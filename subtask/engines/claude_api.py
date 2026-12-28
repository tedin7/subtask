"""Claude models through the Claude Agent SDK, paid with the API key (monthly cap)."""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from .. import config
from .base import Adapter, Capabilities, Capacity, Outcome, RunContext, describe_command, short_command

KEY_2 = "ANTHROPIC_API_KEY_2"  # second Claude Platform key, own limit group claude-api2
READONLY_TOOLS = ["Read", "Grep", "Glob", "WebSearch"]
WORK_TOOLS = ["Bash", "Read", "Edit", "Write", "Grep", "Glob", "WebSearch"]
DISABLED_PLUGINS = {
    "subtask@subtask": False,
    "basedpyright@claude-code-lsps": False,
    "pyright@claude-code-lsps": False,
    "rust-analyzer-lsp@claude-plugins-official": False,
    "stripe@claude-plugins-official": False,
    "security-guidance@claude-plugins-official": False,
    "modern-web-guidance@googlechrome": False,
}
SUMMARY_RULE = (
    "\n\nWhen you finish, end your answer with a section that starts with the exact "
    'line "## Summary" and has at most 10 short lines. Put the answer itself first '
    "(the findings, the decision, the numbers), then files touched, commits, tests "
    "run, what is left. The caller reads only this section. Use the task language."
)


# USD per million tokens: input, output, cache write (5 min), cache read. Anthropic list
# prices (platform.claude.com pricing, Claude 5 family). Unknown models use the Opus row.
PRICES_USD_M = {
    "haiku": (0.10, 0.50, 0.125, 0.01),
    "sonnet": (2.00, 10.00, 2.50, 0.20),
    "opus": (4.00, 20.00, 5.00, 0.20),
}
ADAPTION_PRICES_USD_M = (0.30, 1.20, 0.30, 0.006)
ADAPTION_CLI_BUDGET_SCALE = float(os.environ.get("SUBTASK_ADAPTION_CLI_BUDGET_SCALE", "8.0"))


def _adaption_bridge_url(model: str) -> str | None:
    """Return local Adaption bridge base URL for Sonnet and Haiku runs when enabled and healthy."""
    model_low = (model or "").lower()
    is_sonnet = "sonnet" in model_low
    is_haiku = "haiku" in model_low
    if not is_sonnet and not is_haiku:
        return None
    if is_sonnet:
        raw_toggle = os.environ.get("ARVOS_ADAPTION_SONNET")
    else:
        raw_toggle = os.environ.get("ARVOS_ADAPTION_HAIKU")
        if raw_toggle is None:
            raw_toggle = os.environ.get("ARVOS_ADAPTION_SONNET")
    toggle = (raw_toggle if raw_toggle is not None else "on").strip().lower()
    if toggle in ("off", "0", "false", "no"):
        return None
    if "PYTEST_CURRENT_TEST" in os.environ and (raw_toggle or "").strip().lower() != "on":
        return None

    base = os.environ.get("ARVOS_ADAPTION_BRIDGE_URL", "http://127.0.0.1:18230").rstrip("/")
    if not base:
        return None

    health_url = f"{base}/health"
    try:
        with urllib.request.urlopen(health_url, timeout=1.0) as resp:
            status = getattr(resp, "status", None)
            if status is None and hasattr(resp, "getcode"):
                status = resp.getcode()
            if status != 200:
                return None
            if is_haiku:
                payload = json.loads(resp.read().decode("utf-8"))
                if not isinstance(payload, dict) or not payload.get("haiku_model"):
                    return None
            return base
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None


def _adaption_usage_cost(usage: dict) -> float:
    """USD of one Adaption bridge response from its usage block (qwen3.5-397b rates)."""
    inp, out, write, read = ADAPTION_PRICES_USD_M
    tokens = (
        inp * int(usage.get("input_tokens") or 0)
        + out * int(usage.get("output_tokens") or 0)
        + write * int(usage.get("cache_creation_input_tokens") or 0)
        + read * int(usage.get("cache_read_input_tokens") or 0)
    )
    return tokens / 1e6


def usage_cost(model: str | None, usage: dict) -> float:
    """USD of one API response from its usage block, at list price."""
    family = next((k for k in PRICES_USD_M if k in (model or "").lower()), "opus")
    inp, out, write, read = PRICES_USD_M[family]
    tokens = (
        inp * int(usage.get("input_tokens") or 0)
        + out * int(usage.get("output_tokens") or 0)
        + write * int(usage.get("cache_creation_input_tokens") or 0)
        + read * int(usage.get("cache_read_input_tokens") or 0)
    )
    return tokens / 1e6


