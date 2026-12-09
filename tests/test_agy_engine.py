"""Unit tests for the Google Antigravity CLI (`agy`) engine adapter."""

from __future__ import annotations

import json
import subprocess
import threading
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from subtask import config, live_limits, policy
from subtask.engines import registry
from subtask.engines.agy import Agy, parse_usage_output
from subtask.engines.base import RunContext

LIVE_USAGE_SAMPLE = """Quota:
Gemini Models          Weekly Limit Remaining     72%   2026-12-08 07:05 CET
Gemini Models          Five Hour Limit Remaining  95%   2026-12-03 04:05 CET
Claude and GPT models  Weekly Limit Remaining     100%  2026-12-06 22:45 CET
Claude and GPT models  Five Hour Limit Remaining  100%  1970-01-01 01:00 CET
"""

TSV_USAGE_SAMPLE = (
    "Gemini Models\tWeekly Limit Remaining\t72%\t2026-12-08T06:05:41Z\n"
    "Gemini Models\tFive Hour Limit Remaining\t92%\t2026-12-03T03:05:41Z\n"
    "Claude and GPT models\tWeekly Limit Remaining\t100%\t2026-12-06T21:45:53Z\n"
    "Claude and GPT models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z\n"
)


def _ctx(tmp_path, *, model: str | None = None, effort: str | None = None, resume: str | None = None):
    spec: dict = {"cwd": str(tmp_path)}
    if model is not None:
        spec["model"] = model
    if effort is not None:
        spec["effort"] = effort
    return RunContext(
        job_id="st-agy-test",
        spec=spec,
        prompt="say ok",
        resume=resume,
        attempt=1,
        folder=tmp_path,
        emit=lambda *a, **kw: None,
        started=threading.Event(),
        wrap=lambda argv, env: (argv, env),
        env={},
    )


def test_argv_defaults_effort_and_resume(tmp_path):
    adapter = Agy()
    argv = adapter.argv(_ctx(tmp_path))
    assert argv[:5] == [
        "agy",
        "--output-format",
        "stream-json",
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
    ]
    assert "--model" in argv and argv[argv.index("--model") + 1] == "gemini-4-hydrogen"
    assert "--effort" not in argv
    assert argv[-2:] == ["-p", "say ok"]

    with_effort = adapter.argv(_ctx(tmp_path, effort="medium"))
    assert with_effort[with_effort.index("--model") + 1] == "gemini-4-hydrogen"
    assert with_effort[with_effort.index("--effort") + 1] == "medium"

    custom = adapter.argv(_ctx(tmp_path, model="gemini-4-hydrogen-low", effort="high", resume="conv-123"))
    assert custom[custom.index("--model") + 1] == "gemini-4-hydrogen-low"
    assert "--effort" not in custom
    assert custom[custom.index("--conversation") + 1] == "conv-123"

    cont = adapter.argv(_ctx(tmp_path, resume="continue"))
    assert "--continue" in cont and "--conversation" not in cont


def test_argv_effort_clamping_and_suffixed_models(tmp_path):
    adapter = Agy()

    hydrogen_max = adapter.argv(_ctx(tmp_path, model="gemini-4-hydrogen", effort="max"))
    assert hydrogen_max[hydrogen_max.index("--effort") + 1] == "xhigh"

    neon_max = adapter.argv(_ctx(tmp_path, model="gemini-4-neon", effort="max"))
    assert neon_max[neon_max.index("--effort") + 1] == "xhigh"

    for model in ("gemini-4-carbon", "claude-sonnet-5-5", "claude-opus-5-5"):
        for level in ("xhigh", "max"):
            clamped = adapter.argv(_ctx(tmp_path, model=model, effort=level))
            assert clamped[clamped.index("--effort") + 1] == "high"

    for suffixed in ("gemini-4-hydrogen-low", "claude-sonnet-5-5-high"):
        argv = adapter.argv(_ctx(tmp_path, model=suffixed, effort="medium"))
        assert argv[argv.index("--model") + 1] == suffixed
        assert "--effort" not in argv


