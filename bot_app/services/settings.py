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

# KV key holding the whole settings dict when running KV-only (no Supabase).
_KV_SETTINGS_KEY = "system_settings_data"


def _get_default_settings() -> dict:
    """Return fallback baseline settings derived from initial env/config or local edits."""
    if _FALLBACK_SETTINGS is not None:
        return dict(_FALLBACK_SETTINGS)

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
        "maintenance_message": "🔧 ခဏတာ ပြင်ဆင်နေပါတယ် — မကြာခင် ပြန်ဝယ်လို့ရပါမယ်။",
        "vps_costs": [],
        "payment_qr": "",
        "server_alert_enabled": True,
    }


def invalidate_settings_cache(reset_fallback: bool = False):
    """Clear memory cache forcing next read to sync with Supabase or defaults."""
    global _SETTINGS_CACHE, _LAST_CACHE_TIME, _FALLBACK_SETTINGS
    _SETTINGS_CACHE = None
    _LAST_CACHE_TIME = 0.0
    if reset_fallback:
        _FALLBACK_SETTINGS = None


def get_system_settings(force_refresh: bool = False) -> dict:
    """Fetch all dynamic settings from Supabase (or memory cache/defaults)."""
    global _SETTINGS_CACHE, _LAST_CACHE_TIME

    now = time.time()
    if not force_refresh and _SETTINGS_CACHE and (now - _LAST_CACHE_TIME < _CACHE_TTL_SECONDS):
        return _SETTINGS_CACHE

    defaults = _get_default_settings()

    if not is_supabase_configured():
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
            _SETTINGS_CACHE = merged
            _LAST_CACHE_TIME = now
            return _SETTINGS_CACHE
        _SETTINGS_CACHE = defaults
        _LAST_CACHE_TIME = now
        return _SETTINGS_CACHE

    try:
        rows = supabase_get("system_settings", {"select": "*"})
        if rows and isinstance(rows, list):
            settings_map = {r["key"]: r["value"] for r in rows if "key" in r and "value" in r}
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
                "maintenance_message": settings_map.get("maintenance_message", defaults["maintenance_message"]),
            }
            _SETTINGS_CACHE = merged
            _LAST_CACHE_TIME = now
            return _SETTINGS_CACHE
        elif rows == []:
            # Seed initial defaults to Supabase so table is populated
            seed_rows = [
                {"key": k, "value": v, "description": f"Initial {k} config", "updated_by": "System"}
                for k, v in defaults.items()
            ]
            supabase_upsert("system_settings", seed_rows, on_conflict="key")
            _SETTINGS_CACHE = defaults
            _LAST_CACHE_TIME = now
            return _SETTINGS_CACHE
    except Exception:
        pass

    _SETTINGS_CACHE = defaults
    _LAST_CACHE_TIME = now
    return _SETTINGS_CACHE


def save_system_settings(new_settings: dict, updated_by: str = "Admin") -> dict:
    """Save updated configurations to Supabase and invalidate cache."""
    now_str = myanmar_now().strftime("%Y-%m-%d %H:%M:%S")
    current = get_system_settings()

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
    payment_qr = str(new_settings.get("payment_qr", current.get("payment_qr", "")) or "")
    server_alert_enabled = bool(new_settings.get("server_alert_enabled", current.get("server_alert_enabled", True)))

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
        {"key": "payment_qr", "value": payment_qr, "updated_at": now_str, "updated_by": str(updated_by)},
        {"key": "server_alert_enabled", "value": server_alert_enabled, "updated_at": now_str, "updated_by": str(updated_by)},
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
        "payment_qr": payment_qr,
        "server_alert_enabled": server_alert_enabled,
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
    """(enabled, message) for maintenance mode; fail open.

    Force-refresh: the 45 s in-memory cache is per Vercel instance, so a
    toggle saved on one instance stayed invisible to buy requests landing
    on another (owner 2026-12-22: ON but keys still buyable). Buy paths
    are low-frequency, so a fresh settings read there is cheap.
    """
    try:
        s = get_system_settings(force_refresh=True)
        return bool(s.get("maintenance_mode")), str(s.get("maintenance_message") or "🔧 ခဏတာ ပြင်ဆင်နေပါတယ်။")
    except Exception:
        return False, ""


def maintenance_block_message(chat_id):
    """Maintenance message if this user is blocked, else None (admins exempt)."""
    from bot_app.config import ADMIN_CHAT_IDS
    if str(chat_id) in [str(a) for a in ADMIN_CHAT_IDS]:
        return None
    enabled, message = maintenance_status()
    return message if enabled else None
