"""How much room each engine has: value, unit, source, freshness, confidence.

Unknown stays unknown (value None). The router may use a prior for unknown
engines, and it says so. Quota exhaustion seen in a real run (e.g. Codex
"usage limit") is remembered until its reset time.
"""

from __future__ import annotations

import fcntl
import re
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from . import config, jobs
from .engines import registry

CACHE_TTL_S = 120
_LIVE_QUOTA_SOURCES = frozenset({"Kimi managed /usages", "OpenCode Go /usage", "agy usage"})


def _cache():
    return config.HOME / "capacity.json"


def _hints():
    return config.HOME / "quota-hints.json"


@contextmanager
def _hints_locked() -> Iterator[None]:
    """Workers read-modify-write one shared file: without the lock one writer drops another's block."""
    config.HOME.mkdir(parents=True, exist_ok=True)
    with (config.HOME / "quota-hints.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def note_exhausted(engine: str, until: float | None, message: str) -> None:
    """Record that a run hit the engine's quota (from the worker)."""
    with _hints_locked():
        hints = jobs.read_json(_hints())
        hints[engine] = {"seen": time.time(), "until": until, "message": message[:200]}
        jobs.write_json(_hints(), hints)
    _cache().unlink(missing_ok=True)


def clear_quota_hint(engine: str, started: float) -> None:
    """Forget a quota block after a successful run that started after the block was recorded.

    A block with no reset time never expires on its own; a run that began before the block only
    proves the quota was there earlier, so it must not erase newer evidence."""
    with _hints_locked():
        hints = jobs.read_json(_hints())
        hint = hints.get(engine)
        if not hint or float(hint.get("seen") or 0) >= started:
            return
        jobs.write_json(_hints(), {k: v for k, v in hints.items() if k != engine})
    _cache().unlink(missing_ok=True)


_PROVIDER_BLOCKS = (
    (re.compile(r"credit balance is too low", re.IGNORECASE), "provider credit exhausted"),
    (
        re.compile(
            r"invalid (x-)?api[ -]?key|authentication_error|\b401\b.{0,80}(unauthori|authenticat|invalid)",
            re.IGNORECASE,
        ),
        "provider rejected the key (HTTP 401)",
    ),
)

_ANTHROPIC_HINT_MESSAGES = frozenset(reason for _, reason in _PROVIDER_BLOCKS)


def provider_block(text: str) -> str | None:
    """Reason when an API run failed because the provider refused the account, else None."""
    for pattern, reason in _PROVIDER_BLOCKS:
        if pattern.search(text or ""):
            return reason
    return None


def _uses_bridge(adapter) -> bool:
    fn = getattr(adapter, "uses_adaption_bridge", None)
    return bool(fn()) if callable(fn) else False


def _same_key(adapter) -> list[str]:
    key = getattr(adapter, "key_name", None)
    if not key:
        return [adapter.name]
    bridged = _uses_bridge(adapter)
    return [
        n
        for n, a in registry.all_engines().items()
        if getattr(a, "key_name", None) == key and _uses_bridge(a) == bridged
    ]


def note_provider_failure(adapter, text: str) -> bool:
    """An API run died on credit or key: mark every engine on that key as blocked."""
    reason = provider_block(text)
    if not reason:
        return False
    until = time.time() + PROVIDER_BLOCK_TTL_S  # not the 1h default: credit does not return by itself
    for name in _same_key(adapter):
        note_exhausted(name, until, reason)
    return True


PROVIDER_BLOCK_TTL_S = 12 * 3600


def _ok_file():
    return config.HOME / "provider-ok.json"


PROVIDER_OK_TTL_S = 24 * 3600


def provider_ok_recently(key_name: str) -> bool:
    """True when a real run on this key succeeded within the last day."""
    seen = jobs.read_json(_ok_file()).get(key_name)
    return bool(seen) and time.time() - float(seen) < PROVIDER_OK_TTL_S


def clear_provider_block(adapter) -> None:
    """A real success on this key proves the block is over."""
    key = getattr(adapter, "key_name", None)
    if key:
        config.HOME.mkdir(parents=True, exist_ok=True)
        jobs.write_json(_ok_file(), {**jobs.read_json(_ok_file()), key: time.time()})
    with _hints_locked():
        hints = jobs.read_json(_hints())
        names = [n for n in _same_key(adapter) if n in hints]
        if names:
            jobs.write_json(_hints(), {k: v for k, v in hints.items() if k not in names})
    if names:
        _cache().unlink(missing_ok=True)


def key_rejected_by_report(key_name: str) -> bool:
    """True when the last live cost-report read of this key's group failed with HTTP 401.

    The 12h block from a failed run expires by itself; a key that keeps answering 401 on the
    cost report must not go back to looking available (F-15979)."""
    from . import live_limits

    group = "claude-api2" if key_name == "ANTHROPIC_API_KEY_2" else "claude-api"
    entry = live_limits._load_cache().get(group)
    return isinstance(entry, dict) and "HTTP Error 401" in str(entry.get("note", ""))


def _hint(engine: str, hints: dict | None = None) -> dict | None:
    hint = (jobs.read_json(_hints()) if hints is None else hints).get(engine)
    if not hint:
        return None
    until = hint.get("until")
    return hint if until is None or until > time.time() else None


def snapshot(refresh: bool = False) -> dict[str, dict]:
    cache = _cache()
    if not refresh and cache.is_file() and time.time() - cache.stat().st_mtime < CACHE_TTL_S:
        cached = jobs.read_json(cache)
        if cached.get("v") == 2:
            return cached["engines"]
    all_eng = list(registry.all_engines().items())
    hints = jobs.read_json(_hints())

    def _probe_one(item: tuple[str, object]) -> tuple[str, dict]:
        name, adapter = item
        try:
            reading = adapter.capacity().as_dict()
        except Exception as exc:  # noqa: BLE001 - one broken source must not hide the others
            reading = {"value": None, "unit": "pct_free", "source": "error", "ts": time.time(),
                       "confidence": "none", "note": f"{type(exc).__name__}: {exc}"[:120]}  # fmt: skip
        hint = _hint(name, hints)
        if hint and not (_uses_bridge(adapter) and hint.get("message") in _ANTHROPIC_HINT_MESSAGES):
            is_live_high = (
                reading.get("source") in _LIVE_QUOTA_SOURCES
                and reading.get("confidence") == "high"
                and reading.get("value") is not None
            )
            hint_until = hint.get("until")
            if (
                is_live_high
                and reading["value"] > 0
                and (hint_until is None or float(reading.get("ts") or 0) > float(hint.get("seen") or 0))
            ):
                if hint_until is None:
                    stale_hints.append(name)
                return name, reading
            if (
                is_live_high
                and reading["value"] == 0
                and reading.get("resets_at") is not None
                and hint_until is None
            ):
                return name, reading
            reading = {**reading, "value": 0.0, "confidence": "high", "source": "last run: quota exhausted",
                       "note": hint["message"], "ts": hint["seen"], "resets_at": hint_until}  # fmt: skip
        return name, reading

    stale_hints: list[str] = []
    if len(all_eng) > 1:
        with ThreadPoolExecutor(max_workers=min(8, len(all_eng))) as pool:
            out = dict(pool.map(_probe_one, all_eng))
    else:
        out = dict(_probe_one(item) for item in all_eng)
    if stale_hints:
        with _hints_locked():
            current = jobs.read_json(_hints())
            cleaned = {k: v for k, v in current.items() if k not in stale_hints or v.get("until") is not None}
            if cleaned != current:
                jobs.write_json(_hints(), cleaned)
    config.HOME.mkdir(parents=True, exist_ok=True)
    jobs.write_json(cache, {"v": 2, "engines": out})  # atomic: parallel readers never see half a file
    return out


def report() -> str:
    lines = []
    for engine, info in snapshot(refresh=True).items():
        value = "?" if info["value"] is None else f"{info['value']:.0f}%"
        age = int(time.time() - float(info.get("ts") or time.time()))
        label = "local budget" if info.get("source") == "local ledger vs monthly cap" else "free"
        lines.append(
            f"{engine:12} {label} {value:>4} · conf {info['confidence']:6} · age {age}s · {info['note']}"
        )
    return "\n".join(lines)


def pick(kind: str = "code", max_usd: float | None = None, readonly: bool = False) -> tuple[str, str]:
    """v0 API, kept for callers: (engine, reason). The router does the work."""
    from . import policy, router

    engine, reason, _ = router.pick(kind, max_usd, policy.demand(readonly=readonly))
    return engine, reason


def __getattr__(name: str):
    if name == "KINDS":  # v0 API: the kind table now lives in the router
        from .router import KINDS

        return KINDS
    raise AttributeError(name)
