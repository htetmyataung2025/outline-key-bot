"""Outline VPN server client: keys, usage, search, renew/create."""

import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import requests
from bot_app.timeutil import myanmar_now
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot_app import config as _config
from bot_app.config import ADMIN_CHAT_IDS
from bot_app.services.orders import load_key_orders, map_key_to_order
from bot_app.storage.kv import kv_configured, redis_delete, redis_set_nx
from bot_app.services.registry import (is_phantom_registry_entry,
                                 load_persistent_keys, save_persistent_key,
                                 sync_keys_to_persistent_registry)
from bot_app.utils import bytes_to_gb, extract_chat_id_from_key_name


def _is_local_sandbox() -> bool:
    return os.environ.get("LOCAL_SANDBOX") == "1"


def get_configured_servers():
    """Return the servers that are actually usable (with a non-empty API URL).

    The dynamic settings store (Settings page / Supabase) is the source of
    truth; its defaults derive from the environment (.env). Rows saved without
    an API URL — mid-edit in Settings, or legacy rows — are filtered out so
    provisioning, telemetry and the dashboard filters never see a phantom
    server that isn't configured anywhere.
    """
    if _is_local_sandbox():
        return [
            {"id": "1", "name": "Server 1 (SG-1)", "api_url": "https://sandbox.local/s1"},
            {"id": "2", "name": "Server 2 (SG-2)", "api_url": "https://sandbox.local/s2"},
        ]
    from bot_app.services.settings import get_system_settings
    configured = get_system_settings().get("servers") or []
    return [srv for srv in configured if (srv.get("api_url") or "").strip()]


def server_enabled(srv):
    """Bot Update #57: Control Center On/Off. Missing = On (legacy)."""
    return srv.get("enabled", True) is not False


def get_enabled_servers():
    """Servers shown to customers (Bot/App/Mini App buy surfaces).

    Off servers stay in get_configured_servers() so existing keys on
    them still renew/replace/show usage; only new-key surfaces hide.
    """
    return [srv for srv in get_configured_servers() if server_enabled(srv)]


def get_server_api_url(server_id):
    """Resolve the Outline API URL for a given server id, or None if not found."""
    for srv in get_configured_servers():
        if str(srv.get("id")) == str(server_id):
            return srv.get("api_url", "") or None
    return None


_LEGACY_ENV_URL_SLOTS = {"1": "OUTLINE_API_URL_1", "2": "OUTLINE_API_URL_2", "3": "OUTLINE_API_URL_3"}


def _env_server_api_url(server_id):
    """Legacy .env slot (OUTLINE_API_URL_1/2/3) for a server id, read at call
    time so monkeypatched/late-injected config values are honoured."""
    attr = _LEGACY_ENV_URL_SLOTS.get(str(server_id))
    return (getattr(_config, attr, "") or "").rstrip("/") if attr else ""


def resolve_server_api_url(server_id):
    """Authoritative API URL for a server id ('' when it resolves to nothing).

    The dynamic settings store (Settings page) is the source of truth so
    servers added there (e.g. Server 4) are honoured on every code path.
    The legacy .env slots (ids 1-3) remain a fallback for env-only setups
    and for rows saved mid-edit without a URL.
    """
    return (get_server_api_url(server_id) or "").rstrip("/") or _env_server_api_url(server_id)


def server_num_for_api_url(api_url):
    """Reverse-map an Outline API URL back to its configured server id, or None."""
    needle = (api_url or "").rstrip("/")
    if not needle:
        return None
    for srv in get_configured_servers():
        if (srv.get("api_url") or "").rstrip("/") == needle:
            return str(srv.get("id"))
    for slot_id in _LEGACY_ENV_URL_SLOTS:
        if _env_server_api_url(slot_id) == needle:
            return slot_id
    return None


def clean_server_label(name):
    """Strip decoration emojis the admin may leave in a Settings server name."""
    cleaned = (name or "").replace("📡", "").replace("🇸🇬", "").replace("🇯🇵", "").replace("🇺🇸", "").replace("⚡", "")
    return " ".join(cleaned.split())


def get_server_display_name(server_id) -> str:
    """Human-readable name for a server id ("Server 1 (SG-1)" …).

    Reads the dynamic Settings store, so renames/removals there are reflected
    everywhere this is shown. Ids missing from the store (e.g. a server that
    was later deleted but still referenced by historical sales) fall back to
    "Server <id>".
    """
    sid = str(server_id)
    for srv in get_configured_servers():
        if str(srv.get("id")) == sid:
            return clean_server_label(srv.get("name", "")) or f"Server {sid}"
    return f"Server {sid}"


# Country flag per server id — the owner's fleet: 1/2 Singapore,
# 3 Japan, 4 United States. Unknown ids get no flag rather than a
# wrong one.
_SERVER_FLAGS = {"1": "🇸🇬", "2": "🇸🇬", "3": "🇯🇵", "4": "🇺🇸"}


def server_flag(server_id) -> str:
    """Country flag for a server id ('' when the id has no known flag)."""
    return _SERVER_FLAGS.get(str(server_id), "")


def get_server_label(server_id) -> str:
    """Customer-facing server label: display name + flag ('SG-1 🇸🇬').

    The single format used across the bot, the app-facing messages and
    admin summaries (owner's format, 2026-11-24) — never a hard-coded
    'Server N 🇸🇬' that would mislabel the Japan / US servers.
    """
    name = get_server_display_name(server_id)
    flag = server_flag(server_id)
    return f"{name} {flag}" if flag else name


def iter_configured_server_urls():
    """Yield API URLs for every configured server.

    When the dynamic settings store (Settings page) has servers, those are the
    sole source of truth — env-only .env slots are NOT mixed in, because a
    server saved to Settings may point at the same host under a different path
    than its legacy OUTLINE_API_URL_* env var, producing duplicate probes.

    Only when NO server is configured via Settings do we fall back to the
    legacy .env slots (OUTLINE_API_URL_1/2/3) so env-only setups keep working.
    """
    servers = get_configured_servers()
    if servers:
        seen = set()
        for srv in servers:
            url = (srv.get("api_url") or "").rstrip("/")
            if url and url not in seen:
                seen.add(url)
                yield url
        return
    seen = set()
    for slot_id in _LEGACY_ENV_URL_SLOTS:
        url = _env_server_api_url(slot_id)
        if url and url not in seen:
            seen.add(url)
            yield url


def refresh_registry_from_servers():
    """Fetch live access-keys from every configured server (in parallel) and sync
    them into the persistent registry. Best-effort: unreachable servers are skipped."""
    configured = get_configured_servers()

    def fetch(srv):
        server_num = str(srv.get("id"))
        api_url = srv.get("api_url", "")
        if not api_url:
            return server_num, None
        try:
            resp = requests.get(f"{api_url}/access-keys", verify=False, timeout=4)
            if resp.status_code == 200:
                return server_num, resp.json().get("accessKeys", [])
        except Exception:
            pass
        return server_num, None

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(configured)))) as executor:
        results = list(executor.map(fetch, configured))

    for server_num, keys in results:
        if keys:
            sync_keys_to_persistent_registry(server_num, keys)


