"""Dynamic System Settings Service.

Allows Outline Servers, Payment Phones, Required Channel, OCR Key, and Plans
to be managed in real-time from the Admin Control Center, removing the need to
edit `.env` or redeploy on configuration changes.

Persistence backend (first available wins):
  1. Supabase `system_settings` table — used only when SUPABASE_URL/KEY are set
     (kept so existing Supabase deployments keep working unchanged).
  2. KV (Upstash Redis) `system_settings_data` key — the single-store default.
  3. In-memory fallback / env defaults — local dev and tests.
"""

import json
import os
import time
import requests
from bot_app.storage.kv import redis_get, redis_set
from bot_app.storage.paths import SETTINGS_FILE
from bot_app.storage.supabase import is_supabase_configured, supabase_get, supabase_upsert
from bot_app.timeutil import myanmar_now

# In-memory settings cache and local fallback
_SETTINGS_CACHE: dict | None = None
_LAST_CACHE_TIME: float = 0.0
_CACHE_TTL_SECONDS: float = 45.0
_FALLBACK_SETTINGS: dict | None = None
# Last settings successfully read from the backend (or just saved) in
# this process. On a backend read ERROR this is served (flagged
# ``_settings_error``/``_settings_stale``) instead of env defaults —
# defaults would silently turn maintenance OFF and resurrect servers
# the owner switched Off (e.g. SG-2) for every buy path.
_LAST_KNOWN_GOOD: dict | None = None

# KV key holding the whole settings dict when running KV-only (no Supabase).
_KV_SETTINGS_KEY = "system_settings_data"


def _get_default_settings() -> dict:
    """Return fallback baseline settings derived from initial env/config or local edits."""
    if _FALLBACK_SETTINGS is not None:
        return dict(_FALLBACK_SETTINGS)

    from bot_app.services.app_content import normalize_app_content
    from bot_app.config import (
        OCR_API_KEY,
        OUTLINE_API_URL_1,
        OUTLINE_API_URL_2,
        OUTLINE_API_URL_3,
        REQUIRED_CHANNEL,
        default_plans,
        default_points_settings,
        env_payment_phones,
    )

    # Only servers actually configured in the environment become part of the
    # baseline: an unset OUTLINE_API_URL_* must never surface as a phantom
    # server in the dashboard, the bot, or the Supabase seed.
    servers = [
        {"id": server_id, "name": name, "api_url": url}
        for server_id, name, url in (
            (1, "Server 1 (SG-1)", OUTLINE_API_URL_1),
            (2, "Server 2 (SG-2)", OUTLINE_API_URL_2),
            (3, "Server 3 (VIP)", OUTLINE_API_URL_3),
        )
        if url
    ]

    # NOTE: every value here must come from env/constants only. Reading the
    # dynamic views (``MY_PAYMENT_PHONES``, ``PLANS``) re-enters
    # ``get_system_settings`` before the cache is populated — that mutual
    # recursion swallowed a whole /start handler in ~300 RecursionError
    # unwinds (each doing a Redis round-trip) and froze the bot.
    return {
        "servers": servers,
        "payment_phones": env_payment_phones(),
        "payment_accounts": [],  # empty = derive from payment_phones/hardcoded
        "required_channel": REQUIRED_CHANNEL,
        "ocr_api_key": OCR_API_KEY,
        "plans": default_plans(),
        "points": default_points_settings(),
        # Monotonic server-id counter (audit M42): the dashboard bumps this on
        # every add so a deleted server's id is never reused. Defaults to
        # max(existing env server ids) + 1.
        "next_server_id": max([s["id"] for s in servers], default=0) + 1,
        "maintenance_mode": False,
        "app_content": normalize_app_content(None),
        "maintenance_message": "🔧 ခဏတာ ပြင်ဆင်နေပါတယ် — မကြာခင် ပြန်ဝယ်လို့ရပါမယ်။",
        "vps_costs": [],
        "profit_config": {"monthly_cost_ks": 156000},
        "payment_qr": "",
        "server_alert_enabled": True,
    }


def invalidate_settings_cache(reset_fallback: bool = False):
    """Clear memory cache forcing next read to sync with Supabase or defaults."""
    global _SETTINGS_CACHE, _LAST_CACHE_TIME, _FALLBACK_SETTINGS, _LAST_KNOWN_GOOD
    _SETTINGS_CACHE = None
    _LAST_CACHE_TIME = 0.0
    if reset_fallback:
        _FALLBACK_SETTINGS = None
        _LAST_KNOWN_GOOD = None


