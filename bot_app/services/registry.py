"""Persistent key registry (Outline keys + legacy sales/orders)."""

import json
import os
import re
import time
from contextlib import contextmanager

from bot_app.services.orders import load_key_orders
from bot_app.storage.kv import (KvUnavailableError, clear_kv_cache,
                                kv_configured, redis_delete, redis_get,
                                redis_get_strict, redis_set, redis_set_nx)
from bot_app.storage.paths import PERSISTENT_KEYS_FILE
from bot_app.utils import extract_chat_id_from_key_name


# Per-registry Redis lock (audit M19): every load–mutate–save of the whole
# registry dict runs under this lock so two concurrent writers cannot
# last-writer-win each other's entry away. Lock semantics (shared contract):
# redis_set_nx True = held; False = busy (retry briefly, then raise);
# None + kv_configured() = lock service down (raise, fail closed);
# None + not kv_configured() = dev/tests, proceed unlocked.
_REGISTRY_LOCK_KEY = "registry_lock"
_REGISTRY_LOCK_TTL_S = 30
_REGISTRY_LOCK_RETRIES = 50
_REGISTRY_LOCK_RETRY_DELAY_S = 0.15


@contextmanager
def _registry_lock():
    """Hold the per-registry lock for one load–mutate–save cycle."""
    lock = redis_set_nx(_REGISTRY_LOCK_KEY, _REGISTRY_LOCK_TTL_S)
    attempts = 0
    while lock is False and attempts < _REGISTRY_LOCK_RETRIES:
        time.sleep(_REGISTRY_LOCK_RETRY_DELAY_S)
        attempts += 1
        lock = redis_set_nx(_REGISTRY_LOCK_KEY, _REGISTRY_LOCK_TTL_S)
    if lock is False:
        raise RuntimeError("registry_lock_busy")
    if lock is None and kv_configured():
        raise RuntimeError("registry_lock_unavailable")
    try:
        yield
    finally:
        if lock is True:
            redis_delete(_REGISTRY_LOCK_KEY)


def is_phantom_registry_entry(k_data):
    """True for registry rows that are not a real live Outline key.

    Legacy/phantom rows (audit M13/H5): order-derived rows (``key_id``
    ``ord_...``), rows with no key URL (``access_url`` ``"N/A"`` — sales and
    order placeholders), and rows whose server is unknown (``"?"``). These
    must never be pruned as "stale live keys", and must never be returned
    as a key lookup result.
    """
    if not isinstance(k_data, dict):
        return True
    if str(k_data.get("key_id", "")).startswith("ord_"):
        return True
    if (k_data.get("access_url") or "") == "N/A":
        return True
    if str(k_data.get("server", "")) == "?":
        return True
    return False


def _extract_trailing_expiry(name):
    """Expiry date carried at the END of a key name, or None (audit M15).

    Anchored to the trailing date — the same rule as
    ``outline._parse_expiry_from_name`` — so a date-like fragment in a
    display name (e.g. a birthday) is never mistaken for the expiry.
    Two-digit years are accepted only in the window 24–40 (-> 2024–2040);
    anything else (``99`` -> 2099, ``00`` -> 2000) is treated as no expiry.
    Returns the raw matched date string, or None.
    """
    m = re.search(r'(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})$', (name or "").strip())
    if not m:
        return None
    day, month, year_str = int(m.group(1)), int(m.group(2)), m.group(3)
    if len(year_str) == 2:
        yy = int(year_str)
        if yy < 24 or yy > 40:
            return None
        year = 2000 + yy
    else:
        year = int(year_str)
    try:
        from datetime import datetime
        datetime(year, month, day)
    except ValueError:
        return None
    return m.group(0)


# Outline stores one free-text `name` per key, so historically the display
# name, the owner's (chat_id) and the expiry date were all packed into it
# (e.g. "FAFAFA OFFICIAL 🧢 (7672856636) 26.10.2026"). The dashboard now keeps
# server / expiry / owner in their own columns, so for display we strip the
# embedded (chat_id) and trailing date back down to just the human label. The
# raw name is left untouched on the server and in the registry (it stays the
# disaster-recovery source of truth and keeps the regex parsers working).
def clean_key_label(name: str) -> str:
    if not name:
        return ""
    label = re.sub(r'\(\s*\d+\s*\)', '', name)                      # drop (chat_id)
    label = re.sub(r'\d{1,2}\.\d{1,2}\.(\d{4}|\d{2})', '', label)   # drop DD.MM.YYYY
    label = re.sub(r'\s{2,}', ' ', label).strip(' -–—·|')           # tidy leftovers
    return label.strip() or name.strip()