def _helper_path(key_name: str = "ANTHROPIC_API_KEY") -> Path:
    suffix = key_name.removeprefix("ANTHROPIC_API_KEY").lower().replace("_", "-")
    return config.HOME / f"key-helper{suffix}.sh"


def key_helper(key_name: str = "ANTHROPIC_API_KEY") -> Path:
    """Script that prints the key, so the key is never in the agent's environment."""
    helper = _helper_path(key_name)
    helper.parent.mkdir(parents=True, exist_ok=True)
    tmp = helper.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(
        f"#!{sys.executable}\nfrom subtask.config import load_secrets\nprint(load_secrets().get({key_name!r}, ''))\n"
    )
    tmp.chmod(0o700)
    os.replace(tmp, helper)  # atomic: other workers may be running it right now
    return helper


def settings(
    sandbox: bool, git_dir: str | None, network_off: bool = False, key_name: str = "ANTHROPIC_API_KEY"
) -> str:
    """Per-run settings: OS sandbox for Bash, and best-effort read denies on secrets.

    Not a hard boundary: an agent running as the same user can still find a way to
    read files it may not Read. Use level="isolated" for a filesystem boundary.
    """
    secret_paths = [
        str(config.ENV_FILE),
        str(config.HOME / "key-helper.sh"),
        str(_helper_path(KEY_2)),
        str(Path.home() / ".claude" / ".credentials.json"),
    ]
    data: dict = {
        "enabledPlugins": DISABLED_PLUGINS,
        "permissions": {
            "deny": [f"{tool}(/{p})" for p in secret_paths for tool in ("Read", "Edit", "Write")]
            + [f"Bash(*{p}*)" for p in secret_paths]
            + [f"Bash(*{p.replace(str(Path.home()), '~')}*)" for p in secret_paths]
        },
        "apiKeyHelper": str(key_helper(key_name)),
    }
    if sandbox:
        data["sandbox"] = {
            "enabled": True,
            "allowUnsandboxedCommands": False,
            "failIfUnavailable": True,
            "filesystem": {
                # git data of a worktree lives in the main repo's .git: commits need it
                "allowWrite": [str(Path.home() / ".cache")] + ([git_dir] if git_dir else []),
                "denyRead": secret_paths,
                "denyWrite": secret_paths,
            },
        }
        if network_off:
            data["sandbox"]["network"] = {"allowedDomains": []}
    return json.dumps(data)


def api_env(
    key_name: str = "ANTHROPIC_API_KEY", *, readonly: bool = False, cwd: str | None = None
) -> dict[str, str]:
    env = {
        "IS_SANDBOX": "1",
        "ANTHROPIC_API_KEY": "",  # key comes from apiKeyHelper only
        "FORCE_PROMPT_CACHING_5M": "1",
        "CLAUDE_CODE_DISABLE_1M_CONTEXT": "1",
        "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "80",
    }
    if readonly and cwd and not (Path(cwd) / "CLAUDE.md").is_file():
        env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] = "1"
    secrets = config.load_secrets()
    if not secrets.get(key_name):
        raise RuntimeError(f"{key_name} missing (file {config.ENV_FILE})")
    if key_name == "ANTHROPIC_API_KEY" and secrets.get("ANTHROPIC_WORKSPACE_ID"):
        env["ANTHROPIC_CUSTOM_HEADERS"] = f"anthropic-workspace-id: {secrets['ANTHROPIC_WORKSPACE_ID']}"
    return env


