"""The engine output is readable while the job runs (F-22037)."""

from __future__ import annotations

import sys

from subtask import runners
from subtask.engines.base import Capabilities, CliAdapter, RunContext

# Prints one event, then succeeds only if that line reaches the output file while it is still running.
CHILD = """
import sys, time
from pathlib import Path
print('{"event": "first"}', flush=True)
for _ in range(200):
    if "first" in Path(sys.argv[1]).read_text():
        sys.exit(0)
    time.sleep(0.05)
sys.exit(3)
"""


class _LiveAdapter(CliAdapter):
    name = "live-test"
    family = "cli"
    capabilities = Capabilities(
        readonly=False,
        levels=("worktree",),
        command_network_off=False,
        cost="none",
        resume=False,
        structured_events=False,
        paid=False,
    )

    def argv(self, ctx: RunContext) -> list[str]:
        return [sys.executable, "-c", CHILD, str(ctx.folder / f"output-{ctx.attempt}.jsonl")]


class _Started:
    def set(self) -> None:
        pass


def test_output_line_is_on_disk_while_the_engine_still_runs(tmp_path):
    ctx = RunContext(
        job_id="st-testlive",
        spec={"cwd": str(tmp_path)},
        prompt="hi",
        resume=None,
        attempt=1,
        folder=tmp_path,
        emit=lambda *a, **k: None,
        started=_Started(),
        wrap=runners.direct,
        env={},
    )

    outcome = _LiveAdapter().run(ctx)

    assert outcome.subtype == "exit 0"