def _remember_good(settings: dict) -> dict:
    """Cache a successfully-read settings dict as last-known-good."""
    global _SETTINGS_CACHE, _LAST_CACHE_TIME, _LAST_KNOWN_GOOD
    clean = {k: v for k, v in settings.items()
             if k not in ("_settings_error", "_settings_stale")}
    _SETTINGS_CACHE = clean
    _LAST_CACHE_TIME = time.time()
    _LAST_KNOWN_GOOD = clean
    return _SETTINGS_CACHE


def _settings_error_result(defaults: dict) -> dict:
    """Fail-closed result for a backend read error.

    Last-known-good wins when this process has ever read (or saved)
    real settings: it is returned flagged ``_settings_error`` +
    ``_settings_stale`` so buy paths keep the owner's real
    maintenance/server choices. With no last-known copy, env defaults
    are returned for display purposes but with maintenance forced ON
    and ``_settings_error`` set — an outage must never silently
    re-open sales on default servers. The error result is NOT cached
    for the TTL (``_LAST_CACHE_TIME`` stays 0) so the next read
    retries the backend immediately.
    """
    global _SETTINGS_CACHE, _LAST_CACHE_TIME
    if _LAST_KNOWN_GOOD is not None:
        result = dict(_LAST_KNOWN_GOOD)
        result["_settings_error"] = True
        result["_settings_stale"] = True
    else:
        result = dict(defaults)
        result["maintenance_mode"] = True
        result["_settings_error"] = True
        result["_settings_stale"] = False
    _SETTINGS_CACHE = result
    _LAST_CACHE_TIME = 0.0
    return _SETTINGS_CACHE


def get_system_settings(force_refresh: bool = False) -> dict:
    """Fetch all dynamic settings from Supabase (or memory cache/defaults).

    Fail-closed on a backend read ERROR (``supabase_get`` returns None
    for transport/HTTP errors vs ``[]`` for a genuinely empty table):
    the last-known-good settings are served flagged
    ``_settings_error``/``_settings_stale``, or — with no last-known
    copy in this process — env defaults with maintenance forced ON.
    Defaults must never silently replace real settings, or an outage
    would turn maintenance off and resurrect Off servers (SG-2).
    """
    global _SETTINGS_CACHE, _LAST_CACHE_TIME

    now = time.time()
    if not force_refresh and _SETTINGS_CACHE and (now - _LAST_CACHE_TIME < _CACHE_TTL_SECONDS):
        return _SETTINGS_CACHE

    defaults = _get_default_settings()

    if not is_supabase_configured():
        # Supabase env present but unusable (bad URL / missing key) is
        # a misconfiguration, not local dev: fail closed like a read
        # error instead of serving maintenance-off defaults.
        if ((os.environ.get("SUPABASE_URL") or os.environ.get("SUPABASE_KEY"))
                and os.environ.get("LOCAL_SANDBOX") != "1"
                and os.environ.get("DISABLE_REMOTE_DB") != "1"):
            return _settings_error_result(defaults)
        # KV-only mode: settings persist in the same Redis store as everything
        # else. In local sandbox mode, fall back to SETTINGS_FILE so Admin
        # Dashboard edits survive local restarts.
        kv_data = redis_get(_KV_SETTINGS_KEY)
        if not kv_data and os.environ.get("LOCAL_SANDBOX") == "1" and os.path.exists(SETTINGS_FILE):
            try:
                with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                    kv_data = json.load(f)
            except Exception:
                kv_data = None
        if isinstance(kv_data, dict) and kv_data:
            merged = {k: kv_data.get(k, defaults[k]) for k in defaults}
            return _remember_good(merged)
        _SETTINGS_CACHE = defaults
        _LAST_CACHE_TIME = now
        return _SETTINGS_CACHE

    try:
        rows = supabase_get("system_settings", {"select": "key,value"})
    except Exception:
        return _settings_error_result(defaults)
    if rows is None or not isinstance(rows, list):
        # None = transport/HTTP error in supabase_get; [] below is the
        # genuinely-empty table. Only the latter may seed defaults.
        return _settings_error_result(defaults)
    if rows:
        settings_map = {r["key"]: r["value"] for r in rows
                        if isinstance(r, dict) and "key" in r and "value" in r}
        if not settings_map:
            return _settings_error_result(defaults)
        merged = {
            "servers": settings_map.get("servers", defaults["servers"]),
            "payment_phones": settings_map.get("payment_phones", defaults["payment_phones"]),
            "payment_accounts": settings_map.get("payment_accounts", defaults["payment_accounts"]),
            "required_channel": settings_map.get("required_channel", defaults["required_channel"]),
            "ocr_api_key": settings_map.get("ocr_api_key", defaults["ocr_api_key"]),
            "plans": settings_map.get("plans", defaults["plans"]),
            "points": settings_map.get("points", defaults["points"]),
            "next_server_id": settings_map.get("next_server_id", defaults["next_server_id"]),
            "maintenance_mode": settings_map.get("maintenance_mode", defaults["maintenance_mode"]),
            "server_alert_enabled": settings_map.get("server_alert_enabled", defaults["server_alert_enabled"]),
            "payment_qr": settings_map.get("payment_qr", defaults["payment_qr"]),
            "vps_costs": settings_map.get("vps_costs", defaults["vps_costs"]),
            "profit_config": settings_map.get("profit_config", defaults["profit_config"]),
            "maintenance_message": settings_map.get("maintenance_message", defaults["maintenance_message"]),
            "app_content": settings_map.get("app_content", defaults["app_content"]),
        }
        return _remember_good(merged)
    # rows == []: genuinely empty table — seed initial defaults so the
    # table is populated. This is first-boot, not an outage.
    seed_rows = [
        {"key": k, "value": v, "description": f"Initial {k} config", "updated_by": "System"}
        for k, v in defaults.items()
    ]
    supabase_upsert("system_settings", seed_rows, on_conflict="key")
    return _remember_good(defaults)