# Per-key data usage lives in a separate Outline endpoint (/metrics/transfer),
# not in /access-keys, so the key list joins it on read. The map is fetched per
# server and cached briefly: a dashboard reload within the window reuses it
# instead of re-probing every server (the metrics call costs ~1 s each).
USAGE_CACHE_TTL = 120.0
# Seconds to wait for one Outline /metrics/transfer call. Was 3 s: SG-1's
# manager sometimes answers slower than that, so the Keys page showed "—" for
# every Server 1 key — and a failed (empty) fetch is cached for USAGE_CACHE_TTL,
# so Refresh could not revive it either. Raised to 7 s in bot update #28 to
# match the overview probe (bot update #27, same endpoint), then lowered to
# 5 s in bot update #29: the owner found 7 s slow on Refresh.
METRICS_PROBE_TIMEOUT = 5
_usage_cache = {}  # {server_id(str): {"ts": monotonic, "data": {key_id(str): bytes}}}
_usage_cache_lock = threading.Lock()


def fetch_transfer_metrics(api_url, timeout=METRICS_PROBE_TIMEOUT):
    """Return one server's ``bytesTransferredByUserId`` map ``{key_id: bytes}``.

    Empty dict on any failure (unreachable server, non-200, malformed body) so
    callers degrade gracefully — a missing usage figure is never fatal. The
    figure is Outline's *lifetime* transfer for the key; it does not reset when
    a key is extended.
    """
    if not api_url or _is_local_sandbox():
        return {}
    try:
        resp = requests.get(f"{api_url}/metrics/transfer", verify=False, timeout=timeout)
        if resp.status_code == 200:
            return resp.json().get("bytesTransferredByUserId", {}) or {}
    except Exception:
        pass
    return {}


def get_usage_by_server(server_ids=None, force=False):
    """Return ``{server_id: {key_id: bytes}}`` for the requested configured servers.

    Fetches ``/metrics/transfer`` in parallel and caches each server's map for
    ``USAGE_CACHE_TTL`` seconds. ``server_ids`` limits the probe to the servers
    actually shown on the current page; ``force`` bypasses the cache.
    Unreachable servers resolve to ``{}`` and are simply omitted from usage
    display.
    """
    if _is_local_sandbox():
        result = {}
        for k_data in load_persistent_keys().values():
            sid = str(k_data.get("server", "1"))
            kid = str(k_data.get("key_id", ""))
            used_b = k_data.get("used_bytes", 0)
            if kid and used_b:
                result.setdefault(sid, {})[kid] = int(used_b)
        return result

    configured = get_configured_servers()
    if server_ids is not None:
        wanted = {str(s) for s in server_ids}
        configured = [srv for srv in configured if str(srv.get("id")) in wanted]

    now = time.monotonic()
    result = {}
    to_fetch = []
    with _usage_cache_lock:
        for srv in configured:
            sid = str(srv.get("id"))
            cached = _usage_cache.get(sid)
            if not force and cached and now - cached["ts"] < USAGE_CACHE_TTL:
                result[sid] = cached["data"]
            else:
                to_fetch.append(srv)

    if to_fetch:
        def fetch(srv):
            return str(srv.get("id")), fetch_transfer_metrics(srv.get("api_url", ""))

        with ThreadPoolExecutor(max_workers=min(8, max(1, len(to_fetch)))) as executor:
            fetched = list(executor.map(fetch, to_fetch))
        stamp = time.monotonic()
        with _usage_cache_lock:
            for sid, data in fetched:
                # Audit M20: never cache a failed (empty) result — a single
                # metrics timeout must not blank usage for USAGE_CACHE_TTL.
                # Only non-empty maps are cached; the empty result is still
                # returned for this call, and the next call re-probes.
                if data:
                    _usage_cache[sid] = {"ts": stamp, "data": data}
                result[sid] = data

    return result


# Live access-key IDs per server, fetched from /access-keys and cached
# briefly like the usage map. Needed to tell "key still exists on the
# server" apart from "key was deleted on the server" — the metrics endpoint
# cannot distinguish a deleted key from one that simply has no traffic yet.
LIVE_KEYS_CACHE_TTL = 60.0
_live_keys_cache = {}  # {server_id(str): {"ts": monotonic, "data": [accessKey, ...]}}
_live_keys_cache_lock = threading.Lock()


def invalidate_live_keys_cache(server_num=None):
    """Drop cached live-key lists after a key create/renew/delete.

    Without this, a just-bought key is absent from the cached list for
    up to LIVE_KEYS_CACHE_TTL and the App purchases gone-filter drops
    its record as "deleted on server" — the key never seeds My Keys
    (owner test buy 2026-12-28). Cross-worker staleness is covered by
    the recent-purchase guard in routes_app.app_purchases.
    """
    with _live_keys_cache_lock:
        if server_num is None:
            _live_keys_cache.clear()
        else:
            _live_keys_cache.pop(str(server_num), None)


def fetch_access_keys_detailed(api_url, timeout=4):
    """Fetch one server's live ``accessKeys`` list with an error report.

    Returns ``(keys, None)`` on success and ``(None, error)`` on failure,
    where ``error`` is a short string (exception class name or HTTP status)
    that never contains the API URL — the URL embeds a secret path.
    """
    api_url = (api_url or "").rstrip("/")
    if not api_url:
        return None, "no api_url"
    if _is_local_sandbox():
        return None, "local sandbox"
    try:
        resp = requests.get(f"{api_url}/access-keys", verify=False, timeout=timeout)
    except Exception as exc:
        return None, type(exc).__name__
    if resp.status_code != 200:
        return None, f"HTTP {resp.status_code}"
    try:
        keys = resp.json().get("accessKeys", [])
    except Exception:
        return None, "bad json"
    if not isinstance(keys, list):
        return None, "bad payload"
    return keys, None


def fetch_access_keys(api_url, timeout=4):
    """Return one server's live ``accessKeys`` list, or ``None`` on any failure.

    ``None`` (unreachable server, non-200, malformed body) is deliberately
    different from an empty list: callers must fail open on ``None`` and only
    treat a key as deleted when the server actually answered successfully.
    """
    keys, _error = fetch_access_keys_detailed(api_url, timeout=timeout)
    return keys


def get_live_keys_by_server(server_ids=None, force=False):
    """Return ``{server_id: [accessKey, ...]}`` with each server's live keys.

    Only servers whose ``/access-keys`` fetch succeeded appear in the result;
    a missing server id means "unknown — fail open", never "all keys gone".
    Results are cached for ``LIVE_KEYS_CACHE_TTL`` seconds per server;
    failed probes are not cached, so a recovered server is retried next time.
    """
    if _is_local_sandbox():
        result = {}
        for k_data in load_persistent_keys().values():
            sid = str(k_data.get("server", "1"))
            kid = str(k_data.get("key_id", ""))
            if kid:
                result.setdefault(sid, []).append(
                    {"id": kid, "accessUrl": k_data.get("access_url", "")}
                )
        return result

    configured = get_configured_servers()
    if server_ids is not None:
        wanted = {str(s) for s in server_ids}
        configured = [srv for srv in configured if str(srv.get("id")) in wanted]

    now = time.monotonic()
    result = {}
    to_fetch = []
    with _live_keys_cache_lock:
        for srv in configured:
            sid = str(srv.get("id"))
            cached = _live_keys_cache.get(sid)
            if not force and cached and now - cached["ts"] < LIVE_KEYS_CACHE_TTL:
                result[sid] = cached["data"]
            else:
                to_fetch.append(srv)

    if to_fetch:
        def fetch(srv):
            sid = str(srv.get("id"))
            # Resolve the URL exactly like every other server call (settings
            # store, trailing slash stripped, legacy env fallback) — the raw
            # stored value may carry a trailing slash or be blank mid-edit.
            api_url = resolve_server_api_url(sid) or (srv.get("api_url") or "")
            return sid, fetch_access_keys(api_url)

        with ThreadPoolExecutor(max_workers=min(8, max(1, len(to_fetch)))) as executor:
            fetched = list(executor.map(fetch, to_fetch))
        stamp = time.monotonic()
        with _live_keys_cache_lock:
            for sid, keys in fetched:
                if keys is None:
                    continue  # unreachable — stay fail-open, do not cache
                _live_keys_cache[sid] = {"ts": stamp, "data": keys}
                result[sid] = keys

    return result


