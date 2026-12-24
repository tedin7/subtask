"""Text cut by `result` and `inspect` says how to read it whole (F-21883)."""

from __future__ import annotations


def _finished_job(text: str) -> str:
    from subtask import jobs

    job = "st-0123456789"
    folder = jobs.job_dir(job)
    folder.mkdir(parents=True)
    jobs.write_json(folder / "spec.json", {"engine": "fake", "task": "review"})
    jobs.write_json(folder / "status.json", {"state": "done", "attempt": 1})
    (folder / "result.md").write_text(text)
    return job


def test_result_says_when_findings_are_left_out_and_how_to_read_them(home):
    from subtask import core

    job = _finished_job("1. HIGH: the lock is never taken\n2. LOW: typo\n\n## Summary\n- two findings\n")

    out = core.result(job)

    assert "the lock is never taken" not in out
    assert f"2 more lines not shown: subtask result {job} --full" in out
    assert "not shown" not in core.result(job, full=True)


def test_result_that_shows_everything_adds_no_notice(home):
    from subtask import core

    job = _finished_job("## Summary\n- nothing wrong\n")

    assert "not shown" not in core.result(job)


def test_inspect_says_when_it_cuts_a_line_and_how_to_read_the_answer(home):
    from subtask import core, jobs

    job = _finished_job("## Summary\n- one finding\n")
    log = jobs.job_dir(job) / "output-1.jsonl"
    log.write_text("x" * 400 + "\n")

    out = core.inspect(job)
    assert f"lines cut at 300 characters; final answer: subtask result {job} --full" in out
    assert f"raw logs (not redacted): {log.parent}" in out

    log.write_text("short\n")

    assert "lines cut" not in core.inspect(job)


def test_inspect_masks_a_secret_that_the_line_cut_would_split(home):
    from subtask import core, jobs

    job = _finished_job("## Summary\n- one finding\n")
    token = "ghp_" + "A" * 36  # synthetic
    (jobs.job_dir(job) / "output-1.jsonl").write_text("x" * 270 + " " + token + "\n")

    assert "ghp_" not in core.inspect(job)


def test_inspect_masks_a_private_key_that_tail_or_grep_would_split(home):
    from subtask import core, jobs

    job = _finished_job("## Summary\n- one finding\n")
    pem = ["-----BEGIN PRIVATE KEY-----", "c3ludGhldGljLWJvZHk", "-----END PRIVATE KEY-----"]  # synthetic
    (jobs.job_dir(job) / "output-1.jsonl").write_text("\n".join(pem) + "\n")

    assert "c3ludGhldGlj" not in core.inspect(job, tail=2)
    assert "c3ludGhldGlj" not in core.inspect(job, grep="c3lu")
