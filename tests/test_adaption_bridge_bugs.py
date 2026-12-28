"""Tests for Adaption bridge isolation and CLI budget scaling (T-1014236)."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import types
from pathlib import Path
from unittest.mock import patch

import pytest

from subtask import capacity, config, core, ledger, live_limits
from subtask.engines import registry
from subtask.engines.base import RunContext
from subtask.engines.claude_api import ADAPTION_CLI_BUDGET_SCALE, ClaudeApi


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(config, "MONTHLY_CAP_USD", 100.0)
    monkeypatch.setattr(config, "load_secrets", lambda: {"ANTHROPIC_API_KEY": "sk-ant-test"})

    engines = {
        "haiku-api": ClaudeApi("haiku-api", "claude-haiku-4-5-20251001"),
        "sonnet-api": ClaudeApi("sonnet-api", "claude-sonnet-4-6"),
        "opus-api": ClaudeApi("opus-api", "claude-opus-4-6"),
    }
    monkeypatch.setattr(registry, "all_engines", lambda: engines)
    monkeypatch.setenv("ARVOS_ADAPTION_SONNET", "on")

    # Simulate healthy local Adaption bridge so sonnet-api uses the bridge while haiku/opus do not.
    monkeypatch.setattr(
        "subtask.engines.claude_api._adaption_bridge_url",
        lambda model: "http://127.0.0.1:18230" if "sonnet" in (model or "").lower() else None,
    )
    return engines


def test_anthropic_credit_block_isolated_from_bridged_sonnet(isolated_env) -> None:
    engines = isolated_env
    assert engines["sonnet-api"].uses_adaption_bridge() is True
    assert engines["haiku-api"].uses_adaption_bridge() is False
    assert engines["opus-api"].uses_adaption_bridge() is False

    # Failure on haiku-api must block haiku-api and opus-api, leaving bridged sonnet-api admissible.
    assert capacity.note_provider_failure(engines["haiku-api"], "Credit balance is too low") is True

    snap = capacity.snapshot(refresh=True)
    assert snap["haiku-api"]["value"] == 0.0
    assert snap["opus-api"]["value"] == 0.0
    assert snap["sonnet-api"]["value"] == 100.0
    assert snap["sonnet-api"]["confidence"] == "high"

    # A success on bridged sonnet-api must NOT clear the Anthropic block on haiku-api or opus-api.
    capacity.clear_provider_block(engines["sonnet-api"])
    snap_after = capacity.snapshot(refresh=True)
    assert snap_after["haiku-api"]["value"] == 0.0
    assert snap_after["opus-api"]["value"] == 0.0
    assert snap_after["sonnet-api"]["value"] == 100.0


def test_stale_anthropic_hint_ignored_when_bridged_but_non_anthropic_honored(isolated_env) -> None:
    # Pre-existing Anthropic credit exhausted hint on sonnet-api is ignored when bridge is active.
    capacity.note_exhausted("sonnet-api", time.time() + 3600, "provider credit exhausted")
    snap = capacity.snapshot(refresh=True)
    assert snap["sonnet-api"]["value"] == 100.0

    # Non-Anthropic quota hint on sonnet-api is still honored even when bridge is active.
    capacity.note_exhausted("sonnet-api", time.time() + 3600, "bridge rate limit exceeded")
    snap_rate_limited = capacity.snapshot(refresh=True)
    assert snap_rate_limited["sonnet-api"]["value"] == 0.0
    assert snap_rate_limited["sonnet-api"]["note"] == "bridge rate limit exceeded"


def test_bridged_capacity_bypasses_missing_key_and_401_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(config, "MONTHLY_CAP_USD", 100.0)
    monkeypatch.setattr(config, "load_secrets", dict)
    monkeypatch.setattr(capacity, "key_rejected_by_report", lambda _k: True)
    monkeypatch.setattr(
        "subtask.engines.claude_api._adaption_bridge_url",
        lambda model: "http://127.0.0.1:18230" if "sonnet" in (model or "").lower() else None,
    )

    sonnet = ClaudeApi("sonnet-api", "claude-sonnet-4-6")
    cap = sonnet.capacity()
    assert cap.value == 100.0
    assert cap.source == "local ledger vs monthly cap"
    assert cap.confidence == "high"


def test_run_scales_max_budget_usd_only_when_adaption_bridge_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(config, "load_secrets", lambda: {"ANTHROPIC_API_KEY": "sk-ant-test"})

    captured_options: list[object] = []

    class FakeClaudeAgentOptions:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class FakeResultMessage:
        def __init__(self):
            self.is_error = False
            self.subtype = "success"
            self.result = "ok"
            self.session_id = "sess-1"
            self.total_cost_usd = 0.25
            self.num_turns = 1
            self.usage = {"input_tokens": 100, "output_tokens": 50}

    async def fake_query(prompt, options):
        captured_options.append(options)
        yield FakeResultMessage()

    fake_sdk = types.ModuleType("claude_agent_sdk")
    fake_sdk.AssistantMessage = type("AssistantMessage", (), {})
    fake_sdk.UserMessage = type("UserMessage", (), {})
    fake_sdk.ToolUseBlock = type("ToolUseBlock", (), {})
    fake_sdk.ToolResultBlock = type("ToolResultBlock", (), {})
    fake_sdk.ClaudeAgentOptions = FakeClaudeAgentOptions
    fake_sdk.ResultMessage = FakeResultMessage
    fake_sdk.query = fake_query
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", fake_sdk)

    adapter = ClaudeApi("sonnet-api", "claude-sonnet-4-6")
    spec = {
        "cwd": str(tmp_path),
        "model": "claude-sonnet-4-6",
        "max_turns": 5,
        "max_usd": 1.25,
        "effort": "medium",
        "readonly": True,
    }
    ctx = RunContext(
        job_id="j-1",
        spec=spec,
        prompt="hello",
        resume=None,
        attempt=1,
        folder=tmp_path,
        emit=lambda *a, **kw: None,
        started=threading.Event(),
        wrap=lambda argv, env: (argv, env),
        env={},
    )

    # 1. Bridge active -> max_budget_usd is scaled by ADAPTION_CLI_BUDGET_SCALE (default 8.0), spec untouched.
    with patch("subtask.engines.claude_api._adaption_bridge_url", return_value="http://127.0.0.1:18230"):
        asyncio.run(adapter._run(ctx))
    assert captured_options[-1].max_budget_usd == round(1.25 * ADAPTION_CLI_BUDGET_SCALE, 2)
    assert spec["max_usd"] == 1.25

    # 2. Bridge off -> max_budget_usd is unscaled.
    with patch("subtask.engines.claude_api._adaption_bridge_url", return_value=None):
        asyncio.run(adapter._run(ctx))
    assert captured_options[-1].max_budget_usd == 1.25


def test_bridged_sonnet_api2_isolated_from_claude_api2_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(config, "MONTHLY_CAP_USD", 100.0)
    monkeypatch.setattr(config, "ENGINE_LIMITS_USD", {"claude-api2": 20.0})
    monkeypatch.setattr(config, "load_secrets", dict)
    monkeypatch.setattr(live_limits, "cached_spent", lambda _g: None)

    sonnet2 = ClaudeApi("sonnet-api2", "claude-sonnet-4-6")
    engines = {"sonnet-api2": sonnet2}
    monkeypatch.setattr(registry, "all_engines", lambda: engines)
    monkeypatch.setattr(registry, "get", lambda name: engines.get(name))
    monkeypatch.setattr(registry, "names", lambda: list(engines.keys()))
    monkeypatch.setattr(
        "subtask.engines.claude_api._adaption_bridge_url",
        lambda model: "http://127.0.0.1:18230" if "sonnet" in (model or "").lower() else None,
    )
    monkeypatch.setattr(core, "_spawn", lambda job_id, *extra: {"pid": 999999})

    # Fill claude-api2 cap completely (20.0 USD).
    assert ledger.reserve("r-full", "j-full", 20.0, engine="sonnet-api2", group="claude-api2") is not None
    assert ledger.close("r-full", 20.0, "settle") == 20.0
    assert live_limits._ledger_spent("claude-api2") == 20.0

    # With bridge active, sonnet-api2 start/reserve/settle succeeds under group 'adaption'.
    started = core.start("bridged task", engine="sonnet-api2", cwd=str(tmp_path), max_usd=5.0)
    assert " started " in started
    job_id = started.split()[0]
    rid = f"{job_id}#1"
    assert ledger.close(rid, 3.0, "settle") == 3.0

    rows = ledger.spend_rows()
    by_rid = {r.get("rid"): r for r in rows if r.get("rid") == rid}
    assert by_rid[rid]["group"] == "adaption"
    assert live_limits._ledger_spent("adaption") == 3.0
    assert "adaption" in config.ENGINE_LIMIT_GROUPS
    assert live_limits._ledger_spent("claude-api2") == 20.0
    assert ledger._group_committed(ledger.month_of(), "adaption") == 3.0
    assert ledger._group_committed(ledger.month_of(), "claude-api2") == 20.0

    # Still honors MONTHLY_CAP_USD when total committed would exceed cap.
    monkeypatch.setattr(config, "MONTHLY_CAP_USD", 22.0)
    assert ledger.reserve("r-over-cap", "j-over-cap", 1.0, engine="sonnet-api2", group="adaption") is None
    monkeypatch.setattr(config, "MONTHLY_CAP_USD", 100.0)

    # Still honors an explicit 'adaption' limit when set.
    monkeypatch.setattr(config, "ENGINE_LIMITS_USD", {"claude-api2": 20.0, "adaption": 4.0})
    assert (
        ledger.reserve("r-over-adaption", "j-over-adaption", 2.0, engine="sonnet-api2", group="adaption")
        is None
    )
    assert (
        ledger.reserve("r-within-adaption", "j-within-adaption", 1.0, engine="sonnet-api2", group="adaption")
        is not None
    )


def test_unbridged_sonnet_api2_rejected_and_legacy_rows_count_toward_claude_api2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(config, "MONTHLY_CAP_USD", 100.0)
    monkeypatch.setattr(config, "ENGINE_LIMITS_USD", {"claude-api2": 10.0})
    monkeypatch.setattr(config, "load_secrets", dict)
    monkeypatch.setattr(live_limits, "cached_spent", lambda _g: None)

    sonnet2 = ClaudeApi("sonnet-api2", "claude-sonnet-4-6")
    engines = {"sonnet-api2": sonnet2}
    monkeypatch.setattr(registry, "all_engines", lambda: engines)
    monkeypatch.setattr(registry, "get", lambda name: engines.get(name))
    monkeypatch.setattr(registry, "names", lambda: list(engines.keys()))
    monkeypatch.setattr("subtask.engines.claude_api._adaption_bridge_url", lambda _model: None)

    assert live_limits.group_of("sonnet-api2") == "claude-api2"
    assert live_limits.group_of("sonnet-api") == "claude-api"

    # Historical row without 'group' still counts toward claude-api2.
    (tmp_path / "ledger").mkdir(parents=True, exist_ok=True)
    month = ledger.month_of()
    ledger._append(
        month,
        {
            "v": ledger.VERSION,
            "ts": ledger.now(),
            "op": "reserve",
            "rid": "r-hist#1",
            "job": "j-hist",
            "usd": 10.0,
            "month": month,
            "engine": "sonnet-api2",
        },
    )
    ledger._append(
        month,
        {
            "v": ledger.VERSION,
            "ts": ledger.now(),
            "op": "settle",
            "rid": "r-hist#1",
            "job": "j-hist",
            "usd": 10.0,
            "month": month,
            "engine": "sonnet-api2",
        },
    )
    assert live_limits._ledger_spent("claude-api2") == 10.0
    assert ledger._group_committed(month, "claude-api2") == 10.0

    # With bridge inactive, starting sonnet-api2 is rejected when claude-api2 cap is full.
    out = core.start("unbridged task", engine="sonnet-api2", cwd=str(tmp_path), max_usd=2.0)
    assert "monthly cap reached" in out


def test_adaption_bridge_url_routes_haiku_only_when_bridge_exposes_haiku_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from subtask.engines import claude_api

    class FakeResp:
        def __init__(self, status: int, body: bytes) -> None:
            self.status = status
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args) -> None:
            return None

    monkeypatch.setenv("ARVOS_ADAPTION_BRIDGE_URL", "http://127.0.0.1:18230")
    monkeypatch.setenv("ARVOS_ADAPTION_SONNET", "on")
    monkeypatch.delenv("ARVOS_ADAPTION_HAIKU", raising=False)

    # 1. Bridge exposing haiku_model routes both sonnet and haiku, never opus.
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda _url, timeout=1.0: FakeResp(
            200, b'{"status":"ok","model":"glm-5.2","haiku_model":"qwen3.5-397b"}'
        ),
    )
    assert claude_api._adaption_bridge_url("haiku") == "http://127.0.0.1:18230"
    assert claude_api._adaption_bridge_url("claude-haiku-4-5-20251001") == "http://127.0.0.1:18230"
    assert claude_api._adaption_bridge_url("sonnet") == "http://127.0.0.1:18230"
    assert claude_api._adaption_bridge_url("opus") is None

    # 2. Bridge without haiku_model fails open for haiku while keeping sonnet bridged.
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda _url, timeout=1.0: FakeResp(200, b'{"status":"ok","model":"glm-5.2"}'),
    )
    assert claude_api._adaption_bridge_url("haiku") is None
    assert claude_api._adaption_bridge_url("sonnet") == "http://127.0.0.1:18230"

    # 3. ARVOS_ADAPTION_HAIKU=off disables only haiku bridging.
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda _url, timeout=1.0: FakeResp(
            200, b'{"status":"ok","model":"glm-5.2","haiku_model":"qwen3.5-397b"}'
        ),
    )
    monkeypatch.setenv("ARVOS_ADAPTION_HAIKU", "off")
    assert claude_api._adaption_bridge_url("haiku") is None
    assert claude_api._adaption_bridge_url("sonnet") == "http://127.0.0.1:18230"

    # 4. ARVOS_ADAPTION_SONNET=off disables both when HAIKU is unset.
    monkeypatch.delenv("ARVOS_ADAPTION_HAIKU", raising=False)
    monkeypatch.setenv("ARVOS_ADAPTION_SONNET", "off")
    assert claude_api._adaption_bridge_url("haiku") is None
    assert claude_api._adaption_bridge_url("sonnet") is None

    # 5. Explicit ARVOS_ADAPTION_HAIKU=on overrides global off for haiku only.
    monkeypatch.setenv("ARVOS_ADAPTION_HAIKU", "on")
    assert claude_api._adaption_bridge_url("haiku") == "http://127.0.0.1:18230"
    assert claude_api._adaption_bridge_url("sonnet") is None


def test_run_maps_haiku_alias_to_claude_haiku_model_when_bridged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(config, "load_secrets", lambda: {"ANTHROPIC_API_KEY": "sk-ant-test"})

    captured_options: list[object] = []

    class FakeClaudeAgentOptions:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class FakeResultMessage:
        def __init__(self):
            self.is_error = False
            self.subtype = "success"
            self.result = "ok"
            self.session_id = "sess-h1"
            self.total_cost_usd = 0.05
            self.num_turns = 1
            self.usage = {"input_tokens": 100, "output_tokens": 20}

    async def fake_query(prompt, options):
        captured_options.append(options)
        yield FakeResultMessage()

    fake_sdk = types.ModuleType("claude_agent_sdk")
    fake_sdk.AssistantMessage = type("AssistantMessage", (), {})
    fake_sdk.UserMessage = type("UserMessage", (), {})
    fake_sdk.ToolUseBlock = type("ToolUseBlock", (), {})
    fake_sdk.ToolResultBlock = type("ToolResultBlock", (), {})
    fake_sdk.ClaudeAgentOptions = FakeClaudeAgentOptions
    fake_sdk.ResultMessage = FakeResultMessage
    fake_sdk.query = fake_query
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", fake_sdk)

    adapter = ClaudeApi("haiku-api", "haiku")
    spec = {
        "cwd": str(tmp_path),
        "model": "haiku",
        "max_turns": 5,
        "max_usd": 1.0,
        "effort": "medium",
        "readonly": True,
    }
    ctx = RunContext(
        job_id="j-h1",
        spec=spec,
        prompt="hello",
        resume=None,
        attempt=1,
        folder=tmp_path,
        emit=lambda *a, **kw: None,
        started=threading.Event(),
        wrap=lambda argv, env: (argv, env),
        env={},
    )

    with patch("subtask.engines.claude_api._adaption_bridge_url", return_value="http://127.0.0.1:18230"):
        asyncio.run(adapter._run(ctx))
    assert captured_options[-1].model == "claude-haiku-4-5-20251001"
    assert captured_options[-1].env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:18230"

    with patch("subtask.engines.claude_api._adaption_bridge_url", return_value=None):
        asyncio.run(adapter._run(ctx))
    assert captured_options[-1].model == "haiku"
    assert "ANTHROPIC_BASE_URL" not in captured_options[-1].env