def get_live_key_ids_by_server(server_ids=None, force=False):
    """Return ``{server_id: {key_id, ...}}`` of keys that exist on each server.

    Derived from :func:`get_live_keys_by_server`; same fail-open semantics —
    a server missing from the result was unreachable, not emptied.
    """
    return {
        sid: {str(k.get("id")) for k in keys
              if isinstance(k, dict) and k.get("id") is not None}
        for sid, keys in get_live_keys_by_server(server_ids, force=force).items()
    }


def probe_live_servers():
    """Diagnostic snapshot of every configured server's ``/access-keys`` probe.

    Returns ``{server_id: {"ok": bool, "count": int | None, "error": str | None}}``.
    Successful probes refresh the live-keys cache, so a following
    :func:`get_live_keys_by_server` call reuses them instead of refetching.
    Errors are short and never contain the API URL (it embeds a secret path).
    """
    if _is_local_sandbox():
        return {
            sid: {"ok": True, "count": len(keys), "error": None}
            for sid, keys in get_live_keys_by_server().items()
        }
    report = {}
    configured = get_configured_servers()
    if not configured:
        return report

    def probe(srv):
        sid = str(srv.get("id"))
        api_url = resolve_server_api_url(sid) or (srv.get("api_url") or "")
        keys, error = fetch_access_keys_detailed(api_url)
        return sid, keys, error

    with ThreadPoolExecutor(max_workers=min(8, len(configured))) as executor:
        results = list(executor.map(probe, configured))
    stamp = time.monotonic()
    with _live_keys_cache_lock:
        for sid, keys, error in results:
            if keys is None:
                report[sid] = {"ok": False, "count": None,
                               "error": error or "unreachable"}
            else:
                _live_keys_cache[sid] = {"ts": stamp, "data": keys}
                report[sid] = {"ok": True, "count": len(keys), "error": None}
    return report


def get_servers_total_usage():
    def get_server_stats(api_url):
        total_keys = 0
        total_bytes = 0

        try:
            keys_resp = requests.get(f"{api_url}/access-keys", verify=False, timeout=6)
            metrics_resp = requests.get(f"{api_url}/metrics/transfer", verify=False, timeout=6)

            if keys_resp.status_code == 200:
                keys_data = keys_resp.json().get("accessKeys", [])
                total_keys = len(keys_data)

            if metrics_resp.status_code == 200:
                bytes_dict = metrics_resp.json().get("bytesTransferredByUserId", {})
                total_bytes = sum(bytes_dict.values())
        except:
            pass

        return total_keys, total_bytes

    servers = get_configured_servers()
    per_server = []
    for srv in servers:
        sid = str(srv.get("id"))
        s_total, s_bytes = get_server_stats(srv.get("api_url", ""))
        per_server.append((sid, s_total, s_bytes))

    if not servers:
        # Legacy env-only setup: fall back to the hard .env slots.
        env_urls = list(iter_configured_server_urls())
        per_server = [(str(i + 1),) + get_server_stats(u)
                      for i, u in enumerate(env_urls)]

    report_lines = []
    overall_bytes = 0
    for sid, s_total, s_bytes in per_server:
        s_gb = bytes_to_gb(s_bytes)
        overall_bytes += s_bytes
        report_lines.append(
            f"📡 <b>{get_server_label(sid)}</b>\n🔑 Total Keys: <b>{s_total}</b>\n🧰 Total Usage: <b>{s_gb} GB</b>\n"
        )

    overall_gb = bytes_to_gb(overall_bytes)
    overall_tb = round(overall_gb / 1000, 2)

    report = (
        "📊 <b>SERVER DATA STATS REPORT</b>\n\n"
        + "\n".join(report_lines)
        + "━━━━━━━━━━━━━━━━━\n"
        f"🌟 <b>Overall Total Usage:</b> <b>{overall_gb} GB (~{overall_tb} TB)</b>"
    )
    return report

def get_customer_summary_stats():
    per_server_users = {}
    total_unique_users = set()

    for srv in get_configured_servers():
        sid = str(srv.get("id"))
        try:
            res = requests.get(f"{srv.get('api_url')}/access-keys", verify=False, timeout=4)
            if res.status_code == 200:
                keys = res.json().get("accessKeys", [])
                for k in keys:
                    k_name = k.get("name", "").strip()
                    cid_match = re.search(r'\((\d+)\)', k_name)
                    identifier = cid_match.group(1) if cid_match else k_name.lower()
                    if identifier:
                        per_server_users.setdefault(sid, set()).add(identifier)
                        total_unique_users.add(identifier)
        except Exception:
            pass

    persistent_registry = load_persistent_keys()
    for k_data in persistent_registry.values():
        if is_phantom_registry_entry(k_data):
            continue  # sale_/ord_ mirrors are not customers' keys
        cid = k_data.get("chat_id")
        k_name = k_data.get("name", "").strip()
        srv = str(k_data.get("server", "1"))
        identifier = cid if cid else k_name.lower()
        if identifier:
            per_server_users.setdefault(srv, set()).add(identifier)
            total_unique_users.add(identifier)

    servers = get_configured_servers()
    if servers:
        server_lines = "\n".join(
            f"📡 {get_server_label(srv.get('id'))} : <b>{len(per_server_users.get(str(srv.get('id')), set()))}</b> ယောက်\n"
            for srv in servers
        )
    else:
        server_lines = (
            f"📡 {get_server_label('1')} : <b>{len(per_server_users.get('1', set()))}</b> ယောက်\n"
            f"📡 {get_server_label('2')} : <b>{len(per_server_users.get('2', set()))}</b> ယောက်\n"
            f"📡 {get_server_label('3')} : <b>{len(per_server_users.get('3', set()))}</b> ယောက်\n"
        )

    summary_text = (
        f"👥 <b>လက်ရှိ Customer စာရင်း အကျဉ်းချုပ်</b>\n\n"
        f"{server_lines}"
        f"━━━━━━━━━━━━━━━━━\n"
        f"🌟 <b>စုစုပေါင်း Customer ဦးရေ:</b> <b>{len(total_unique_users)}</b> ယောက်\n\n"
        f"👇 ရှာဖွေလိုသော <b>Cus နာမည်အစ စာလုံး (ဥပမာ - H, T, A) သို့မဟုတ် Chat ID / Order ID</b> ကို ဒီ Chat ထဲသို့ ရိုက်ပို့ပေးပါခင်ဗျာ:"
    )
    return summary_text

