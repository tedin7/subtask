"""Behavior tests for hot-path caches and fast CLI paths."""

from __future__ import annotations

import json
import subprocess

from subtask import cli, context
from subtask.engines import registry


def test_ledger_committed_cache_recomputes_when_month_file_changes(home):
    from subtask import ledger as active_ledger

    month = active_ledger.month_of()
    rid = "rid-cache-test-1"
    assert active_ledger.reserve(rid, "st-1111111111", 1.5, cap=100.0, engine="codex") == 1.5
    assert active_ledger.committed(month) == 1.5
    # Second read hits the stat-keyed cache with the exact same total.
    assert active_ledger.committed(month) == 1.5
    active_ledger.close(rid, 0.75, "settle")
    assert active_ledger.committed(month) == 0.75
    # External rewrite/correction invalidates the cache immediately.
    assert active_ledger.correct(rid, 0.25, "overcharge")
    assert active_ledger.committed(month) == 0.25


def test_builtin_paid_matches_every_adapter():
    registry.reset()
    for name, adapter in registry._builtins().items():
        assert registry.is_paid(name) is adapter.capabilities.paid


def test_plain_board_matches_full_parser(home, monkeypatch, capsys):
    from subtask import core

    monkeypatch.setattr(cli, "core", core)
    monkeypatch.setattr("sys.argv", ["subtask", "board", "--json", "--limit", "5"])
    rc_fast = cli.run()
    out_fast = capsys.readouterr()
    monkeypatch.setattr(cli, "_plain_board", lambda _args: None)
    rc_full = cli.run()
    out_full = capsys.readouterr()
    assert rc_fast == rc_full == 0
    assert json.loads(out_fast.out) == json.loads(out_full.out)


def test_repomap_stops_at_max_map_with_exact_cut(home, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    for i in range(40):
        (repo / f"m{i:02d}.py").write_text(f"def fn_{i}():\n    return {i}\n")
    (repo / "notes.md").write_text("# ignored non-code file\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)

    monkeypatch.setattr(context, "MAX_MAP", 120)
    out = context.repomap(str(repo))
    assert out.endswith("\n… map cut")
    assert len(out) == 120 + len("\n… map cut")
    assert "m00.py: fn_0" in out
