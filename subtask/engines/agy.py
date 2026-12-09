"""Google Antigravity CLI (`agy --output-format stream-json -p`). Tested with agy >=0.1."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

from .base import Capabilities, Capacity, CliAdapter, RunContext, describe_command, json_line, short_command

AGY_USAGE_CACHE_TTL_S = 600.0

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
_USAGE_LINE_RE = re.compile(
    r"^\s*(?P<group>.+?)(?:\t|\s{2,})(?P<window>.+?)(?:\t|\s+)(?P<pct>\d+(?:\.\d+)?)%(?:(?:\t|\s+)(?P<reset>.+))?$"
)
_EXIT_CODE_RE = re.compile(r"Command exited with code (-?\d+)\.")
_QUOTA_RE = re.compile(r"\b429\b|quota|usage limit|rate limit|exhausted", re.IGNORECASE)
_TARGET_KEYS = ("Path", "AbsolutePath", "TargetFile", "path", "file_path", "pattern")
_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_EFFORT_SUFFIXES = tuple(f"-{level}" for level in _EFFORTS)
_XHIGH_MODELS = frozenset(("gemini-4-hydrogen", "gemini-4-neon"))
_HIGH_ONLY_MODELS = frozenset(("gemini-4-carbon", "claude-sonnet-5-5", "claude-opus-5-5"))


def agy_home() -> Path:
    return Path(os.environ.get("AGY_HOME") or Path.home() / ".gemini" / "antigravity-cli")


def _parse_reset_ts(raw: str | None) -> float | None:
    if not raw:
        return None
    token = raw.strip()
    if not token:
        return None
    try:
        dt = datetime.fromisoformat(token)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    ts = dt.timestamp()
    return ts if ts >= 86400 else None


def parse_usage_output(text: str, *, model_group: str = "gemini") -> Capacity:
    """Parse `agy usage` output into a Capacity, selecting the tightest matching window."""
    cleaned = _ANSI_RE.sub("", text).replace("\r", "\n")
    rows: list[tuple[str, str, float, float | None]] = []
    for line in cleaned.splitlines():
        match = _USAGE_LINE_RE.match(line)
        if not match:
            continue
        pct = float(match.group("pct"))
        if 0.0 <= pct <= 100.0:
            rows.append(
                (
                    match.group("group").strip(),
                    match.group("window").strip(),
                    pct,
                    _parse_reset_ts(match.group("reset")),
                )
            )
    if not rows:
        raise ValueError("agy usage windows missing")
    needle = "claude" if "claude" in model_group.lower() else "gemini"
    selected = [row for row in rows if needle in row[0].lower()] or rows
    min_pct = min(pct for _, _, pct, _ in selected)
    tightest_reset = next(
        (reset for _, _, pct, reset in selected if pct == min_pct and reset is not None), None
    )
    note = "; ".join(f"{group} {window} {pct:g}% free" for group, window, pct, _ in selected)
    return Capacity(min_pct, "pct_free", "agy usage", time.time(), "high", note, resets_at=tightest_reset)


def _resolve_model_and_effort(
    requested_model: str | None,
    effort: str | None,
    default_model: str | None,
) -> tuple[str | None, str | None]:
    """Return `(model, effort)` with suffixed models omitting `--effort` and unsupported levels clamped."""
    model = requested_model or default_model
    if model and model.endswith(_EFFORT_SUFFIXES):
        return model, None
    if effort not in _EFFORTS:
        return model, None
    if model in _XHIGH_MODELS and effort == "max":
        return model, "xhigh"
    if model in _HIGH_ONLY_MODELS and effort in ("xhigh", "max"):
        return model, "high"
    return model, effort


def _record_error(state: dict, err: str) -> None:
    state["error"] = err
    if _QUOTA_RE.search(err):
        state["quota"] = True
        state["error_kind"] = "quota exhausted"


def _usage_cache_ttl() -> float:
    raw = os.environ.get("SUBTASK_AGY_USAGE_CACHE_S", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return AGY_USAGE_CACHE_TTL_S


def _usage_cache_path() -> Path:
    from .. import live_limits

    return live_limits.CACHE_FILE.parent / "agy-usage-cache.json"


def _read_cached_usage(cache_path: Path, ttl: float) -> Capacity | None:
    if ttl <= 0:
        return None
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    ts = data.get("ts")
    val = data.get("value")
    if not isinstance(ts, (int, float)) or not isinstance(val, (int, float)):
        return None
    if time.time() - float(ts) >= ttl:
        return None
    resets = data.get("resets_at")
    return Capacity(
        float(val),
        str(data.get("unit") or "pct_free"),
        str(data.get("source") or "agy usage"),
        float(ts),
        str(data.get("confidence") or "high"),
        str(data.get("note") or ""),
        resets_at=float(resets) if isinstance(resets, (int, float)) else None,
    )


def _write_cached_usage(cache_path: Path, cap: Capacity) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "value": cap.value,
            "unit": cap.unit,
            "source": cap.source,
            "ts": cap.ts,
            "confidence": cap.confidence,
            "note": cap.note,
            "resets_at": cap.resets_at,
        }
        tmp = cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(cache_path)
    except OSError:
        pass


def probe_usage(*, binary: str = "agy", timeout: float = 15.0, force: bool = False) -> Capacity:
    """Read `agy usage` through a shared file-locked cache so engines/limits do not stampede."""
    ttl = 0.0 if force else _usage_cache_ttl()
    cache_path = _usage_cache_path()
    cached = _read_cached_usage(cache_path, ttl)
    if cached is not None:
        return cached

    def _run_probe() -> Capacity:
        exe = shutil.which(binary) or binary
        done = subprocess.run(
            [exe, "usage"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        if done.returncode != 0:
            raise RuntimeError(f"agy usage exited {done.returncode}")
        cap = parse_usage_output(done.stdout or done.stderr or "")
        _write_cached_usage(cache_path, cap)
        return cap

    if ttl <= 0:
        return _run_probe()

    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with (cache_path.with_suffix(".lock")).open("a", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            cached = _read_cached_usage(cache_path, ttl)
            if cached is not None:
                return cached
            return _run_probe()
    except OSError:
        return _run_probe()


class Agy(CliAdapter):
    name = "agy"
    family = "agy"
    binary = "agy"
    model = "gemini-4-hydrogen"
    supported = "agy >=0.1"
    default_timeout_s = 1500.0
    timeout_env_var = "SUBTASK_AGY_TIMEOUT_S"
    capabilities = Capabilities(
        readonly=False,
        levels=("worktree", "isolated"),
        command_network_off=False,
        cost="none",
        resume=True,
        structured_events=True,
        paid=False,
        notes="Antigravity CLI subscription quota; use level=isolated for a filesystem boundary",
    )

    def help_args(self) -> list[str]:
        return ["--help"]

    def required_flags(self) -> list[str]:
        return ["--output-format", "--print", "--conversation", "--dangerously-skip-permissions"]

    def auth_state(self) -> str:
        home = agy_home()
        if (home / "settings.json").is_file():
            return "present"
        if home.is_dir() and any(home.iterdir()):
            return "present"
        return "unknown"

    def capacity(self) -> Capacity:
        try:
            return probe_usage(binary=self.binary, timeout=15.0)
        except (OSError, subprocess.TimeoutExpired, ValueError, RuntimeError):
            return Capacity(None, "pct_free", "agy usage", time.time(), "none", "agy usage unavailable")

    def argv(self, ctx: RunContext) -> list[str]:
        argv = [
            "agy",
            "--output-format",
            "stream-json",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
        ]
        model, effort = _resolve_model_and_effort(ctx.spec.get("model"), ctx.spec.get("effort"), self.model)
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        if ctx.resume:
            argv += ["--conversation", ctx.resume] if ctx.resume != "continue" else ["--continue"]
        return argv + ["-p", ctx.prompt]

    def parse(self, line: str, state: dict) -> str | None:
        event = json_line(line)
        if not event:
            return None
        kind = event.get("event")
        su = event.get("step_update") if isinstance(event.get("step_update"), dict) else {}
        res = event.get("result") if isinstance(event.get("result"), dict) else {}
        conv_id = event.get("conversation_id") or su.get("conversation_id") or res.get("conversation_id")
        if isinstance(conv_id, str) and conv_id:
            state["session"] = conv_id

        if kind == "step_update":
            step_type = su.get("step_type")
            if step_type == "tool":
                info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
                tool = su.get("tool_name") or info.get("name") or "tool"
                cmd = params.get("CommandLine") or params.get("command")
                step_state = su.get("state")
                if step_state == "DONE" and cmd:
                    output = info.get("output")
                    exit_code = None
                    if isinstance(output, str):
                        match = _EXIT_CODE_RE.search(output)
                        if match:
                            exit_code = int(match.group(1))
                    state["commands"].append({"command": short_command(cmd), "exit_code": exit_code})
                elif step_state == "ACTIVE":
                    if cmd:
                        return describe_command(short_command(cmd))
                    target = next((params.get(k) for k in _TARGET_KEYS if params.get(k)), "")
                    return f"{tool} {Path(str(target)).name}".strip() if target else str(tool)
            elif step_type == "agent_response":
                delta = su.get("text_delta")
                if isinstance(delta, str) and delta:
                    deltas = state.setdefault("_deltas", [])
                    deltas.append(delta)
                    state["text"] = ["".join(deltas)]
        elif kind == "result":
            resp = res.get("response")
            if isinstance(resp, str) and resp.strip():
                state["text"] = [resp]
            elif state.get("_deltas") and not state["text"]:
                state["text"] = ["".join(state["_deltas"])]
            usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
            for key, value in usage.items():
                if isinstance(value, int) and not isinstance(value, bool):
                    state["tokens"][key] = value
            status = res.get("status")
            if status not in (None, "SUCCESS"):
                _record_error(state, str(res.get("error") or res.get("message") or status)[:500])
        elif kind == "error":
            raw_err = event.get("error") or event.get("message") or "agy error"
            err = raw_err.get("message") if isinstance(raw_err, dict) else raw_err
            _record_error(state, str(err)[:500])
        return None
