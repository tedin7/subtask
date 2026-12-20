"""R08-R11, R15, R16: capacity with provenance, explainable routing, evidence, ROI, GC, doctor."""

from __future__ import annotations

import json
import subprocess
import time

import pytest

from .conftest import fake_cli, wait_final, wait_until


def test_unknown_capacity_stays_unknown(home):
    from subtask import capacity

    snap = capacity.snapshot(refresh=True)
    assert snap["kimi"]["value"] is None and snap["kimi"]["confidence"] == "none"
    assert snap["sonnet-api"]["unit"] == "pct_free" and snap["sonnet-api"]["source"].startswith(
        "local ledger"
    )
    assert {"value", "unit", "source", "ts", "confidence", "freshness_s"} <= set(snap["sonnet-api"])


def test_claude_budget_display_does_not_claim_provider_credit(home, monkeypatch):
    from subtask import capacity, config, ledger
    from subtask.engines.claude_api import ClaudeApi

    (home / "env").write_text(
        "ANTHROPIC_API_KEY=sk-ant-test-0000000000\nANTHROPIC_API_KEY_2=sk-ant-test-2-000000\n"
    )
    monkeypatch.setattr(config, "MONTHLY_CAP_USD", 100.0)
    monkeypatch.setattr(ledger, "committed", lambda: 25.0)
    monkeypatch.setattr(
        capacity.registry,
        "all_engines",
        lambda: {
            "sonnet-api": ClaudeApi("sonnet-api", "sonnet"),
            "sonnet-api2": ClaudeApi("sonnet-api2", "sonnet", "ANTHROPIC_API_KEY_2"),
        },
    )
    lines = capacity.report().splitlines()
    assert len(lines) == 2
    for line in lines:
        assert "local budget  75%" in line
        assert "75.00$ of 100$" in line
        assert "provider credit unknown" in line
        assert "conf low" in line and "no successful provider call" in line  # T-8452

    capacity.clear_provider_block(ClaudeApi("sonnet-api", "sonnet"))  # a real success on key 1
    lines = capacity.snapshot(refresh=True)
    assert lines["sonnet-api"]["confidence"] == "high"
    assert lines["sonnet-api2"]["confidence"] == "low"  # other key never proven

    capacity.note_exhausted("sonnet-api", time.time() + 60, "provider quota exhausted")
    line = capacity.report().splitlines()[0]
    assert "free   0%" in line and "provider quota exhausted" in line


def test_engine_without_key_or_with_rejected_key_shows_no_room(home, monkeypatch):
    from subtask import capacity, live_limits
    from subtask.engines.claude_api import ClaudeApi

    missing = ClaudeApi("sonnet-api2", "sonnet", "ANTHROPIC_API_KEY_2").capacity()  # F-15979
    assert missing.value == 0.0 and "missing" in missing.note

    monkeypatch.setattr(
        live_limits,
        "_load_cache",
        lambda: {
            "claude-api": {
                "note": "live read failed (HTTPError: HTTP Error 401: Unauthorized); last known value"
            }
        },
    )
    rejected = ClaudeApi("sonnet-api", "sonnet").capacity()
    assert rejected.value == 0.0 and "HTTP 401" in rejected.note
    capacity.clear_provider_block(ClaudeApi("sonnet-api", "sonnet"))  # a real run succeeded: trust it
    assert ClaudeApi("sonnet-api", "sonnet").capacity().value > 0.0


def test_capacity_report_preserves_long_provider_note(monkeypatch):
    from subtask import capacity

    note = "local budget detail " * 10 + "provider credit unknown"
    monkeypatch.setattr(
        capacity,
        "snapshot",
        lambda refresh: {"sonnet-api": {"value": 50, "confidence": "high", "ts": time.time(), "note": note}},
    )

    assert note in capacity.report()


def test_codex_capacity_reads_rate_limits_with_age_and_confidence(tmp_path):
    from subtask.engines.codex import codex_capacity

    day = tmp_path / "2026" / "10" / "14"
    day.mkdir(parents=True)
    line = {"payload": {"rate_limits": {"primary": {"used_percent": 30, "resets_at": time.time() + 3600}}}}
    (day / "s.jsonl").write_text(json.dumps(line) + "\n")
    cap = codex_capacity(tmp_path)
    assert cap.value == 70 and cap.confidence == "high" and "30% used" in cap.note
    (day / "s.jsonl").write_text('{"payload": {"other": 1}}\n')
    unknown = codex_capacity(tmp_path)
    assert unknown.value is None and "format changed" in unknown.note


