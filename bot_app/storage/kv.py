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
  * In-process read cache (20 s default; 60 s for the large read-mostly
    history blobs in ``_CACHE_TTL_BY_KEY``), invalidated on set/delete.
    Writers of those blobs clear the cache before loading to mutate
    (or load with ``fresh=True``) so a longer display cache can never
    make a read-modify-write overwrite newer records.
  * Writes ask PostgREST for ``return=minimal``: echoing the stored
    value back (``return=representation``) re-downloaded the whole
    blob on every write and was a major Supabase egress cost.
  * ``redis_get_field(key, field)`` reads one top-level field of a
    dict blob server-side (JSONB ``->`` extraction) so per-user
    display paths (purchase history, balance, points, profile) stop
    downloading every customer's records.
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

import copy
import json
import re
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from bot_app.helpers.http_session import get_session
from bot_app.storage.supabase import get_supabase_config, is_supabase_configured

_KV_TABLE = "kv_store"
_SB_CACHE = {}
# Ownership tokens for locks THIS process acquired via redis_set_nx.
# redis_delete(key) on such a key releases only if the stored value
# still matches our token, so a holder whose TTL expired mid-work can
# never delete a later acquirer's lock (audit 2026-12-28: token-less
# release at ~40 call sites). Explicit-value claims keep their value.
_LOCK_TOKENS = {}
_SB_CACHE_TTL = 20.0
_SB_DISABLED_UNTIL = 0.0

# Large, read-mostly history blobs: display paths (app sync, dashboard)
# re-read these constantly and each whole-blob download counts against
# the Supabase egress quota, so they cache for 60 s in-process. Money
# blobs (wallets/credits/points/slips/redeem codes) deliberately stay
# at the 20 s default. Writers of the blobs below clear the cache
# before loading to mutate (the registry sync writer re-loads fresh
# before any actual write — see registry.sync_keys_to_persistent_
# registry), so the longer cache only ever delays a *display* by up
# to a minute across instances — it can never feed a stale copy into
# a whole-blob overwrite. A write through this process still
# invalidates/refreshes the entry immediately (redis_set).
_CACHE_TTL_BY_KEY = {
    "sales_history": 60.0,
    "user_purchases_data": 60.0,
    "key_orders": 60.0,
    "user_profiles": 60.0,
    "all_users": 60.0,
    "app_versions": 60.0,
    "persistent_keys_registry": 60.0,
}

# Keys that never bump the dashboard data-version: the version counter
# itself (recursion), high-frequency user tracking / telemetry, and
# transient dialog states. A bump costs two extra Supabase requests
# (read + write of admin_data_version — log ingestion) and makes every
# open Control Center re-fetch, so per-customer/per-message keys are
# excluded by prefix too. The dashboard-visible signals still bump:
# admin_slips_data (slip queue/badge), support_index (support
# waiting), wallets/points/registry/sales/settings (money + keys).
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
    "app_versions",
    "agent_pending_index",
    "support_presence",
    "support_fwd_map",
    "points_reminder_last_scan",
}
_NO_BUMP_PREFIXES = (
    "app_notifs:",
    "support_thread:",
    "support_typing:",
    "app_buy:",
    "app_topup:",
    "app_redeem:",
    "miniapp_buy:",
    "app_link:",
    "app_link_pending:",
)


def _should_bump_data_version(key) -> bool:
    key = str(key)
    return key not in _NO_BUMP_KEYS and not key.startswith(_NO_BUMP_PREFIXES)

# Per-field slice cache for redis_get_field: (key, field) -> (value, expiry).
# Invalidated whenever the parent key is written/deleted/cleared here.
_SB_FIELD_CACHE = {}
_FIELD_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _cache_ttl(key):
    return _CACHE_TTL_BY_KEY.get(key, _SB_CACHE_TTL)


