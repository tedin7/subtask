"""On 2026-12-12 a job ended its cleanup with `tmux kill-server` and closed the user's own tmux sessions."""

import shutil
import subprocess

import pytest

from subtask import runners, worker


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux not installed")
def test_tmux_kill_server_in_a_job_leaves_the_user_server_alive(tmp_path, monkeypatch):
    user_sockets = tmp_path / "u"
    user_sockets.mkdir()
    folder = tmp_path / "j"
    folder.mkdir()
    # tmux falls back to TMUX_TMPDIR, then /tmp: here the "default" server is the one in user_sockets
    monkeypatch.setattr(runners, "BASE_ENV", (*runners.BASE_ENV, "TMUX_TMPDIR"))
    monkeypatch.setenv("TMUX_TMPDIR", str(user_sockets))
    monkeypatch.delenv("TMUX", raising=False)
    subprocess.run(["tmux", "new-session", "-d", "-s", "user", "sleep 60"], check=True, timeout=10)
    try:
        env = runners.minimal_env()
        env.update(worker._isolated_vars("st-1", {}, folder, "worktree"))
        subprocess.run(["tmux", "kill-server"], env=env, capture_output=True, timeout=10, check=False)
        alive = subprocess.run(
            ["tmux", "has-session", "-t", "user"], capture_output=True, timeout=10, check=False
        )
        assert alive.returncode == 0
    finally:
        subprocess.run(["tmux", "kill-session", "-t", "user"], capture_output=True, timeout=10, check=False)