def save_system_settings(new_settings: dict, updated_by: str = "Admin") -> dict:
    """Save updated configurations to Supabase and invalidate cache.

    Raises ``RuntimeError("settings_unavailable")`` when the current
    settings could not be read from the backend: merging into
    stale/default values and writing the whole set back would clobber
    the owner's real servers/plans/maintenance choices.
    """
    now_str = myanmar_now().strftime("%Y-%m-%d %H:%M:%S")
    current = get_system_settings()
    if current.get("_settings_error"):
        raise RuntimeError("settings_unavailable")

    # Merge incoming keys
    servers = new_settings.get("servers", current.get("servers"))
    payment_phones = new_settings.get("payment_phones", current.get("payment_phones"))
    payment_accounts = new_settings.get("payment_accounts", current.get("payment_accounts"))
    required_channel = new_settings.get("required_channel", current.get("required_channel"))
    ocr_api_key = new_settings.get("ocr_api_key", current.get("ocr_api_key"))
    plans = new_settings.get("plans", current.get("plans"))
    points = new_settings.get("points", current.get("points"))
    next_server_id = new_settings.get("next_server_id", current.get("next_server_id"))
    maintenance_mode = bool(new_settings.get("maintenance_mode", current.get("maintenance_mode", False)))
    maintenance_message = str(new_settings.get("maintenance_message", current.get("maintenance_message", "")) or "")
    vps_costs = new_settings.get("vps_costs", current.get("vps_costs", []))
    profit_config = new_settings.get("profit_config", current.get("profit_config", {"monthly_cost_ks": 156000}))
    payment_qr = str(new_settings.get("payment_qr", current.get("payment_qr", "")) or "")
    server_alert_enabled = bool(new_settings.get("server_alert_enabled", current.get("server_alert_enabled", True)))
    from bot_app.services.app_content import normalize_app_content
    _raw_content = new_settings.get("app_content", current.get("app_content"))
    app_content = normalize_app_content(_raw_content if isinstance(_raw_content, dict) else current.get("app_content"))

    payload_rows = [
        {"key": "servers", "value": servers, "updated_at": now_str, "updated_by": str(updated_by)},
        {"key": "payment_phones", "value": payment_phones, "updated_at": now_str, "updated_by": str(updated_by)},
        {"key": "payment_accounts", "value": payment_accounts, "updated_at": now_str, "updated_by": str(updated_by)},
        {"key": "required_channel", "value": required_channel, "updated_at": now_str, "updated_by": str(updated_by)},
        {"key": "ocr_api_key", "value": ocr_api_key, "updated_at": now_str, "updated_by": str(updated_by)},
        {"key": "plans", "value": plans, "updated_at": now_str, "updated_by": str(updated_by)},
        {"key": "points", "value": points, "updated_at": now_str, "updated_by": str(updated_by)},
        {"key": "next_server_id", "value": next_server_id, "updated_at": now_str, "updated_by": str(updated_by)},
        {"key": "maintenance_mode", "value": maintenance_mode, "updated_at": now_str, "updated_by": str(updated_by)},
        {"key": "maintenance_message", "value": maintenance_message, "updated_at": now_str, "updated_by": str(updated_by)},
        {"key": "vps_costs", "value": vps_costs, "updated_at": now_str, "updated_by": str(updated_by)},
        {"key": "profit_config", "value": profit_config, "updated_at": now_str, "updated_by": str(updated_by)},
        {"key": "payment_qr", "value": payment_qr, "updated_at": now_str, "updated_by": str(updated_by)},
        {"key": "server_alert_enabled", "value": server_alert_enabled, "updated_at": now_str, "updated_by": str(updated_by)},
        {"key": "app_content", "value": app_content, "updated_at": now_str, "updated_by": str(updated_by)},
    ]

    global _FALLBACK_SETTINGS
    _FALLBACK_SETTINGS = {
        "servers": servers,
        "payment_phones": payment_phones,
        "payment_accounts": payment_accounts,
        "required_channel": required_channel,
        "ocr_api_key": ocr_api_key,
        "plans": plans,
        "points": points,
        "next_server_id": next_server_id,
        "maintenance_mode": maintenance_mode,
        "maintenance_message": maintenance_message,
        "vps_costs": vps_costs,
        "profit_config": profit_config,
        "payment_qr": payment_qr,
        "server_alert_enabled": server_alert_enabled,
        "app_content": app_content,
    }

    if is_supabase_configured():
        supabase_upsert("system_settings", payload_rows, on_conflict="key")
        # Supabase writes skip redis_set, so bump the live-refresh version here.
        from bot_app.storage.versioning import bump_data_version
        bump_data_version()
    else:
        # KV-only mode: persist the whole settings dict. redis_set bumps the
        # live-refresh data version itself (no separate bump needed).
        redis_set(_KV_SETTINGS_KEY, _FALLBACK_SETTINGS)
        if os.environ.get("LOCAL_SANDBOX") == "1":
            try:
                with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                    json.dump(_FALLBACK_SETTINGS, f, indent=2)
            except Exception:
                pass

    # The just-saved values are last-known-good even if the refresh
    # read below hits a transient backend error.
    _remember_good(dict(_FALLBACK_SETTINGS))
    invalidate_settings_cache()
    return get_system_settings(force_refresh=True)


