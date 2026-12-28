"""T-4821: engine limits read live, with a last-known fallback.

Per group (claude-api, dsh, codex, kimi, opencode) one reader asks the provider. A reading is
{"group","status","limit_usd","spent_usd","balance_usd","used_percent","note","as_of"} where status is
- "live": read now (or from the cache, younger than CACHE_SECONDS);
- "stale": the call failed, this is the last known reading (its own as_of);
- "configured": no live source, the number comes from limits.json / SUBTASK_LIMIT_*;
- "unknown": nothing at all. A number is never invented.
Keys come only from files that already exist (never argv, never printed). Cache: <ENV_FILE dir>/live-limits.json.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import config

CACHE_SECONDS = 300
TIMEOUT = 15
CACHE_FILE = Path(config.ENV_FILE.parent / "live-limits.json")
CODEX_AUTH = Path.home() / ".codex" / "auth.json"
OPENCODE_AUTH = Path.home() / ".local" / "share" / "opencode" / "auth.json"
OPENCODE_DB = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
KIMI_CREDENTIALS = Path.home() / ".kimi-code" / "credentials"


def group_of(engine: str) -> str:
    if engine.endswith("-api2"):
        return "claude-api2"
    if engine.endswith("-api"):
        return "claude-api"
    if engine.startswith("opencode"):
        return "opencode"
    return engine


def _num(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _get(url: str, headers: dict[str, str]) -> dict:
    req = urllib.request.Request(url, headers={**headers, "User-Agent": "subtask"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        data = json.loads(resp.read().decode())
    if not isinstance(data, dict):
        raise ValueError("unexpected reply")  # noqa: TRY004 (callers catch ValueError)
    return data


def _ledger_spent(group: str) -> float:
    from . import ledger

    total = 0.0
    for row in ledger.spend_rows():
        if (
            row.get("op") == "settle"
            and (row.get("group") or group_of(str(row.get("engine") or ""))) == group
        ):
            total += _num(row.get("usd")) or 0.0
    return total


LIVE_MAX_AGE = 2 * 86400  # a live spend older than this no longer gates


def cached_spent(group: str) -> float | None:
    """Spend this month as last read from the provider, from the cache only (no network).

    None when there is no recent live reading for the group or it is from another month.
    """
    entry = _load_cache().get(group)
    if not isinstance(entry, dict) or entry.get("status") not in ("live", "stale"):
        return None
    spent, ts = _num(entry.get("spent_usd")), _num(entry.get("ts")) or 0.0
    if spent is None or time.time() - ts > LIVE_MAX_AGE:
        return None
    if time.strftime("%Y-%m", time.gmtime(ts)) != time.strftime("%Y-%m", time.gmtime()):
        return None
    return spent


def _month_start() -> str:
    return datetime.now(UTC).strftime("%Y-%m-01T00:00:00Z")


def _claude_cost_page(data: dict) -> float:
    buckets = data.get("data")
    if not isinstance(buckets, list):
        raise TypeError("invalid cost report")
    total = 0.0
    for bucket in buckets:
        if not isinstance(bucket, dict) or not isinstance(bucket.get("results"), list):
            raise TypeError("invalid cost report bucket")
        for result in bucket["results"]:
            amount = _num(result.get("amount")) if isinstance(result, dict) else None
            if amount is None:
                raise ValueError("invalid cost report amount")
            total += amount / 100.0
    return total


def read_claude_api(key_name: str = "ANTHROPIC_API_KEY") -> dict:
    """Month-to-date spend from the Admin API cost report. Anthropic exposes no spend-limit call,
    so the limit stays the configured one."""
    secrets = config.load_secrets()
    # The cost report accepts only an Admin API key (sk-ant-admin...); the run key cannot read it
    # (T-1003143). ANTHROPIC_ADMIN_KEY[_2] holds the admin key; without it the run key is tried.
    admin_name = key_name.replace("ANTHROPIC_API_KEY", "ANTHROPIC_ADMIN_KEY")
    key = secrets.get(admin_name, "") or secrets.get(key_name, "")
    if not key:
        raise RuntimeError(f"no {admin_name} or {key_name} in the env file")
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    try:
        return _claude_month_spend(headers)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403) and not key.startswith("sk-ant-admin"):
            raise RuntimeError(
                f"cost report needs an Admin API key: set {admin_name} (the run key {key_name} is rejected, HTTP {exc.code})"
            ) from None
        raise


def _claude_month_spend(headers: dict) -> dict:
    start = _month_start()
    # The report holds closed UTC days only: ending_at must be after starting_at, so on day 1 of the
    # month there is nothing to ask (HTTP 400 "ending date must be after starting date").
    end = datetime.now(UTC).strftime("%Y-%m-%dT00:00:00Z")
    note = "spend live up to yesterday (UTC); Anthropic has no limit endpoint, limit is configured"
    if end <= start:
        # Day 1: nothing to sum, but still prove the key works with a one-bucket probe of the
        # previous (closed) month, so a rejected key raises instead of looking live (T-6314).
        prev = (datetime.fromisoformat(start) - timedelta(days=1)).strftime("%Y-%m-01T00:00:00Z")
        probe = _get(
            f"https://api.anthropic.com/v1/organizations/cost_report?starting_at={prev}&ending_at={start}&limit=1",
            headers,
        )
        _claude_cost_page(probe)
        return {"spent_usd": 0.0, "note": note}
    page, total, seen_pages = "", 0.0, set()
    for _ in range(10):
        url = f"https://api.anthropic.com/v1/organizations/cost_report?starting_at={start}&ending_at={end}&limit=31"
        if page:
            url += f"&page={page}"
        data = _get(url, headers)
        total += _claude_cost_page(data)
        if not data.get("has_more"):
            break
        page = data.get("next_page")
        if not isinstance(page, str) or not page or page in seen_pages:
            raise ValueError("incomplete cost report")
        seen_pages.add(page)
    else:
        raise ValueError("cost report exceeds page limit")
    return {"spent_usd": round(total, 4), "note": note}


def read_claude_api2() -> dict:
    """Second Claude Platform key (own limit group); same cost report, its own key (T-6139)."""
    return read_claude_api("ANTHROPIC_API_KEY_2")


def require_claude_api2_report() -> float:
    """Refuse paid work if the second account's cost report cannot be read now."""
    try:
        report = read_claude_api2()
        spent = _num(report.get("spent_usd")) if isinstance(report, dict) else None
        if spent is None:
            raise ValueError("missing spend")
    except Exception as exc:  # noqa: BLE001 (fail closed without printing provider responses)
        detail = f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__
        raise RuntimeError(f"claude-api2 cost report unavailable ({detail})") from None
    return spent


