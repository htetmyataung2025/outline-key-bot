"""Supabase-backed KV store — DROP-IN REPLACEMENT for the Upstash Redis client.

PREP ONLY — do not copy into the live repo until the 23:30 cutover
(see CUTOVER-23-30.md). At cutover this file replaces
``bot_app/storage/kv.py`` verbatim (same module path, same public API),
so no other file needs to change.

Public interface (identical to the Upstash ``kv.py`` it replaces):
  redis_get(key) / redis_get_strict(key) / redis_set(key, value)
  redis_delete(key) / redis_delete_if_value(key, value)
  redis_increment_with_expiry(key, ttl_seconds)
  redis_incrby_with_expiry(key, amount, ttl_seconds)
  redis_set_nx(key, ttl_seconds, value="1")
  kv_configured() / clear_kv_cache(key=None)

Backend: Supabase PostgREST against a ``kv_store`` table::

    key        TEXT PRIMARY KEY
    value      JSONB NOT NULL
    expires_at TIMESTAMPTZ        -- NULL = no expiry (plain redis_set)

Semantics preserved from the Redis client:
  * 20 s in-process read cache (same TTL, same invalidation on set/delete).
  * Circuit breaker: 401/403/429 from the backend disables the store for
    600 s (same as the Redis client).
  * Every shared-state write bumps the dashboard data-version via
    ``bump_data_version()`` — EXCEPT the keys in ``_NO_BUMP_KEYS``
    (copied verbatim from the Redis client).
  * ``redis_set_nx`` returns True (acquired) / False (held by someone else)
    / None (backend unreachable — callers fail closed, audit H9, Bot
    Update #31). The acquire is a single atomic
    ``INSERT ... ON CONFLICT DO NOTHING`` via PostgREST
    ``Prefer: resolution=ignore-duplicates``; an expired lock row is
    deleted and the insert retried once.
  * Counters (``redis_incrby_with_expiry``) are a single atomic call to
    the ``kv_incr(p_key, p_amount, p_ttl_seconds)`` Postgres function
    (see scripts/schema.sql). A plain PostgREST read-modify-write would
    NOT be atomic under concurrent serverless invocations and could
    oversell the JP/US stock counters, so there is no REST fallback:
    if the RPC is missing the call returns None and callers fail closed.
  * TTLs live in ``expires_at`` and are enforced lazily on read
    (expired rows read as missing and are deleted best-effort).

When Supabase env vars are absent (local dev / tests) the helpers degrade
exactly like the Redis client did: reads return None, writes return
False, locks return None — and callers fall back to the /tmp JSON files.
"""

import json
import time
from datetime import datetime, timezone

from bot_app.helpers.http_session import get_session
from bot_app.storage.supabase import get_supabase_config, is_supabase_configured

_KV_TABLE = "kv_store"
_SB_CACHE = {}
_SB_CACHE_TTL = 20.0
_SB_DISABLED_UNTIL = 0.0


class KvUnavailableError(RuntimeError):
    """A KV read could not be completed (transport/HTTP/config error).

    Raised only by ``redis_get_strict`` so money-moving callers can tell
    a genuine miss (``None``) from "the store is unreachable" — treating
    the latter as an empty blob and writing it back would erase every
    customer's wallet/credits.
    """


def _is_sb_available():
    return time.time() >= _SB_DISABLED_UNTIL


def _disable_sb_temporary(seconds=600):
    global _SB_DISABLED_UNTIL
    _SB_DISABLED_UNTIL = time.time() + seconds


def clear_kv_cache(key=None):
    if key:
        _SB_CACHE.pop(key, None)
    else:
        _SB_CACHE.clear()


def _sb_config():
    """(base REST url, api key) or ("", "") when unconfigured."""
    url, key = get_supabase_config()
    if not url or not key:
        return "", ""
    return url.rstrip("/"), key


def kv_configured():
    """True when a Supabase backend is configured (production).

    Same contract as the Redis client's ``kv_configured``: locks are only
    enforceable when this is True. When this is True and a
    ``redis_set_nx`` call returns None, the lock service itself is down
    and money-moving callers must fail closed (503) rather than proceed
    unlocked (audit H9, Bot Update #31).
    """
    return is_supabase_configured()


