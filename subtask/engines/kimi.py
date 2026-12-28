"""Kimi Code CLI (`kimi -p --output-format stream-json`). Tested with 2.1.1.

Kimi 2.1 refuses `--prompt` together with `--auto` ("Cannot combine --prompt
with --auto"); prompt mode already runs tools without asking.
"""

from __future__ import annotations

import json
import math
import os
import time
import tomllib
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from .base import Capabilities, Capacity, CliAdapter, RunContext, describe_command, json_line, short_command


def kimi_home() -> Path:
    return Path(os.environ.get("KIMI_CODE_HOME") or Path.home() / ".kimi-code")


class _ManagedTokenNeedsRefresh(ValueError):
    """The CLI owns OAuth renewal; a read-only quota probe must not trigger it."""


_KIMI_EFFORT_MODELS = {
    "kimi-code/k3-256k",
    "kimi-code/k3",
    "kimi-code/k3.1-pro",
    "kimi-code/k3.1-pro-highspeed",
    "kimi-code/k3.2-flash",
    "kimi-code/kimi-for-coding",
}

_KIMI_DEFAULT_MODEL = "kimi-code/k3.2-flash"
_KIMI_KNOWN_WINDOWS = (
    "limit_5h",
    "limit_7d",
    "limit_month_total",
    "limit_month_code",
    "month_total",
    "month_code",
    "monthTotal",
    "monthCode",
)


def _effective_effort(requested: str, model: str | None) -> str:
    # Managed models expose only low, high and max. Round up so an explicit
    # request is never silently given less reasoning than requested.
    if model is None or model in _KIMI_EFFORT_MODELS:
        return {"medium": "high", "xhigh": "max"}.get(requested, requested)
    return requested


def _managed_account(*, require_fresh: bool = False) -> tuple[str, str]:
    """Read only the configured managed account; never send its token to a custom host."""
    home = kimi_home()
    settings = tomllib.loads((home / "config.toml").read_text())
    providers = settings.get("providers", {})
    if not isinstance(providers, dict):
        raise TypeError("invalid managed Kimi configuration")
    provider = providers.get("managed:kimi-code", {})
    if not isinstance(provider, dict):
        raise TypeError("invalid managed Kimi configuration")
    base = provider.get("base_url", "")
    if not isinstance(base, str):
        raise TypeError("invalid managed Kimi endpoint")
    base = base.rstrip("/")
    if base not in ("https://api.kimi.ai/coding/v1", "https://api.kimi.com/coding/v1"):
        raise ValueError("managed Kimi quota endpoint not configured")
    oauth = provider.get("oauth", {})
    if not isinstance(oauth, dict):
        raise TypeError("invalid managed Kimi authentication")
    key = oauth.get("key", "")
    if oauth.get("storage") != "file" or not isinstance(key, str) or not key.startswith("oauth/"):
        raise ValueError("managed Kimi file authentication not configured")
    name = key.removeprefix("oauth/")
    if not name or Path(name).name != name or "\\" in name or name in (".", ".."):
        raise ValueError("invalid managed Kimi credential reference")
    credentials = json.loads((home / "credentials" / f"{name}.json").read_text())
    if not isinstance(credentials, dict):
        raise TypeError("invalid managed Kimi credentials")
    token = credentials.get("access_token")
    if not isinstance(token, str) or not token:
        raise ValueError("managed Kimi authentication missing")
    expires = credentials.get("expires_at")
    if require_fresh and expires is not None:
        if type(expires) not in (int, float) or not math.isfinite(expires) or expires < 0:
            raise ValueError("invalid managed Kimi token expiry")
        if expires and expires <= time.time() + 10:
            raise _ManagedTokenNeedsRefresh
    return base, token