def test_parse_stream_json_events_no_text_duplication():
    adapter = Agy()
    state: dict = {"text": [], "commands": [], "session": None, "tokens": {}, "cost": None}

    lines = [
        json.dumps(
            {
                "event": "init",
                "conversation_id": "c6941e33-0001",
                "init": {"model": "gemini-4-hydrogen-low", "cwd": "/root", "tools": ["run_command"]},
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "c6941e33-0001",
                    "step_index": 2,
                    "state": "ACTIVE",
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "tool_info": {"name": "run_command", "parameters": {"CommandLine": "echo hello"}},
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "c6941e33-0001",
                    "step_index": 2,
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "duration_seconds": 0.116,
                    "tool_info": {
                        "name": "run_command",
                        "parameters": {"CommandLine": "echo hello"},
                        "output": "Created At: ...\nCommand exited with code 0.\n\nCommand output:\nhello\r\n",
                    },
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "c6941e33-0001",
                    "step_index": 2,
                    "state": "ACTIVE",
                    "step_type": "tool",
                    "tool_name": "read_file",
                    "tool_info": {"name": "read_file", "parameters": {"Path": "/tmp/foo/bar.py"}},
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "c6941e33-0001",
                    "step_index": 3,
                    "state": "ACTIVE",
                    "step_type": "agent_response",
                    "text_delta": "O",
                },
            }
        ),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "c6941e33-0001",
                    "step_index": 3,
                    "state": "ACTIVE",
                    "step_type": "agent_response",
                    "text_delta": "K",
                },
            }
        ),
        json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": "c6941e33-0001",
                    "status": "SUCCESS",
                    "response": "OK\n",
                    "duration_seconds": 4.62,
                    "num_turns": 1,
                    "usage": {
                        "input_tokens": 13564,
                        "output_tokens": 95,
                        "thinking_tokens": 52,
                        "cache_read_tokens": 9293,
                        "total_tokens": 13659,
                    },
                },
            }
        ),
    ]

    activities = [adapter.parse(line, state) for line in lines]
    assert activities[1] == "running: echo hello"
    assert activities[3] == "read_file bar.py"
    assert state["session"] == "c6941e33-0001"
    assert state["commands"] == [{"command": "echo hello", "exit_code": 0}]
    assert state["text"] == ["OK\n"]
    assert state["tokens"]["input_tokens"] == 13564
    assert state["tokens"]["output_tokens"] == 95
    assert state["tokens"]["total_tokens"] == 13659


def test_parse_result_error_and_quota_exhaustion():
    adapter = Agy()
    state: dict = {"text": [], "commands": [], "session": None, "tokens": {}, "cost": None}
    adapter.parse(
        json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": "c-err",
                    "status": "ERROR",
                    "error": "HTTP 429 quota exhausted for Gemini Models",
                },
            }
        ),
        state,
    )
    assert state["quota"] is True
    assert state["error_kind"] == "quota exhausted"
    assert "429" in state["error"]


def test_parse_usage_output_and_ansi_stripping():
    noisy = "\x1b[2K\r\x1b[32m-\x1b[0m \r" + LIVE_USAGE_SAMPLE
    cap = parse_usage_output(noisy)
    assert cap.value == 72.0
    assert cap.unit == "pct_free"
    assert cap.confidence == "high"
    assert "72% free" in cap.note
    assert "95% free" in cap.note
    assert "Claude" not in cap.note

    claude_cap = parse_usage_output(LIVE_USAGE_SAMPLE, model_group="claude-4-sonnet")
    assert claude_cap.value == 100.0
    assert "Claude and GPT models" in claude_cap.note

    with pytest.raises(ValueError, match="agy usage windows missing"):
        parse_usage_output("no quota lines here\n")


def test_parse_usage_output_non_tty_tsv_and_resets_at():
    cap = parse_usage_output(TSV_USAGE_SAMPLE)
    assert cap.value == 72.0
    assert cap.confidence == "high"
    assert cap.resets_at == datetime(2026, 12, 8, 6, 5, 41, tzinfo=UTC).timestamp()
    assert "72% free" in cap.note
    assert "92% free" in cap.note

    claude_cap = parse_usage_output(TSV_USAGE_SAMPLE, model_group="claude-sonnet-5-5")
    assert claude_cap.value == 100.0
    assert claude_cap.resets_at == datetime(2026, 12, 6, 21, 45, 53, tzinfo=UTC).timestamp()

    epoch_only = parse_usage_output(
        "Claude and GPT models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z\n", model_group="claude"
    )
    assert epoch_only.value == 100.0
    assert epoch_only.resets_at is None


def test_auth_state_with_temp_agy_home(tmp_path, monkeypatch):
    adapter = Agy()
    missing = tmp_path / "missing"
    monkeypatch.setenv("AGY_HOME", str(missing))
    assert adapter.auth_state() == "unknown"

    missing.mkdir()
    assert adapter.auth_state() == "unknown"

    (missing / "settings.json").write_text("{}")
    assert adapter.auth_state() == "present"


def test_live_limits_read_agy_and_alignment(monkeypatch):
    assert "agy" in config.ENGINE_LIMIT_GROUPS
    assert "agy" in live_limits.READERS

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=LIVE_USAGE_SAMPLE, stderr=""),
    )
    reading = live_limits.read_agy()
    assert reading["used_percent"] == 28.0
    assert "72% free" in reading["note"]


def test_agy_usage_cache_shared_between_capacity_and_live_limits(monkeypatch):
    calls = 0

    def fake_run(*args, **kwargs):
        nonlocal calls
        calls += 1
        return SimpleNamespace(returncode=0, stdout=TSV_USAGE_SAMPLE, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    adapter = Agy()
    cap1 = adapter.capacity()
    reading = live_limits.read_agy()
    cap2 = adapter.capacity()

    assert calls == 1
    assert cap1.value == 72.0
    assert cap2.value == 72.0
    assert reading["used_percent"] == 28.0


def test_registry_and_policy_for_agy():
    registry.reset()
    adapter = registry.get("agy")
    assert isinstance(adapter, Agy)
    assert policy.effective(adapter, policy.demand(readonly=True))[0] is None
    assert policy.effective(adapter, policy.demand(level="isolated"))[0] == "isolated"