def load_persistent_keys(fresh=False, strict=False):
    # Read-modify-write callers clear_kv_cache() first (60 s display
    # cache must never feed a whole-blob overwrite). strict=True
    # (writers) raises on a KV outage instead of reading {}/stale
    # file data and writing it back over the registry (2026-12-28).
    if strict and kv_configured():
        clear_kv_cache("persistent_keys_registry")
        try:
            data = redis_get_strict("persistent_keys_registry")
        except KvUnavailableError as exc:
            raise RuntimeError("registry_unavailable") from exc
        return data if isinstance(data, dict) else {}
    data = redis_get("persistent_keys_registry", fresh=fresh)
    if data is not None:
        return data
    if os.path.exists(PERSISTENT_KEYS_FILE):
        try:
            with open(PERSISTENT_KEYS_FILE, 'r') as f:
                return json.load(f)
        except:
            pass
    return {}

def save_persistent_key(server_num, key_id, name, access_url, limit_bytes=None, order_id=None, chat_id=None):
    if not key_id or not server_num:
        return
    with _registry_lock():
        _save_persistent_key_locked(server_num, key_id, name, access_url, limit_bytes, order_id, chat_id)


def _save_persistent_key_locked(server_num, key_id, name, access_url, limit_bytes=None, order_id=None, chat_id=None):
    registry = load_persistent_keys(strict=True)
    uid = f"{server_num}_{key_id}"

    # Trailing-date expiry only (audit M15); a name with no trailing date
    # keeps the previously stored expiry instead of "unknown".
    exp_date = _extract_trailing_expiry(name)

    existing = registry.get(uid, {})
    # Falsy-vs-None (audit H5): preserve the old value ONLY when the new
    # one is missing (None). An explicitly falsy-but-meaningful value
    # (e.g. limit_bytes=0, access_url="") overwrites the old one.
    registry[uid] = {
        "server": str(server_num),
        "key_id": str(key_id),
        "name": name,
        "access_url": access_url if access_url is not None else existing.get("access_url", ""),
        "limit_bytes": limit_bytes if limit_bytes is not None else existing.get("limit_bytes"),
        "expire_date": exp_date if exp_date is not None else existing.get("expire_date", "မသိရှိပါ"),
        "order_id": order_id if order_id else existing.get("order_id", "N/A"),
        "chat_id": str(chat_id) if chat_id else existing.get("chat_id", "")
    }
    redis_set("persistent_keys_registry", registry)
    try:
        with open(PERSISTENT_KEYS_FILE, 'w') as f:
            json.dump(registry, f)
    except:
        pass

def update_persistent_key_fields(server_num, key_id, *, name=None,
                                 access_url=None, limit_bytes=...,
                                 expire_date=None, chat_id=...):
    """Update selected fields of one registry row under the registry lock.

    ``limit_bytes=...`` (Ellipsis) means "leave unchanged" so an explicit
    ``None`` can store an unlimited key — ``save_persistent_key`` cannot
    express that (None there preserves the old limit). ``chat_id=...``
    likewise means unchanged, so an explicit ``""`` can clear the owner.
    Returns the updated entry, or None when the row does not exist.
    Raises when the registry lock is busy/unavailable so callers fail
    closed instead of overwriting a concurrent writer's whole blob.
    """
    with _registry_lock():
        registry = load_persistent_keys(strict=True)
        uid = f"{server_num}_{key_id}"
        entry = registry.get(uid)
        if entry is None:
            for k, v in registry.items():
                if (str(v.get("key_id")) == str(key_id)
                        and str(v.get("server")) == str(server_num)):
                    uid, entry = k, v
                    break
        if entry is None:
            return None
        entry = dict(entry)
        if name is not None:
            entry["name"] = name
        if access_url is not None:
            entry["access_url"] = access_url
        if limit_bytes is not ...:
            entry["limit_bytes"] = limit_bytes
        if expire_date is not None:
            entry["expire_date"] = expire_date
        if chat_id is not ...:
            entry["chat_id"] = str(chat_id or "")
        registry[uid] = entry
        redis_set("persistent_keys_registry", registry)
        try:
            with open(PERSISTENT_KEYS_FILE, 'w') as f:
                json.dump(registry, f)
        except Exception:
            pass
        return entry