def _copy(value):
    """Deep-copy dict/list cache values.

    Callers routinely mutate what a loader returns before saving it
    back; handing out the cached object itself would let an unsaved
    (or failed-save) mutation poison every later read in this
    process. Scalars pass through untouched.

    CPU (2026-12-27 Vercel audit): every cache hit deep-copied the
    whole blob, and copy.deepcopy is the slowest way to do it —
    measured ~1.3 ms for a 65 KB blob, ~15 ms for the 579 KB slips
    blob, ~27 ms for the 1.19 MB audit blob, on paths polled
    thousands of times a day. Values here originate as JSONB, so a
    JSON round-trip is an exact copy for them and roughly 2-3x
    faster. Anything not JSON-serialisable (local dev/file values)
    falls back to deepcopy, preserving the old semantics.
    """
    if isinstance(value, (dict, list)):
        try:
            return json.loads(json.dumps(value))
        except (TypeError, ValueError):
            return copy.deepcopy(value)
    return value


def _store_cache(key, value, now=None):
    _SB_CACHE[key] = (_copy(value), (now or time.time()) + _cache_ttl(key))


def _invalidate_field_cache(key=None):
    if key is None:
        _SB_FIELD_CACHE.clear()
    else:
        for cache_key in [k for k in _SB_FIELD_CACHE if k[0] == key]:
            _SB_FIELD_CACHE.pop(cache_key, None)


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
        _invalidate_field_cache(key)
    else:
        _SB_CACHE.clear()
        _invalidate_field_cache()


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


def redis_get(key, fresh=False):
    """Read ``key`` (None on miss/outage/unconfigured).

    ``fresh=True`` bypasses the in-process cache and re-reads from
    Supabase (refreshing the cache). Read-modify-write callers of the
    long-TTL history blobs must use it (or clear_kv_cache first):
    serving them a 60 s-old copy to mutate and write back whole
    would erase records another instance added meanwhile.
    """
    if not _is_sb_available():
        return None
    url, token = _sb_config()
    if not url or not token:
        return None
    now = time.time()
    if not fresh:
        cached = _SB_CACHE.get(key)
        if cached and now < cached[1]:
            return _copy(cached[0])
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
                # result for the TTL on a 200, and callers (e.g. lock and
                # idempotency checks) rely on that read pattern.
                _store_cache(key, None, now)
                return None
            row = rows[0]
            if _is_expired(row):
                _delete_row_best_effort(key)
                _SB_CACHE.pop(key, None)
                _invalidate_field_cache(key)
                return None
            parsed = row.get("value")
            _store_cache(key, parsed, now)
            return parsed
        if res.status_code in (401, 403, 429):
            _disable_sb_temporary(600)
            return None
    except Exception:
        pass
    return None


