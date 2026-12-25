from __future__ import annotations

from pathlib import Path


def _orphan(tmp_path: Path) -> Path:
    orphan = tmp_path / "st-orphan"
    (orphan / ".reports").mkdir(parents=True)
    (orphan / ".reports" / "CONSEGNA.md").write_text("report")
    (orphan / ".hypothesis").mkdir()
    return orphan


def test_orphan_with_collected_reports_and_caches_counts_as_gone(tmp_path):
    """F-22727: without `.git` git answers 128, which kept these job folders forever."""
    from subtask import gc

    orphan = _orphan(tmp_path)
    assert gc.worktree_clean(str(orphan)) is False  # no receipt yet
    (orphan / ".reports" / ".collected").write_text("done")
    assert gc.worktree_clean(str(orphan)) is None


def test_orphan_with_any_other_file_is_kept(tmp_path):
    from subtask import gc

    orphan = _orphan(tmp_path)
    (orphan / ".reports" / ".collected").write_text("done")
    (orphan / "notes.md").write_text("work")
    assert gc.worktree_clean(str(orphan)) is False