def sync_keys_to_persistent_registry(server_num, keys_data):
    """Mirror live Outline keys into the persistent registry.

    Writes (and therefore data-version bumps) happen only when an entry is
    new or actually differs — a no-change re-sync triggered by read paths
    (e.g. GET /keys) must not signal the dashboard that data changed,
    otherwise every read would re-trigger every client's refresh forever.

    Pruning (audit H5): registry entries for this server that are absent
    from the live list are removed — a key deleted/renamed on Outline must
    not linger as a stale registry row. Legacy/phantom rows
    (``is_phantom_registry_entry``) are NEVER pruned. ``keys_data is None``
    (no live list at all) prunes nothing; an empty live list prunes every
    non-phantom entry for the server.
    """
    if keys_data is None:
        return
    with _registry_lock():
        key_orders_map = load_key_orders()

        def _apply(registry):
            """Merge the live list into ``registry`` in place; True if changed."""
            changed = False

            live_uids = set()
            for k in keys_data:
                k_id = str(k.get("id"))
                uid = f"{server_num}_{k_id}"
                live_uids.add(uid)
                k_name = k.get("name", "")
                raw_url = k.get("accessUrl", "")
                full_url = f"{raw_url}#{k_name}" if k_name else raw_url
                l_bytes = k.get("dataLimit", {}).get("bytes")
                ord_id = key_orders_map.get(k_name.strip().lower(), "N/A")

                # Owner chat id: the 8-12 digit pattern only (audit M13) — the
                # first parenthesised number may be a key counter, not the owner.
                cid = extract_chat_id_from_key_name(k_name) or ""

                exp_date = _extract_trailing_expiry(k_name) or "မသိရှိပါ"

                existing = registry.get(uid) or {}
                entry = {
                    "server": str(server_num),
                    "key_id": k_id,
                    "name": k_name,
                    "access_url": full_url,
                    "limit_bytes": l_bytes,
                    "expire_date": exp_date,
                    # A stale key_orders cache must not erase a known
                    # order id, nor a name without (chat_id) a known owner.
                    "order_id": ord_id if ord_id != "N/A"
                                else existing.get("order_id", "N/A"),
                    "chat_id": cid or existing.get("chat_id", "")
                }
                if registry.get(uid) != entry:
                    registry[uid] = entry
                    changed = True

            for uid in list(registry.keys()):
                entry = registry[uid]
                if (str(entry.get("server")) == str(server_num)
                        and uid not in live_uids
                        and not is_phantom_registry_entry(entry)):
                    del registry[uid]
                    changed = True

            return changed

        # Cached load first (60 s display cache): this runs per-server
        # on admin read paths and a no-change sync must cost no egress.
        # But a cached copy must never be written back whole — another
        # instance may have added/edited rows inside the TTL window.
        # So when the cached merge shows a change, re-load FRESH and
        # re-apply onto the current blob before writing.
        registry = load_persistent_keys()
        if not _apply(registry):
            return
        registry = load_persistent_keys(strict=True)
        if _apply(registry):
            redis_set("persistent_keys_registry", registry)
            try:
                with open(PERSISTENT_KEYS_FILE, 'w') as f:
                    json.dump(registry, f)
            except:
                pass

def delete_persistent_key(server_num, key_id):
    """Remove a key from the persistent registry. Returns True if an entry was removed."""
    with _registry_lock():
        registry = load_persistent_keys(strict=True)
        uid = f"{server_num}_{key_id}"
        removed = registry.pop(uid, None)

        if removed is None:
            # Fallback: match by key_id + server across differently-keyed entries.
            for k in list(registry.keys()):
                v = registry[k]
                if str(v.get("key_id")) == str(key_id) and str(v.get("server")) == str(server_num):
                    removed = registry.pop(k)
                    break

        if removed is not None:
            redis_set("persistent_keys_registry", registry)
            try:
                with open(PERSISTENT_KEYS_FILE, 'w') as f:
                    json.dump(registry, f)
            except:
                pass

        return removed is not None


def sync_legacy_redis_data_to_registry():
    """DEPRECATED no-op (owner 2026-12-23): phantom mirrors are gone.

    This used to synthesise ``sale_*`` / ``ord_*`` registry rows from
    ``sales_history`` / ``orders_data`` on every customer search /
    summary. Those rows are not keys, inflated every key count
    (Bulk Move preview showed 130 vs the server's real 53), and are
    now deleted by ``services.cleanup``. Sales/orders themselves are
    untouched and read directly wherever accounting/search needs
    them, so regenerating mirrors would only resurrect the clutter.
    Kept as a no-op so older callers/imports do not break.
    """
    return 0


# 📇 Customer Purchase History Storage Helpers