def search_users_by_query(query):
    query_clean = query.strip().lower()
    markup = InlineKeyboardMarkup()
    # (rank, server_num, key_id, k_name): rank 0 = exact chat-id / exact
    # order-id match, rank 1 = substring match, rank 2 = registry-only row
    # not present on any live server that answered (demoted, audit M16).
    found_matches = []
    seen_identifiers = set()
    key_orders_map = load_key_orders()

    # Live (server, key_id) uids per server, plus which servers answered —
    # a registry row is only "registry-only" when its server answered and
    # still did not list the key (a failed probe stays fail-open).
    live_uids = set()
    live_ok_servers = set()

    def _rank(k_name_lower, assigned_ord, k_cid):
        if query_clean and (query_clean == k_cid
                            or query_clean == (extract_chat_id_from_key_name(k_name_lower) or "")
                            or (assigned_ord and query_clean == assigned_ord)):
            return 0
        return 1

    for srv in get_configured_servers():
        server_num = str(srv.get("id"))
        api_url = srv.get("api_url", "")
        try:
            res = requests.get(f"{api_url}/access-keys", verify=False, timeout=4)
            if res.status_code == 200:
                live_ok_servers.add(server_num)
                keys = res.json().get("accessKeys", [])
                sync_keys_to_persistent_registry(server_num, keys)
                for k in keys:
                    k_name = k.get("name", "").strip()
                    k_name_lower = k_name.lower()
                    assigned_ord = key_orders_map.get(k_name_lower, "").lower()
                    k_id = str(k.get("id"))
                    uid = f"{server_num}_{k_id}"
                    live_uids.add(uid)
                    k_cid = (extract_chat_id_from_key_name(k_name) or "").lower()

                    if len(query_clean) == 1:
                        if k_name_lower.startswith(query_clean):
                            found_matches.append((1, server_num, k_id, k_name))
                            seen_identifiers.add(uid)
                    else:
                        if query_clean in k_name_lower or (assigned_ord and query_clean in assigned_ord):
                            found_matches.append((_rank(k_name_lower, assigned_ord, k_cid), server_num, k_id, k_name))
                            seen_identifiers.add(uid)
        except Exception:
            pass

    persistent_registry = load_persistent_keys()
    for uid, k_data in persistent_registry.items():
        if uid in seen_identifiers:
            continue
        # Phantom legacy rows (ord_ / "N/A" / server "?") are never a key
        # lookup result (audit M13).
        if is_phantom_registry_entry(k_data):
            continue

        k_name = k_data.get("name", "")
        k_name_lower = k_name.lower()
        k_ord = k_data.get("order_id", "").lower()
        srv_num = k_data.get("server", "1")
        k_id = k_data.get("key_id", "0")
        k_cid = k_data.get("chat_id", "").lower()

        if len(query_clean) == 1:
            if k_name_lower.startswith(query_clean):
                rank = 2 if (str(srv_num) in live_ok_servers and uid not in live_uids) else 1
                found_matches.append((rank, srv_num, k_id, k_name))
                seen_identifiers.add(uid)
        else:
            if query_clean in k_name_lower or (k_ord and query_clean in k_ord) or (k_cid and query_clean in k_cid):
                rank = _rank(k_name_lower, k_ord, k_cid)
                if rank == 1 and str(srv_num) in live_ok_servers and uid not in live_uids:
                    rank = 2
                found_matches.append((rank, srv_num, k_id, k_name))
                seen_identifiers.add(uid)

    # Exact matches first, then substring, then demoted registry-only rows;
    # stable order within each rank; the 30-result cap still applies.
    found_matches.sort(key=lambda item: item[0])
    ranked = [(server_num, key_id, k_name) for _rank, server_num, key_id, k_name in found_matches[:30]]

    for server_num, key_id, k_name in ranked:
        srv_icon = f"📡 S{server_num}{server_flag(server_num)}" if server_num != "VIP" else "⚡ VIP 🇸🇬"
        btn_text = f"{srv_icon} | {k_name}"
        markup.add(InlineKeyboardButton(btn_text, callback_data=f"viewkey_{server_num}_{key_id}"))

    return ranked, markup

# 🔙 Back to Main Menu Callback Handler

def get_user_next_key_number(user_name, target_chat_id=None):
    max_num = 0
    found_any = False
    clean_user = user_name.strip().lower()

    def _matches(k_name):
        # Audit M12: when a chat id is known, match ONLY keys whose name
        # carries the exact "(chat_id)" token. The old name-substring
        # fallback let one customer's counter bleed into another's
        # ("Aung" matching "Aung Thiha", a chat id read as a key number).
        if target_chat_id:
            return f"({target_chat_id})" in k_name
        return clean_user in k_name.lower()

    persistent_registry = load_persistent_keys()
    for k_data in persistent_registry.values():
        k_name = k_data.get("name", "")
        if _matches(k_name):
            found_any = True
            num_match = re.search(r'\((\d+)\)\s*\d{1,2}\.\d{1,2}\.', k_name)
            if not num_match:
                num_match = re.search(r'\((\d+)\)', k_name)

            if num_match:
                try:
                    val = int(num_match.group(1))
                    if str(val) != str(target_chat_id) and val > max_num:
                        max_num = val
                except:
                    pass

    for api_url in ([] if _is_local_sandbox() else iter_configured_server_urls()):
        try:
            res = requests.get(f"{api_url}/access-keys", verify=False, timeout=4)
            if res.status_code == 200:
                keys = res.json().get("accessKeys", [])
                for k in keys:
                    k_name = k.get("name", "")
                    if _matches(k_name):
                        found_any = True
                        num_match = re.search(r'\((\d+)\)\s*\d{1,2}\.\d{1,2}\.', k_name)
                        if not num_match:
                            num_match = re.search(r'\((\d+)\)', k_name)

                        if num_match:
                            try:
                                val = int(num_match.group(1))
                                if str(val) != str(target_chat_id) and val > max_num:
                                    max_num = val
                            except:
                                pass
        except:
            pass

    if not found_any:
        return 0, 1
    elif max_num == 0:
        return 1, 2
    else:
        return max_num, max_num + 1

def _parse_expiry_from_name(key_name):
    """Return the trailing ``dd.mm.yyyy`` (or ``dd.mm.yy``) expiry carried in a
    key name as a ``datetime``, or ``None`` when the name has no readable date."""
    m = re.search(r'(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})$', (key_name or "").strip())
    if not m:
        return None
    day, month, year_str = int(m.group(1)), int(m.group(2)), m.group(3)
    year = int("20" + year_str) if len(year_str) == 2 else int(year_str)
    try:
        return datetime(year, month, day)
    except ValueError:
        return None


def is_renewable_plan(plan_code, plan):
    """Bot Update #49 (owner 2026-12-21): every normal plan (Starter..
    Ultimate) can be renewed; manual/HMA plans never can."""
    if not plan or plan.get("manual"):
        return False
    if "hma" in str(plan_code or "").lower():
        return False
    if "hma" in str(plan.get("name") or "").lower():
        return False
    return True


def normalize_plan_name(name):
    """Bot Update #51: canonical plan name for renew matching.

    "Starter Plan (Points Reward)" -> "starter"; "Ultimate VIP Plan"
    -> "ultimate vip". Strips parenthetical suffixes and a trailing
    "Plan" for plan-name matching. NOTE: normalizing alone must never
    make a points/promo key renewable — callers that decide renew
    eligibility check the raw record first (owner rule: points keys
    never renew, incl. after an admin replacement drops the [GW]
    marker from the key name).
    """
    s = str(name or "").strip().lower()
    s = re.sub(r"\s*\([^)]*\)\s*$", "", s).strip()
    s = re.sub(r"\s+", " ", s)
    if s.endswith(" plan"):
        s = s[:-5].strip()
    return s

def _plan_name_for_key(chat_id, access_url):
    """Plan name of the LATEST purchase record for this key, or None.

    A renewal appends a fresh record with the same access URL and plan,
    so the latest record names the plan the key currently belongs to.
    Matching is on the clean ss:// URL (password+host), which survives
    the name/date rewrite a renewal applies."""
    try:
        from bot_app.services.orders import load_all_user_history
        from bot_app.utils import clean_ss_url
        target = clean_ss_url(access_url or "")
        if not target:
            return None
        found = None
        for rec in load_all_user_history().get(str(chat_id), []) or []:
            if clean_ss_url(rec.get("vpn_key") or "") == target:
                found = rec.get("plan_name")
        return found
    except Exception:
        return None