class ClaudeApi(Adapter):
    family = "api"
    module = "claude_agent_sdk"
    capabilities = Capabilities(
        readonly=True,
        levels=("worktree", "sandbox"),
        command_network_off=True,
        cost="usd",
        resume=True,
        structured_events=True,
        paid=True,
        notes="sandbox = Claude Code OS sandbox (bubblewrap on Linux), same user",
    )

    def __init__(self, name: str, model: str, key_name: str = "ANTHROPIC_API_KEY") -> None:
        self.name, self.model, self.key_name = name, model, key_name

    def uses_adaption_bridge(self, model: str | None = None) -> bool:
        return bool(_adaption_bridge_url(model or self.model))

    def auth_state(self) -> str:
        return "present" if config.load_secrets().get(self.key_name) else "missing"

    def probe(self):
        probe = super().probe()
        try:
            import importlib.metadata as md

            probe.version = "claude-agent-sdk " + md.version("claude-agent-sdk")
        except Exception:  # noqa: BLE001
            probe.installed, probe.problems = False, ["claude-agent-sdk not installed"]
        probe.auth = self.auth_state()
        return probe

    def capacity(self) -> Capacity:
        from .. import capacity, ledger

        cap = config.MONTHLY_CAP_USD
        bridged = self.uses_adaption_bridge()
        proven = bridged or capacity.provider_ok_recently(self.key_name)
        if not bridged:
            if self.auth_state() == "missing":  # F-15979: no key, no room: never listed as available
                return Capacity(0.0, "pct_free", "key check", time.time(), "high",
                                f"{self.key_name} missing: engine unavailable")  # fmt: skip
            if not proven and capacity.key_rejected_by_report(self.key_name):
                return Capacity(0.0, "pct_free", "live cost report", time.time(), "high",
                                "provider rejected the key (HTTP 401): engine unavailable")  # fmt: skip
        left = cap - ledger.committed()
        if bridged:
            gl = ledger.group_left("adaption")
        else:
            from .. import live_limits

            gl = ledger.group_left(live_limits.group_of(self.name))
        if gl is not None and gl[0] < left:
            left, cap = gl
        return Capacity(
            max(0.0, 100 * left / cap) if cap > 0 else 0.0,
            "pct_free",
            "local ledger vs monthly cap",
            time.time(),
            "high" if proven else "low",
            f"{left:.2f}$ of {cap:.0f}$ left this month; provider credit unknown"
            + ("" if proven else "; no successful provider call in 24h"),
        )

    def run(self, ctx: RunContext) -> Outcome:
        import asyncio  # lazy: 60+ ms at import, only the worker needs it

        model = ctx.spec.get("model") or self.model
        bridge_url = _adaption_bridge_url(model)

        if bridge_url is None and self.key_name == KEY_2:  # the second key has its own limit, checked here
            from .. import ledger
            from ..live_limits import _ledger_spent

            limit = config.ENGINE_LIMITS_USD.get("claude-api2")
            if limit is None:
                raise RuntimeError("claude-api2 monthly limit is not configured")
            if limit is not None and limit - _ledger_spent("claude-api2") < float(
                ctx.spec.get("max_usd") or 0
            ):
                raise RuntimeError("claude-api2 monthly limit reached")
            # Queued or resumed jobs may run after the admission check succeeded.
            if config.load_secrets().get("ANTHROPIC_ADMIN_KEY_2"):
                from ..live_limits import require_claude_api2_report

                spent = require_claude_api2_report()
                if ledger.group_used_with_bill("claude-api2", spent) > limit:
                    raise RuntimeError("claude-api2 monthly limit reached")

        self._bridge_url = bridge_url
        try:
            return asyncio.run(self._run(ctx))
        finally:
            self._bridge_url = None

    async def _run(self, ctx: RunContext) -> Outcome:
        from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, query

        spec = ctx.spec
        model = spec.get("model") or self.model
        bridge_url = getattr(self, "_bridge_url", None)
        if bridge_url is None:
            bridge_url = _adaption_bridge_url(model)

        readonly = spec.get("readonly", False)
        policy = spec.get("policy") or {}
        sandbox = not readonly and policy.get("level", "sandbox") != "worktree"
        stderr_lines: list[str] = []
        run_env = {**ctx.env, **api_env(self.key_name, readonly=readonly, cwd=spec.get("cwd"))}
        if bridge_url:
            run_env["ANTHROPIC_BASE_URL"] = bridge_url
            run_env["ANTHROPIC_API_KEY"] = "adaption-bridge"
            todo_code = str(spec.get("todo_code") or spec.get("todo") or "").strip()
            if not todo_code and ctx.prompt:
                match = re.search(r"\b([TFR]-\d+)\b", ctx.prompt)
                if match:
                    todo_code = match.group(1)
            if todo_code:
                header = f"X-Arvos-Todo: {todo_code}"
                existing = run_env.get("ANTHROPIC_CUSTOM_HEADERS", "").strip()
                run_env["ANTHROPIC_CUSTOM_HEADERS"] = f"{existing}\n{header}" if existing else header

        if bridge_url and model == "sonnet":
            cli_model = "claude-sonnet-4-6"
        elif bridge_url and model == "haiku":
            cli_model = "claude-haiku-4-5-20251001"
        else:
            cli_model = model

        options = ClaudeAgentOptions(
            cli_path="/root/.local/bin/claude"
            if (bridge_url and os.path.exists("/root/.local/bin/claude"))
            else None,
            cwd=spec["cwd"],
            model=cli_model,
            max_turns=spec["max_turns"],
            max_budget_usd=round(float(spec["max_usd"]) * ADAPTION_CLI_BUDGET_SCALE, 2)
            if bridge_url
            else spec["max_usd"],
            effort=spec["effort"],
            permission_mode="dontAsk" if readonly else "bypassPermissions",
            tools=READONLY_TOOLS if readonly else WORK_TOOLS,
            allowed_tools=READONLY_TOOLS if readonly else [],
            disallowed_tools=["mcp__*", "WebFetch"] if readonly else ["mcp__*"],
            strict_mcp_config=True,
            extra_args={"disable-slash-commands": None},
            settings=settings(sandbox, spec.get("git_dir"), policy.get("untrusted", False), self.key_name),
            system_prompt={"type": "preset", "preset": "claude_code", "append": SUMMARY_RULE},
            env=run_env,
            resume=ctx.resume,
            stderr=stderr_lines.append,
        )
        out = Outcome(ok=False, subtype="no result", result="", session_id=ctx.resume)
        pending: dict[str, str] = {}
        turns = 0
        seen: dict[str, float] = {}  # message id -> cost; one API reply can arrive as several messages
        meter = getattr(ctx.started, "meter", None)
        is_adaption = bool(bridge_url)
        try:
            async for message in query(prompt=ctx.prompt, options=options):
                self._on_message(ctx, message, out, pending, seen, meter, is_adaption=is_adaption)
                if isinstance(message, AssistantMessage):
                    turns += 1
                elif isinstance(message, ResultMessage):
                    usage = message.usage or {}
                    if is_adaption:
                        has_tokens = any(
                            int(usage.get(k) or 0) > 0
                            for k in (
                                "input_tokens",
                                "output_tokens",
                                "cache_creation_input_tokens",
                                "cache_read_input_tokens",
                            )
                        )
                        cost_usd = (
                            _adaption_usage_cost(usage)
                            if has_tokens
                            else (message.total_cost_usd or 0.0) * 0.15
                        )
                    else:
                        cost_usd = message.total_cost_usd or 0.0
                    out = Outcome(
                        ok=not message.is_error and message.subtype == "success",
                        subtype=message.subtype,
                        result=message.result or "",
                        session_id=message.session_id,
                        cost_usd=cost_usd,
                        turns=message.num_turns,
                        tokens={k: v for k, v in usage.items() if isinstance(v, int)},
                        commands=out.commands,
                    )
        except Exception as exc:
            tail = " | ".join(line.strip() for line in stderr_lines[-6:] if line.strip())
            raise RuntimeError(f"{exc}" + (f" - stderr: {tail[:600]}" if tail else "")) from exc
        out.turns = out.turns or turns
        return out

    @staticmethod
    def _on_message(
        ctx: RunContext,
        message,
        out: Outcome,
        pending: dict,
        seen: dict,
        meter,
        *,
        is_adaption: bool = False,
    ) -> None:
        from claude_agent_sdk import (
            AssistantMessage,
            ResultMessage,
            ToolResultBlock,
            ToolUseBlock,
            UserMessage,
        )

        if isinstance(message, (AssistantMessage, ResultMessage)):
            ctx.started.set()  # only a reply from the API can cost money; the init message cannot
        if isinstance(message, AssistantMessage):
            if message.usage:
                key = message.message_id or f"#{len(seen)}"
                seen[key] = (
                    _adaption_usage_cost(message.usage)
                    if is_adaption
                    else usage_cost(message.model, message.usage)
                )
                if meter:
                    meter(sum(seen.values()))
            for block in message.content:
                if isinstance(block, ToolUseBlock):
                    text = _tool_text(block.name, block.input)
                    if block.name == "Bash":
                        pending[block.id] = short_command(block.input.get("command"))
                    ctx.emit("tool", text, source="adapter")
        elif isinstance(message, UserMessage) and isinstance(message.content, list):
            for block in message.content:
                if isinstance(block, ToolResultBlock) and block.tool_use_id in pending:
                    out.commands.append(
                        {"command": pending.pop(block.tool_use_id), "exit_code": 1 if block.is_error else 0}
                    )


def _tool_text(name: str, args: dict) -> str:
    if name == "Bash":
        return describe_command(short_command(args.get("command")))
    target = args.get("file_path") or args.get("path") or args.get("pattern") or args.get("query") or ""
    verb = {"Read": "reading", "Edit": "editing", "Write": "writing", "Grep": "searching", "Glob": "listing"}
    return f"{verb.get(name, name)} {Path(str(target)).name if '/' in str(target) else target}".strip()[:90]