def _headers(prefer=None):
    _, key = _sb_config()
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer
    return headers


def _rest_url():
    url, _ = _sb_config()
    return f"{url}/rest/v1"


def _iso_from_now(seconds):
    return datetime.fromtimestamp(time.time() + seconds, tz=timezone.utc).isoformat()


def _is_expired(row):
    expires_at = row.get("expires_at") if isinstance(row, dict) else None
    if not expires_at:
        return False
    try:
        exp = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
        return exp <= datetime.now(timezone.utc)
    except Exception:
        return False


def _delete_row_best_effort(key):
    """Delete one row, ignoring all errors (used for lazy expiry cleanup)."""
    try:
        url, _ = _sb_config()
        get_session().delete(
            f"{_rest_url()}/{_KV_TABLE}",
            headers=_headers(),
            params={"key": f"eq.{key}"},
            timeout=5,
        )
    except Exception:
        pass


def redis_get(key):
    if not _is_sb_available():
        return None
    url, token = _sb_config()
    if not url or not token:
        return None
    now = time.time()
    cached = _SB_CACHE.get(key)
    if cached and now < cached[1]:
        return cached[0]
    try:
        res = get_session().get(
            f"{_rest_url()}/{_KV_TABLE}",
            headers=_headers(),
            params={"key": f"eq.{key}", "select": "value,expires_at", "limit": 1},
            timeout=5,
        )
        if res.status_code == 200:
            rows = res.json() or []
            if not rows:
                # Cache the miss too: the Redis client caches a None
                # result for 20 s on a 200, and callers (e.g. lock and
                # idempotency checks) rely on that read pattern.
                _SB_CACHE[key] = (None, now + _SB_CACHE_TTL)
                return None
            row = rows[0]
            if _is_expired(row):
                _delete_row_best_effort(key)
                return None
            parsed = row.get("value")
            _SB_CACHE[key] = (parsed, now + _SB_CACHE_TTL)
            return parsed
        if res.status_code in (401, 403, 429):
            _disable_sb_temporary(600)
            return None
    except Exception:
        pass
    return None


def redis_get_strict(key):
    """Fail-closed read: value, or ``None`` ONLY for a genuine miss.

    Unlike ``redis_get`` (which returns ``None`` for miss, outage and
    unconfigured alike), any transport error, non-200 response,
    circuit-breaker window or missing configuration raises
    ``KvUnavailableError``. Money-moving callers must use this so an
    outage can never be mistaken for an empty wallet blob and written
    back over the real one.

    A fresh (<=20 s) cache entry is served as-is — it only ever holds
    values/misses from a successful 200 read or write. Callers doing a
    read-modify-write under a lock clear the cache first
    (``clear_kv_cache(key)``) to force a fresh read.
    """
    if not _is_sb_available():
        raise KvUnavailableError(f"kv circuit breaker open reading {key!r}")
    url, token = _sb_config()
    if not url or not token:
        raise KvUnavailableError(f"kv not configured reading {key!r}")
    now = time.time()
    cached = _SB_CACHE.get(key)
    if cached and now < cached[1]:
        return cached[0]
    try:
        res = get_session().get(
            f"{_rest_url()}/{_KV_TABLE}",
            headers=_headers(),
            params={"key": f"eq.{key}", "select": "value,expires_at", "limit": 1},
            timeout=5,
        )
    except Exception as exc:
        raise KvUnavailableError(f"kv read failed for {key!r}: {exc}") from exc
    if res.status_code in (401, 403, 429):
        _disable_sb_temporary(600)
        raise KvUnavailableError(
            f"kv read for {key!r} rejected with HTTP {res.status_code}")
    if res.status_code != 200:
        raise KvUnavailableError(
            f"kv read for {key!r} failed with HTTP {res.status_code}")
    try:
        rows = res.json() or []
    except Exception as exc:
        raise KvUnavailableError(f"kv read for {key!r} returned bad JSON") from exc
    if not rows:
        _SB_CACHE[key] = (None, now + _SB_CACHE_TTL)
        return None
    row = rows[0]
    if _is_expired(row):
        _delete_row_best_effort(key)
        return None
    parsed = row.get("value")
    _SB_CACHE[key] = (parsed, now + _SB_CACHE_TTL)
    return parsed