def test_outline_server(api_url: str) -> dict:
    """Test reachability and latency of an Outline API URL before saving."""
    if not api_url or not api_url.startswith("http"):
        return {"success": False, "error": "Invalid URL. Must start with http:// or https://"}

    start_time = time.time()
    try:
        resp = requests.get(f"{api_url.rstrip('/')}/access-keys", verify=False, timeout=4)
        latency_ms = int((time.time() - start_time) * 1000)
        if resp.status_code == 200:
            keys_count = len(resp.json().get("accessKeys", []))
            return {
                "success": True,
                "latency_ms": latency_ms,
                "keys_count": keys_count,
            }
        return {
            "success": False,
            "latency_ms": latency_ms,
            "error": f"Server responded with HTTP {resp.status_code}",
        }
    except Exception as e:
        latency_ms = int((time.time() - start_time) * 1000)
        return {
            "success": False,
            "latency_ms": latency_ms,
            "error": str(e),
        }


def maintenance_status():
    """(enabled, message) for maintenance mode; fail CLOSED.

    Force-refresh: the 45 s in-memory cache is per Vercel instance, so a
    toggle saved on one instance stayed invisible to buy requests landing
    on another (owner 2026-12-22: ON but keys still buyable). Buy paths
    are low-frequency, so a fresh settings read there is cheap.

    On a backend read error with no last-known settings in this
    process, maintenance reports ON — an outage must not silently
    re-open sales (the defaults would also resurrect Off servers).
    With last-known settings, their real maintenance value is used.
    """
    default_message = "🔧 ခဏတာ ပြင်ဆင်နေပါတယ် — မကြာခင် ပြန်ဝယ်လို့ရပါမယ်။"
    try:
        s = get_system_settings(force_refresh=True)
    except Exception:
        return True, default_message
    message = str(s.get("maintenance_message") or default_message)
    if s.get("_settings_error") and not s.get("_settings_stale"):
        return True, message
    return bool(s.get("maintenance_mode")), message


def maintenance_block_message(chat_id):
    """Maintenance message if this user is blocked, else None (admins exempt)."""
    from bot_app.config import ADMIN_CHAT_IDS
    if str(chat_id) in [str(a) for a in ADMIN_CHAT_IDS]:
        return None
    enabled, message = maintenance_status()
    return message if enabled else None