def get_user_plan_keys(chat_id, server_num="1", plan_code=None, plan=None):
    """The customer's live, renewable keys on one server.

    Bot Update #49: with ``plan_code``/``plan`` given, only keys bought
    as that same plan are returned (purchase-record plan name; a key
    with no record falls back to an exact data-limit match). Expired
    keys are excluded — after the expiry day the server deletes the
    key, so there is nothing left to renew; a key expiring TODAY is
    still renewable. No-expiry (unlimited) and giveaway keys are
    excluded too."""
    api_url = resolve_server_api_url(server_num)
    if not api_url:
        return []
    today = myanmar_now().replace(hour=0, minute=0, second=0, microsecond=0)
    user_keys = []
    try:
        res = requests.get(f"{api_url}/access-keys", verify=False, timeout=6)
        if res.status_code != 200:
            return []
        for k in res.json().get("accessKeys", []):
            k_name = k.get("name", "")
            extracted_cid = extract_chat_id_from_key_name(k_name)
            if not ((extracted_cid and str(extracted_cid) == str(chat_id))
                    or (f"({chat_id})" in k_name)):
                continue
            if "[gw]" in k_name.lower():
                continue
            expiry = _parse_expiry_from_name(k_name)
            if expiry is None or expiry < today:
                continue
            # Owner rule: points keys NEVER renew — and neither do
            # free promo keys. The raw record name still says so
            # ("Starter Plan (Points Reward)" / "Free Promo
            # (Facebook)") even after an admin replacement re-minted
            # the key without its [GW] name marker, which used to let
            # normalize_plan_name() turn it into a renewable Starter
            # (2026-12-24 audit). Checked unconditionally, not only
            # when a plan filter is given.
            rec_plan = _plan_name_for_key(chat_id, k.get("accessUrl", ""))
            if rec_plan is not None:
                _raw = str(rec_plan).lower()
                if "points reward" in _raw or "free promo" in _raw:
                    continue
            if plan_code is not None:
                if rec_plan is not None:
                    if normalize_plan_name(rec_plan) != normalize_plan_name(
                            (plan or {}).get("name")):
                        continue
                else:
                    # No purchase record (admin-minted key): exact quota
                    # match only, so a cheap plan can never renew a
                    # bigger key. Legacy Ultimate keys may carry no
                    # data limit at all.
                    # No-limit (manual/unlimited) keys are NEVER
                    # guessed as Ultimate (2026-12-28 audit): without a
                    # purchase record naming the plan, exact quota
                    # match only — a manual key must not be charged
                    # as an Ultimate renewal.
                    limit = (k.get("dataLimit") or {}).get("bytes")
                    if not plan or limit != plan.get("bytes"):
                        continue
            limit = (k.get("dataLimit") or {}).get("bytes")
            user_keys.append({
                "id": k.get("id"),
                "name": k_name,
                "server": str(server_num),
                "expire_date": expiry.strftime("%d.%m.%Y"),
                "plan_code": plan_code,
                "limit_bytes": limit,
                "unlimited_data": limit is None,
                "remaining_gb": None,
            })
    except Exception:
        return []
    # Bot Update #50: remaining GB for the renew-choice button label.
    # Usage is cached metrics; on failure remaining stays None and the
    # label simply omits GB (never invent a figure).
    if user_keys:
        try:
            usage = (get_usage_by_server([str(server_num)])
                     .get(str(server_num)) or {})
        except Exception:
            usage = {}
        if usage:
            for uk in user_keys:
                if uk["limit_bytes"] is not None:
                    used = usage.get(str(uk["id"]), 0) or 0
                    uk["remaining_gb"] = max(
                        uk["limit_bytes"] - used, 0) / 1000 ** 3
    return user_keys


def get_user_ultimate_keys(chat_id, server_num="1"):
    """Legacy name: the customer's Ultimate-plan keys on one server."""
    from bot_app.config import PLANS
    return get_user_plan_keys(chat_id, server_num, "ultimate",
                              PLANS.get("ultimate"))


def _carry_over_expiry(key_name, today, months_count=1, custom_days=None):
    """Renewed expiry string, carrying over any validity the key hasn't used.

    The new term is added on top of the key's current expiry rather than
    today's date, so a customer who renews early keeps the days they already
    paid for. A key that has already lapsed — or whose name carries no readable
    date — starts fresh from today. Mirrors the carry-over rule applied by
    ``routes_admin.extend_key_endpoint``.
    """
    base = _parse_expiry_from_name(key_name)
    if base is None or base < today:
        base = today
    if custom_days:
        return (base + timedelta(days=custom_days)).strftime("%d.%m.%Y")
    return (base + timedelta(days=30 * months_count)).strftime("%d.%m.%Y")


def _scaled_add_bytes(base_bytes, custom_days):
    """Scale a quota by ``custom_days / 30`` (audit M23).

    **BEHAVIOUR CHANGE (owner may want to revert):** a renewal/creation
    funded by a short bonus grant used to receive the FULL monthly quota
    (e.g. a 7-day Ultimate renewal got all 500 GB). Now the quota scales
    with the term: ``base * custom_days / 30``. ``custom_days=None`` is
    unchanged (full monthly quota).
    """
    if custom_days is None:
        return int(base_bytes)
    return int(round(float(base_bytes) * float(custom_days) / 30.0))


def _outline_put_with_retry(api_url, key_id, suffix, data=None, json_body=None, timeout=8):
    """PUT one Outline key field, retrying once on failure (audit C7).

    Returns True only on HTTP 200/201/204. A failed name/data-limit PUT
    must never be silently ignored — an un-capped or mis-named key must
    not be handed to a paying customer.
    """
    url = f"{api_url}/access-keys/{key_id}/{suffix}"
    for _attempt in range(2):
        try:
            resp = requests.put(url, data=data, json=json_body, verify=False, timeout=timeout)
            if resp.status_code in (200, 201, 204):
                return True
        except Exception:
            pass
    return False


def _apply_renewal(api_url, key_id, target_key_name, used_bytes, add_bytes, new_expire_date, target_chat_id=None, old_limit_bytes=None):
    """Apply a renewal's new name + data limit to a live Outline key.

    Returns ``(updated_name, new_fup_limit)`` on success, or ``None`` on
    failure (audit C7). The name PUT runs first; if the data-limit PUT
    then fails, the original name is restored best-effort so the old key
    keeps its old name/limit, untouched.

    Owner rule (2026-12-05): the remaining quota CARRIES OVER — the new
    cap is ``max(old limit, used) + new quota``, so a customer who used
    300 of 500 GB and renews for 500 GB ends with Total 1000 GB, Used
    300 GB, Remaining 700 GB (the data check shows exactly that). A key
    with no readable limit falls back to ``used`` (old behaviour); a
    key used past its limit gets ``used + new quota`` fresh.
    """
    updated_name = re.sub(r'\d{1,2}\.\d{1,2}\.(\d{4}|\d{2})$', new_expire_date, target_key_name)
    if updated_name == target_key_name:
        # No trailing date to replace (audit M18): rebuild the name but
        # keep the (chat_id) token, exactly like renew_or_create does —
        # dropping it would orphan the key from every chat-id lookup.
        cid = target_chat_id or extract_chat_id_from_key_name(target_key_name)
        base = target_key_name.split('(')[0].strip()
        updated_name = f"{base} ({cid}) {new_expire_date}" if cid else f"{base} {new_expire_date}"

    base_bytes = old_limit_bytes if old_limit_bytes is not None else used_bytes
    new_fup_limit = max(base_bytes, used_bytes) + add_bytes
    if not _outline_put_with_retry(api_url, key_id, "name", data={"name": updated_name}):
        return None
    if not _outline_put_with_retry(api_url, key_id, "data-limit", json_body={"limit": {"bytes": new_fup_limit}}):
        _outline_put_with_retry(api_url, key_id, "name", data={"name": target_key_name})
        return None
    return updated_name, new_fup_limit


