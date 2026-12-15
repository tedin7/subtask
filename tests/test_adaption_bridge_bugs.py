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

from subtask import capacity, config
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
    engines = isolated_env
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
    monkeypatch.setattr(config, "load_secrets", lambda: {})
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
