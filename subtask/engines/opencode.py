"""OpenCode CLI (`opencode run --format json`). Tested with v2.0.28."""

from __future__ import annotations

import functools
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from .base import Capabilities, Capacity, CliAdapter, RunContext, describe_command, json_line, short_command

_JOB_DB_SEED_TABLES = (
    "__drizzle_migrations",
    "migration",
    "credential",
    "account",
    "account_state",
    "control_account",
    "env_secret",
)
_JOB_DB_TTL_S = 48 * 3600


def _opencode_data_dir() -> Path:
    return Path.home() / ".local" / "share" / "opencode"


def _seed_job_db(source: Path, dest: Path) -> None:
    """Create a tiny per-job OpenCode SQLite DB carrying only schema, migrations, and credentials.

    Avoids LockTimeoutError on the multi-GB shared opencode.db across concurrent --standalone jobs (T-1021276).
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(dest.parent, 0o700)
    except OSError:
        pass
    if not source.is_file():
        return
    tmp = dest.parent / f".{dest.name}.{os.getpid()}.{time.time_ns()}.tmp"
    last_err: sqlite3.Error | None = None
    for delay in (0.0, 0.25, 0.75):
        if delay:
            time.sleep(delay)
        src = dst = None
        try:
            src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=15)
            dst = sqlite3.connect(tmp)
            for kind in ("table", "index", "trigger", "view"):
                for (sql,) in src.execute(
                    "SELECT sql FROM sqlite_master WHERE type=? AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%'",
                    (kind,),
                ).fetchall():
                    dst.execute(sql)
            for table in _JOB_DB_SEED_TABLES:
                if not src.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone():
                    continue
                rows = src.execute(f'SELECT * FROM "{table}"').fetchall()
                if rows:
                    placeholders = ",".join("?" * len(rows[0]))
                    dst.executemany(f'INSERT OR REPLACE INTO "{table}" VALUES ({placeholders})', rows)
            dst.commit()
            dst.close()
            dst = None
            src.close()
            src = None
            os.chmod(tmp, 0o600)
            os.replace(tmp, dest)
            return
        except sqlite3.Error as exc:
            last_err = exc
        finally:
            if dst is not None:
                dst.close()
            if src is not None:
                src.close()
            if tmp.exists():
                tmp.unlink(missing_ok=True)
                for suffix in ("-wal", "-shm"):
                    Path(f"{tmp}{suffix}").unlink(missing_ok=True)
    if last_err is not None:
        raise last_err


def _prune_stale_job_dbs(job_dbs_dir: Path, keep_stem: str, now: float | None = None) -> None:
    if not job_dbs_dir.is_dir():
        return
    cutoff = (time.time() if now is None else now) - _JOB_DB_TTL_S
    try:
        entries = list(job_dbs_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith(keep_stem):
            continue
        if not (
            entry.name.endswith(".db") or entry.name.endswith(".db-wal") or entry.name.endswith(".db-shm")
        ):
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)
        except OSError:
            pass


def _prepare_job_db(job_id: str, *, resume: bool, data_dir: Path | None = None) -> Path | None:
    """Return the isolated per-job OPENCODE_DB path under ~/.local/share/opencode/job-dbs/ (inside bwrap)."""
    safe_id = Path(job_id).name
    if not safe_id or safe_id in (".", ".."):
        return None
    base = data_dir or _opencode_data_dir()
    job_dbs = base / "job-dbs"
    dest = job_dbs / f"{safe_id}.db"
    if resume:
        # Legacy jobs started before per-job DB isolation have no job DB: keep resuming on global DB.
        return dest if dest.is_file() else None
    if not dest.is_file():
        _seed_job_db(base / "opencode.db", dest)
    _prune_stale_job_dbs(job_dbs, dest.name)
    return dest


@functools.lru_cache(maxsize=1)
def _pid_unshare_prefix() -> tuple[str, ...]:
    """Isolate OpenCode's PID namespace so scripts cannot signal host processes (T-1005921)."""
    if sys.platform != "linux" or not shutil.which("unshare"):
        return ()
    try:
        done = subprocess.run(
            ["unshare", "--pid", "--fork", "--mount-proc", "--kill-child", "true"],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ()
    return ("unshare", "--pid", "--fork", "--mount-proc", "--kill-child") if done.returncode == 0 else ()


class OpenCode(CliAdapter):
    name = "opencode"
    family = "opencode"
    binary = "opencode"
    supported = "opencode >=2.0"
    extra: tuple[str, ...] = ()
    capabilities = Capabilities(
        readonly=False,
        levels=("worktree", "isolated"),
        command_network_off=False,
        cost="usd",
        resume=True,
        structured_events=True,
        paid=False,
        notes="cost is what OpenCode reports per step; billed by the provider, not the subtask cap",
    )

    def help_args(self) -> list[str]:
        return ["run", "--help"]

    def required_flags(self) -> list[str]:
        return ["--format", "--auto", "--session", "--model"]

    def auth_state(self) -> str:
        auth = _opencode_data_dir() / "auth.json"
        return "present" if auth.is_file() else "unknown"

    def run(self, ctx: RunContext):
        if not ctx.env.get("OPENCODE_DB"):
            try:
                job_db = _prepare_job_db(ctx.folder.name, resume=bool(ctx.resume))
            except (OSError, sqlite3.Error):
                job_db = None
            if job_db is not None:
                ctx.env = {**ctx.env, "OPENCODE_DB": str(job_db)}
        return super().run(ctx)

    def _resolved_model(self, ctx: RunContext) -> str | None:
        return ctx.spec.get("model") or self.model

    def argv(self, ctx: RunContext) -> list[str]:
        argv = ["opencode", "run", "--format", "json", "--auto", *self.extra]
        model = self._resolved_model(ctx)
        if model:
            argv += ["--model", model]
        if ctx.resume:
            argv += ["--session", ctx.resume] if ctx.resume != "continue" else ["--continue"]
        prefix = () if ctx.spec.get("policy") in ("isolated", "untrusted") else _pid_unshare_prefix()
        return [*prefix, *argv, "--", ctx.prompt]

    def parse(self, line: str, state: dict) -> str | None:
        event = json_line(line)
        if not event:
            return None
        state["session"] = event.get("sessionID") or state.get("session")
        part = event.get("part") or {}
        kind = event.get("type")
        if kind == "tool_use":
            tool = part.get("tool", "tool")
            st = part.get("state") or {}
            args = st.get("input") or {}
            if args.get("command"):
                cmd = short_command(args["command"])
                if st.get("status") == "completed":
                    exit_code = (st.get("metadata") or {}).get("exit")
                    state["commands"].append({"command": cmd, "exit_code": exit_code})
                return describe_command(cmd)
            target = args.get("filePath") or args.get("path") or args.get("pattern") or ""
            return f"{tool} {Path(str(target)).name}".strip()
        if kind == "text":
            state["text"].append(part.get("text") or "")
        elif kind == "step_finish":
            if isinstance(part.get("cost"), (int, float)):
                state["cost_reported"] = state.get("cost_reported", 0.0) + part["cost"]
            for key, value in (part.get("tokens") or {}).items():
                if isinstance(value, int):
                    state["tokens"][key] = state["tokens"].get(key, 0) + value
        elif kind == "error":
            err = event.get("error") or {}
            state["error"] = str(err.get("message") or err)[:500]
            if "quota" in str(err.get("type", "")) or err.get("status") == 402:
                state["quota"] = True
                state["error_kind"] = "quota exhausted"
        return None


class OpenCodeGo(OpenCode):
    """OpenCode on the opencode-go subscription: fixed model, private server per job."""

    name = "opencode-go"
    model = "opencode-go/deepseek-v4.1-flash"
    extra = ("--standalone",)

    def _resolved_model(self, ctx: RunContext) -> str | None:
        explicit = ctx.spec.get("model")
        if explicit:
            return explicit
        if ctx.spec.get("kind") == "hard" or ctx.spec.get("effort") in ("high", "xhigh", "max"):
            return f"{self.model}#max"
        return self.model

    def capacity(self) -> Capacity:
        from .. import live_limits

        try:
            reading = live_limits.read_opencode()
            free = max(0.0, 100.0 - float(reading["used_percent"]))
            reset_iso = reading.get("resets_at")
            reset_epoch = None
            if isinstance(reset_iso, str) and reset_iso:
                reset_epoch = datetime.fromisoformat(reset_iso).astimezone(UTC).timestamp()
            return Capacity(
                free,
                "pct_free",
                "OpenCode Go /usage",
                time.time(),
                "high",
                str(reading.get("note") or ""),
                resets_at=reset_epoch,
            )
        except Exception as exc:  # noqa: BLE001 (never crash snapshot on provider failure)
            return Capacity(
                None,
                "pct_free",
                "OpenCode Go /usage",
                time.time(),
                "none",
                f"OpenCode Go quota unavailable: {type(exc).__name__}",
            )