# Unified per-key renew lock (2026-12-28 audit): Bot, App, Mini App and
# Auto Renew all funnel through renew_specific_key /
# renew_or_create_plan_key, so the lock lives HERE — one lock for every
# surface, instead of Bot/Auto holding it while App/Mini raced unlocked.
# On success a done-claim keyed by the OLD expiry is kept for 2 days:
# a stale Auto Renew run (scanned before a manual renew) carries the old
# expiry and is refused (caller refunds), while a legitimate second
# renew sees the NEW expiry in the key name and is allowed.
_RENEW_LOCK_TTL_S = 600
_RENEW_DONE_TTL_S = 2 * 86400


def _acquire_renew_lock(server_num, key_id):
    """(lock_key, held) — held False = busy/unavailable in production
    (fail closed, caller refunds); held True also in dev/tests with no
    KV (single process, best-effort)."""
    lock_key = f"auto_renew_lock:{server_num}:{key_id}"
    lock = redis_set_nx(lock_key, _RENEW_LOCK_TTL_S)
    if lock is False:
        return lock_key, False
    if lock is None and kv_configured():
        return lock_key, False
    return lock_key, True


def _renew_done_key(server_num, key_id, old_expiry):
    return f"renew_done:{server_num}:{key_id}:{old_expiry}"


def _claim_renew_done(server_num, key_id, old_expiry):
    """True when this old-expiry renewal may proceed (claim taken or
    no KV); False when it was already renewed (stale duplicate)."""
    if not old_expiry:
        return True
    claim = redis_set_nx(
        _renew_done_key(server_num, key_id, old_expiry),
        _RENEW_DONE_TTL_S)
    if claim is False:
        return False
    if claim is None and kv_configured():
        return False
    return True


def _release_renew_done(server_num, key_id, old_expiry):
    if old_expiry:
        redis_delete(_renew_done_key(server_num, key_id, old_expiry))


def renew_specific_key(server_num, key_id, plan_bytes, months_count=1, custom_days=None, order_id=None, expected_expiry=None):
    """Renew one exact key under the unified per-key renew lock.

    Busy/unavailable lock -> (None, None, None) so the caller refunds;
    never renew unlocked in production."""
    lock_key, held = _acquire_renew_lock(server_num, key_id)
    if not held:
        return None, None, None
    try:
        return _renew_specific_key_locked(
            server_num, key_id, plan_bytes, months_count=months_count,
            custom_days=custom_days, order_id=order_id,
            expected_expiry=expected_expiry)
    finally:
        redis_delete(lock_key)


def _renew_specific_key_locked(server_num, key_id, plan_bytes, months_count=1, custom_days=None, order_id=None, expected_expiry=None):
    """Renew one exact key by ``plan_bytes`` (Bot Update #49: any plan).

    Carry-over: new limit = max(old limit, used) + plan quota; expiry
    = current expiry + 30 days (remaining days carry). A key already
    past its expiry day is refused — the server deletes it then, so
    the customer must buy a new key. Expiry day itself still renews."""
    api_url = resolve_server_api_url(server_num)
    if not api_url:
        return None, None, None
    today = myanmar_now()
    add_bytes = _scaled_add_bytes(int(plan_bytes) * months_count, custom_days)

    try:
        keys_resp = requests.get(f"{api_url}/access-keys", verify=False, timeout=8)
        if keys_resp.status_code != 200:
            return None, None, None
        # Audit C8: a failed metrics fetch must FAIL the renewal — never
        # compute a new limit from used=0, or the customer silently loses
        # quota they already paid for. Callers refund on None.
        metrics_resp = requests.get(f"{api_url}/metrics/transfer", verify=False, timeout=8)
        if metrics_resp.status_code != 200:
            return None, None, None
        keys_data = keys_resp.json().get("accessKeys", [])
        bytes_transferred = metrics_resp.json().get("bytesTransferredByUserId", {}) or {}

        target_key = None
        for k in keys_data:
            if str(k.get("id")) == str(key_id):
                target_key = k
                break

        if target_key:
            target_key_name = target_key.get("name", "")
            expiry = _parse_expiry_from_name(target_key_name)
            if expiry is not None and expiry < today.replace(
                    hour=0, minute=0, second=0, microsecond=0):
                return None, None, None
            old_expiry = expiry.strftime("%d.%m.%Y") if expiry else None
            if expected_expiry and old_expiry != str(expected_expiry):
                # Caller decided on a stale expiry (e.g. Auto Renew
                # scanned before a manual renew already extended this
                # key) — refuse so the caller refunds, never stack a
                # second renewal the customer did not ask for now.
                return None, None, None
            if not _claim_renew_done(server_num, key_id, old_expiry):
                # This old-expiry renewal already happened (stale
                # Auto/manual duplicate) — refuse, caller refunds.
                return None, None, None
            used_bytes = bytes_transferred.get(str(key_id), 0)
            new_expire_date = _carry_over_expiry(target_key_name, today, months_count, custom_days)

            applied = _apply_renewal(api_url, key_id, target_key_name, used_bytes, add_bytes, new_expire_date,
                                     old_limit_bytes=(target_key.get("dataLimit") or {}).get("bytes"))
            if applied is None:
                _release_renew_done(server_num, key_id, old_expiry)
                return None, None, None
            updated_name, new_fup_limit = applied

            if order_id:
                map_key_to_order(updated_name, order_id)

            raw_access_url = target_key.get("accessUrl", "")
            final_key = f"{raw_access_url}#{updated_name}"
            save_persistent_key(server_num, key_id, updated_name, final_key, new_fup_limit, order_id)
            invalidate_live_keys_cache(server_num)
            return final_key, updated_name, new_expire_date
    except Exception as e:
        print("Specific Key Renewal Error:", e)
    return None, None, None

def renew_specific_unlimited_key(server_num, key_id, months_count=1, custom_days=None, order_id=None, expected_expiry=None):
    """Legacy Ultimate wrapper (500 GB) around renew_specific_key."""
    return renew_specific_key(server_num, key_id, 500 * 1000**3,
                              months_count=months_count,
                              custom_days=custom_days, order_id=order_id,
            expected_expiry=expected_expiry)