def _reset(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def parse_capacity(payload: dict) -> Capacity:
    """Use the tightest reported window; missing or malformed windows are not free quota."""
    windows: list[tuple[float, str, float | None]] = []
    usages = payload.get("usages")
    if isinstance(usages, dict):
        seen: set[str] = set()
        ordered_names = [n for n in _KIMI_KNOWN_WINDOWS if n in usages]
        ordered_names += [
            n
            for n, d in usages.items()
            if n not in ordered_names and isinstance(d, dict) and "used_ratio" in d
        ]
        for name in ordered_names:
            if name in seen:
                continue
            seen.add(name)
            detail = usages.get(name)
            if detail is None:
                continue
            if not isinstance(detail, dict):
                raise TypeError("invalid Kimi quota window")
            ratio = detail.get("used_ratio")
            if (
                isinstance(ratio, bool)
                or not isinstance(ratio, (int, float))
                or not math.isfinite(ratio)
                or not 0 <= ratio <= 1
            ):
                raise ValueError("invalid Kimi quota ratio")
            windows.append((100 * (1 - ratio), name, _reset(detail.get("reset_time"))))
    if not windows:
        # Older services return counters instead of normalized ratios.
        details = [("week", payload.get("usage"))]
        limits = payload.get("limits", [])
        if not isinstance(limits, list):
            raise ValueError("invalid Kimi quota limits")
        details.extend(
            (f"window-{i + 1}", row.get("detail")) for i, row in enumerate(limits) if isinstance(row, dict)
        )
        for name, detail in details:
            if not isinstance(detail, dict):
                continue
            raw_limit = detail.get("limit")
            raw_remaining = detail.get("remaining")
            if isinstance(raw_limit, bool) or isinstance(raw_remaining, bool):
                raise TypeError("invalid Kimi quota counters")
            limit = float(raw_limit)
            if raw_remaining is None:
                raw_used = detail.get("used")
                if isinstance(raw_used, bool) or raw_used is None:
                    raise TypeError("invalid Kimi quota counters")
                remaining = limit - float(raw_used)
            else:
                remaining = float(raw_remaining)
            if (
                not math.isfinite(limit)
                or not math.isfinite(remaining)
                or limit <= 0
                or not 0 <= remaining <= limit
            ):
                raise ValueError("invalid Kimi quota counters")
            windows.append((100 * remaining / limit, name, _reset(detail.get("resetTime"))))
    if not windows:
        raise ValueError("Kimi quota windows missing")
    exhausted = [row for row in windows if row[0] <= 0]
    if exhausted:
        with_reset = [row for row in exhausted if row[2] is not None]
        free, _, reset = max(with_reset, key=lambda row: row[2]) if with_reset else exhausted[0]
    else:
        free, _, reset = min(windows, key=lambda row: row[0])
    note = "; ".join(f"{name} {value:.1f}% free" for value, name, _ in windows)
    if reset is not None:
        note += f"; resets {datetime.fromtimestamp(reset, UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}"
    return Capacity(free, "pct_free", "Kimi managed /usages", time.time(), "high", note, reset)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Kimi(CliAdapter):
    name = "kimi"
    family = "kimi"
    binary = "kimi"
    supported = "kimi >=2.1"
    default_timeout_s = 1500.0
    timeout_env_var = "SUBTASK_KIMI_TIMEOUT_S"
    capabilities = Capabilities(
        readonly=False,  # --plan is a mode, not an enforced read-only boundary
        levels=("worktree", "isolated"),
        command_network_off=False,
        cost="none",
        resume=True,
        structured_events=True,
        paid=False,
        notes="no engine sandbox: use level=isolated for a filesystem boundary",
    )

    def help_args(self) -> list[str]:
        return ["--help"]

    def required_flags(self) -> list[str]:
        return ["--output-format", "--prompt", "--session"]

    def auth_state(self) -> str:
        try:
            _managed_account()
            return "present"
        except (OSError, ValueError, TypeError, KeyError):
            return "unknown"

    def capacity(self) -> Capacity:
        from .. import config

        def _probe_url(base: str, token: str) -> Capacity:
            request = urllib.request.Request(
                base + "/usages",
                headers={
                    "Authorization": "Bearer " + token,
                    "User-Agent": "KimiCLI/2.2.0 subtask-mcp",
                },
            )
            # Refuse redirects so a quota response cannot forward the bearer credential.
            opener = urllib.request.build_opener(_NoRedirect())
            with opener.open(request, timeout=10) as response:
                raw = response.read(128 * 1024 + 1)
            if len(raw) > 128 * 1024:
                raise ValueError("Kimi quota response too large")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise TypeError("invalid Kimi quota response")
            return parse_capacity(payload)

        api_key = ""
        try:
            try:
                base, token = _managed_account(require_fresh=True)
            except (_ManagedTokenNeedsRefresh, OSError, ValueError, TypeError, KeyError):
                api_key = config.load_secrets().get("KIMI_API_KEY", "")
                if not api_key:
                    raise
                base, token = "https://api.kimi.com/coding/v1", api_key
            return _probe_url(base, token)
        except _ManagedTokenNeedsRefresh:
            note = "Kimi quota unavailable: CLI token refresh needed; the next Kimi run renews it"
        except urllib.error.HTTPError as exc:
            note = f"Kimi quota HTTP {exc.code}; authentication or service unavailable"
        except (OSError, ValueError, TypeError, KeyError):
            # Do not put provider bodies, configuration values or tokens in tool output.
            note = "Kimi quota unavailable; authentication, network or response not verified"
        return Capacity(None, "pct_free", "Kimi managed /usages", time.time(), "none", note)

    def run(self, ctx: RunContext):
        from .. import jobs

        marker = ctx.folder / "kimi-thinking.json"
        effort = None
        if not ctx.resume:
            effort = ctx.spec.get("effort") or "low"
            if effort not in ("low", "medium", "high", "xhigh", "max"):
                raise ValueError("Invalid Kimi thinking effort; refusing to start session")
            effective = _effective_effort(effort, ctx.spec.get("model"))
            jobs.write_json(marker, {"v": 2, "effort": effort, "effective_effort": effective})
        elif marker.exists():
            recorded = jobs.read_json(marker)
            effort = recorded.get("effort")
            if (
                recorded.get("v") not in (1, 2)
                or effort not in ("low", "medium", "high", "xhigh", "max")
                or effort != (ctx.spec.get("effort") or "low")
            ):
                raise ValueError("Invalid recorded Kimi thinking effort; refusing to change session")
            effective = recorded.get("effective_effort") if recorded["v"] == 2 else effort
            if recorded["v"] == 2 and effective != _effective_effort(effort, ctx.spec.get("model")):
                raise ValueError("Invalid recorded Kimi thinking effort; refusing to change session")
        # Kimi rereads its global default on resume. Restore only the effort
        # pinned by this adapter at session start; leave legacy sessions alone.
        if effort is not None:
            ctx.env = {**ctx.env, "KIMI_MODEL_THINKING_EFFORT": effective}
        return super().run(ctx)

    def argv(self, ctx: RunContext) -> list[str]:
        empty_skills = kimi_home() / "empty-skills"
        try:
            empty_skills.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        argv = ["kimi", "--output-format", "stream-json"]
        if ctx.spec.get("model"):
            argv += ["-m", ctx.spec["model"]]
        elif not ctx.resume:
            argv += ["-m", _KIMI_DEFAULT_MODEL]
        if ctx.resume:
            argv += ["-S", ctx.resume] if ctx.resume != "continue" else ["-c"]
        argv += ["--skills-dir", str(empty_skills)]
        return argv + ["-p", ctx.prompt]

    def parse(self, line: str, state: dict) -> str | None:
        event = json_line(line)
        if not event:
            return None
        role = event.get("role")
        if role == "meta" and event.get("type") == "session.resume_hint":
            state["session"] = event.get("session_id")
        elif role == "assistant":
            if event.get("content"):
                content = event["content"]
                state["text"].append(content if isinstance(content, str) else json.dumps(content))
            for call in event.get("tool_calls") or []:
                fn = call.get("function") or {}
                name = fn.get("name", "tool")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                state.setdefault("pending", {})[call.get("id")] = args.get("command")
                if args.get("command"):
                    return describe_command(short_command(args["command"]))
                target = args.get("path") or args.get("file_path") or args.get("pattern") or ""
                return f"{name} {Path(str(target)).name}".strip()
        elif role == "tool":
            command = state.get("pending", {}).pop(event.get("tool_call_id"), None)
            if command:
                state["commands"].append({"command": short_command(command), "exit_code": None})
        return None
