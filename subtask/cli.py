"""Command line twin of the MCP tools, for agents or humans without MCP.

subtask start "brief" [--engine auto] [--kind code] [--repo PATH] [--readonly] [--max-usd 2]
subtask wait ID [ID...] [--timeout 50]
subtask status [ID] | result ID [--full|--evidence] | reply ID "msg" | stop ID | cleanup ID | spend | limits [--force] | engines
subtask steer ID hint|abort|retry ["text"] | inspect ID [--tail N] [--grep W] | board [--json]
subtask integrate ID... [--action diff|apply|discard] [--auto-resolve] | map-reduce GLOB "tpl {{files}}"
subtask install|uninstall --client claude|codex|kimi|opencode|all [--yes]
subtask doctor [--json] [--client X] | gc [--days 30] [--apply] | du | roi | routing explain|calibrate | watch ID...
subtask jev [status] [--json] | jev setup [--key-stdin] [--mode manual|auto|off] | jev auto|manual|off

Differences from the MCP tools: the CLI also has --model, --no-sandbox (same as
--policy worktree), --untrusted, spend, install, doctor, gc, du, roi,
routing and watch. MCP `engines` returns capacity plus spend in one call.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from . import __version__

PACKAGE_DIR = Path(__file__).resolve().parent
_TIERS = ("auto", "fast", "balanced", "deep", "free_only")


def _core():
    mod = globals().get("core")
    if mod is None:
        from . import core as mod

        globals()["core"] = mod
    return mod


def __getattr__(name: str):
    if name == "core":
        return _core()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def installed_commit() -> str:
    """Read the immutable VCS revision of this installation, when recorded."""
    import re
    from importlib import metadata  # 20 ms: only --version needs it, not every command

    try:
        dist = metadata.distribution("subtask-mcp")
        if Path(dist.locate_file("subtask/__init__.py")).resolve() != PACKAGE_DIR / "__init__.py":
            return "unknown"
        source = json.loads(dist.read_text("direct_url.json") or "{}")
        vcs = source.get("vcs_info", {})
        revision = vcs.get("commit_id", "") if vcs.get("vcs") == "git" else ""
        return (
            revision
            if isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40,64}", revision)
            else "unknown"
        )
    except (metadata.PackageNotFoundError, OSError, ValueError, AttributeError, TypeError):
        return "unknown"


def main() -> int:
    import argparse

    class _VersionAction(argparse.Action):
        """Defer installed_commit() (importlib.metadata, ~35 ms) until --version is actually passed."""

        def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS, help=None):
            super().__init__(option_strings=option_strings, dest=dest, default=default, nargs=0, help=help)

        def __call__(self, parser, namespace, values, option_string=None):
            print(f"{parser.prog} {__version__} (commit {installed_commit()})")
            parser.exit()

    class _Parser(argparse.ArgumentParser):
        def error(self, message: str) -> None:
            # A mistyped key flag must not echo the credential back into logs.
            if "jev" in sys.argv[1:]:
                message = "opzioni Jev non valide; usa subtask jev --help. Inserisci la chiave solo nel setup o su stdin"
            super().error(message)

    p = _Parser(prog="subtask", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    from .install import commands as install_commands  # after the parser line: bench/jev_real_cases edits it

    p.add_argument("--version", action=_VersionAction, help="show program's version number and exit")
    sub = p.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("plan", help="preview JSON tasks, then launch immutable plan once")
    pl.add_argument("--tasks-file", help="JSON task list; - reads stdin")
    pl.add_argument("--id", dest="plan_id")
    pl.add_argument("--launch", action="store_true")
    s = sub.add_parser("start")
    s.add_argument("task", help="brief, or - to read it from stdin")
    s.add_argument("--engine", default="auto")
    s.add_argument("--kind", default="code", choices=["read", "code", "review", "hard"])
    s.add_argument("--repo")
    s.add_argument("--cwd")
    s.add_argument("--base", default="HEAD")
    s.add_argument("--readonly", action="store_true")
    s.add_argument("--isolation", choices=["shared", "worktree"], default="shared")
    s.add_argument("--max-usd", type=float)
    s.add_argument("--max-turns", type=int, default=60)
    s.add_argument("--effort", default="medium")
    s.add_argument("--tier", choices=list(_TIERS), default="auto")
    s.add_argument("--fast", action="store_true", help="fast tier: effort=low + Codex ultrafast service tier")
    s.add_argument("--model")
    s.add_argument("--no-sandbox", action="store_true")
    s.add_argument("--file", action="append", dest="files", help="path the agent reads first")
    s.add_argument("--policy", choices=["worktree", "sandbox", "isolated", "untrusted"])
    s.add_argument("--untrusted", action="store_true")
    s.add_argument("--contract-file", help="coordinator contract JSON")
    s.add_argument("--verify", help="command subtask runs itself on the result (exit 0 = verified)")
    w = sub.add_parser("wait")
    w.add_argument("ids", nargs="+")
    w.add_argument("--timeout", type=int, default=300)
    w.add_argument("--no-results", action="store_true")
    w.add_argument("--any", action="store_true", help="return when the first job ends")
    w.add_argument("--since", help="cursor from a previous wait ('' to start): adds what changed")
    w.add_argument("--mode", choices=["all", "any", "first_success"])
    st = sub.add_parser("status")
    st.add_argument("id", nargs="?")
    r = sub.add_parser("result")
    r.add_argument("id")
    r.add_argument("--full", action="store_true")
    r.add_argument("--evidence", action="store_true", help="JSON envelope with sources")
    rv = sub.add_parser("review", help="advisory Jev review of a finished delivery")
    rv.add_argument("id")
    rv.add_argument("--packets", action="store_true", help="prepare separate offline claim packet manifests")
    rv.add_argument("--criterion", action="append", required=True, dest="criteria")
    rv.add_argument(
        "--submit", action="store_true", help="send one provider request; default prepares offline"
    )
    je = sub.add_parser("jev", help="stato e configurazione del controllo Jev", allow_abbrev=False)
    je.add_argument(
        "jev_cmd",
        nargs="?",
        default="status",
        choices=["status", "setup", "auto", "manual", "off"],
        help="stato, setup interattivo oppure modalità manual/auto/off",
    )
    je.add_argument("--json", action="store_true", help="stato leggibile da automazione")
    je.add_argument("--key-stdin", action="store_true", help="legge la nuova chiave da stdin, mai da argv")
    je.add_argument("--mode", choices=["manual", "auto", "off"], help="modalità per il setup")
    source = rv.add_mutually_exclusive_group()
    source.add_argument("--original-request", help="original request supplied by the coordinator")
    source.add_argument("--request-file", help="original request file supplied by the coordinator")
    rp = sub.add_parser("reply")
    rp.add_argument("id")
    rp.add_argument("message")
    for name in ("stop", "cleanup"):
        sub.add_parser(name).add_argument("id")
    sub.add_parser("spend")
    lm = sub.add_parser("limits", help="engine limits read live (T-4821); cap = their sum")
    lm.add_argument("--force", action="store_true", help="ignore the 5 minute cache")
    sub.add_parser("engines")
    install_commands.add_parsers(sub)
    g = sub.add_parser("gc")
    g.add_argument("--days", type=int, help="default: SUBTASK_JOB_RETENTION_DAYS, or 30")
    g.add_argument("--apply", action="store_true")
    g.add_argument(
        "--branches",
        action="store_true",
        help="only delete local subtask/st-* branches already in origin/HEAD",
    )
    du_parser = sub.add_parser("du")
    du_parser.add_argument(
        "--refresh", action="store_true", help="scan again instead of using a recent cached measurement"
    )
    sub.add_parser("roi")
    ro = sub.add_parser("routing")
    ro.add_argument("action", choices=["explain", "calibrate"])
    ro.add_argument("--kind", default="code", choices=["read", "code", "review", "hard"])
    ro.add_argument("--policy", choices=["worktree", "sandbox", "isolated", "untrusted"])
    ro.add_argument("--readonly", action="store_true")
    bo = sub.add_parser("board", help="groups, jobs, verify and budget in one view (the OpenCode panel)")
    bo.add_argument("--json", action="store_true")
    bo.add_argument("--limit", type=int, default=10)
    se = sub.add_parser("steer")
    se.add_argument("id")
    se.add_argument("action", choices=["hint", "abort", "retry"])
    se.add_argument("instruction", nargs="?")
    ins = sub.add_parser("inspect")
    ins.add_argument("id")
    ins.add_argument("--tail", type=int, default=80)
    ins.add_argument("--grep")
    ig = sub.add_parser("integrate")
    ig.add_argument("ids", nargs="+")
    ig.add_argument("--action", default="apply", choices=["diff", "apply", "discard"])
    ig.add_argument("--auto-resolve", action="store_true")
    mr = sub.add_parser("map-reduce")
    mr.add_argument("glob")
    mr.add_argument("template", help="prompt with {{files}}")
    mr.add_argument("--batch-size", type=int, default=5)
    mr.add_argument("--concurrency", type=int, default=3)
    mr.add_argument("--verify")
    mr.add_argument("--isolation", default="worktree", choices=["shared", "worktree"])
    mr.add_argument("--repo")
    mr.add_argument("--engine", default="auto")
    wa = sub.add_parser("watch", help="terminal view of job progress (diagnostic, not the chat)")
    wa.add_argument("ids", nargs="+")
    wa.add_argument("--interval", type=float, default=2.0)
    a = p.parse_args()

    if a.cmd == "install-skill":
        print("\n".join(install_commands.install_skill(a.dest, a.client)))
        return 0
    if a.cmd in ("install", "uninstall") or (a.cmd == "doctor" and a.client):
        return install_commands.run(a)

    if a.cmd in (
        "plan",
        "start",
        "wait",
        "status",
        "result",
        "reply",
        "stop",
        "cleanup",
        "engines",
        "board",
        "steer",
        "inspect",
        "limits",
        "spend",
    ):
        core = _core()

    if a.cmd == "plan":
        if a.launch and not a.plan_id:
            p.error("--launch needs --id")
        import json
        from pathlib import Path

        tasks = None
        if a.tasks_file:
            tasks = json.loads(sys.stdin.read() if a.tasks_file == "-" else Path(a.tasks_file).read_text())
        out = core.plan(tasks, a.plan_id, a.launch)
    elif a.cmd == "start":
        task = sys.stdin.read() if a.task == "-" else a.task
        out = core.start(
            task,
            a.engine,
            a.repo,
            a.cwd,
            a.base,
            a.readonly,
            a.max_usd,
            a.max_turns,
            a.effort,
            a.model,
            not a.no_sandbox,
            a.kind,
            a.files,
            policy=a.policy,
            verify=a.verify,
            untrusted=a.untrusted,
            isolation=a.isolation,
            tier=a.tier,
            fast=a.fast,
            contract=__import__("json").loads(__import__("pathlib").Path(a.contract_file).read_text())
            if a.contract_file
            else None,
        )
    elif a.cmd == "wait":
        out = core.wait(a.ids, a.timeout, a.any, not a.no_results, since=a.since, mode=a.mode)
    elif a.cmd == "status":
        out = core.status(a.id)
    elif a.cmd == "result":
        out = core.result(a.id, a.full, a.evidence)
    elif a.cmd == "review":
        import json
        from pathlib import Path

        from .delivery_review import _read, review

        original = _read(Path(a.request_file)) if a.request_file else a.original_request
        if a.packets:
            from .delivery_review import prepare_packets

            if a.submit:
                raise ValueError("targeted packets are offline only")
            out = json.dumps(prepare_packets(a.id, a.criteria, original), ensure_ascii=False, indent=2)
        else:
            out = json.dumps(review(a.id, a.criteria, a.submit, original), ensure_ascii=False, indent=2)
    elif a.cmd == "reply":
        out = core.reply(a.id, a.message)
    elif a.cmd == "stop":
        out = core.stop(a.id)
    elif a.cmd == "cleanup":
        out = core.cleanup(a.id)
    elif a.cmd == "engines":
        out = core.engines()
    elif a.cmd == "doctor":
        from . import doctor

        out = doctor.report(a.json)
    elif a.cmd == "gc":
        from . import gc

        if a.branches:
            out = gc.run_branches(a.apply)
        else:
            out = gc.run(gc.RETENTION_DAYS if a.days is None else a.days, a.apply)
    elif a.cmd == "du":
        from . import gc

        cached = None if a.refresh else gc.read_du_cache()
        if cached:
            from datetime import UTC, datetime

            print(f"cached measurement: {datetime.fromtimestamp(cached[0], UTC).isoformat()}", flush=True)
            parts = cached[1].items()
        else:
            print("scanning disk usage", flush=True)
            parts = gc.du_parts()
        measured_parts = {}
        for name, size in parts:
            print(f"{name}: {size / 1e6:.1f} MB", flush=True)
            measured_parts[name] = size
        if cached is None:
            gc.write_du_cache(measured_parts)
        out = ""
    elif a.cmd == "roi":
        from . import roi

        out = roi.report()
    elif a.cmd == "routing":
        from . import policy, router

        wanted = policy.demand(a.readonly, a.policy)
        out = router.explain(a.kind, None, wanted) if a.action == "explain" else router.calibrate()
    elif a.cmd == "board":
        import json

        out = json.dumps(core.board_data(a.limit)) if a.json else core.board(a.limit)
    elif a.cmd == "steer":
        out = core.steer(a.id, a.action, a.instruction)
    elif a.cmd == "inspect":
        out = core.inspect(a.id, a.tail, a.grep)
    elif a.cmd == "integrate":
        from .integrate import integrate

        out = integrate(a.ids, a.action, a.auto_resolve)
    elif a.cmd == "map-reduce":
        from .map_reduce import map_reduce

        out = map_reduce(a.glob, a.template, a.batch_size, a.concurrency, a.verify, a.isolation, a.repo,
                         None, a.engine)  # fmt: skip
    elif a.cmd == "watch":
        return _watch(a.ids, a.interval)
    elif a.cmd == "jev":
        from . import jev_config

        return jev_config.run_cli(a)
    elif a.cmd == "limits":
        out = core.limits(force=a.force)
    else:
        out = core.spend()
    if out:
        print(out)
    return 0


def _watch(ids: list[str], interval: float) -> int:
    import time

    from . import jobs
    from .progress import Reporter

    reporter = Reporter(lambda _v, message, _t: print(message, flush=True), ids, min_interval=interval)
    try:
        while True:
            reporter.poll()
            if all(jobs.status(j).get("state") in jobs.FINAL for j in ids):
                reporter.phase(reporter.summary(), force=True)
                return 0
            time.sleep(0.5)
    except KeyboardInterrupt:
        return 130


def _plain_status(args: list[str]) -> bool:
    """`subtask status [ID]` with no option: status lines run it every few minutes, so it skips
    building the parser of every command (and importing the install commands) to give the same output."""
    return args[:1] == ["status"] and len(args) <= 2 and not any(a.startswith("-") for a in args[1:])


def _plain_board(args: list[str]) -> tuple[bool, int] | None:
    """`subtask board [--json] [--limit N]`: polled every 3 s by OpenCode; skips full parser & install imports."""
    if args[:1] != ["board"]:
        return None
    as_json = False
    limit = 10
    i = 1
    while i < len(args):
        a = args[i]
        if a == "--json":
            as_json = True
            i += 1
        elif a == "--limit" and i + 1 < len(args):
            try:
                limit = int(args[i + 1])
            except ValueError:
                return None
            i += 2
        elif a.startswith("--limit="):
            try:
                limit = int(a.split("=", 1)[1])
            except ValueError:
                return None
            i += 1
        else:
            return None
    return as_json, limit


def run() -> int:
    try:
        if _plain_status(sys.argv[1:]):
            print(_core().status(sys.argv[2] if len(sys.argv) > 2 else None))
            return 0
        board_args = _plain_board(sys.argv[1:])
        if board_args is not None:
            as_json, limit = board_args
            c = _core()
            out = json.dumps(c.board_data(limit)) if as_json else c.board(limit)
            if out:
                print(out)
            return 0
        return main()
    except ValueError as exc:  # bad id or argument: one line, no traceback
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(run())