def renew_or_create_plan_key(server_num, user_name, target_chat_id, plan_code, plan, months_count=1, custom_days=None, order_id=None, key_id=None, expected_expiry=None):
    """Renew the customer's same-plan key, or mint a new one if none.

    Audit H3: the key list is the source of truth, and it must be readable
    — if the ``/access-keys`` fetch fails (or the metrics fetch fails, C8),
    return failure (``None, None, None, False``) so the caller refunds;
    NEVER mint a fresh key on a failed read, or the customer ends up with
    two keys for one payment. If MULTIPLE keys match the chat id, also fail
    instead of silently renewing the first one: no caller today can carry
    an explicit key id into this flow (the bot shop buy has no key picker;
    the app uses ``renew_specific_unlimited_key`` via its choose list), so
    the failure tells the caller the user must choose. Pass ``key_id`` to
    renew one exact key (owner-verified) when a caller can carry it.
    """
    api_url = resolve_server_api_url(server_num)
    if not api_url:
        return None, None, None, False
    today = myanmar_now()
    plan_bytes = int(plan.get("bytes") or 0)
    add_bytes = _scaled_add_bytes(plan_bytes * months_count, custom_days)

    if _is_local_sandbox():
        # Unscaled base bytes: create_outline_key applies the M23
        # custom_days/30 scaling itself, so passing the already-scaled
        # add_bytes here would scale twice.
        vpn_key, key_name, expire_date = create_outline_key(
            server_num, user_name, plan_info={"bytes": (500 * months_count) * 1000**3},
            target_chat_id=target_chat_id, months_count=months_count,
            custom_days=custom_days, is_giveaway=False, order_id=order_id,
        )
        return vpn_key, key_name, expire_date, False

    try:
        keys_resp = requests.get(f"{api_url}/access-keys", verify=False, timeout=8)
        if keys_resp.status_code != 200:
            return None, None, None, False
        metrics_resp = requests.get(f"{api_url}/metrics/transfer", verify=False, timeout=8)
        if metrics_resp.status_code != 200:
            return None, None, None, False
        keys_data = keys_resp.json().get("accessKeys", [])
        bytes_transferred = metrics_resp.json().get("bytesTransferredByUserId", {}) or {}

        today0 = today.replace(hour=0, minute=0, second=0, microsecond=0)
        renewable_ids = {str(k.get("id")) for k in get_user_plan_keys(
            target_chat_id, server_num, plan_code, plan)}
        matches = []
        for k in keys_data:
            k_name = k.get("name", "")
            extracted_cid = extract_chat_id_from_key_name(k_name)
            if (extracted_cid and str(extracted_cid) == str(target_chat_id)) or (f"({target_chat_id})" in k_name):
                if "[gw]" in k_name.lower():
                    continue
                expiry = _parse_expiry_from_name(k_name)
                if expiry is None or expiry < today0:
                    continue
                if str(k.get("id")) not in renewable_ids:
                    continue
                matches.append(k)

        if key_id is not None:
            matches = [k for k in matches if str(k.get("id")) == str(key_id)]
            if not matches:
                return None, None, None, False

        if len(matches) > 1:
            return None, None, None, False
        if len(matches) == 1:
            target_key = matches[0]
            target_key_id = target_key.get("id")
            # Unified per-key renew lock (same as renew_specific_key):
            # Mini App renew must not race Bot/App/Auto on this key.
            lock_key, held = _acquire_renew_lock(server_num, target_key_id)
            if not held:
                return None, None, None, False
            try:
                # Re-read the key under the lock: a renew that finished
                # while we waited already moved the expiry/limit, and
                # applying from the stale snapshot would double-extend.
                fresh_resp = requests.get(
                    f"{api_url}/access-keys", verify=False, timeout=8)
                if fresh_resp.status_code != 200:
                    return None, None, None, False
                fresh = next(
                    (k for k in fresh_resp.json().get("accessKeys", [])
                     if str(k.get("id")) == str(target_key_id)), None)
                if fresh is None:
                    return None, None, None, False
                target_key = fresh
                target_key_name = target_key.get("name", "")
                expiry = _parse_expiry_from_name(target_key_name)
                if expiry is None or expiry < today0:
                    return None, None, None, False
                old_expiry = expiry.strftime("%d.%m.%Y")
                if expected_expiry and old_expiry != str(expected_expiry):
                    return None, None, None, False
                if not _claim_renew_done(server_num, target_key_id,
                                         old_expiry):
                    return None, None, None, False
                target_access_url = target_key.get("accessUrl", "")
                used_bytes = bytes_transferred.get(str(target_key_id), 0)
                new_expire_date = _carry_over_expiry(target_key_name, today, months_count, custom_days)

                applied = _apply_renewal(api_url, target_key_id, target_key_name, used_bytes, add_bytes, new_expire_date, target_chat_id,
                                         old_limit_bytes=(target_key.get("dataLimit") or {}).get("bytes"))
                if applied is None:
                    _release_renew_done(server_num, target_key_id,
                                        old_expiry)
                    return None, None, None, False
                updated_name, new_fup_limit = applied

                if order_id:
                    map_key_to_order(updated_name, order_id)

                raw_access_url = target_access_url
                final_key = f"{raw_access_url}#{updated_name}"
                save_persistent_key(server_num, target_key_id, updated_name, final_key, new_fup_limit, order_id, target_chat_id)
                return final_key, updated_name, new_expire_date, True
            finally:
                redis_delete(lock_key)
    except Exception as e:
        print("Plan Renewal Error:", e)
        return None, None, None, False

    vpn_key, key_name, expire_date = create_outline_key(server_num, user_name, plan_info={"bytes": plan_bytes * months_count}, target_chat_id=target_chat_id, months_count=months_count, custom_days=custom_days, is_giveaway=False, order_id=order_id)
    return vpn_key, key_name, expire_date, False


def renew_or_create_unlimited_key(server_num, user_name, target_chat_id, months_count=1, custom_days=None, order_id=None, key_id=None):
    """Legacy Ultimate wrapper around renew_or_create_plan_key."""
    from bot_app.config import PLANS
    return renew_or_create_plan_key(
        server_num, user_name, target_chat_id, "ultimate",
        PLANS.get("ultimate") or {"bytes": 500 * 1000**3},
        months_count=months_count, custom_days=custom_days,
        order_id=order_id, key_id=key_id)