def test_quota_exhaustion_seen_in_a_run_excludes_the_engine(home, monkeypatch):
    from subtask import capacity, core, policy, router

    monkeypatch.setenv("SUBTASK_FAKE_SCRIPT", 'echo \'{"error":"usage limit","quota":true}\'')
    job = core.start("x", engine="fake", cwd=str(home), max_usd=1).split()[0]
    assert wait_final(job)["state"] == "failed"
    assert capacity.snapshot()["fake"]["value"] == 0.0
    router.KINDS["code"] = ["fake", "kimi"]
    try:
        fake_cli(home, "kimi", "echo hi")
        engine, _, options = router.pick("code", 1, policy.demand())
        assert engine == "kimi"
        assert any("free 0%" in w for o in options if o.engine == "fake" for w in o.why)
    finally:
        import importlib

        importlib.reload(router)


def test_successful_run_clears_an_open_ended_quota_block(home, monkeypatch):
    """A quota hint with no reset time (subscription out of funds) used to stay forever: a CLI
    engine that ran fine again after the user topped up still read "free 0%" (opencode-go 15/11)."""
    from subtask import capacity, core

    capacity.note_exhausted("fake", None, "Upstream request failed: Insufficient account funds")
    assert capacity.snapshot(refresh=True)["fake"]["value"] == 0.0
    monkeypatch.setenv("SUBTASK_FAKE_SCRIPT", 'echo \'{"say":"ok"}\'')
    job = core.start("x", engine="fake", cwd=str(home), max_usd=1).split()[0]
    assert wait_final(job)["state"] == "done"
    assert capacity._hint("fake") is None
    assert capacity.snapshot(refresh=True)["fake"]["value"] != 0.0


def test_failed_run_keeps_the_quota_block(home, monkeypatch):
    from subtask import capacity, core

    capacity.note_exhausted("fake", None, "Insufficient account funds")
    monkeypatch.setenv("SUBTASK_FAKE_SCRIPT", 'echo \'{"error":"boom"}\'; exit 1')
    job = core.start("x", engine="fake", cwd=str(home), max_usd=1).split()[0]
    assert wait_final(job)["state"] == "failed"
    assert capacity._hint("fake") is not None


def test_a_run_that_started_before_the_block_cannot_clear_it(home, monkeypatch):
    """A job still running when a *newer* run reports quota must not erase that block when it ends:
    its success only proves the quota was there before the block was recorded."""
    from subtask import capacity, core, jobs

    monkeypatch.setenv("SUBTASK_FAKE_SCRIPT", 'sleep 3; echo \'{"say":"ok"}\'')
    older = core.start("x", engine="fake", cwd=str(home), max_usd=1).split()[0]
    wait_until(lambda: jobs.status(older).get("state") == "running")
    # A parallel job on the same engine hits the limit with a reset time an hour away.
    capacity.note_exhausted("fake", time.time() + 3600, "usage limit, resets in 1h")
    assert wait_final(older, 30)["state"] == "done"
    assert capacity._hint("fake") is not None  # newer evidence, must survive the stale success


def test_clearing_one_engine_does_not_lose_a_block_written_meanwhile(home, monkeypatch):
    """quota-hints.json is one file for every engine: a clear for engine A that rewrites the file
    from a stale read must not drop a block another worker wrote for engine B in between."""
    import threading

    from subtask import capacity, jobs

    capacity.note_exhausted("alpha", time.time() - 60, "no funds")
    capacity.note_exhausted("alpha", None, "no funds")
    hints = capacity._hints()
    real_read = jobs.read_json
    read_done, may_write = threading.Event(), threading.Event()

    def read_json(path, default=None):
        data = real_read(path, default)
        if path == hints and threading.current_thread().name == "clear":
            read_done.set()
            may_write.wait(5)
        return data

    monkeypatch.setattr(jobs, "read_json", read_json)
    clearer = threading.Thread(
        target=capacity.clear_quota_hint, args=("alpha", time.time() + 1), name="clear"
    )
    writer = threading.Thread(target=capacity.note_exhausted, args=("beta", None, "quota"))
    clearer.start()
    assert read_done.wait(5)
    writer.start()  # another worker, same file, while the clear holds a stale read
    writer.join(0.5)
    may_write.set()
    clearer.join(5)
    writer.join(5)
    assert not clearer.is_alive() and not writer.is_alive()
    assert capacity._hint("alpha") is None
    assert capacity._hint("beta") is not None