def redis_set(key, value):
    # Every shared-state mutation bumps the dashboard data-version so the
    # admin UI can live-refresh (see bot_app/storage/versioning.py). Runs
    # even when Supabase is unconfigured (dev/tests) — the version then
    # lives in the local file copy. Keys below never bump: the version
    # counter itself (recursion), high-frequency user tracking, and
    # transient dialog states. Copied verbatim from the Redis client.
    _NO_BUMP_KEYS = {
        "admin_data_version",
        "user_profiles",
        "all_users",
        "admin_search_state",
        "user_redeem_state",
        "user_replacement_state",
        "admin_broadcast_state",
        "admin_manual_dispatch_state",
        "user_topup_state",
        "user_custom_topup",
        "admin_deduct_state",
        "admin_reject_state",
        "user_renew_choice",
    }
    if key not in _NO_BUMP_KEYS:
        try:
            from bot_app.storage.versioning import bump_data_version

            bump_data_version()
        except Exception:
            pass

    if not _is_sb_available():
        return False
    url, token = _sb_config()
    if not url or not token:
        return False
    try:
        res = get_session().post(
            f"{_rest_url()}/{_KV_TABLE}",
            headers=_headers("resolution=merge-duplicates,return=representation"),
            params={"on_conflict": "key"},
            json={"key": key, "value": value, "expires_at": None},
            timeout=5,
        )
        if res.status_code in (401, 403, 429):
            _disable_sb_temporary(600)
            return False
        ok = 200 <= res.status_code < 300
        if ok:
            _SB_CACHE[key] = (value, time.time() + _SB_CACHE_TTL)
        return ok
    except Exception:
        return False


def redis_increment_with_expiry(key, ttl_seconds):
    """INCR ``key`` and keep a TTL on it (refreshed every call).

    Same contract as the Redis client: used by rate limiting, bypasses
    ``redis_set`` (no data-version bump), returns the new count, or None
    when the backend is unconfigured/unreachable (the caller decides how
    to degrade).
    """
    return redis_incrby_with_expiry(key, 1, ttl_seconds)


def redis_incrby_with_expiry(key, amount, ttl_seconds):
    """INCRBY ``key`` by ``amount`` and keep a TTL on it (refreshed per call).

    Same contract as the Redis client — bypasses ``redis_set`` (no
    data-version bump) and returns the new value, or None when the
    backend is unconfigured/unreachable. Passing ``amount=0`` reads the
    current counter value without changing it.

    Atomicity: a single call to the ``kv_incr`` Postgres function (see
    scripts/schema.sql). There is deliberately NO read-modify-write
    fallback — under concurrent serverless invocations it could lose
    increments and oversell the JP/US stock counters.
    """
    if not _is_sb_available():
        return None
    url, token = _sb_config()
    if not url or not token:
        return None
    try:
        res = get_session().post(
            f"{_rest_url()}/rpc/kv_incr",
            headers=_headers(),
            json={
                "p_key": key,
                "p_amount": int(amount),
                "p_ttl_seconds": int(ttl_seconds),
            },
            timeout=5,
        )
        if res.status_code in (401, 403, 429):
            _disable_sb_temporary(600)
            return None
        if res.status_code != 200:
            # 404 = the kv_incr function was not created yet (schema.sql
            # not applied). Fail closed: callers treat None as "counter
            # service down" (stock sales abort, rate limits degrade).
            return None
        data = res.json()
        if isinstance(data, (int, float)) and not isinstance(data, bool):
            return int(data)
        if isinstance(data, dict):
            for val in data.values():
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    return int(val)
            return None
        if isinstance(data, list) and data:
            row = data[0]
            if isinstance(row, (int, float)):
                return int(row)
            if isinstance(row, dict):
                for val in row.values():
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        return int(val)
        return None
    except Exception:
        return None


