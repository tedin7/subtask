import subprocess

from subtask import core


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)


def test_push_from_a_new_worktree_runs_the_project_pre_push(tmp_path):
    remote, repo, work = tmp_path / "remote.git", tmp_path / "repo", tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    generated = repo / ".husky" / "_"
    generated.mkdir(parents=True)
    (repo / ".husky" / "pre-push").write_text("echo refused-by-project >&2\nexit 1\n")
    (generated / ".gitignore").write_text("*")
    (generated / "h").write_text('sh -e "$(dirname "$(dirname "$0")")/$(basename "$0")"\n')
    (generated / "pre-push").write_text('#!/bin/sh\n. "$(dirname "$0")/h"\n')
    (generated / "pre-push").chmod(0o755)
    for args in (
        ["config", "user.email", "a@b.invalid"],
        ["config", "user.name", "a"],
        ["config", "core.hooksPath", ".husky/_"],
        ["remote", "add", "origin", str(remote)],
        ["add", ".husky/pre-push"],
        ["commit", "-q", "-m", "x"],
        ["worktree", "add", "-q", "--detach", str(work)],
    ):
        assert git(repo, *args).returncode == 0, args

    core._prepare_push_hook(str(repo / ".git"), str(work))
    push = git(work, "push", "origin", "HEAD:refs/heads/main")

    assert push.returncode != 0 and "refused-by-project" in push.stderr
    assert git(work, "status", "--porcelain").stdout == ""


def test_incomplete_husky_install_does_not_stop_the_job(tmp_path):
    generated = tmp_path / "repo" / ".husky" / "_"
    generated.mkdir(parents=True)
    (generated / "pre-push").write_text("")
    (tmp_path / "work" / ".husky").mkdir(parents=True)
    (tmp_path / "work" / ".husky" / "pre-push").write_text("exit 0\n")

    core._prepare_push_hook(str(tmp_path / "repo" / ".git"), str(tmp_path / "work"))