def test_routing_explains_every_term_and_flags_assumptions(home):
    from subtask import policy, router

    fake_cli(home, "kimi", "true")
    _, reason, options = router.pick("code", None, policy.demand())
    kimi = next(o for o in options if o.engine == "kimi")
    assert kimi.terms["free_assumed"] is True and "prior" in kimi.terms["p_source"]
    assert "u=" in reason and "P=" in reason


def test_legacy_mode_is_kept_as_baseline(home, tmp_path):
    from subtask import policy, router

    (tmp_path / "routing.json").write_text(json.dumps({"mode": "legacy"}))
    engine, reason, _ = router.pick("code", None, policy.demand())
    assert "legacy" in reason and engine


def test_learned_success_only_after_enough_verified_samples(home):
    from subtask import policy, router, telemetry

    fake_cli(home, "kimi", "true")
    for i in range(12):
        telemetry.record({"job": f"st-k{i}", "engine": "kimi", "kind": "code", "attempt_kind": "start",
                          "verified": i < 11, "run_s": 60, "outcome": "done"})  # fmt: skip
    _, _, options = router.pick("code", None, policy.demand())
    kimi = next(o for o in options if o.engine == "kimi")
    assert kimi.terms["p_source"].startswith("learned n=12")
    assert kimi.terms["p_success"] == pytest.approx(12 / 14, abs=1e-3)
    assert "learned" in router.calibrate()


def _repo(path):
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "i"],
        check=True,
    )
    return path


def test_evidence_envelope_separates_sources(home, tmp_path):
    from subtask import core

    repo = _repo(tmp_path / "repo")
    fake_cli(
        home,
        "kimi",
        "echo b > b.txt && git add b.txt && git -c user.email=w@w -c user.name=w commit -qm work; "
        'echo "## Summary"; echo "tests passed (claimed)"',
    )
    job = core.start("x", engine="kimi", repo=str(repo), verify="test -f b.txt").split()[0]
    wait_final(job)
    env = json.loads(core.result(job, evidence=True))
    assert env["git"]["changed_files"] == ["b.txt"] and env["git"]["commits"] == 1
    assert env["git"]["level"] == "runner_observed"
    assert env["summary"]["level"] == "worker_reported" and "claimed" in env["summary"]["text"]
    assert env["verification"]["level"] == "independently_verified"
    assert env["verification"]["exit_code"] == 0
    assert env["verification"]["head"] == env["git"]["head"]
    assert env["tests_status"] == "none_observed"  # a claim in the summary is not an observed test
    assert "verified" in core.status(job)


def test_failed_verification_is_not_success(home, tmp_path):
    from subtask import core

    repo = _repo(tmp_path / "repo")
    fake_cli(home, "kimi", "echo done")
    job = core.start("x", engine="kimi", repo=str(repo), verify="exit 3").split()[0]
    wait_final(job)
    assert "verify FAILED" in core.status(job)
    assert json.loads(core.result(job, evidence=True))["verification"]["exit_code"] == 3


def test_telemetry_and_roi_count_failures_and_label_estimates(home, monkeypatch):
    from subtask import core, roi, telemetry

    monkeypatch.setenv("SUBTASK_FAKE_SCRIPT", 'echo \'{"say":"ok"}\'')
    ok = core.start("x", engine="fake", cwd=str(home), max_usd=1, verify="true").split()[0]
    wait_final(ok)
    monkeypatch.setenv("SUBTASK_FAKE_SCRIPT", "exit 2")
    bad = core.start("x", engine="fake", cwd=str(home), max_usd=1).split()[0]
    wait_final(bad)

    def recorded_attempts():
        rows = telemetry.rows()
        return rows if {ok, bad} <= {row["job"] for row in rows} else None

    rows = wait_until(recorded_attempts)
    assert {r["job"] for r in rows} == {ok, bad}
    assert all(r["v"] == 1 and "run_s" in r for r in rows)
    data = roi.compute()["fake/code"]
    assert data["accepted_verified"] == 1 and data["jobs"] == 2
    assert data["usd_total_incl_failures"] == pytest.approx(0.25 + 1.0)  # failure charged its reservation
    assert data["usd_per_accepted"] == pytest.approx(1.25)
    assert "est" in roi.report()