def redis_delete(key):
    """DEL ``key``. True on success, False when unconfigured/unreachable."""
    _SB_CACHE.pop(key, None)
    if not _is_sb_available():
        return False
    url, token = _sb_config()
    if not url or not token:
        return False
    try:
        res = get_session().delete(
            f"{_rest_url()}/{_KV_TABLE}",
            headers=_headers(),
            params={"key": f"eq.{key}"},
            timeout=5,
        )
        if res.status_code in (401, 403, 429):
            _disable_sb_temporary(600)
            return False
        return 200 <= res.status_code < 300
    except Exception:
        return False


def redis_delete_if_value(key, value):
    """DEL ``key`` only if its stored value still equals ``value``.

    Lock-release primitive: a holder whose TTL expired mid-work must
    never delete the lock a later acquirer now owns. The value filter
    rides in the same PostgREST DELETE (``value`` is JSONB, so the
    comparison value is its JSON encoding), making check-and-delete a
    single atomic statement. Returns True only when a row was actually
    deleted; False on mismatch, unconfigured or unreachable backend.
    """
    if not _is_sb_available():
        return False
    url, token = _sb_config()
    if not url or not token:
        return False
    try:
        res = get_session().delete(
            f"{_rest_url()}/{_KV_TABLE}",
            headers=_headers("return=representation"),
            params={"key": f"eq.{key}", "value": f"eq.{json.dumps(value)}"},
            timeout=5,
        )
        if res.status_code in (401, 403, 429):
            _disable_sb_temporary(600)
            return False
        if not (200 <= res.status_code < 300):
            return False
        try:
            rows = res.json() or []
        except Exception:
            rows = []
        deleted = bool(rows)
        if deleted:
            _SB_CACHE.pop(key, None)
        return deleted
    except Exception:
        return False


def _set_nx_insert(key, ttl_seconds, value):
    """One atomic acquire attempt. True/False, or None on transport error."""
    try:
        res = get_session().post(
            f"{_rest_url()}/{_KV_TABLE}",
            headers=_headers("resolution=ignore-duplicates,return=representation"),
            params={"on_conflict": "key"},
            json={
                "key": key,
                "value": value,
                "expires_at": _iso_from_now(ttl_seconds),
            },
            timeout=5,
        )
        if res.status_code in (401, 403, 429):
            _disable_sb_temporary(600)
            return None
        if not (200 <= res.status_code < 300):
            # A held lock is a 2xx with zero rows (ignore-duplicates);
            # any HTTP error means the lock service itself failed, which
            # callers must see as None (fail closed), not False (busy).
            return None
        rows = res.json() or []
        return bool(rows)
    except Exception:
        return None


def redis_set_nx(key, ttl_seconds, value="1"):
    """Acquire a short-lived lock: atomic insert-if-absent with a TTL.

    Used to guard non-idempotent flows (e.g. the points claim, wallet
    updates, stock sales) against a double-tap in the serverless
    runtime. Deliberately bypasses ``redis_set`` so a lock never bumps
    the dashboard data-version.

    Returns:
      * ``True``  — lock acquired (key did not exist).
      * ``False`` — key already held by a concurrent request.
      * ``None``  — backend unconfigured/unreachable; caller treats as
        best-effort in dev/tests, and fails closed (503) in production
        when ``kv_configured()`` is True (audit H9, Bot Update #31).
    """
    if not _is_sb_available():
        return None
    url, token = _sb_config()
    if not url or not token:
        return None
    acquired = _set_nx_insert(key, ttl_seconds, value)
    if acquired is not False:
        return acquired
    # Conflict: someone holds the key. It may be an expired lock row that
    # was never cleaned up — delete it (only if expired) and retry once.
    # The retry is itself atomic, so a concurrent acquirer still wins.
    try:
        res = get_session().get(
            f"{_rest_url()}/{_KV_TABLE}",
            headers=_headers(),
            params={"key": f"eq.{key}", "select": "value,expires_at", "limit": 1},
            timeout=5,
        )
        if res.status_code != 200:
            return None
        rows = res.json() or []
        if not rows:
            return _set_nx_insert(key, ttl_seconds, value)
        if _is_expired(rows[0]):
            _delete_row_best_effort(key)
            return _set_nx_insert(key, ttl_seconds, value)
        return False
    except Exception:
        return None