def redis_get_field(key, field):
    """Read one top-level ``field`` of a dict-valued blob, server-side.

    Returns ``(True, value)`` when the slice was read successfully —
    ``value`` is None when the row or the field does not exist — and
    ``(False, None)`` when the slice could not be read (unconfigured,
    transport/HTTP error, unsafe field name), in which case the
    caller must fall back to its normal whole-blob loader (which owns
    the dev/file fallback and any fail-closed behaviour).

    Why: blobs like ``user_purchases_data`` / ``user_wallets_data`` /
    ``points_data`` hold every customer in one JSONB value, so a
    per-user display read used to download all of it (Supabase
    egress). PostgREST JSONB extraction (``value->"field"``) returns
    only that customer's slice. Display paths only — money mutations
    keep loading the whole blob fresh under their locks.

    Cached per (key, field) for the key's cache TTL and invalidated
    by any write/delete/clear of the parent key in this process. A
    fresh whole-blob cache entry also answers the slice with no
    network call. Expired rows (locks/TTL keys are never sliced in
    practice) report as missing via the expires_at check.
    """
    field = str(field)
    if not _FIELD_RE.match(field):
        return False, None
    if not _is_sb_available():
        return False, None
    url, token = _sb_config()
    if not url or not token:
        return False, None
    now = time.time()
    cached = _SB_FIELD_CACHE.get((key, field))
    if cached and now < cached[1]:
        return True, _copy(cached[0])
    whole = _SB_CACHE.get(key)
    if whole and now < whole[1] and isinstance(whole[0], dict):
        value = whole[0].get(field)
        _SB_FIELD_CACHE[(key, field)] = (_copy(value), now + _cache_ttl(key))
        return True, _copy(value)
    try:
        res = get_session().get(
            f"{_rest_url()}/{_KV_TABLE}",
            headers=_headers(),
            params={
                "key": f"eq.{key}",
                "select": f'slice:value->"{field}",expires_at',
                "limit": 1,
            },
            timeout=5,
        )
    except Exception:
        return False, None
    if res.status_code in (401, 403, 429):
        _disable_sb_temporary(600)
        return False, None
    if res.status_code != 200:
        return False, None
    try:
        rows = res.json() or []
    except Exception:
        return False, None
    if not rows or _is_expired(rows[0]):
        value = None
    else:
        value = rows[0].get("slice")
    _SB_FIELD_CACHE[(key, field)] = (_copy(value), now + _cache_ttl(key))
    return True, value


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
        return _copy(cached[0])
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
        _store_cache(key, None, now)
        return None
    row = rows[0]
    if _is_expired(row):
        _delete_row_best_effort(key)
        _SB_CACHE.pop(key, None)
        _invalidate_field_cache(key)
        return None
    parsed = row.get("value")
    _store_cache(key, parsed, now)
    return parsed


def redis_set(key, value):
    # Every shared-state mutation bumps the dashboard data-version so the
    # admin UI can live-refresh (see bot_app/storage/versioning.py). Runs
    # even when Supabase is unconfigured (dev/tests) — the version then
    # lives in the local file copy. Keys below never bump: the version
    # counter itself (recursion), high-frequency user tracking, and
    # transient dialog states. Copied verbatim from the Redis client.
    if _should_bump_data_version(key):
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
            headers=_headers("resolution=merge-duplicates,return=minimal"),
            params={"on_conflict": "key"},
            json={"key": key, "value": value, "expires_at": None},
            timeout=5,
        )
        if res.status_code in (401, 403, 429):
            _disable_sb_temporary(600)
            return False
        ok = 200 <= res.status_code < 300
        if ok:
            _store_cache(key, value)
            _invalidate_field_cache(key)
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
        _SB_CACHE.pop(key, None)
        _invalidate_field_cache(key)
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
    """DEL ``key``. True on success, False when unconfigured/unreachable.

    If this process acquired ``key`` as a lock (redis_set_nx), the
    delete is value-conditional on our ownership token — an expired
    holder must not delete the next holder's lock.
    """
    token = _LOCK_TOKENS.pop(key, None)
    if token is not None:
        return redis_delete_if_value(key, token)
    _SB_CACHE.pop(key, None)
    _invalidate_field_cache(key)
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
    if _LOCK_TOKENS.get(key) == value:
        _LOCK_TOKENS.pop(key, None)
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
            _invalidate_field_cache(key)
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


def _redis_set_nx_raw(key, ttl_seconds, value="1"):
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
    if acquired is True:
        _SB_CACHE.pop(key, None)
        _invalidate_field_cache(key)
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
            acquired = _set_nx_insert(key, ttl_seconds, value)
            if acquired is True:
                _SB_CACHE.pop(key, None)
                _invalidate_field_cache(key)
            return acquired
        if _is_expired(rows[0]):
            _delete_row_best_effort(key)
            acquired = _set_nx_insert(key, ttl_seconds, value)
            if acquired is True:
                _SB_CACHE.pop(key, None)
                _invalidate_field_cache(key)
            return acquired
        return False
    except Exception:
        return None