def test_round_trips_are_counted_per_job(home):
    from subtask import core, telemetry

    fake_cli(home, "kimi", "echo hi")
    job = core.start("x", engine="kimi", cwd=str(home)).split()[0]
    core.wait([job], 30)
    core.result(job)
    assert [c["tool"] for c in telemetry.calls(job)] == ["start", "wait", "result"]


def test_gc_dry_run_then_apply_keeps_dirty_worktrees(home, tmp_path):
    from subtask import core, gc, jobs

    repo = _repo(tmp_path / "repo")
    fake_cli(home, "kimi", "echo scratch > notes.txt; echo hi")
    dirty = core.start("x", engine="kimi", repo=str(repo)).split()[0]
    wait_final(dirty)
    fake_cli(home, "kimi", "echo hi")
    clean = core.start("x", engine="kimi", cwd=str(home)).split()[0]
    wait_final(dirty)
    wait_final(clean)
    for job in (dirty, clean):
        path = jobs.job_dir(job) / "status.json"
        jobs.write_json(path, {**jobs.read_json(path), "updated": time.time() - 40 * 86400})
    preview = gc.run(days=30)
    assert "would remove 1" in preview and "keep " + dirty in preview
    assert jobs.job_dir(clean).is_dir()
    gc.run(days=30, apply=True)
    assert not jobs.job_dir(clean).exists() and jobs.job_dir(dirty).is_dir()
    assert "jobs" in gc.du()


def test_doctor_reports_without_spending(home, monkeypatch):
    from subtask import doctor
    from subtask.engines import base

    # Avoid invoking real host CLI binaries (--version/--help) during offline unit tests.
    monkeypatch.setattr(base, "_run", lambda argv, timeout=10: "")
    data = json.loads(doctor.report(as_json=True))
    names = {c["check"] for c in data["checks"]}
    assert {"git", "bwrap", "state dir", "mcp protocol"} <= names
    engines = {e["engine"]: e for e in data["engines"]}
    assert engines["fake"]["capabilities"]["paid"] is True
    assert "kimi" in engines and "auth" in engines["kimi"]


def test_active_index_makes_counting_independent_of_history(home):
    """Counting must not grow with finished jobs: compare with an empty history, not a fixed time."""
    from subtask import admission, config, jobs

    def per_call() -> float:
        t = time.perf_counter()
        for _ in range(20):
            admission.count()
        return (time.perf_counter() - t) / 20

    admission.count()
    empty = per_call()
    for i in range(300):
        folder = config.JOBS / f"st-old{i:05d}"
        folder.mkdir(parents=True)
        jobs.write_json(folder / "status.json", {"state": "done"})
    full = per_call()
    assert full < empty * 3 + 0.005, (empty, full)  # O(history) would be ~300x


def test_provider_credit_or_401_marks_key_engines_blocked(home):
    (home / "env").write_text(
        "ANTHROPIC_API_KEY=sk-ant-test-0000000000\nANTHROPIC_API_KEY_2=sk-ant-test-2-000000\n"
    )
    from subtask import capacity
    from subtask.engines.claude_api import ClaudeApi

    adapter = ClaudeApi("sonnet-api2", "sonnet", "ANTHROPIC_API_KEY_2")
    assert capacity.provider_block(
        "RuntimeError: Claude Code returned an error result: Credit balance is too low"
    )
    assert capacity.provider_block("API Error: 401 authentication_error invalid x-api-key")
    assert capacity.provider_block("Il test 4011 ha un errore di rete") is None
    assert capacity.note_provider_failure(adapter, "API Error: 401 Unauthorized") is True
    snap = capacity.snapshot(refresh=True)
    assert snap["sonnet-api2"]["value"] == 0.0 and "401" in snap["sonnet-api2"]["note"]
    assert snap["opus-api2"]["value"] == 0.0  # same key
    assert snap["sonnet-api2"]["resets_at"] - time.time() > 6 * 3600  # stays skipped past the 1h default
    assert snap["sonnet-api"]["value"] != 0.0  # other key untouched
    assert capacity.note_provider_failure(adapter, "tests failed") is False
    capacity.clear_provider_block(adapter)
    assert capacity.snapshot(refresh=True)["sonnet-api2"]["value"] != 0.0