def create_outline_key(server_num, user_name, plan_info=None, custom_gb=None, target_chat_id=None, custom_days=None, months_count=1, is_giveaway=False, custom_expire_date=None, order_id=None, unlimited_data=False):
    # Bot Update #52: custom_gb=0 is data-full, NOT unlimited. Refuse
    # it; unlimited must be requested explicitly via unlimited_data.
    if custom_gb is not None and not unlimited_data and float(custom_gb) <= 0:
        return None, None, None
    today = myanmar_now()
    if custom_expire_date:
        expire_date = custom_expire_date
    elif custom_days:
        expire_date = (today + timedelta(days=custom_days)).strftime("%d.%m.%Y")
    else:
        expire_date = (today + timedelta(days=30 * months_count)).strftime("%d.%m.%Y")
    
    curr_max, next_number = get_user_next_key_number(user_name, target_chat_id)
    id_str = f" ({target_chat_id})" if target_chat_id else ""
    gw_str = " [GW]" if is_giveaway else ""
    crown_str = " 👑" if str(target_chat_id) in [str(aid) for aid in ADMIN_CHAT_IDS] else ""
    
    if curr_max == 0:
        key_name = f"{user_name}{crown_str}{id_str}{gw_str} {expire_date}"
    else:
        key_name = f"{user_name}{crown_str}{id_str}{gw_str} ({next_number}) {expire_date}"
    
    api_url = resolve_server_api_url(server_num)
    if not api_url:
        print(f"Key Generation Error: Server {server_num} is not configured — no API URL resolved.")
        return None, None, None

    if _is_local_sandbox():
        key_id = str(int(time.time() * 1000) % 100000)
        limit_bytes = None
        if unlimited_data:
            limit_bytes = None
        elif custom_gb is not None:
            limit_bytes = int(custom_gb * 1000**3)
        elif plan_info:
            # Audit M23: scale the plan quota by custom_days/30 when a
            # short bonus-funded term is used (see _scaled_add_bytes).
            limit_bytes = _scaled_add_bytes(plan_info.get("bytes", 0) * months_count, custom_days)
        if order_id:
            map_key_to_order(key_name, order_id)
        final_key = f"ss://Y2hhY2hhMjA6c2FuZGJveEtleUAxMjcuMC4wLjE6MTA4MA==#{key_name}"
        save_persistent_key(server_num, key_id, key_name, final_key, limit_bytes, order_id, target_chat_id)
        return final_key, key_name, expire_date

    try:
        res = requests.post(f"{api_url}/access-keys", verify=False, timeout=10)
        if res.status_code in [200, 201]:
            key_data = res.json()
            key_id = key_data.get("id")

            # Audit C7: the name and data-limit PUTs are status-checked
            # (each retried once). If EITHER fails, delete the just-created
            # key and return None so the buy flow refunds — a customer must
            # never receive an unlimited or mis-named key for a paid plan.
            name_ok = _outline_put_with_retry(api_url, key_id, "name", data={"name": key_name})

            limit_bytes = None
            if unlimited_data:
                limit_bytes = None
            elif custom_gb is not None:
                limit_bytes = int(custom_gb * 1000**3)
            elif plan_info:
                # Audit M23: scale the plan quota by custom_days/30 when a
                # short bonus-funded term is used (see _scaled_add_bytes).
                limit_bytes = _scaled_add_bytes(plan_info.get("bytes", 0) * months_count, custom_days)

            limit_ok = True
            if limit_bytes and limit_bytes > 0:
                limit_ok = _outline_put_with_retry(api_url, key_id, "data-limit", json_body={"limit": {"bytes": limit_bytes}})

            if not (name_ok and limit_ok):
                try:
                    requests.delete(f"{api_url}/access-keys/{key_id}", verify=False, timeout=8)
                except Exception:
                    pass
                return None, None, None

            if order_id:
                map_key_to_order(key_name, order_id)

            raw_access_url = key_data.get("accessUrl", "")
            final_key = f"{raw_access_url}#{key_name}"

            save_persistent_key(server_num, key_id, key_name, final_key, limit_bytes, order_id, target_chat_id)
            invalidate_live_keys_cache(server_num)
            return final_key, key_name, expire_date
    except Exception as e:
        print("Key Generation Error:", e)
    return None, None, None

# ----------------- FORCE JOIN CHANNEL CALLBACK HANDLER -----------------

# ⚡️ Fetch Key From Server
def fetch_key_from_server(api_url, input_value):
    if not api_url or "dummyKey" in api_url:
        return None, None, None
        
    api_url = api_url.rstrip('/')
    server_num = server_num_for_api_url(api_url) or "1"
    
    try:
        keys_resp = requests.get(f"{api_url}/access-keys", verify=False, timeout=5)
        bytes_transferred = {}
        try:
            metrics_resp = requests.get(f"{api_url}/metrics/transfer", verify=False, timeout=4)
            if metrics_resp.status_code == 200:
                bytes_transferred = metrics_resp.json().get("bytesTransferredByUserId", {})
        except:
            bytes_transferred = {}
        
        if keys_resp.status_code == 200:
            keys_data = keys_resp.json().get("accessKeys", [])
            sync_keys_to_persistent_registry(server_num, keys_data)
            
            target_key = None
            input_raw = input_value.strip()

            if re.search(r'^\d+$', input_raw):
                for key in keys_data:
                    if str(key.get("id")) == input_raw:
                        target_key = key
                        break

            # An ss:// URL identifies a key by its secret (unique per key) —
            # match it precisely and never by name. The "#" name-fragment
            # branch used to run first for ss:// input and matched ANY key
            # whose name appears in the URL fragment — even an empty name
            # ("" is a substring of everything) — so a pasted US key could
            # return a wrong-server key, with that key's usage, plan and
            # expiry shown as the customer's own (bot update #30, 2026-12-05:
            # Hsu's US key showed as JP, 0.57 GB, expiry unknown).
            if not target_key and input_raw.startswith("ss://"):
                clean_input = input_raw.replace("ss://", "").split("?")[0].split("#")[0].strip()
                for key in keys_data:
                    server_url = key.get("accessUrl", "").replace("ss://", "").split("?")[0].split("#")[0].strip()
                    if clean_input and (clean_input in server_url or server_url in clean_input):
                        target_key = key
                        break
                    try:
                        input_secret = clean_input.split("@")[0]
                        server_secret = server_url.split("@")[0]
                        if input_secret and input_secret == server_secret:
                            target_key = key
                            break
                    except:
                        pass

            if not target_key and "#" in input_raw and not input_raw.startswith("ss://"):
                raw_hash_name = input_raw.split("#")[-1].strip().lower()
                for key in keys_data:
                    k_name = key.get("name", "").strip().lower()
                    if raw_hash_name and k_name and (raw_hash_name in k_name or k_name in raw_hash_name):
                        target_key = key
                        break

            if not target_key and not input_raw.startswith("ss://"):
                for key in keys_data:
                    k_name = key.get("name", "").strip().lower()
                    if input_raw and k_name and input_raw.lower() in k_name:
                        target_key = key
                        break

            if target_key:
                return target_key, bytes_transferred, server_num
    except Exception as e:
        print("Fetch Key Error:", type(e).__name__)  # never log api_url (server secret)
        
    # Registry fallback (live /access-keys fetch failed): audit H5 — it must
    # use the SAME matching rules as the live branch above, or the #30
    # wrong-key bug survives here. ss:// input matches by secret only
    # (never by name, never on an empty input); every name match requires
    # a non-empty input AND a non-empty key name; phantom legacy rows
    # (ord_ / "N/A" / server "?") are never a lookup result (audit M13).
    from bot_app.services.registry import is_phantom_registry_entry
    persistent_registry = load_persistent_keys()
    input_raw = input_value.strip()
    for uid, k_data in persistent_registry.items():
        if str(k_data.get("server")) != str(server_num):
            continue
        if is_phantom_registry_entry(k_data):
            continue
        k_name = (k_data.get("name", "") or "").strip()
        acc_url = (k_data.get("access_url", "") or "").strip()
        matched = False

        if re.search(r'^\d+$', input_raw):
            matched = str(k_data.get("key_id")) == input_raw
        elif input_raw.startswith("ss://"):
            clean_input = input_raw.replace("ss://", "").split("?")[0].split("#")[0].strip()
            clean_acc = acc_url.replace("ss://", "").split("?")[0].split("#")[0].strip()
            if clean_input and clean_acc:
                if clean_input in clean_acc or clean_acc in clean_input:
                    matched = True
                else:
                    try:
                        input_secret = clean_input.split("@")[0]
                        acc_secret = clean_acc.split("@")[0]
                        if input_secret and input_secret == acc_secret:
                            matched = True
                    except Exception:
                        pass
        elif "#" in input_raw:
            raw_hash_name = input_raw.split("#")[-1].strip().lower()
            k_name_lower = k_name.lower()
            if raw_hash_name and k_name_lower and (raw_hash_name in k_name_lower or k_name_lower in raw_hash_name):
                matched = True
        else:
            if input_raw and k_name and input_raw.lower() in k_name.lower():
                matched = True

        if matched:
            dummy_key = {
                "id": k_data.get("key_id"),
                "name": k_data.get("name"),
                "accessUrl": k_data.get("access_url", "").split("#")[0],
                "dataLimit": {"bytes": k_data.get("limit_bytes")} if k_data.get("limit_bytes") else {}
            }
            return dummy_key, {}, server_num

    return None, None, None

# 🔄 Admin Key Replacement Approval Callback Handler
