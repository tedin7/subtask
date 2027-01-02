"""T-1021276: per-job OPENCODE_DB isolation avoids SQLite LockTimeoutError on shared opencode.db."""

import os
import sqlite3
import stat
from types import SimpleNamespace

from subtask.engines import opencode
from subtask.engines.base import CliAdapter


def _make_global_db(data_dir):
    data_dir.mkdir(parents=True, exist_ok=True)
    db = data_dir / "opencode.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE __drizzle_migrations (id INTEGER PRIMARY KEY, hash TEXT)")
    conn.execute(
        "CREATE TABLE credential (id TEXT PRIMARY KEY, integration_id TEXT, value TEXT, active INTEGER)"
    )
    conn.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE session (id TEXT PRIMARY KEY, title TEXT)")
    conn.execute("INSERT INTO __drizzle_migrations VALUES (1, 'h1')")
    conn.execute("INSERT INTO credential VALUES ('c1', 'opencode-go', '{\"key\":\"secret\"}', 1)")
    conn.execute("INSERT INTO kv VALUES ('big', 'should-not-copy')")
    conn.execute("INSERT INTO session VALUES ('ses_old', 'should-not-copy')")
    conn.commit()
    conn.close()
    return db


def test_fresh_job_seeds_isolated_db_with_credentials_only(tmp_path, monkeypatch):
    data_dir = tmp_path / "opencode-data"
    _make_global_db(data_dir)
    monkeypatch.setattr(opencode, "_opencode_data_dir", lambda: data_dir)
    monkeypatch.setattr(CliAdapter, "run", lambda self, ctx: ctx.env)

    orig_env = {"PATH": "/usr/bin"}
    ctx = SimpleNamespace(folder=tmp_path / "jobs" / "st-abc123", env=orig_env, resume=None)
    got_env = opencode.OpenCodeGo().run(ctx)

    assert "OPENCODE_DB" not in orig_env
    job_db = data_dir / "job-dbs" / "st-abc123.db"
    assert got_env["OPENCODE_DB"] == str(job_db)
    assert job_db.is_file()
    assert stat.S_IMODE(job_db.stat().st_mode) == 0o600

    conn = sqlite3.connect(job_db)
    assert conn.execute("SELECT id, integration_id, active FROM credential").fetchall() == [
        ("c1", "opencode-go", 1)
    ]
    assert conn.execute("SELECT id, hash FROM __drizzle_migrations").fetchall() == [(1, "h1")]
    assert conn.execute("SELECT count(*) FROM kv").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM session").fetchone()[0] == 0
    conn.close()


def test_resume_reuses_job_db_and_legacy_resume_uses_global(tmp_path, monkeypatch):
    data_dir = tmp_path / "opencode-data"
    _make_global_db(data_dir)
    monkeypatch.setattr(opencode, "_opencode_data_dir", lambda: data_dir)
    monkeypatch.setattr(CliAdapter, "run", lambda self, ctx: ctx.env)
    adapter = opencode.OpenCodeGo()

    # Legacy job: resume without pre-existing job DB leaves OPENCODE_DB unset.
    legacy = SimpleNamespace(folder=tmp_path / "jobs" / "st-legacy", env={}, resume="ses_1")
    assert "OPENCODE_DB" not in adapter.run(legacy)

    # New job followed by resume reuses the exact same job DB without re-seeding.
    first = SimpleNamespace(folder=tmp_path / "jobs" / "st-new", env={}, resume=None)
    first_env = adapter.run(first)
    job_db = data_dir / "job-dbs" / "st-new.db"
    conn = sqlite3.connect(job_db)
    conn.execute("INSERT INTO session VALUES ('ses_live', 'keep-me')")
    conn.commit()
    conn.close()

    resumed = SimpleNamespace(folder=tmp_path / "jobs" / "st-new", env={}, resume="ses_live")
    resumed_env = adapter.run(resumed)
    assert resumed_env["OPENCODE_DB"] == first_env["OPENCODE_DB"]
    conn = sqlite3.connect(job_db)
    assert conn.execute("SELECT id FROM session").fetchall() == [("ses_live",)]
    conn.close()


def test_respects_caller_override_and_prunes_stale_job_dbs(tmp_path, monkeypatch):
    data_dir = tmp_path / "opencode-data"
    _make_global_db(data_dir)
    monkeypatch.setattr(opencode, "_opencode_data_dir", lambda: data_dir)
    monkeypatch.setattr(CliAdapter, "run", lambda self, ctx: ctx.env)
    adapter = opencode.OpenCodeGo()

    custom = SimpleNamespace(
        folder=tmp_path / "jobs" / "st-x", env={"OPENCODE_DB": "/custom.db"}, resume=None
    )
    assert adapter.run(custom)["OPENCODE_DB"] == "/custom.db"

    job_dbs = data_dir / "job-dbs"
    job_dbs.mkdir(parents=True, exist_ok=True)
    stale = job_dbs / "st-old.db"
    stale.write_bytes(b"old")
    old_ts = 1_000_000
    os.utime(stale, (old_ts, old_ts))

    fresh = SimpleNamespace(folder=tmp_path / "jobs" / "st-fresh", env={}, resume=None)
    adapter.run(fresh)
    assert not stale.exists()
    assert (job_dbs / "st-fresh.db").is_file()


def test_missing_global_db_still_assigns_per_job_path(tmp_path, monkeypatch):
    data_dir = tmp_path / "empty-opencode"
    monkeypatch.setattr(opencode, "_opencode_data_dir", lambda: data_dir)
    monkeypatch.setattr(CliAdapter, "run", lambda self, ctx: ctx.env)
    ctx = SimpleNamespace(folder=tmp_path / "jobs" / "st-empty", env={}, resume=None)
    got_env = opencode.OpenCodeGo().run(ctx)
    assert got_env["OPENCODE_DB"] == str(data_dir / "job-dbs" / "st-empty.db")


def test_opencode_go_model_uses_max_only_for_hard_or_high_effort():
    adapter = opencode.OpenCodeGo()

    def _model_arg(spec):
        ctx = SimpleNamespace(spec=spec, resume=None, prompt="hi")
        argv = adapter.argv(ctx)
        return argv[argv.index("--model") + 1]

    assert _model_arg({}) == "opencode-go/deepseek-v4.1-flash"
    assert _model_arg({"kind": "normal", "effort": "low"}) == "opencode-go/deepseek-v4.1-flash"
    assert _model_arg({"effort": "medium"}) == "opencode-go/deepseek-v4.1-flash"
    assert _model_arg({"kind": "hard"}) == "opencode-go/deepseek-v4.1-flash#max"
    assert _model_arg({"effort": "high"}) == "opencode-go/deepseek-v4.1-flash#max"
    assert _model_arg({"effort": "xhigh"}) == "opencode-go/deepseek-v4.1-flash#max"
    assert _model_arg({"effort": "max"}) == "opencode-go/deepseek-v4.1-flash#max"
    assert (
        _model_arg({"model": "opencode-go/custom", "kind": "hard", "effort": "max"}) == "opencode-go/custom"
    )