def test_block_without_reset_stays_blocked_until_cleared(home, monkeypatch):
    (home / "env").write_text(
        "ANTHROPIC_API_KEY=sk-ant-test-0000000000\nANTHROPIC_API_KEY_2=sk-ant-test-2-000000\n"
    )
    from subtask import capacity
    from subtask.engines.claude_api import ClaudeApi

    now = [1_000_000.0]
    monkeypatch.setattr(capacity.time, "time", lambda: now[0])
    adapter = ClaudeApi("sonnet-api2", "sonnet", "ANTHROPIC_API_KEY_2")
    assert capacity.note_provider_failure(adapter, "API Error: 401 Unauthorized")
    now[0] += 7200
    assert capacity.snapshot(refresh=True)["sonnet-api2"]["value"] == 0.0
    capacity.clear_provider_block(adapter)
    assert capacity.snapshot(refresh=True)["sonnet-api2"]["value"] != 0.0


def test_block_with_reset_expires_at_reset(home, monkeypatch):
    from subtask import capacity

    now = [1_000_000.0]
    monkeypatch.setattr(capacity.time, "time", lambda: now[0])
    capacity.note_exhausted("fake", now[0] + 7200, "quota exhausted")
    now[0] += 3600
    assert capacity.snapshot(refresh=True)["fake"]["value"] == 0.0
    now[0] += 3600
    assert capacity._hint("fake") is None


def test_live_opencode_quota_overrides_open_ended_hint(home, monkeypatch):
    from subtask import capacity, live_limits

    capacity.note_exhausted("opencode-go", None, "OpenCode Go limit is used up")
    monkeypatch.setattr(
        live_limits,
        "read_opencode",
        lambda: {
            "used_percent": 15.0,
            "resets_at": "2026-12-21T00:00:00Z",
            "note": "OpenCode Go (rolling 0%, weekly 15%, monthly 10%), resets 2026-12-21T00:00:00Z; limit is configured",
        },
    )
    snap = capacity.snapshot(refresh=True)
    assert snap["opencode-go"]["value"] == pytest.approx(85.0)
    assert snap["opencode-go"]["source"] == "OpenCode Go /usage"
    assert capacity._hint("opencode-go") is None


def test_live_opencode_exhausted_preserves_reset_over_open_ended_hint(home, monkeypatch):
    from subtask import capacity, live_limits

    capacity.note_exhausted("opencode-go", None, "OpenCode Go limit is used up")
    monkeypatch.setattr(
        live_limits,
        "read_opencode",
        lambda: {
            "used_percent": 100.0,
            "resets_at": "2026-12-21T00:00:00Z",
            "note": "OpenCode Go (rolling 0%, weekly 100%, monthly 50%), resets 2026-12-21T00:00:00Z; limit is configured",
        },
    )
    snap = capacity.snapshot(refresh=True)
    assert snap["opencode-go"]["value"] == 0.0
    assert snap["opencode-go"]["source"] == "OpenCode Go /usage"
    assert snap["opencode-go"]["resets_at"] is not None
    assert "2026-12-21T00:00:00Z" in snap["opencode-go"]["note"]


def test_claude_api_capacity_reports_tighter_group_remainder(home, monkeypatch):
    from subtask import config, ledger
    from subtask.engines.claude_api import ClaudeApi

    monkeypatch.setattr(config, "ENGINE_LIMITS_USD", {"claude-api": 200.0, "claude-api2": 198.78})
    monkeypatch.setattr(config, "MONTHLY_CAP_USD", 781.0)
    monkeypatch.setattr(ledger, "_group_used", lambda m, g: 196.79 if g == "claude-api2" else 0.0)
    (home / "env").write_text("ANTHROPIC_API_KEY_2=sk-ant-test-2-000000\n")
    adapter = ClaudeApi("opus-api2", "opus", "ANTHROPIC_API_KEY_2")
    monkeypatch.setattr(adapter, "uses_adaption_bridge", lambda model=None: False)
    cap = adapter.capacity()
    assert "1.99$ of 199$ left this month" in cap.note


def test_codex_capacity_reports_missing_cli_and_missing_auth(monkeypatch, tmp_path):
    from subtask.engines import codex

    monkeypatch.setattr(codex.shutil, "which", lambda _b: None)
    cap_cli = codex.Codex().capacity()
    assert cap_cli.value == 0.0
    assert "not installed" in cap_cli.note

    monkeypatch.setattr(codex.shutil, "which", lambda _b: "/usr/bin/codex")
    monkeypatch.setattr(codex.Path, "home", lambda: tmp_path)
    cap_auth = codex.Codex().capacity()
    assert cap_auth.value == 0.0
    assert "auth.json missing" in cap_auth.note