def read_dsh() -> dict:
    key = config.deepseek_key()
    if not key:
        raise RuntimeError("no DeepSeek key")
    data = _get("https://api.deepseek.com/user/balance", {"Authorization": f"Bearer {key}"})
    for info in data.get("balance_infos", []):
        if info.get("currency") == "USD":
            balance = _num(info.get("total_balance"))
            if balance is None:
                break
            spent = _ledger_spent("dsh")
            return {
                "balance_usd": balance,
                "spent_usd": round(spent, 4),
                "limit_usd": round(spent + balance, 4),
                "note": "limit = spent this month + prepaid balance",
            }
    raise ValueError("no USD balance in the reply")


def _iso_utc(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_codex() -> dict:
    """ChatGPT subscription: weekly window used percent. A flat plan has no dollar limit."""
    if not CODEX_AUTH.is_file():
        raise RuntimeError("codex auth.json missing")
    token = json.loads(CODEX_AUTH.read_text())["tokens"]["access_token"]
    data = _get("https://chatgpt.com/backend-api/wham/usage", {"Authorization": f"Bearer {token}"})
    window = (data.get("rate_limit") or {}).get("primary_window") or {}
    used = _num(window.get("used_percent"))
    if used is None:
        raise ValueError("no used_percent in the reply")
    reset_h = (_num(window.get("reset_after_seconds")) or 0) / 3600
    return {
        "used_percent": used,
        "note": f"plan {data.get('plan_type')}, window resets in {reset_h:.0f}h; flat plan, limit is configured",
    }


def _kimi_token() -> str:
    """Valid access token from the CLI's credential files, or '' (read only)."""
    for path in sorted(KIMI_CREDENTIALS.glob("*.json")):
        try:
            cred = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if cred.get("access_token") and (_num(cred.get("expires_at")) or 0) > time.time():
            return cred["access_token"]
    return ""


def _kimi_usage(data: dict) -> tuple[float | None, str | None]:
    """(used_percent, reset_iso) from Kimi /usages reply; prefers normalized `usages` windows."""
    windows: list[tuple[float, str | None]] = []
    usages = data.get("usages")
    if isinstance(usages, dict):
        known = (
            "limit_5h",
            "limit_7d",
            "limit_month_total",
            "limit_month_code",
            "month_total",
            "month_code",
            "monthTotal",
            "monthCode",
        )
        names = [n for n in known if n in usages]
        names += [
            n
            for n, b in usages.items()
            if n not in names and isinstance(b, dict) and "used_ratio" in b
        ]
        for name in names:
            block = usages.get(name)
            if not isinstance(block, dict):
                continue
            ratio = block.get("used_ratio")
            if (
                isinstance(ratio, bool)
                or not isinstance(ratio, (int, float))
                or not math.isfinite(ratio)
                or not 0 <= ratio <= 1
            ):
                continue
            windows.append((round(100.0 * ratio, 1), _iso_utc(block.get("reset_time"))))
    if not windows:
        candidates = [data.get("usage")]
        candidates += [(w or {}).get("detail") for w in data.get("limits") or [] if isinstance(w, dict)]
        for block in candidates:
            if not isinstance(block, dict):
                continue
            limit = _num(block.get("limit"))
            used = _num(block.get("used"))
            if used is None and limit is not None:
                remaining = _num(block.get("remaining"))
                if remaining is not None:
                    used = max(0.0, limit - remaining)
            if limit and used is not None:
                windows.append((round(100.0 * used / limit, 1), _iso_utc(block.get("resetTime"))))
    if not windows:
        return None, None
    exhausted = [w for w in windows if w[0] >= 100.0]
    if exhausted:
        with_reset = [w for w in exhausted if w[1] is not None]
        if with_reset:
            return max(with_reset, key=lambda w: w[1] or "")
        return exhausted[0]
    # Non-exhausted: highest used percent; tie-break by earliest non-None reset.
    return max(
        windows,
        key=lambda w: (
            w[0],
            0 if w[1] is not None else -1,
            -datetime.fromisoformat(w[1]).timestamp() if w[1] is not None else 0.0,
        ),
    )


def _kimi_percent(data: dict) -> float | None:
    """Used percent from the reply; the top-level `usage` block, else the first window in `limits`."""
    return _kimi_usage(data)[0]


def read_kimi() -> dict:
    """Read usage with KIMI_API_KEY when configured, else an unexpired CLI token."""
    api_key = config.load_secrets().get("KIMI_API_KEY", "")
    if api_key:
        data = _get("https://api.kimi.com/coding/v1/usages", {"Authorization": f"Bearer {api_key}"})
    else:
        token = _kimi_token()
        if not token:
            raise RuntimeError("kimi token missing or expired; usage unavailable until the CLI renews it")
        data = _get("https://api.kimi.ai/coding/v1/usages", {"Authorization": f"Bearer {token}"})
    percent, reset_iso = _kimi_usage(data)
    if percent is None:
        raise ValueError("no usage figures in the reply")
    out: dict = {
        "used_percent": percent,
        "note": f"Kimi Code plan usage{f', resets {reset_iso}' if reset_iso else ''}; limit is configured",
    }
    if reset_iso:
        out["resets_at"] = reset_iso
    return out


def _opencode_key() -> str:
    """Active OpenCode Go key from OpenCode's SQLite credential table, else auth.json."""
    if OPENCODE_DB.is_file():
        try:
            conn = sqlite3.connect(f"file:{OPENCODE_DB}?mode=ro", uri=True, timeout=5)
            try:
                rows = conn.execute(
                    "SELECT value, active FROM credential WHERE integration_id = 'opencode-go' ORDER BY time_updated DESC"
                ).fetchall()
            finally:
                conn.close()
            active = [r for r in rows if r[1] == 1]
            chosen = active[0] if active else (rows[0] if len(rows) == 1 else None)
            if chosen is not None:
                val = json.loads(chosen[0])
                key = val.get("key") if isinstance(val, dict) else None
                if isinstance(key, str) and key:
                    return key
        except (sqlite3.Error, ValueError, TypeError):
            pass
    try:
        auth = json.loads(OPENCODE_AUTH.read_text())
        entry = auth.get("opencode-go") if isinstance(auth, dict) else None
        key = entry.get("key") if isinstance(entry, dict) else None
        return key if isinstance(key, str) else ""
    except (OSError, ValueError, TypeError):
        return ""


def read_opencode() -> dict:
    """Live OpenCode Go usage across rolling, weekly, and monthly windows."""
    key = _opencode_key()
    if not key:
        raise RuntimeError("no opencode-go key found")
    data = _get("https://opencode.ai/zen/go/v1/usage", {"Authorization": f"Bearer {key}"})
    usage = data.get("usage")
    if not isinstance(usage, dict):
        raise ValueError("no usage figures in the reply")  # noqa: TRY004 (callers catch ValueError)
    parsed: list[tuple[str, float, str | None]] = []
    for name in ("rolling", "weekly", "monthly"):
        block = usage.get(name)
        if not isinstance(block, dict):
            continue
        pct = _num(block.get("percent"))
        status = block.get("status")
        exhausted = (status not in (None, "ok")) or (pct is not None and pct >= 100.0)
        used = 100.0 if exhausted else pct
        if used is None:
            continue
        parsed.append((name, used, _iso_utc(block.get("resetsAt"))))
    if not parsed:
        raise ValueError("no usage figures in the reply")
    exhausted_rows = [row for row in parsed if row[1] >= 100.0]
    if exhausted_rows:
        with_reset = [row for row in exhausted_rows if row[2] is not None]
        if with_reset:
            _wname, worst_used, reset_iso = max(with_reset, key=lambda row: row[2] or "")
        else:
            _wname, worst_used, reset_iso = exhausted_rows[0]
    else:
        _wname, worst_used, reset_iso = max(parsed, key=lambda row: row[1])
    summary = ", ".join(f"{name} {u:.0f}%" for name, u, _ in parsed)
    out: dict = {
        "used_percent": round(worst_used, 1),
        "note": f"OpenCode Go ({summary}){f', resets {reset_iso}' if reset_iso else ''}; limit is configured",
    }
    if reset_iso:
        out["resets_at"] = reset_iso
    return out


def read_agy() -> dict:
    """Antigravity CLI subscription quota from `agy usage` (shared cache with Agy.capacity)."""
    from .engines.agy import probe_usage

    cap = probe_usage(timeout=TIMEOUT)
    if cap.value is None:
        raise ValueError("no usage figures in agy usage")
    return {"used_percent": round(100.0 - cap.value, 1), "note": cap.note}


def read_openai() -> dict:
    """Month-to-date bill from the OpenAI organization cost report (needs an admin key, read-only is
    enough). The report includes today, so it is the real spend; the limit stays the configured one."""
    try:
        key = config.OPENAI_ADMIN_KEY_FILE.read_text().strip()
    except OSError:
        key = ""
    if not key:
        raise RuntimeError(f"no OpenAI admin key in {config.OPENAI_ADMIN_KEY_FILE.name}")
    start = int(datetime.strptime(_month_start(), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp())
    headers = {"Authorization": f"Bearer {key}"}
    page, total = "", 0.0
    for _ in range(10):
        url = f"https://api.openai.com/v1/organization/costs?start_time={start}&bucket_width=1d&limit=31"
        if page:
            url += f"&page={page}"
        data = _get(url, headers)
        for bucket in data.get("data", []):
            for result in bucket.get("results", []):
                total += _num((result.get("amount") or {}).get("value")) or 0.0
        page = data.get("next_page") or ""
        if not data.get("has_more") or not page:
            break
    return {"spent_usd": round(total, 4), "note": "OpenAI cost report, month to date; limit is configured"}


def read_adaption() -> dict:
    """Adaption bridge health + month-to-date local ledger spend for group 'adaption'."""
    base = (os.environ.get("ARVOS_ADAPTION_BRIDGE_URL") or "http://127.0.0.1:18230").rstrip("/")
    data = _get(f"{base}/health", {})
    if data.get("status") != "ok":
        raise RuntimeError(f"adaption bridge unhealthy ({data.get('status')!r})")
    model = data.get("model") or "adaption"
    haiku = data.get("haiku_model")
    desc = f"{model}, haiku={haiku}" if haiku else str(model)
    spent = round(_ledger_spent("adaption"), 4)
    return {"spent_usd": spent, "note": f"Adaption bridge ok ({desc}); limit is configured"}


READERS: dict[str, Callable[[], dict]] = {
    "openai": read_openai,
    "claude-api": read_claude_api,
    "claude-api2": read_claude_api2,
    "dsh": read_dsh,
    "codex": read_codex,
    "kimi": read_kimi,
    "opencode": read_opencode,
    "agy": read_agy,
    "adaption": read_adaption,
}


def _load_cache() -> dict:
    try:
        data = json.loads(CACHE_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_cache(cache: dict) -> None:
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, indent=1))
        tmp.chmod(0o600)
        tmp.replace(CACHE_FILE)
    except OSError:
        pass


def _clean_error(exc: Exception) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return re.sub(r"(sk-[\w-]+|Bearer\s+\S+)", "<hidden>", text)[:160]


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def read_group(group: str, *, force: bool = False, cache: dict | None = None) -> dict:
    """One reading for one group; never raises."""
    cache = _load_cache() if cache is None else cache
    previous = cache.get(group) if isinstance(cache.get(group), dict) else None
    if (
        previous
        and not force
        and previous.get("status") == "live"
        and time.time() - previous.get("ts", 0) < CACHE_SECONDS
    ):
        return previous
    try:
        reader = READERS.get(group)
        if reader is None:
            raise RuntimeError("no live reader for this group")
        fresh = reader()
    except Exception as exc:  # noqa: BLE001 (any failure falls back to the last known value)
        error = _clean_error(exc)
        if previous and previous.get("ts"):
            return {**previous, "status": "stale", "note": f"live read failed ({error}); last known value"}
        configured = config.engine_limits().get(group)
        if configured is not None:
            return {
                "group": group,
                "status": "configured",
                "limit_usd": configured,
                "ts": 0,
                "note": f"live read failed ({error}); configured value",
            }
        return {"group": group, "status": "unknown", "ts": 0, "note": f"live read failed ({error})"}
    reading = {"group": group, "status": "live", "ts": time.time(), "as_of": _now(), **fresh}
    if reading.get("limit_usd") is None:
        configured = config.engine_limits().get(group)
        if configured is not None:
            reading["limit_usd"] = configured
            reading["limit_source"] = "configured"
    else:
        reading["limit_source"] = "live"
    return reading


def refresh(*, force: bool = False) -> dict[str, dict]:
    cache = _load_cache()
    out = {group: read_group(group, force=force, cache=cache) for group in config.ENGINE_LIMIT_GROUPS}
    _save_cache(out)
    return out


def limits_from(readings: dict[str, dict]) -> dict[str, float]:
    return {g: r["limit_usd"] for g, r in readings.items() if _num(r.get("limit_usd")) is not None}


def apply(readings: dict[str, dict]) -> None:
    """Put the readings' limits into config, so the cap (their sum) follows the live values."""
    limits = limits_from(readings)
    if limits:
        config.ENGINE_LIMITS_USD = limits
        config.MONTHLY_CAP_USD = sum(limits.values())


def render(readings: dict[str, dict]) -> str:
    lines = []
    for group in config.ENGINE_LIMIT_GROUPS:
        r = readings.get(group, {})
        parts = [f"{group}: {r.get('status', 'unknown')}"]
        if _num(r.get("limit_usd")) is not None:
            parts.append(f"limit {r['limit_usd']:.2f}$ ({r.get('limit_source', r.get('status'))})")
        if _num(r.get("spent_usd")) is not None:
            parts.append(f"spent {r['spent_usd']:.2f}$")
        if _num(r.get("balance_usd")) is not None:
            parts.append(f"balance {r['balance_usd']:.2f}$")
        if _num(r.get("used_percent")) is not None:
            parts.append(f"used {r['used_percent']:.0f}%")
        if r.get("as_of"):
            parts.append(f"as of {r['as_of']}")
        if r.get("note"):
            parts.append(r["note"])
        lines.append(" | ".join(parts))
    total = sum(limits_from(readings).values())
    lines.append(f"cap (sum of limits): {total:.2f}$")
    return "\n".join(lines)