def redis_set_nx(key, ttl_seconds, value="1"):
    """Acquire a lock/claim; see _redis_set_nx_raw for the contract.

    The default value "1" is replaced with a unique ownership token
    remembered in-process, making the matching redis_delete(key)
    release token-safe at every existing call site. Callers passing
    an explicit value (idempotency markers) keep it verbatim.
    """
    token = f"lock:{uuid.uuid4().hex}" if value == "1" else value
    acquired = _redis_set_nx_raw(key, ttl_seconds, token)
    if acquired is True and ttl_seconds <= 3600:
        # Only short-lived locks are remembered: long claims
        # (webhook dedupe, idempotency) are never released by key,
        # and remembering every one would leak memory in the
        # long-lived Spaceship process.
        if len(_LOCK_TOKENS) > 5000:
            for _old in list(_LOCK_TOKENS)[:1000]:
                _LOCK_TOKENS.pop(_old, None)
        _LOCK_TOKENS[key] = token
    return acquired


@contextmanager
def blob_lock(key, ttl_seconds=30, wait_s=8.0):
    """Serialise a whole-blob read-modify-write (shared helper).

    Waits up to ``wait_s`` for a busy lock instead of failing a
    legitimate writer after ~2 s (audit 2026-12-28); raises
    RuntimeError("blob_unavailable") when still busy, or when the
    lock service is down in a KV-configured environment (fail
    closed). Dev/tests without KV proceed unlocked.
    """
    lock_key = f"blob_lock:{key}"
    deadline = time.time() + wait_s
    lock = None
    while True:
        lock = redis_set_nx(lock_key, ttl_seconds)
        if lock is not False or time.time() >= deadline:
            break
        time.sleep(0.15)
    if lock is False or (lock is None and kv_configured()):
        raise RuntimeError("blob_unavailable")
    try:
        yield
    finally:
        if lock is True:
            redis_delete(lock_key)


# Idempotency records written with plain redis_set carry their expiry
# inside the value (_idem_expires_at) and no row expires_at, so the
# expired-row purge below cannot see them; purge them by prefix.
_IDEM_PURGE_PREFIXES = ("app_buy:", "app_topup:", "app_redeem:",
                        "miniapp_buy:")


def _purge_delete(params) -> int:
    """DELETE matching kv rows; returns deleted count (0 on failure).

    ``count=exact`` + ``return=minimal``: the count rides the
    Content-Range header, so no row bodies are downloaded (egress).
    """
    try:
        res = get_session().delete(
            f"{_rest_url()}/{_KV_TABLE}",
            headers=_headers("return=minimal,count=exact"),
            params=params,
            timeout=15,
        )
        if res.status_code in (401, 403, 429):
            _disable_sb_temporary(600)
            return 0
        if not (200 <= res.status_code < 300):
            return 0
        content_range = res.headers.get("Content-Range", "")
        # "*/123" or "0-122/123"
        tail = content_range.rsplit("/", 1)[-1].strip()
        return int(tail) if tail.isdigit() else 0
    except Exception:
        return 0


def purge_expired_rows() -> dict:
    """Delete dead KV rows so kv_store does not pile up (daily cron).

    Two classes, both provably dead:
    1. Rows whose ``expires_at`` has passed — locks, claims, webhook
       dedupe, rate counters, confirm claims. Lazy read-expiry only
       removes a row when its exact key is read again, which most
       one-shot claim keys never are.
    2. Idempotency records past their in-value ``_idem_expires_at``
       (epoch seconds; 10-digit, so the text comparison is exact).
    Live blobs (expires_at NULL, no _idem field) are never touched.
    """
    result = {"expired_rows": 0, "idem_rows": 0}
    if not _is_sb_available() or not kv_configured():
        return result
    now_iso = datetime.now(timezone.utc).isoformat()
    result["expired_rows"] = _purge_delete(
        {"expires_at": f"lt.{now_iso}"})
    now_epoch = int(time.time())
    for prefix in _IDEM_PURGE_PREFIXES:
        result["idem_rows"] += _purge_delete({
            "key": f"like.{prefix}*",
            "value->>_idem_expires_at": f"lt.{now_epoch}",
        })
    return result
