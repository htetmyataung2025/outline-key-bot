"""Public API for the H&E VPN Android app (``/api/app/*``).

Auth model — possession of the key IS the credential
----------------------------------------------------
The ``ss://`` access key itself is a bearer secret: only the customer who
bought the key holds its password. ``POST /api/app/key-detail`` therefore
needs **no Telegram login** — it looks the key up by the password inside
the submitted access key and returns *only that one key's* plan data.
No admin data, no other customers' keys and no credentials are ever
returned, and the access URL / password is never echoed back.

Data sources (live data is Upstash Redis KV, NOT Supabase — see
``bot_app/storage/kv.py`` and ``bot_app/services/registry.py``):
- ``persistent_keys_registry`` — one entry per Outline key:
  ``{server, key_id, name, access_url (full ss://), limit_bytes,
  expire_date ("DD.MM.YYYY", parsed from the key name), order_id,
  chat_id}``. The Outline key name packs ``"<label> (<chat_id>)
  DD.MM.YYYY"``.
- Per-key *lifetime* usage comes live from the Outline server
  ``/metrics/transfer`` endpoint via ``get_usage_by_server()``
  (30 s cache); an unreachable server yields ``used_bytes: null``
  rather than a fabricated 0.
- Plans come from ``bot_app.config.PLANS`` (dynamic Settings store,
  hardcoded defaults as fallback).

Rate limiting: fixed-window per client IP (Redis INCR when configured,
in-memory fallback otherwise), following ``bot_app/helpers/rate_limit.py``.
"""

import html
import base64
import binascii
import hashlib
import hmac
import os
import re
import threading
import time
from datetime import datetime

import requests
from flask import Blueprint, Response, jsonify, request

from bot_app.config import PLANS, TELEGRAM_TOKEN, payment_accounts
from bot_app.helpers.rate_limit import client_ip_from_headers
from bot_app.services.outline import (
    _parse_expiry_from_name,
    get_configured_servers,
    get_enabled_servers,
    get_server_label,
    get_usage_by_server,
)
from bot_app.services.registry import clean_key_label, load_persistent_keys
from bot_app.services.stock import record_stock_sale, stock_available, stock_out_message
from bot_app.utils import parse_ss_key  # noqa: F401  (re-exported; canonical in utils)
from bot_app.storage.kv import (
    clear_kv_cache,
    kv_configured,
    redis_delete,
    redis_get,
    redis_increment_with_expiry,
    redis_set,
    redis_set_nx,
)
from bot_app.timeutil import myanmar_now

app_bp = Blueprint("app_bp", __name__, url_prefix="/api/app")

# --- rate limiting (per client IP, fixed window) ---------------------------
PLANS_RATE_LIMIT = 60      # requests / minute / IP
KEY_DETAIL_RATE_LIMIT = 30  # requests / minute / IP
_RATE_WINDOW_S = 60

_memory_rl_lock = threading.Lock()
_memory_rl: dict = {}


def _rate_limited(bucket: str, limit: int, memory_only: bool = False) -> bool:
    """True when the caller exceeded ``limit`` requests in the window.

    ``memory_only`` is for the public CDN-cached catalogue endpoints
    (plans/payment-accounts/content/update) and the authenticated
    read-only poll endpoints (account/purchases/topups/notifications/
    support-messages/auto-renew list): skipping one Supabase RPC per
    poll saves egress, log ingestion and ~1-2 ms Active CPU of
    requests-library work per call (2026-12-27 CPU audit; the app
    polls these thousands of times a day). The per-instance counter
    still caps abuse from one IP at ``limit`` x warm instances, and
    these endpoints move no money and reveal only the caller's own
    data. Credential-probing (key-detail), auth, buy/topup/points/
    replace, support send and every other write keep the shared KV
    counter.
    """
    key = f"app_api_rl:{bucket}"
    count = None if memory_only else redis_increment_with_expiry(
        key, _RATE_WINDOW_S)
    if count is None:
        now = time.time()
        with _memory_rl_lock:
            # Bound the table: buckets are per-IP hashes, so without
            # pruning a long-lived instance accumulates one entry per
            # caller IP forever.
            if len(_memory_rl) > 4096:
                for stale in [k for k, (_, exp) in _memory_rl.items()
                              if now >= exp]:
                    del _memory_rl[stale]
            hits, expires_at = _memory_rl.get(key, (0, 0.0))
            if now >= expires_at:
                hits, expires_at = 0, now + _RATE_WINDOW_S
            hits += 1
            _memory_rl[key] = (hits, expires_at)
        count = hits
    return count > limit


def _client_bucket(endpoint: str) -> str:
    ip = client_ip_from_headers(request.headers)
    digest = hashlib.sha256(ip.encode("utf-8")).hexdigest()[:32]
    return f"{endpoint}:{digest}"


def _rate_limit_response():
    return jsonify({
        "error": "rate_limited",
        "message": "Too many requests — please wait a minute and try again.",
    }), 429


# --- registry lookup ---------------------------------------------------------
def _entry_matches_password(entry: dict, password: str, host: str | None) -> bool:
    """True when a registry entry is the key carrying ``password``.

    Registry ``access_url`` values are full ``ss://`` URLs, so the same
    parser is applied to them. Synthesised history rows (``access_url``
    ``"N/A"``) never match.
    """
    parsed = parse_ss_key(str(entry.get("access_url") or ""))
    if parsed is None:
        return False
    if parsed["password"] != password:
        return False
    if host and parsed["host"] and parsed["host"] != host:
        return False
    return True


def _find_keys_by_password(password: str, host: str | None):
    """ALL registry entries carrying ``password`` (and ``host``, if given)."""
    return [entry for entry in load_persistent_keys().values()
            if _entry_matches_password(entry, password, host)]


def _find_key_by_password(password: str, host: str | None):
    """The single registry entry carrying ``password``, or None.

    A password that matches zero entries — or MORE than one — yields
    None: keys that share a password (e.g. every sandbox key uses the
    same hardcoded one) must never resolve to an arbitrary first match
    (audit M9). Callers that need to tell "none" from "ambiguous" use
    :func:`_find_keys_by_password` directly.
    """
    matches = _find_keys_by_password(password, host)
    if len(matches) == 1:
        return matches[0]
    return None


def _find_key_by_owner_and_name(owner_uid: str, key_name: str,
                                server: str | None = None,
                                key_id: str | None = None):
    """Fallback lookup: owner's keys, matched by display name.

    Only used when the caller supplies ``telegram_id`` + ``key_name``
    instead of an access key (e.g. a customer who lost the link but
    remembers the plan name). Matching is on the cleaned label so the
    packed ``(chat_id)`` / expiry suffix in the raw name is ignored.
    When several of the owner's keys share that label and the caller
    also supplies ``server`` + ``key_id``, the exact ``(server,
    key_id)`` entry wins over the first match (audit M9).
    """
    wanted = (key_name or "").strip().lower()
    if not wanted:
        return None
    matches = []
    for entry in load_persistent_keys().values():
        # Phantom/legacy rows (server "?", ord_ ids, "N/A" URL) are not
        # live keys and must never shadow the real key (audit M13/H5).
        if str(entry.get("server") or "").strip() == "?":
            continue
        if str(entry.get("key_id") or "").startswith("ord_"):
            continue
        if str(entry.get("access_url") or "").strip() == "N/A":
            continue
        if str(entry.get("chat_id") or "").strip() != str(owner_uid).strip():
            continue
        if clean_key_label(str(entry.get("name") or "")).lower() == wanted:
            matches.append(entry)
    if not matches:
        return None
    if len(matches) > 1 and server is not None and key_id is not None:
        for entry in matches:
            if (str(entry.get("server") or "").strip() == str(server).strip()
                    and str(entry.get("key_id") or "").strip() == str(key_id).strip()):
                return entry
    return matches[0]


# --- plan detail assembly ------------------------------------------------------
def _parse_registry_expiry(entry: dict):
    """Expiry ``datetime`` from the registry's ``expire_date`` (DD.MM.YYYY),
    falling back to the trailing date packed in the Outline key name."""
    raw = str(entry.get("expire_date") or "").strip()
    for fmt in ("%d.%m.%Y", "%d.%m.%y"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return _parse_expiry_from_name(str(entry.get("name") or ""))


def build_key_detail(entry: dict, used_bytes):
    """Shape one registry entry (+ live usage) into the public payload.

    ``used_bytes`` may be ``None`` (Outline server unreachable) — the
    response then says so instead of pretending 0 were used.
    """
    server = str(entry.get("server") or "1")
    key_id = str(entry.get("key_id") or "")
    raw_name = str(entry.get("name") or "")
    key_name = clean_key_label(raw_name) or raw_name

    limit = entry.get("limit_bytes")
    try:
        limit = int(limit) if limit is not None else None
    except (TypeError, ValueError):
        limit = None
    if limit is not None and limit <= 0:
        limit = None  # 0 / negative = unlimited in the Outline model

    used = None
    if used_bytes is not None:
        try:
            used = max(0, int(used_bytes))
        except (TypeError, ValueError):
            used = None

    if limit is not None and used is not None:
        remaining = max(0, limit - used)
        used_percent = round(used / limit * 100, 1) if limit > 0 else None
    else:
        remaining = None
        used_percent = None

    exp_dt = _parse_registry_expiry(entry)
    now = myanmar_now()
    if exp_dt is not None:
        days_left = (exp_dt.date() - now.date()).days
        if days_left < 0:
            status = "expired"
        elif days_left <= 5:
            status = "expiring"
        else:
            status = "active"
        expires_at = exp_dt.strftime("%Y-%m-%d")
        expires_display = exp_dt.strftime("%d.%m.%Y")
    else:
        days_left = None
        status = "active"
        expires_at = None
        expires_display = str(entry.get("expire_date") or "") or None

    return {
        "key_name": key_name,
        "server_name": get_server_label(server),
        "server_id": server,
        "key_id": key_id,
        "data_used_bytes": used,
        "data_limit_bytes": limit,
        "data_remaining_bytes": remaining,
        "used_percent": used_percent,
        "expires_at": expires_at,
        "expires_display": expires_display,
        "days_left": days_left,
        "status": status,
    }


def _live_used_bytes(server: str, key_id: str):
    """Live lifetime usage for one key from the Outline server.

    Returns ``int`` bytes, or ``None`` when the server cannot be reached
    (best-effort: a missing figure must never block the plan card).
    """
    try:
        usage = get_usage_by_server({str(server)})
        value = (usage or {}).get(str(server), {}).get(str(key_id))
        return int(value) if value is not None else None
    except Exception:
        return None


# --- endpoints ---------------------------------------------------------------
@app_bp.route("/plans", methods=["GET"])
def list_plans():
    """Public plan catalogue for the VPN app's Plans screen.

    No auth: plan names/prices are public shop information (the same data
    the customer Mini App bootstrap already serves).
    """
    if _rate_limited(_client_bucket("plans"), PLANS_RATE_LIMIT, memory_only=True):
        return _rate_limit_response()

    plans = []
    for code, p in PLANS.items():
        months = 1
        try:
            months = int(p.get("months", 1) or 1)
        except (TypeError, ValueError):
            months = 1
        data_bytes = p.get("bytes", 0) or 0
        try:
            data_bytes = int(data_bytes)
        except (TypeError, ValueError):
            data_bytes = 0
        plans.append({
            "code": str(code),
            "name": str(p.get("name", code)),
            "data": str(p.get("data", "")),
            "data_limit_gb": (round(data_bytes / 1000 ** 3, 1)
                              if data_bytes > 0 else None),
            "valid_days": months * 30,
            "price_ks": int(p.get("price", 0) or 0),
            "manual": bool(p.get("manual", False)),
        })
    plans.sort(key=lambda item: item["price_ks"])

    # Bot Update #26: serve the configured servers so the Android app
    # can offer them without an app update — the app reads "servers"
    # (id + label) and falls back to its built-in list when the array
    # is empty. Best-effort: a settings failure must never break the
    # plans response.
    servers = []
    try:
        for srv in get_enabled_servers():
            sid = str(srv.get("id") or "").strip()
            if sid:
                servers.append({"id": sid, "label": get_server_label(sid)})
    except Exception:
        servers = []

    resp = jsonify({"currency": "Ks", "plans": plans, "servers": servers})
    resp.headers["Cache-Control"] = "public, max-age=30, s-maxage=60, stale-while-revalidate=120"
    return resp, 200


@app_bp.route("/payment-accounts", methods=["GET"])
def list_payment_accounts():
    """Public top-up payment accounts for the app's Top Up screen.

    No auth (same public shop info as /plans). Source order: Settings
    ``payment_accounts`` -> Control Center ``payment_phones`` -> hardcoded
    default, so changing the number in Control Center reaches installed
    apps without an app update. Always returns the 5 known providers.
    """
    if _rate_limited(_client_bucket("payment-accounts"), PLANS_RATE_LIMIT, memory_only=True):
        return _rate_limit_response()
    from bot_app.services.settings import get_system_settings
    resp = jsonify({"accounts": payment_accounts(),
                    "qr_image": get_system_settings().get("payment_qr", "")})
    resp.headers["Cache-Control"] = "public, max-age=30, s-maxage=60, stale-while-revalidate=120"
    return resp, 200


@app_bp.route("/content", methods=["GET"])
def app_content():
    """Owner-editable About / Guide / Announcement / Maintenance texts.

    No auth (same public shop info as /plans). Source: Control Center
    ``app_content`` setting merged over the app's built-in texts, so
    the response is never empty and blank fields keep built-in wording.
    Maintenance state rides along so the app can show it on Home
    without waiting for a blocked purchase. Plain text only — there
    are deliberately no promo/price/link/image fields.
    """
    if _rate_limited(_client_bucket("content"), PLANS_RATE_LIMIT, memory_only=True):
        return _rate_limit_response()
    from bot_app.services.app_content import normalize_app_content
    from bot_app.services.settings import get_system_settings
    try:
        settings = get_system_settings()
    except Exception:
        settings = {}
    payload = normalize_app_content(settings.get("app_content"))
    maint_enabled = bool(settings.get("maintenance_mode"))
    if settings.get("_settings_error") and not settings.get("_settings_stale"):
        # Fail closed like maintenance_status(): a settings outage must
        # not silently present sales as open.
        maint_enabled = True
    payload["maintenance"] = {
        "enabled": maint_enabled,
        "message_my": str(settings.get("maintenance_message") or
                          "🔧 ခဏတာ ပြင်ဆင်နေပါတယ် — မကြာခင် ပြန်ဝယ်လို့ရပါမယ်။"),
        "message_en": payload["maintenance"]["message_en"],
    }
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "public, max-age=30, s-maxage=60, stale-while-revalidate=120"
    return resp, 200


# --- app update check (backend-proxied GitHub release) ----------------------
# The Android app must NOT call api.github.com directly: the app excludes
# itself from its own VPN tunnel, so that call leaves via the customer's
# Myanmar ISP, where api.github.com is slow/blocked and the unauthenticated
# 60 req/hour/IP GitHub limit is shared across CGNAT users. The backend
# (Vercel) is reachable direct, so it fetches the latest release once and
# serves it cached; every installed app then shares one upstream call.
_GITHUB_LATEST_RELEASE_URL = (
    "https://api.github.com/repos/htetmyataung2025/outline-key-bot"
    "/releases/latest"
)
_UPDATE_CACHE_TTL_S = 300
_update_cache_lock = threading.Lock()
_update_cache: dict = {"payload": None, "fetched_at": 0.0}


def _parse_latest_release(root) -> dict | None:
    """Normalise a GitHub latest-release payload, or None if unusable."""
    if not isinstance(root, dict) or root.get("draft") or root.get("prerelease"):
        return None
    tag = str(root.get("tag_name") or "").strip()
    match = re.fullmatch(r"v(\d+\.\d+\.\d+)", tag)
    if not match:
        return None
    version = match.group(1)
    notes = str(root.get("body") or "").strip()
    if not notes or notes.lower() == "null":
        notes = "Bug fixes and performance improvements."
    html_url = str(root.get("html_url") or "").strip()
    expected_apk = f"HE-VPN-v{version}.apk"
    apk_url, apk_size, is_direct = "", 0, False
    for asset in root.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        url = str(asset.get("browser_download_url") or "").strip()
        try:
            size = int(asset.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        trusted = url.startswith((
            "https://github.com/",
            "https://objects.githubusercontent.com/",
            "https://release-assets.githubusercontent.com/",
        ))
        if name == expected_apk and trusted and size > 0:
            apk_url, apk_size, is_direct = url, size, True
            break
    if not apk_url:
        apk_url = html_url
    if not apk_url:
        return None
    return {
        "version": version,
        "tag_name": tag,
        "release_notes": notes,
        "notes": notes,
        "apk_url": apk_url,
        "apk_name": expected_apk if is_direct else "",
        "apk_size_bytes": apk_size,
        "is_direct_apk": is_direct,
        "html_url": html_url,
        "published_at": str(root.get("published_at") or ""),
    }


def _fetch_latest_release() -> dict | None:
    """Latest release payload, cached 5 min; stale cache on upstream error."""
    now = time.time()
    with _update_cache_lock:
        cached = _update_cache["payload"]
        if cached and now - _update_cache["fetched_at"] < _UPDATE_CACHE_TTL_S:
            return cached
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "H&E-VPN-Backend",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        resp = requests.get(_GITHUB_LATEST_RELEASE_URL, headers=headers,
                            timeout=8)
        payload = (_parse_latest_release(resp.json())
                   if resp.status_code == 200 else None)
    except Exception:
        payload = None
    with _update_cache_lock:
        if payload:
            _update_cache["payload"] = payload
            _update_cache["fetched_at"] = time.time()
            return payload
        # Upstream failed: serve the last good payload rather than erroring
        # every customer's update check; only a cold cache returns None.
        return _update_cache["payload"]


@app_bp.route("/update", methods=["GET"])
def app_update():
    """Latest Android release for the app's update check/popup.

    No auth (public release info). The app calls this instead of GitHub
    directly — see the note above. CDN-cached like /plans.
    """
    if _rate_limited(_client_bucket("update"), PLANS_RATE_LIMIT, memory_only=True):
        return _rate_limit_response()
    payload = _fetch_latest_release()
    if not payload:
        return jsonify({
            "error": "update_unavailable",
            "message": "Could not check for updates right now.",
        }), 502
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "public, max-age=30, s-maxage=60, stale-while-revalidate=120"
    return resp, 200


@app_bp.route("/key-detail", methods=["POST"])
def key_detail():
    """Plan details for one key, looked up by the access key itself.

    Body (JSON)::

        {"access_key": "ss://..."}                      # preferred
        {"key_password": "<password>", "server_host": "<host>"}
        {"telegram_id": "1695353992", "key_name": "Hein Htet Oo"}

    The ``telegram_id`` + ``key_name`` lookup also accepts optional
    ``server`` and ``key_id``: when several of the owner's keys share
    the same label, the exact ``(server, key_id)`` entry is returned.

    ``telegram_id`` is optional: when supplied it MUST match the key's
    recorded owner, otherwise the request is rejected (403) — a key
    holder may not probe other customers' keys by guessing ids.
    """
    if _rate_limited(_client_bucket("key-detail"), KEY_DETAIL_RATE_LIMIT):
        return _rate_limit_response()

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "invalid_body",
                        "message": "JSON body expected."}), 400

    telegram_id = data.get("telegram_id")
    if telegram_id is not None:
        telegram_id = str(telegram_id).strip()

    entry = None
    ambiguous = False
    access_key = (data.get("access_key") or "").strip()
    key_password = (data.get("key_password") or "").strip()
    server_host = (data.get("server_host") or "").strip().lower() or None
    # Optional disambiguation for the telegram_id + key_name path: when
    # the owner has several keys with the same cleaned label, the exact
    # (server, key_id) entry wins (audit M9).
    lookup_server = data.get("server")
    lookup_server = (str(lookup_server).strip()
                     if lookup_server is not None else None) or None
    lookup_key_id = data.get("key_id")
    lookup_key_id = (str(lookup_key_id).strip()
                     if lookup_key_id is not None else None) or None

    if access_key:
        parsed = parse_ss_key(access_key)
        if parsed is None:
            return jsonify({
                "error": "invalid_key",
                "message": "That does not look like an Outline access key (ss://...).",
            }), 400
        matches = _find_keys_by_password(parsed["password"], parsed["host"])
        ambiguous = len(matches) > 1
        entry = matches[0] if len(matches) == 1 else None
    elif key_password:
        matches = _find_keys_by_password(key_password, server_host)
        ambiguous = len(matches) > 1
        entry = matches[0] if len(matches) == 1 else None

    if entry is None and telegram_id and data.get("key_name"):
        entry = _find_key_by_owner_and_name(
            telegram_id, str(data.get("key_name")),
            server=lookup_server, key_id=lookup_key_id)

    if entry is None:
        if not access_key and not key_password and not (
                telegram_id and data.get("key_name")):
            return jsonify({
                "error": "invalid_body",
                "message": "Send access_key, or key_password, or "
                           "telegram_id + key_name.",
            }), 400
        if ambiguous:
            return jsonify({
                "error": "ambiguous_key",
                "message": "Several keys share this access key — contact "
                           "support so the right key can be identified.",
            }), 404
        return jsonify({
            "error": "key_not_found",
            "message": "No key matching that access key was found. "
                       "Check the key or contact support.",
        }), 404

    if telegram_id:
        owner = str(entry.get("chat_id") or "").strip()
        # A non-empty recorded owner is REQUIRED on this path: entries
        # with no owner (legacy / synced keys) must not skip the check
        # and leak another customer's key (audit M9).
        if not owner or owner != telegram_id:
            return jsonify({
                "error": "forbidden",
                "message": "This key belongs to a different Telegram account.",
            }), 403

    used = _live_used_bytes(str(entry.get("server") or "1"),
                            str(entry.get("key_id") or ""))
    return jsonify(build_key_detail(entry, used)), 200


# --- app account linking + wallet / history (Phase 1) -----------------------
# The native app links a Telegram account once via a one-time deep-link
# code: the app opens https://t.me/<bot>?start=link_<code>, the bot's
# /start handler stores app_link:<code> -> {chat_id, name, username, exp}
# in Redis (10 min), and the app exchanges the code here for a long-lived
# HMAC token bound to that chat_id. Wallet / points / purchase reads are
# then served per linked account. Read-only: no money moves in Phase 1.
import hmac as _hmac
import os as _os

from bot_app.services.billing import get_user_balance_breakdown
from bot_app.services.orders import (
    get_user_combined_purchase_records,
    purchase_record_is_gone,
)
from bot_app.services.points import get_points
from bot_app.services.profiles import get_user_profile

_LINK_CODE_RE = re.compile(r"^[A-Za-z0-9\-_]{8,64}$")
# Owner rule (2026-12-20): app tokens never expire — no max age.


def _app_secret() -> str:
    # Issuing secret: APP_API_SECRET once it is set in Vercel, else the
    # Telegram token (historic fallback). Verification accepts BOTH —
    # see _verify_app_token — so already-linked apps keep working while
    # the new secret rolls out (Bot Update #32, M8 migration).
    return _os.environ.get("APP_API_SECRET") or TELEGRAM_TOKEN or ""


def _make_app_token(chat_id) -> str:
    # Issued strictly AFTER any revocation epoch, so re-linking in the
    # same second as a revoke still produces a working token.
    from bot_app.services.app_token_revoke import revoked_before
    issued = max(int(time.time()), revoked_before(chat_id) + 1)
    payload = f"{chat_id}.{issued}"
    sig = _hmac.new(_app_secret().encode("utf-8"), payload.encode("utf-8"),
                    hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_app_token(token):
    """chat_id for a valid app token, else None.

    M8 migration (Bot Update #32, 2026-12-05): tokens were historically
    signed with the Telegram bot token, because APP_API_SECRET was never
    set in Vercel and ``_app_secret()`` fell back to TELEGRAM_TOKEN.
    New tokens are issued with APP_API_SECRET once it is set, but
    already-linked apps hold Telegram-signed tokens for up to 180 days
    — so verification accepts EITHER secret until the old tokens have
    all expired, at which point the Telegram fallback can be removed.
    """
    if not token:
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    chat_id, issued, sig = parts
    payload = f"{chat_id}.{issued}"
    secrets = []
    for candidate in (_os.environ.get("APP_API_SECRET") or "",
                      TELEGRAM_TOKEN or ""):
        if candidate and candidate not in secrets:
            secrets.append(candidate)
    if not secrets:
        return None
    ok = False
    for secret in secrets:
        expect = _hmac.new(secret.encode("utf-8"), payload.encode("utf-8"),
                           hashlib.sha256).hexdigest()
        if _hmac.compare_digest(expect, sig):
            ok = True
            break
    if not ok:
        return None
    try:
        issued_int = int(issued)
    except ValueError:
        return None
    # Revocation (lost phone): tokens issued at/before the account's
    # revoked-before epoch are dead, however valid the signature is.
    from bot_app.services.app_token_revoke import revoked_before
    if issued_int <= revoked_before(chat_id):
        return None
    return chat_id


def _bearer_chat_id():
    auth = request.headers.get("Authorization") or ""
    if auth.startswith("Bearer "):
        chat_id = _verify_app_token(auth[len("Bearer "):].strip())
        if chat_id:
            # Bot update #17: remember which app version this customer
            # runs (header sent by the app) for the /appstats overview.
            # Best-effort telemetry — never break the request over it.
            version = (request.headers.get("X-App-Version") or "").strip()
            if version:
                try:
                    from bot_app.services import app_stats

                    app_stats.record_seen(chat_id, version)
                except Exception:
                    pass
        return chat_id
    return None


@app_bp.route("/auth/poll", methods=["POST"])
def auth_poll():
    """Exchange a link code for an app token once the bot recorded it."""
    if _rate_limited(_client_bucket("auth_poll"), 60):
        return _rate_limit_response()
    body = request.get_json(silent=True) or {}
    code = str(body.get("code") or "").strip()
    if not _LINK_CODE_RE.match(code):
        return jsonify({"status": "invalid"}), 400
    rec = redis_get(f"app_link:{code}")
    if not isinstance(rec, dict):
        return jsonify({"status": "pending"})
    if int(rec.get("exp") or 0) < int(time.time()):
        redis_delete(f"app_link:{code}")
        return jsonify({"status": "expired"})
    chat_id = str(rec.get("chat_id") or "").strip()
    if not chat_id:
        return jsonify({"status": "pending"})
    redis_delete(f"app_link:{code}")  # one-time use
    return jsonify({
        "status": "linked",
        "token": _make_app_token(chat_id),
        "telegram_id": chat_id,
        "name": rec.get("name") or "",
        "username": rec.get("username") or "",
    })


@app_bp.route("/auth/revoke", methods=["POST"])
def auth_revoke():
    """Revoke every app token issued so far for this account.

    The lost-phone escape hatch: the caller proves account ownership
    with a currently-valid token, and that token (plus every older
    one on any device) stops working. Re-linking from the app issues
    a fresh token. The Bot's /unlinkapp does the same from Telegram.
    """
    if _rate_limited(_client_bucket("auth_revoke"), 10):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    from bot_app.services.app_token_revoke import revoke_app_tokens
    try:
        revoke_app_tokens(chat_id)
    except RuntimeError:
        return jsonify({"success": False,
                        "error": "service_unavailable"}), 503
    return jsonify({"success": True, "revoked": True})


@app_bp.route("/account", methods=["GET"])
def app_account():
    """Linked account summary: wallet balances + loyalty points."""
    if _rate_limited(_client_bucket("account"), 60, memory_only=True):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    main_bal, bonus_bal, total_bal = get_user_balance_breakdown(chat_id)
    pts = get_points(chat_id)
    try:
        profile = get_user_profile(chat_id) or {}
    except Exception:
        profile = {}
    return jsonify({
        "telegram_id": chat_id,
        "name": profile.get("full_name") or "",
        "username": profile.get("username") or "",
        "balance_main_ks": main_bal,
        "balance_bonus_ks": bonus_bal,
        "balance_total_ks": total_bal,
        "points": pts.get("points", 0),
        "points_next_claim_in_s": claim_cooldown_remaining(pts),
        "points_has_topped_up": bool(pts.get("has_topped_up")),
        "points_redeem_cost": _starter_cost(),
        "points_streak_days": pts.get("streak_days", 0),
        "points_lifetime_earned": pts.get("lifetime_earned", 0),
    })


def _starter_cost() -> int:
    try:
        from bot_app.config import points_settings
        return int(points_settings()["starter_cost"])
    except Exception:
        return 5000



def _plan_code_for_name(plan_name):
    """Bot Update #52: stable plan_code for purchase records (old
    records have only plan_name; match normalized, incl. Points Reward)."""
    try:
        from bot_app.services.outline import normalize_plan_name
        wanted = normalize_plan_name(plan_name or "")
        for code, plan in PLANS.items():
            if normalize_plan_name(plan.get("name") or "") == wanted:
                return code
    except Exception:
        pass
    return None


def _select_purchase_records(records, recent=50, cap=200):
    """Bot Update #51: newest `recent` records PLUS the latest record
    for every distinct key older than that, newest first, capped.

    The App matches renew-eligible keys against purchase history;
    a plain last-50 cut dropped older small-plan keys (owner's
    Ultimate records filled the window) so no renew rows showed.
    Latest-per-key keeps renew matching complete while the response
    stays bounded.
    """
    records = list(records or [])
    tail_start = max(0, len(records) - recent)
    chosen = {i: records[i] for i in range(tail_start, len(records))}
    try:
        from bot_app.utils import clean_ss_url
    except Exception:
        clean_ss_url = lambda u: u or ""
    latest_by_key = {}
    for i, r in enumerate(records):
        key = clean_ss_url(r.get("vpn_key") or "")
        if key:
            latest_by_key[key] = i
    for i in latest_by_key.values():
        chosen.setdefault(i, records[i])
    ordered = [chosen[i] for i in sorted(chosen, reverse=True)]
    return ordered[:cap]

def _live_purchase_key_fields(records, chat_id, registry=None):
    """Live ``(key_id, limit_bytes)`` for the newest record of each key.

    A renewed key's purchase records each carry only that purchase's
    plan size (e.g. Ultimate "500 GB") while the registry limit is
    cumulative (500 + 500 = 1000 GB after one renew). Seeding My Keys
    from the record alone therefore showed 500 GB until a key-detail
    refresh landed. Attach the registry's live limit + Outline key id
    to the newest record per ss:// key so History Add / auto-restore
    seed the correct total immediately. Older records of the same key
    get ``(None, None)`` — the live total does not describe them.
    Registry failure must never break History: return {} on error.
    Result is keyed by ``id(record)`` so filtering records afterwards
    (gone-key removal) does not invalidate it or force a recompute.
    ``registry`` reuses the caller's already-loaded snapshot.
    """
    try:
        from bot_app.utils import clean_ss_url
    except Exception:
        clean_ss_url = lambda u: u or ""
    latest = {}
    for i, r in enumerate(records):
        key = clean_ss_url(r.get("vpn_key") or "")
        if key:
            latest[key] = i
    if not latest:
        return {}
    try:
        entries = list((registry if registry is not None
                        else load_persistent_keys()).values())
    except Exception:
        return None
    by_password = {}
    for entry in entries:
        if str(entry.get("server") or "").strip() == "?":
            continue
        if str(entry.get("key_id") or "").startswith("ord_"):
            continue
        owner = str(entry.get("chat_id") or "").strip()
        if owner and owner != str(chat_id).strip():
            continue
        parsed = parse_ss_key(str(entry.get("access_url") or ""))
        if parsed is None:
            continue
        by_password.setdefault(parsed["password"], []).append((parsed, entry))
    out = {}
    for clean_key, i in latest.items():
        r = records[i]
        parsed = parse_ss_key(str(r.get("vpn_key") or ""))
        if parsed is None:
            continue
        matches = [(p, e) for p, e in by_password.get(parsed["password"], [])
                   if not parsed["host"] or not p["host"]
                   or p["host"] == parsed["host"]]
        if len(matches) > 1:
            server = str(r.get("server") or "").strip()
            same_server = [(p, e) for p, e in matches
                           if str(e.get("server") or "").strip() == server]
            if len(same_server) == 1:
                matches = same_server
        if len(matches) != 1:
            continue  # none or ambiguous: never guess a limit
        entry = matches[0][1]
        key_id = str(entry.get("key_id") or "").strip() or None
        limit = entry.get("limit_bytes")
        try:
            limit = int(limit) if limit is not None else None
        except (TypeError, ValueError):
            limit = None
        if limit is not None and limit <= 0:
            limit = None  # 0 / negative = unlimited in the Outline model
        out[id(r)] = (key_id, limit)
    return out


def _purchase_is_recent(record, minutes=10):
    """True when bought within ``minutes`` (Myanmar time).

    A just-bought key may be missing from another gunicorn worker's
    60 s live-keys cache, so the gone-filter must never drop a recent
    purchase as "deleted on server" (owner test buy 2026-12-28: key
    bought OK, My Keys never seeded). Unparseable timestamps are not
    recent — the existing fail-open rules cover them.
    """
    try:
        bought = datetime.strptime(
            str(record.get("timestamp") or ""), "%d/%m/%Y (%I:%M %p)")
    except (ValueError, TypeError):
        return False
    age_s = (myanmar_now().replace(tzinfo=None) - bought).total_seconds()
    return -300 <= age_s <= minutes * 60


@app_bp.route("/purchases", methods=["GET"])
def app_purchases():
    """Linked account's purchase history (newest first).

    Includes each purchase's own ``vpn_key``: the token proves the caller
    is the account owner, and the app's History screen lets them copy the
    key or re-add it to My Keys (e.g. after reinstalling the app).
    """
    if _rate_limited(_client_bucket("purchases"), 60, memory_only=True):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    _registry_snapshot = {}
    records = get_user_combined_purchase_records(
        chat_id, _registry_out=_registry_snapshot)
    # Bot Update #53 (owner 2026-12-21): keys deleted from the server
    # (expiry more than a day past) disappear from App History too —
    # filter before selection so gone records never fill the window.
    records = [r for r in records if not purchase_record_is_gone(r)]
    live_fields = _live_purchase_key_fields(
        records, chat_id, registry=_registry_snapshot.get("registry"))
    # Owner 2026-12-22: keys deleted manually on the server (expiry
    # still future) must vanish from History. Check live server keys;
    # fail open when a server cannot be probed.
    try:
        from bot_app.services.outline import get_live_keys_by_server
        from bot_app.utils import clean_ss_url as _clean
        _live = get_live_keys_by_server()
        _live_pw = {}
        for _sid, _keys in (_live or {}).items():
            _pws = set()
            for _k in _keys or []:
                _parsed = parse_ss_key(str(_k.get("accessUrl") or ""))
                if _parsed:
                    _pws.add(_parsed["password"])
            _live_pw[str(_sid)] = _pws
        if _live_pw:
            _latest = {}
            for _i, _r in enumerate(records):
                _k = _clean(_r.get("vpn_key") or "")
                if _k:
                    _latest[_k] = _i
            _gone = set()
            for _k, _i in _latest.items():
                _r = records[_i]
                if _purchase_is_recent(_r):
                    continue  # just bought: cache may not know it yet
                _sid = str(_r.get("server") or "").strip()
                if _sid not in _live_pw:
                    continue
                _parsed = parse_ss_key(str(_r.get("vpn_key") or ""))
                if _parsed and _parsed["password"] not in _live_pw[_sid]:
                    _gone.add(_k)
            if _gone:
                records = [r for r in records
                           if _clean(r.get("vpn_key") or "") not in _gone]
                # live_fields is id(record)-keyed: still valid after
                # filtering, no second registry scan needed.
    except Exception:
        pass
    if live_fields is None:
        live_fields = {}
    out = []
    for r in _select_purchase_records(records):
        key_id, limit_bytes = live_fields.get(id(r), (None, None))
        out.append({
            "timestamp": r.get("timestamp"),
            "order_id": r.get("order_id"),
            "plan_name": r.get("plan_name"),
            "plan_code": r.get("plan_code") or _plan_code_for_name(r.get("plan_name")),
            "data": r.get("disp_gb"),
            "months": r.get("months"),
            "price": r.get("price_str"),
            "server": r.get("server"),
            "expire_date": r.get("expire_date"),
            "vpn_key": r.get("vpn_key"),
            "replacement": bool(r.get("replacement")),
            "is_renewal": bool(r.get("is_renewal") or r.get("renew")),
            "purchase_type": r.get("purchase_type") or "unknown",
            "purchase_label": purchase_label(r),
            # Live registry values on the newest record per key only
            # (cumulative limit after renewals); null otherwise.
            "key_id": key_id,
            "limit_bytes": limit_bytes,
            "data_limit_bytes": limit_bytes,
        })
    return jsonify({"purchases": out})


# --- app commerce (Phase 2) --------------------------------------------------
# Money-moving endpoints for the native app. Each one mirrors the exact
# service calls the Telegram bot / Mini App already use, so wallet
# semantics (bonus-credit day conversion, refund on key-creation failure,
# purchase records, audit trails) stay identical across channels:
# - POST /topup          -> same slip queue + admin Approve/Reject buttons
#                           as POST /api/user/topup-slip.
# - POST /buy            -> same purchase core as the buywallet_ callback
#                           (incl. Ultimate renew-or-new choice); the new
#                           key is returned so the app can save it at once.
# - POST /points/claim   -> services.points.try_claim (atomic, locked).
# - POST /keys/replace   -> same admin-review request as the Mini App.
# - GET  /notifications  -> services.app_notify inbox (top-up verdicts are
#                           pushed from services.slips.review_slip).
import random as _random
import string as _string

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot_app.config import ADMIN_CHAT_IDS
from bot_app.extensions import bot as _bot
from bot_app.helpers.deeplink import get_key_delivery_markup
from bot_app.services.app_notify import (
    list_app_notifications,
    mark_app_notifications_read,
    push_app_notification,
)
from bot_app.services.billing import (get_user_balance, refund_deduction,
                                      update_user_balance,
                                      update_user_balance_detailed)
from bot_app.services.orders import (
    load_orders,
    load_sales_history,
    purchase_label,
    purchase_type_fields,
    save_key_mapping,
    save_sale_transaction,
    save_user_purchase_record,
)
from bot_app.services.outline import (
    create_outline_key,
    get_user_plan_keys,
    is_renewable_plan,
    renew_specific_key,
)
from bot_app.services.points import (
    claim_cooldown_remaining,
    redeem_starter,
    refund_starter,
    try_claim,
)
from bot_app.services.ocr import NOT_A_SLIP_MESSAGE, extract_slip_facts_full_from_bytes, resolve_slip_amount
from bot_app.services.slips import (
    DUPLICATE_PENDING_MESSAGE, find_pending_duplicate, load_all_slips, record_slip,
    retire_admin_alerts, rewrite_admin_alerts, slip_image_hash,
    update_slip_admin_alert,
)
from bot_app.timeutil import myanmar_now as _mm_now


def _is_admin(chat_id) -> bool:
    return str(chat_id) in [str(a) for a in ADMIN_CHAT_IDS]


# --- idempotency pre-reserve -------------------------------------------------
# The idempotency record used to be written only AFTER a buy/topup/redeem
# succeeded, so two concurrent retries with the same key could both pass
# the replay check and both process (double charge / double slip /
# double points key) — the per-user locks narrowed but did not close
# that window (lock TTL expiry, lock-busy 409s the app retries). Now the
# key is reserved BEFORE processing with a short-lived "pending" marker
# (atomic redis_set_nx on the same record key):
#   * replay while pending  -> 409 in-progress, never re-processed;
#   * success               -> the impl overwrites the marker with the
#                              result record, replayed as before;
#   * definitive failure    -> the marker is cleared, so a retry with
#                              the same key is allowed;
#   * crash mid-processing  -> the marker expires after the TTL below.
# A completed record already present is left alone (replay / M11
# mismatch handling stays in the impl); an expired record is replaced
# by the reservation. Lock semantics match _lock_status: None with KV
# configured fails closed (503), None without KV (dev/tests) proceeds
# unreserved.
_IDEM_PENDING_TTL_S = 300


def _idem_reserve(record_key):
    """Reserve ``record_key`` for processing.

    Returns ``"reserved"`` (we hold the pending marker),
    ``"existing"`` (a completed record is already there — the impl
    decides replay vs new), ``"pending"`` (another request with this
    key is in flight), ``"unavailable"`` (KV configured but the lock
    service is down), or ``"unreserved"`` (no KV backend: dev/tests).
    """
    for _attempt in range(2):
        prior = redis_get(record_key)
        if isinstance(prior, dict):
            expires_at = prior.get("_idem_expires_at")
            try:
                expired = expires_at is not None and int(time.time()) > int(expires_at)
            except (TypeError, ValueError):
                expired = False
            if expired:
                # Stale pending marker / expired result: clear it and
                # race for the reservation like a fresh key.
                redis_delete(record_key)
            elif prior.get("_idem_status") == "pending":
                return "pending"
            else:
                return "existing"
        marker = {
            "_idem_status": "pending",
            "_idem_expires_at": int(time.time()) + _IDEM_PENDING_TTL_S,
        }
        reserved = redis_set_nx(record_key, _IDEM_PENDING_TTL_S, marker)
        if reserved is True:
            return "reserved"
        if reserved is None:
            return "unavailable" if kv_configured() else "unreserved"
        # False: someone else holds the record. Loop once to re-read it
        # (pending vs completed vs expired); if it still cannot be read
        # (20 s read cache), treat it as in-flight — never re-process.
    prior = redis_get(record_key)
    if isinstance(prior, dict) and prior.get("_idem_status") != "pending":
        return "existing"
    return "pending"


def _idem_response_succeeded(response) -> bool:
    """True when an impl response is the stored-success shape."""
    resp = response[0] if isinstance(response, tuple) else response
    try:
        body = resp.get_json(silent=True)
    except Exception:
        body = None
    return isinstance(body, dict) and (
        body.get("status") == "ok" or body.get("success") is True)


def _idem_store(record_key, record):
    """Persist an idempotency success record, retrying transient KV
    failures (2026-12-28 audit): a single unchecked redis_set meant a
    failed write left only the 300 s pending marker, and a retry after
    it expired charged again. Returns True when stored."""
    for _ in range(3):
        if redis_set(record_key, record):
            return True
    return False


def _run_idempotent(record_prefix, pending_error, error_fields, impl):
    """Run ``impl`` under an idempotency pre-reservation (see above).

    Requests without a usable idempotency key or auth are passed
    straight through so the impl returns its usual validation errors.
    """
    body = request.get_json(silent=True) or {}
    idem = str(body.get("idempotency_key") or "").strip()
    chat_id = _bearer_chat_id() if idem and len(idem) <= 64 else None
    if not chat_id:
        return impl()
    record_key = f"{record_prefix}:{chat_id}:{idem}"
    state = _idem_reserve(record_key)
    if state == "pending":
        return jsonify({
            **error_fields,
            "error": pending_error,
            "idempotency_pending": True,
            "message": "Request is already being processed — please retry in a moment.",
            "retry_after_seconds": 5,
        }), 409
    if state == "unavailable":
        return jsonify({
            **error_fields,
            "error": "service_unavailable",
            "message": "Service is temporarily unavailable — please try again.",
        }), 503
    try:
        response = impl()
    except Exception:
        if state == "reserved":
            redis_delete(record_key)
        raise
    if state == "reserved" and _idem_response_succeeded(response):
        # Post-debit recovery: the impl's own success-record write may
        # have failed, leaving only the pending marker. Verify fresh;
        # if still pending/missing, store the response body as the
        # completed record so a retry replays instead of re-charging.
        clear_kv_cache(record_key)
        stored = redis_get(record_key)
        if not isinstance(stored, dict) or stored.get("_idem_status") == "pending":
            resp = response[0] if isinstance(response, tuple) else response
            try:
                body = resp.get_json(silent=True)
            except Exception:
                body = None
            if isinstance(body, dict):
                record = dict(body)
                record["_idem_status"] = "completed"
                record.setdefault("_idem_plan_code", body.get("plan_code"))
                record.setdefault("_idem_server", body.get("server"))
                record["_idem_expires_at"] = int(time.time()) + 86400
                _idem_store(record_key, record)
    if state == "reserved" and not _idem_response_succeeded(response):
        # Definitive failure (incl. the buy "choose" prompt): clear the
        # reservation so the same key may be retried. Unconditional
        # delete — we own the marker, and the impl only overwrites it
        # on success; a read-back could hit the 20 s KV read cache.
        redis_delete(record_key)
    return response


@app_bp.route("/topup", methods=["POST"])
def app_topup():
    return _run_idempotent(
        "app_topup", "topup_in_progress", {"success": False}, _app_topup_impl)


def _app_topup_impl():
    """Submit a payment slip from the app into the admin review queue."""
    if _rate_limited(_client_bucket("topup"), 10):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    body = request.get_json(silent=True) or {}
    try:
        amount = int(re.sub(r"[^\d]", "", str(body.get("amount") or "0")) or 0)
    except (TypeError, ValueError):
        amount = 0
    if amount < 1000:
        return jsonify({"success": False, "error": "Minimum top-up amount is 1,000 Ks"}), 400
    method = str(body.get("method") or "KBZ").strip().upper()[:16] or "KBZ"
    idem = str(body.get("idempotency_key") or "").strip()
    if len(idem) > 64:
        return jsonify({"success": False, "error": "idempotency_key too long"}), 400
    if idem:
        prior = redis_get(f"app_topup:{chat_id}:{idem}")
        if isinstance(prior, dict) and prior.get("success"):
            return jsonify(prior)

    file_bytes = None
    image_b64 = body.get("image_base64")
    if isinstance(image_b64, str) and image_b64:
        try:
            file_bytes = base64.b64decode(image_b64, validate=True)
        except (binascii.Error, ValueError):
            return jsonify({"success": False, "error": "Invalid image data"}), 400
        if len(file_bytes) > 3_500_000:
            return jsonify({"success": False, "error": "Image too large (max ~3.5 MB)"}), 400
    # Bot Update #52: a slip with no image is no evidence — refuse it
    # instead of queueing an unverifiable top-up for admin review.
    if not file_bytes:
        return jsonify({
            "success": False, "error": "image_required",
            "message": "ပြေစာပုံ လိုအပ်ပါသည်။ ပုံရွေးပြီး ထပ်ပို့ပေးပါ။",
        }), 400

    try:
        profile = get_user_profile(chat_id) or {}
    except Exception:
        profile = {}
    username = profile.get("username") or profile.get("full_name") or "AppUser"

    # Bot Update #20: read the amount off the slip photo itself — when OCR
    # finds one it replaces the amount the customer picked in the app, so a
    # wrong selection is never what gets recorded.
    tx_ref = ""
    tx_ref_full = ""
    ocr_amount = None
    probable = True
    _facts = {}
    if file_bytes:
        _facts = extract_slip_facts_full_from_bytes(file_bytes)
        tx_ref, tx_ref_full = _facts["tx_ref"], _facts["tx_ref_full"]
        ocr_amount, probable = _facts["ocr_amount"], _facts["probable"]
    # Bot Update #21: a photo with NO sign of a payment slip is bounced
    # before it reaches the review queue, unless the caller explicitly
    # vouches for it (force_slip) — then it is recorded flagged.
    force_slip = bool(body.get("force_slip"))
    if file_bytes and not probable and not force_slip:
        return jsonify({
            "success": False,
            "error": "not_a_slip",
            "message": NOT_A_SLIP_MESSAGE,
        }), 400
    unverified = bool(file_bytes and not probable and force_slip)
    selected_amount = amount
    amount, amount_status = resolve_slip_amount(amount, ocr_amount)
    # Bot Update #33: the same receipt (or the same amount within 15
    # minutes) re-submitted while the first slip is still PENDING gets
    # no new record and no second admin alert.
    image_hash = slip_image_hash(file_bytes)
    pending_dup = find_pending_duplicate(chat_id, amount, tx_ref_full=tx_ref_full, tx_ref=tx_ref, image_hash=image_hash)
    if pending_dup is not None:
        return jsonify({
            "success": False,
            "error": "duplicate_pending",
            "message": DUPLICATE_PENDING_MESSAGE,
            "slip_id": pending_dup.get("id"),
            "status": "PENDING",
            "amount": pending_dup.get("amount"),
        }), 400
    amount_note = ""
    if unverified:
        amount_note = (
            "\n⚠️ <b>စစ်ဆေးရန် လိုသည်:</b> Customer က 'ပြေစာ အစစ်ပါ' ဟု အတည်ပြု၍ ပို့လာသော slip ဖြစ်သည် — "
            "OCR ဖြင့် ပြေစာ လက္ခဏာ မတွေ့ခဲ့ပါ။ ပုံကို သေချာ စစ်ပြီးမှ Approve လုပ်ပါ။"
        )
    elif amount_status == "ocr" and ocr_amount != selected_amount:
        amount_note = (
            f"\n🤖 <b>OCR ပြင်ထည့်ထားသည်:</b> Customer ရွေးခဲ့သော {selected_amount:,} Ks → "
            f"ပြေစာပါ ပမာဏ <b>{amount:,} Ks</b>"
        )
    elif file_bytes and amount_status == "selected":
        amount_note = (
            "\n⚠️ <i>OCR ဖြင့် ပမာဏ ဖတ်မရပါ — Customer ရွေးသော ပမာဏဖြင့် မှတ်ထားသည်။ "
            "ပုံကို သေချာ စစ်ပေးပါ။</i>"
        )

    # Top-Up ID: TP-<tx last 7> (random TP- fallback), -2 on collision.
    from bot_app.services.slips import generate_unique_slip_id
    slip_id = generate_unique_slip_id(tx_ref_full=tx_ref_full, tx_ref=tx_ref)
    admin_alert_text = (
        f"📥 <b>H&E VPN App Top-Up Slip အသစ် ရောက်ရှိပါသည်!</b>\n\n"
        f"🧾 <b>Top-Up ID:</b> <code>{slip_id}</code>\n"
        f"👤 <b>Customer:</b> @{html.escape(str(username))} (<code>{chat_id}</code>)\n"
        f"💵 <b>ပမာဏ:</b> <code>{amount:,} Ks</code>{amount_note}\n\n"
        f"<i>စစ်ဆေးပြီးပါက အောက်ပါ Approve / Reject ခလုတ်များဖြင့် သတ်မှတ်ပေးပါခင်ဗျာ။</i>"
    )
    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton(
        f"✅ Approve (+{amount:,} MMK)",
        callback_data=f"approve_topup_{chat_id}_{amount}_{slip_id}"))
    markup.add(InlineKeyboardButton("❌ Reject", callback_data=f"reject_topup_{slip_id}"))

    admin_messages = []
    captured_file_id = ""
    for aid in ADMIN_CHAT_IDS:
        sent = None
        try:
            if file_bytes:
                sent = _bot.send_photo(aid, file_bytes, caption=admin_alert_text,
                                       parse_mode="HTML", reply_markup=markup)
            else:
                sent = _bot.send_message(aid, admin_alert_text,
                                         parse_mode="HTML", reply_markup=markup)
        except Exception:
            try:
                sent = _bot.send_message(aid, admin_alert_text,
                                         parse_mode="HTML", reply_markup=markup)
            except Exception:
                pass
        if sent is not None:
            admin_messages.append({"chat_id": sent.chat.id, "message_id": sent.message_id})
            if not captured_file_id and getattr(sent, "photo", None):
                captured_file_id = sent.photo[-1].file_id

    recorded = record_slip(
        slip_id=slip_id,
        chat_id=chat_id,
        amount=amount,
        username=username,
        image_url="app_upload",
        file_id=captured_file_id,
        extracted_tx_id=tx_ref,
        extracted_tx_ref=tx_ref_full,
        admin_messages=admin_messages,
        admin_caption=admin_alert_text,
        method=method,
        ocr_amount=ocr_amount,
        selected_amount=selected_amount,
        unverified_photo=unverified,
        image_hash=image_hash,
        ocr_receiver_ok=bool(_facts.get("ocr_receiver_ok")),
        ocr_datetime=_facts.get("ocr_datetime"),
        ocr_brand=_facts.get("ocr_brand") or "",
    )
    if recorded.get("slip_id_changed"):
        corrected_id = str(recorded.get("id"))
        corrected_caption = admin_alert_text.replace(
            slip_id, corrected_id)
        corrected_markup = InlineKeyboardMarkup()
        corrected_markup.add(InlineKeyboardButton(
            f"✅ Approve (+{amount:,} MMK)",
            callback_data=f"approve_topup_{chat_id}_{amount}_{corrected_id}"))
        corrected_markup.add(InlineKeyboardButton(
            "❌ Reject", callback_data=f"reject_topup_{corrected_id}"))
        rewrite_admin_alerts(admin_messages, corrected_caption,
                             corrected_markup, slip_id=corrected_id)
        update_slip_admin_alert(corrected_id, admin_messages, corrected_caption)
        admin_alert_text = corrected_caption
        slip_id = corrected_id
    if recorded.get("duplicate_of_existing"):
        retire_admin_alerts(admin_messages, admin_alert_text,
            "⚠️ <b>ALREADY PROCESSED — ဤ Alert ကို မသုံးပါနှင့်။</b>", slip_id=slip_id)
        return jsonify({"success": False, "error": "duplicate_of_existing",
            "message": DUPLICATE_PENDING_MESSAGE, "slip_id": recorded.get("id"),
            "status": recorded.get("status"), "amount": recorded.get("amount")}), 400
    if recorded.get("duplicate_pending"):
        retire_admin_alerts(admin_messages, admin_alert_text,
            "⚠️ <b>DUPLICATE — မူရင်း Slip ကို စစ်ဆေးနေပါသည်။ ဤ Alert ကို မသုံးပါနှင့်။</b>", slip_id=slip_id)
        # Bot Update #33 race backstop: another intake recorded the
        # same customer's slip between the guard check and this record.
        return jsonify({
            "success": False,
            "error": "duplicate_pending",
            "message": DUPLICATE_PENDING_MESSAGE,
            "slip_id": recorded.get("id"),
            "status": "PENDING",
            "amount": recorded.get("amount"),
        }), 400
    from bot_app.services.slips import try_fast_path_approve
    _fast = try_fast_path_approve(slip_id)
    _fast_ok = bool(_fast and _fast.get("success"))
    result = {
        "success": True,
        "slip_id": slip_id,
        "status": "APPROVED" if _fast_ok else "PENDING",
        "amount": amount,
        "method": method,
        "ocr_amount": ocr_amount,
        "unverified": unverified,
        "amount_corrected": amount_status == "ocr" and ocr_amount != selected_amount,
        "message": "ပြေစာ လက်ခံရရှိပြီးဖြစ်ပါသည်ခင်ဗျာ။ Admin မှ မကြာမီ စစ်ဆေးအတည်ပြုပေးပါမည်။",
    }
    if idem:
        _idem_store(f"app_topup:{chat_id}:{idem}", result)
    return jsonify(result)


@app_bp.route("/topups", methods=["GET"])
def app_topups():
    """The linked user's own top-up slips with review status."""
    if _rate_limited(_client_bucket("topups"), 60, memory_only=True):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    slips = load_all_slips()
    mine = [s for s in slips.values() if str(s.get("chat_id")) == str(chat_id)]
    mine.sort(key=lambda s: str(s.get("created_at") or ""), reverse=True)
    out = [{
        "slip_id": s.get("id"),
        "amount": s.get("amount"),
        "status": s.get("status"),
        "method": s.get("method"),
        "created_at": s.get("created_at"),
        "reviewed_at": s.get("reviewed_at"),
        "review_reason": s.get("review_reason"),
    } for s in mine[:20]]
    return jsonify({"topups": out})


# --- buy-flow guards (audit Bot Update #31) --------------------------------
_IDEMPOTENCY_TTL_S = 24 * 3600  # cached buy results live one day


def _lock_status(lock):
    """Shared ``redis_set_nx`` outcome for money-moving locks (audit H9).

    Returns ``"ok"`` when the lock is held (``True``) or when there is
    no KV backend to lock against (dev/tests: ``kv_configured()`` is
    False, single process, locks degrade to best-effort); ``"busy"``
    when another request holds it (``False``); ``"unavailable"`` when
    the lock service itself is down in a KV-configured environment
    (``None``) — the caller must then fail closed (503) rather than
    proceed unlocked.
    """
    if lock is False:
        return "busy"
    if lock is None and kv_configured():
        return "unavailable"
    return "ok"


def _unique_order_id():
    """Plan order id ``PD-`` + 6 random alphanumerics (owner
    2026-12-22), colliding with no existing order or recorded sale."""
    try:
        taken = set(load_orders().keys())
    except Exception:
        taken = set()
    try:
        taken |= {str(s.get("order_id")) for s in load_sales_history()}
    except Exception:
        pass
    from bot_app.services.ids import plan_order_id
    return plan_order_id(taken)


def _idem_record(result, plan_code, server_num, amount):
    """Wrap a buy result for the idempotency cache (audit M11).

    The cached record carries the plan/server/amount it was bought
    with plus an expiry, so a replay is honoured ONLY for the exact
    same purchase; the ``_idem_*`` fields are stripped before the
    record is ever sent back to the client.
    """
    record = dict(result)
    record["_idem_plan_code"] = plan_code
    record["_idem_server"] = str(server_num)
    record["_idem_amount"] = amount
    record["_idem_expires_at"] = int(time.time()) + _IDEMPOTENCY_TTL_S
    return record


def _idem_replay(prior, plan_code, server_num, amount):
    """The cached result for a replayed idempotency key, or None.

    Returns the stored response (with the ``_idem_*`` bookkeeping
    stripped) only when the cached purchase is the exact same
    plan/server/amount and has not expired; anything else is a fresh
    purchase, never a replay of the old key (audit M11).
    """
    if not isinstance(prior, dict) or prior.get("status") != "ok":
        return None
    expires_at = prior.get("_idem_expires_at")
    try:
        expired = expires_at is None or int(time.time()) > int(expires_at)
    except (TypeError, ValueError):
        expired = True
    if expired:
        return None
    if (prior.get("_idem_plan_code") != plan_code
            or str(prior.get("_idem_server")) != str(server_num)
            or (prior.get("_idem_amount") is not None
                and prior.get("_idem_amount") != amount)):
        return None
    return {k: v for k, v in prior.items() if not k.startswith("_idem_")}


@app_bp.route("/buy", methods=["POST"])
def app_buy():
    return _run_idempotent(
        "app_buy", "purchase_in_progress", {}, _app_buy_impl)


def _app_buy_impl():
    """Buy a plan with the wallet; returns the new key for instant saving."""
    if _rate_limited(_client_bucket("buy"), 30):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    body = request.get_json(silent=True) or {}
    plan_code = str(body.get("plan_code") or "").strip().lower()
    server_num = str(body.get("server") or body.get("server_id") or "1").strip()
    renew_key_id = body.get("renew_key_id")
    if isinstance(renew_key_id, str):
        renew_key_id = renew_key_id.strip() or None
    elif not renew_key_id:
        renew_key_id = None
    # Bot Update #52: shipped App sends action:"buy" for Create-new
    # without renew_key_id; honour it as explicit create-new instead
    # of returning status:"choose" (which the App showed as fake
    # success). No action at all keeps the choose contract.
    if renew_key_id is None and str(body.get("action") or "").strip().lower() == "buy":
        renew_key_id = "new"
    idem = str(body.get("idempotency_key") or "").strip()
    if not idem or len(idem) > 64:
        return jsonify({"error": "idempotency_key required"}), 400

    from bot_app.services.settings import maintenance_block_message
    _maint_msg = maintenance_block_message(chat_id)
    if _maint_msg:
        return jsonify({"error": "maintenance", "message": _maint_msg}), 503
    plan = PLANS.get(plan_code)
    if not plan:
        return jsonify({"error": "unknown_plan"}), 404
    if plan.get("manual"):
        return jsonify({
            "error": "manual_plan",
            "message": "ဤ Plan ကို Admin မှတစ်ဆင့် သီးသန့် ဆောင်ရွက်ပေးပါသည်။ Customer Service သို့ ဆက်သွယ်ပါ။",
        }), 400
    # Bot Update #49: every normal plan can renew its own key;
    # manual/HMA plans (already rejected above / filtered from PLANS)
    # never can.
    if renew_key_id is not None and not is_renewable_plan(plan_code, plan):
        return jsonify({
            "error": "invalid_renewal",
            "message": "Renewal is not available for this plan.",
        }), 400
    # M6: the server must be one of the configured servers — an
    # unknown id must never reach provisioning or the sale records.
    _buy_servers = get_enabled_servers()
    if server_num not in {str(s.get("id")) for s in _buy_servers}:
        return jsonify({
            "error": "unknown_server",
            "message": "The selected server is not available.",
        }), 400

    amount = int(plan["price"])
    # Confirm-price guard (parity with Bot confirm screen): when the
    # client sends the price its confirm dialog showed, a price change
    # since then must re-confirm, never silently debit the new price.
    _expected = body.get("expected_amount")
    if _expected is not None:
        try:
            _expected = int(_expected)
        except (TypeError, ValueError):
            _expected = -1
        if _expected != amount:
            return jsonify({
                "error": "price_changed",
                "expected_amount": _expected,
                "current_amount": amount,
                "message": "ဈေးနှုန်း ပြောင်းသွားပါပြီ — ပြန်ရွေးပေးပါ။",
            }), 409
    # Idempotent replay: a retried request returns the original result,
    # but ONLY when it is the exact same purchase (audit M11).
    replay = _idem_replay(redis_get(f"app_buy:{chat_id}:{idem}"),
                          plan_code, server_num, amount)
    if replay is not None:
        return jsonify(replay)

    lock = redis_set_nx(f"app_buy_lock:{chat_id}", 120)
    lock_status = _lock_status(lock)
    if lock_status == "busy":
        return jsonify({"error": "purchase_in_progress"}), 409
    if lock_status == "unavailable":
        return jsonify({
            "error": "service_unavailable",
            "message": "Service is temporarily unavailable — please try again.",
        }), 503
    stock_lock = None
    try:
        is_admin = _is_admin(chat_id)
        # Owner rule (2026-12-05): bonus pays for NEW keys only — never
        # renewals. A renewal is paid from the main wallet alone, so the
        # balance check uses the main balance, not the bonus-topped total.
        is_renewal = bool(renew_key_id and str(renew_key_id) != "new")
        balance = get_user_balance(chat_id)
        if not is_admin and is_renewal:
            main_bal, _, _ = get_user_balance_breakdown(chat_id)
            if main_bal < amount:
                return jsonify({
                    "error": "insufficient_balance",
                    "balance": main_bal,
                    "required": amount,
                    "message": "လက်ကျန်ငွေ မလုံလောက်ပါ။ Bonus ငွေဖြင့် Renew လုပ်၍ မရပါ။",
                }), 402
        elif not is_admin and balance < amount:
            return jsonify({
                "error": "insufficient_balance",
                "balance": balance,
                "required": amount,
                "message": "လက်ကျန်ငွေ မလုံလောက်ပါ။ ငွေအရင်ဖြည့်ပေးပါ။",
            }), 402

        # H2: per-server stock lock — acquired BEFORE the stock check
        # and held until AFTER the sale is recorded, so two customers
        # can never both pass the cap check on the same server.
        # Admins neither check nor record stock, so they skip it.
        if not is_admin:
            stock_lock = redis_set_nx(f"stock_lock:{server_num}", 120)
            stock_status = _lock_status(stock_lock)
            if stock_status == "busy":
                return jsonify({
                    "error": "server_busy",
                    "message": "Server is busy — please try again in a moment.",
                }), 409
            if stock_status == "unavailable":
                return jsonify({
                    "error": "service_unavailable",
                    "message": "Service is temporarily unavailable — please try again.",
                }), 503

        # Monthly stock cap (Bot Update #25): capped servers refuse the
        # sale before any money moves; admins are exempt.
        if not is_admin and not stock_available(server_num, plan):
            return jsonify({
                "error": "server_stock_out",
                "message": stock_out_message(server_num),
            }), 400

        main_bal, bonus_bal, _total = get_user_balance_breakdown(chat_id)
        # Renewals never spend bonus, so the bonus-server restriction
        # does not apply to them (owner rule 2026-12-05).
        if bonus_bal > 0 and not is_admin and not is_renewal and server_num != "1":
            return jsonify({
                "error": "redeem_credit_server",
                "message": f"Redeem/Bonus လက်ကျန်ငွေ ပါရှိသဖြင့် {get_server_label('1')} မှသာ ဝယ်ယူနိုင်ပါသည်။",
            }), 400

        # Bot Update #49: same-plan owners choose — renew an existing
        # key (before expiry, incl. expiry day) or mint a new one.
        if is_renewable_plan(plan_code, plan) and renew_key_id is None:
            try:
                existing = get_user_plan_keys(chat_id, server_num,
                                              plan_code, plan)
            except Exception:
                existing = []
            if existing:
                return jsonify({
                    "status": "choose",
                    "keys": [{"id": str(k.get("id")),
                              "name": str(k.get("name") or ""),
                              "server": str(k.get("server") or server_num),
                              "expire_date": k.get("expire_date")}
                             for k in existing],
                })

        # C1/#49: a renewal must name one of the CALLER's own same-plan,
        # not-yet-expired keys on this server — never another
        # customer's key, never a different plan's key. Verified
        # before any money moves; fails closed.
        if renew_key_id and str(renew_key_id) != "new":
            try:
                owned_keys = get_user_plan_keys(chat_id, server_num,
                                                plan_code, plan)
            except Exception:
                owned_keys = []
            _owned_match = next((k for k in owned_keys
                                 if str(k.get("id")) == str(renew_key_id)),
                                None)
            _expected_expiry = (_owned_match or {}).get("expire_date")
            if str(renew_key_id) not in [str(k.get("id"))
                                         for k in owned_keys]:
                return jsonify({
                    "error": "renew_key_not_found",
                    "message": "The key to renew was not found among your "
                               "active keys for this plan on this server.",
                }), 404

        order_id = _unique_order_id()
        try:
            _deduction = update_user_balance_detailed(
                chat_id, -amount, allow_bonus=(is_admin or not is_renewal))
            new_bal, used_bonus_days = _deduction["new_balance"], _deduction["bonus_days"]
        except RuntimeError as exc:
            if str(exc) in ("insufficient_main_balance", "insufficient_balance"):
                return jsonify({
                    "error": "insufficient_balance",
                    "message": "လက်ကျန်ငွေ မလုံလောက်ပါ။ Bonus ငွေဖြင့် Renew လုပ်၍ မရပါ။",
                }), 402
            if str(exc) == "wallet_unavailable":
                return jsonify({
                    "error": "wallet_unavailable",
                    "message": "Wallet service is temporarily unavailable — "
                               "please try again. No money was charged.",
                }), 503
            raise
        try:
            profile = get_user_profile(chat_id) or {}
        except Exception:
            profile = {}
        user_name = (profile.get("full_name") or "Customer").strip()
        apply_days = None if is_admin else used_bonus_days

        try:
            if renew_key_id and str(renew_key_id) != "new":
                vpn_key, key_name, expire_date = renew_specific_key(
                    server_num, str(renew_key_id), plan.get("bytes") or 0,
                    months_count=1, custom_days=apply_days, order_id=order_id,
                    expected_expiry=locals().get("_expected_expiry"))
            else:
                vpn_key, key_name, expire_date = create_outline_key(
                    server_num, user_name, plan_info=plan, target_chat_id=chat_id,
                    months_count=1, custom_days=apply_days, is_giveaway=False,
                    order_id=order_id)
        except Exception:
            # Post-debit failure -> refund path below (audit 2026-12-28).
            vpn_key = None

        if not vpn_key:
            try:
                refund_deduction(chat_id, _deduction)  # exact main+bonus refund
            except RuntimeError as exc:
                if str(exc) == "wallet_unavailable":
                    # Key was NOT minted, but the refund could not be
                    # completed either — say so plainly so the owner can
                    # refund by hand instead of the customer being told
                    # the money is back when it is not.
                    return jsonify({
                        "error": "key_creation_failed",
                        "message": "ဆာဗာလိုင်းမရသဖြင့် မဆောင်ရွက်နိုင်ပါ။ ငွေပြန်အမ်းခြင်း မအောင်မြင်ပါ — Support သို့ ဆက်သွယ်ပေးပါ။",
                    }), 502
                raise
            return jsonify({
                "error": "key_creation_failed",
                "message": "ဆာဗာလိုင်းမရသဖြင့် မဆောင်ရွက်နိုင်ပါ။ ငွေအား ပြန်လည်ထည့်သွင်းပေးထားပါသည်။",
            }), 502

        # Key minted + paid: record writes are best-effort so a failure
        # here never 500s away a delivered key (audit 2026-12-28).
        for _record in (
            lambda: save_sale_transaction(server_num, chat_id, plan_code, plan["name"], 1,
                                          amount, order_id=order_id,
                                          is_renewal=is_renewal),
            lambda: None if is_admin else record_stock_sale(server_num, plan),
            lambda: save_user_purchase_record(
                chat_id=chat_id, order_id=order_id, plan_name=plan["name"],
                disp_gb=plan["data"], months_count=1, price_str=f"{amount:,} Ks",
                server_num=server_num, expire_date=expire_date, vpn_key=vpn_key,
                plan_code=plan_code, is_renewal=is_renewal),
            lambda: save_key_mapping(user_name.strip().lower(), chat_id),
        ):
            try:
                _record()
            except Exception:
                pass

        # Bot Update #52: full key/balance fields so the App need not
        # guess (stale split, used=0, missing serverKeyId).
        _entry = None
        try:
            _parsed = parse_ss_key(vpn_key)
            if _parsed:
                _entry = _find_key_by_password(_parsed["password"], _parsed["host"])
        except Exception:
            _entry = None
        _main, _bonus, _total_bal = get_user_balance_breakdown(chat_id)
        result = {
            "status": "ok",
            "order_id": order_id,
            "access_key": vpn_key,
            "key_name": key_name,
            "expire_date": expire_date,
            "plan_name": plan["name"],
            "plan_code": plan_code,
            "server": server_num,
            "server_id": server_num,
            "server_label": get_server_label(server_num),
            "key_id": str((_entry or {}).get("key_id")
                          or (renew_key_id if is_renewal else "") or ""),
            "data_limit_bytes": (_entry or {}).get("limit_bytes")
                                if _entry else plan.get("bytes"),
            "data_used_bytes": (_live_used_bytes(server_num, str(renew_key_id)) if is_renewal else 0),
            "is_renewal": is_renewal,
            **purchase_type_fields(is_renewal=is_renewal),
            "new_balance": new_bal,
            "balance_main_ks": _main,
            "balance_bonus_ks": _bonus,
            "balance_total_ks": _total_bal,
        }
        _idem_store(f"app_buy:{chat_id}:{idem}",
                    _idem_record(result, plan_code, server_num, amount))
        _type_label = purchase_type_fields(
            is_renewal=is_renewal)["purchase_label"]
        push_app_notification(
            chat_id, "purchase",
            f"{'Renew လုပ်မှု' if is_renewal else 'ဝယ်ယူမှု'} အောင်မြင်ပါပြီ 🎉",
            f"{_type_label} · {plan['name']} · {order_id} · Expire {expire_date}")
        # Mirror the bot purchase: deliver the key in Telegram too.
        try:
            _bot.send_message(
                chat_id,
                f"🎉 <b>{'Renew လုပ်မှု' if is_renewal else 'ဝယ်ယူမှု'} အောင်မြင်ပါသည်ခင်ဗျာ!</b>\n\n"
                f"🏷️ <b>အမျိုးအစား:</b> {_type_label}\n\n"
                f"🧾 <b>Order ID:</b> <code>{order_id}</code>\n\n"
                f"🛍️ <b>Plan:</b> {plan['name']} ({plan['data']})\n\n"
                f"📡 <b>Server:</b> {get_server_label(server_num)}\n\n"
                f"⏰ <b>သက်တမ်းကုန်ဆုံးရက်:</b> {expire_date}\n\n"
                f"🔑 <b>လူကြီးမင်း၏ VPN Key:</b>\n\n<code>{vpn_key}</code>",
                parse_mode="HTML", reply_markup=get_key_delivery_markup(vpn_key))
        except Exception:
            pass
        # Admin sale alert, mirroring the bot and Mini App purchase alerts
        # (this was missing: app purchases never reached the admins).
        for aid in ADMIN_CHAT_IDS:
            try:
                _bot.send_message(
                    aid,
                    f"<b>{'♻️ H&E VPN App မှ Renew ဝယ်ယူမှု' if is_renewal else '🛍️ H&E VPN App မှ ကီးဝယ်ယူသွားပါပြီ'}</b>\n\n"
                    f"🏷️ အမျိုးအစား: <b>{_type_label}</b>\n"
                    f"🧾 Order ID: <code>{order_id}</code>\n"
                    f"👤 Customer: {html.escape(str(user_name))} (ID: <code>{chat_id}</code>)\n"
                    f"🛍️ Plan: {plan['name']}\n"
                    f"📡 Server: {get_server_label(server_num)}\n"
                    f"💵 ရရှိငွေ: {amount:,} MMK\n"
                    f"⏰ သက်တမ်း: {expire_date} ({f'Redeem ငွေဖြင့် {apply_days} ရက်' if apply_days else '၁လစာ'})",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        return jsonify(result)
    finally:
        if stock_lock is True:
            redis_delete(f"stock_lock:{server_num}")
        if lock is True:
            redis_delete(f"app_buy_lock:{chat_id}")


@app_bp.route("/points/claim", methods=["POST"])
def app_points_claim():
    """Daily-points claim; identical rules to the bot's Claim button."""
    if _rate_limited(_client_bucket("points_claim"), 30):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    try:
        from bot_app.config import points_enabled
        if not points_enabled():
            return jsonify({"ok": False, "error": "disabled"}), 400
    except Exception:
        pass
    return jsonify(try_claim(chat_id))


@app_bp.route("/points/redeem", methods=["POST"])
def app_points_redeem():
    return _run_idempotent(
        "app_redeem", "redeem_in_progress", {"ok": False},
        _app_points_redeem_impl)


def _app_points_redeem_impl():
    """Redeem points for a Starter key on the customer's chosen server.

    Mirrors ``handlers/points.py``: deduct via ``redeem_starter`` (gate:
    topped up at least once + balance >= cost), mint on the chosen
    server (``server_id``/``server`` in the body, default Server 1) with
    30-day validity, refund via ``refund_starter`` if minting fails, save
    the purchase record + key mapping, DM the key, and return it so the
    app can save it straight into My Keys.
    """
    if _rate_limited(_client_bucket("points_redeem"), 10):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    from bot_app.services.settings import maintenance_block_message
    _maint_msg = maintenance_block_message(chat_id)
    if _maint_msg:
        return jsonify({"ok": False, "error": "maintenance",
                        "message": _maint_msg}), 503
    try:
        from bot_app.config import points_enabled
        if not points_enabled():
            return jsonify({"ok": False, "error": "disabled"}), 400
    except Exception:
        pass

    body = request.get_json(silent=True) or {}
    # Bot Update #52: validate server BEFORE deducting points; an
    # unknown server must never silently fall back to SG-1.
    server_id = str(body.get("server_id") or body.get("server") or "1").strip()
    if server_id not in {str(s.get("id")) for s in get_enabled_servers()}:
        return jsonify({"ok": False, "error": "unknown_server",
                        "message": "The selected server is not available."}), 400
    idem = str(body.get("idempotency_key") or "").strip()
    if len(idem) > 64:
        return jsonify({"ok": False, "error": "idempotency_key too long"}), 400
    if idem:
        prior = redis_get(f"app_redeem:{chat_id}:{idem}")
        if isinstance(prior, dict) and prior.get("status") == "ok":
            return jsonify(prior)
    plan = PLANS.get("starter") or {
        "name": "Starter Plan", "data": "25 GB", "bytes": 25 * 1000 ** 3}
    # Stock cap applies to points keys too (JP/US 2,500 GB/month),
    # checked under the per-server stock lock like /buy.
    stock_lock = None
    if not _is_admin(chat_id):
        stock_lock = redis_set_nx(f"stock_lock:{server_id}", 120)
        stock_status = _lock_status(stock_lock)
        if stock_status == "busy":
            return jsonify({"ok": False, "error": "server_busy",
                            "message": "Server is busy — please try again in a moment."}), 409
        if stock_status == "unavailable":
            return jsonify({"ok": False, "error": "service_unavailable",
                            "message": "Service is temporarily unavailable — please try again."}), 503
        if not stock_available(server_id, plan):
            if stock_lock is True:
                redis_delete(f"stock_lock:{server_id}")
            return jsonify({"ok": False, "error": "server_stock_out",
                            "message": stock_out_message(server_id)}), 400
    lock = redis_set_nx(f"app_redeem_lock:{chat_id}", 120)
    lock_status = _lock_status(lock)
    if lock_status != "ok":
        if stock_lock is True:
            redis_delete(f"stock_lock:{server_id}")
        if lock_status == "busy":
            return jsonify({"error": "redeem_in_progress"}), 409
        return jsonify({
            "error": "service_unavailable",
            "message": "Service is temporarily unavailable — please try again.",
        }), 503
    try:
        res = redeem_starter(chat_id)
        if not res.get("ok"):
            messages = {
                "needs_topup": "လဲယူရန် အနည်းဆုံး တစ်ကြိမ် ငွေဖြည့်ဖူးရန် လိုအပ်ပါသည်။",
                "insufficient_points": "Points မလုံလောက်ပါ။",
            }
            return jsonify({
                "ok": False,
                "error": res.get("error") or "cannot_redeem",
                "message": messages.get(res.get("error"), "လဲယူ၍ မရနိုင်သေးပါ။"),
                "points": res.get("points", 0),
            }), 400

        order_id = "PTS-" + "".join(
            _random.choices(_string.ascii_uppercase + _string.digits, k=6))
        try:
            profile = get_user_profile(chat_id) or {}
        except Exception:
            profile = {}
        user_name = (profile.get("full_name") or "Customer").strip()
        try:
            vpn_key, key_name, expire_date = create_outline_key(
                server_id, user_name, plan_info=plan, target_chat_id=chat_id,
                custom_days=30, is_giveaway=True, order_id=order_id)
        except Exception:
            vpn_key = key_name = expire_date = None

        if not vpn_key:
            refund = refund_starter(chat_id)
            return jsonify({
                "ok": False,
                "error": "key_creation_failed",
                "message": "ဆာဗာလိုင်းမရသဖြင့် Key ထုတ်မရပါ။ Points ပြန်ထည့်ပေးထားပါသည်။",
                "points": refund.get("new_balance", res.get("new_balance", 0)),
            }), 502

        save_user_purchase_record(
            chat_id=chat_id, order_id=order_id,
            plan_name=f"{plan['name']} (Points Reward)",
            disp_gb=plan.get("data", "25 GB"), months_count=1,
            price_str="0 Ks (Points)", server_num=server_id,
            expire_date=expire_date, vpn_key=vpn_key, plan_code="starter",
            purchase_type="points")
        if not _is_admin(chat_id):
            record_stock_sale(server_id, plan)
        save_key_mapping(user_name.strip().lower(), chat_id)
        push_app_notification(
            chat_id, "points_redeem", "Points လဲယူမှု အောင်မြင်ပါပြီ 🎉",
            f"Starter Plan · {order_id} · Expire {expire_date}")
        try:
            _bot.send_message(
                chat_id,
                f"🎉 <b>Points ဖြင့် Starter Plan လဲယူမှု အောင်မြင်ပါသည်!</b>\n\n"
                f"🧾 <b>Order ID:</b> <code>{order_id}</code>\n\n"
                f"🛍️ <b>Plan:</b> {plan['name']} ({plan.get('data', '25 GB')})\n\n"
                f"📡 <b>Server:</b> {get_server_label(server_id)}\n\n"
                f"⏰ <b>သက်တမ်းကုန်ဆုံးရက်:</b> {expire_date}\n\n"
                f"💎 <b>ကျန်ရှိ Points:</b> {res.get('new_balance', 0):,}\n\n"
                f"🔑 <b>လူကြီးမင်း၏ VPN Key:</b>\n\n<code>{vpn_key}</code>",
                parse_mode="HTML", reply_markup=get_key_delivery_markup(vpn_key))
        except Exception:
            pass
        result = {
            "status": "ok",
            "order_id": order_id,
            "access_key": vpn_key,
            "key_name": key_name,
            "expire_date": expire_date,
            "plan_name": plan["name"],
            "plan_code": "starter",
            "server": server_id,
            "server_id": server_id,
            "server_label": get_server_label(server_id),
            "points": res.get("new_balance", 0),
            "new_points": res.get("new_balance", 0),
        }
        if idem:
            _idem_store(f"app_redeem:{chat_id}:{idem}", result)
        return jsonify(result)
    finally:
        if stock_lock is True:
            redis_delete(f"stock_lock:{server_id}")
        if lock is True:
            redis_delete(f"app_redeem_lock:{chat_id}")


@app_bp.route("/keys/replace", methods=["POST"])
def app_key_replace():
    """Key replacement request to the admin queue (as in the Mini App)."""
    if _rate_limited(_client_bucket("key_replace"), 10):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    # Maintenance blocks replacement requests too (a replacement mints
    # a new key) — same rule as buy/renew/points/promo.
    from bot_app.services.settings import maintenance_block_message
    _maint_msg = maintenance_block_message(chat_id)
    if _maint_msg:
        return jsonify({"success": False, "error": "maintenance",
                        "message": _maint_msg}), 503
    body = request.get_json(silent=True) or {}
    order_id = str(body.get("order_id") or "").strip()
    if not order_id:
        return jsonify({"success": False, "error": "order_id required"}), 400

    matched = None
    for rec in get_user_combined_purchase_records(chat_id):
        if str(rec.get("order_id") or "") == order_id:
            matched = rec
            break
    if not matched:
        return jsonify({"success": False, "error": "VPN key record not found"}), 404

    exp_dt = _parse_expiry_from_name(str(matched.get("expire_date") or ""))
    if exp_dt and exp_dt.date() < _mm_now().date():
        return jsonify({
            "success": False,
            "error": "expired",
            "message": "သက်တမ်းကုန်ဆုံးသွားသော Key အား လဲလှယ်၍ မရနိုင်ပါ။ Plan အသစ် ဝယ်ယူပေးပါရန်။",
        }), 400

    # Build the SAME actionable admin message the bot's own replacement
    # flow sends (handlers/menu.py): one button per target server, whose
    # callback (handlers/keys.py) deletes the old key and mints the
    # replacement with the same remaining data + expiry. A plain text
    # message left the admin with no way to complete the request.
    alert_text = (
        f"♻️ <b>KEY REPLACEMENT REQUEST</b> (H&E VPN App)\n\n"
        f"👤 <b>Customer ID:</b> <code>{chat_id}</code>\n"
        f"🧾 <b>Order ID:</b> <code>{matched.get('order_id')}</code>\n"
        f"📡 <b>Server:</b> Server {matched.get('server')}\n"
        f"⏰ <b>Expiry:</b> {matched.get('expire_date')}\n"
        f"🔑 <b>Key:</b> <code>{matched.get('vpn_key')}</code>"
    )
    markup = None
    entry = None
    exp_str = str(matched.get("expire_date") or "")
    parsed_key = parse_ss_key(str(matched.get("vpn_key") or ""))
    if parsed_key:
        entry = _find_key_by_password(parsed_key["password"], parsed_key["host"])
    if entry is not None:
        try:
            old_server_num = str(entry.get("server") or matched.get("server") or "1")
            key_id = str(entry.get("key_id") or "")
            exp_dt = _parse_registry_expiry(entry)
            exp_str = exp_dt.strftime("%d.%m.%Y") if exp_dt else str(matched.get("expire_date") or "")
            limit = entry.get("limit_bytes")
            # Bot Update #52: no limit = unlimited, never a fake 500 GB.
            total_gb = (int(limit) / 1_000_000_000) if limit else None
            used = _live_used_bytes(old_server_num, key_id)
            used_gb = (used / 1_000_000_000) if used is not None else 0
            rem_gb = (max(0, round(total_gb - used_gb, 2))
                      if total_gb is not None else float("inf"))
            try:
                profile = get_user_profile(chat_id) or {}
            except Exception:
                profile = {}
            buyer = profile.get("full_name") or "Customer"
            alert_text = (
                f"♻️ <b>KEY REPLACEMENT REQUEST</b> (H&E VPN App)\n\n"
                f"👤 ဝယ်ယူသူ: {html.escape(str(buyer))}\n"
                f"🆔 Chat ID: <code>{chat_id}</code>\n"
                f"📡 Server: Server {old_server_num}\n"
                f"🔑 Key အဟောင်း: {html.escape(str(entry.get('name') or ''))}\n"
                f"🧰 ကျန်ရှိ Data: <b>{'∞' if total_gb is None else rem_gb} GB</b> / {'∞' if total_gb is None else total_gb} GB\n"
                f"⏰ သက်တမ်းကုန်ရက်: <b>{exp_str}</b>"
            )
            markup = InlineKeyboardMarkup()
            for srv in get_configured_servers():
                sid = str(srv.get("id"))
                markup.add(InlineKeyboardButton(
                    f"📡 {get_server_label(sid)} သို့",
                    callback_data=f"replace_srv{sid}_{old_server_num}_{key_id}_{chat_id}_{rem_gb}_{exp_str}"))
            markup.row(InlineKeyboardButton(
                "❌ Reject", callback_data=f"replace_reject_{chat_id}_{key_id}"))
        except Exception:
            markup = None

    # H10: the replacement callback carries this expiry verbatim as the
    # new key's custom_expire_date — if no expiry parses from the old
    # key, refuse instead of passing a non-date string (e.g. "မသိရှိပါ")
    # through, which would mint a key the expiry sweep can never delete.
    if _parse_expiry_from_name(exp_str) is None:
        return jsonify({
            "success": False,
            "error": "unknown_expiry",
            "message": "Key ၏ သက်တမ်းကုန်ဆုံးရက် မသိရှိပါသဖြင့် လဲလှယ်၍ မရနိုင်ပါ။ Support သို့ ဆက်သွယ်ပေးပါ။",
        }), 400

    for aid in ADMIN_CHAT_IDS:
        try:
            _bot.send_message(aid, alert_text, parse_mode="HTML",
                              reply_markup=markup)
        except Exception:
            pass
    return jsonify({
        "success": True,
        "message": "Key အစားထိုး လဲလှယ်ရန် Admin ထံ တောင်းဆိုမှု ပို့ဆောင်ပြီးပါပြီခင်ဗျာ။",
    })


# --- Auto Renew toggle (App side; execution in services.lifecycle) --------
# Same per-key opt-in the Bot exposes (🔁 Auto Renew), shared backend
# state: toggling in the App shows in the Bot and vice versa. Only
# eligible keys are listed — normal paid renewable plans; points /
# giveaway / manual-HMA / no-expiry / expired keys are absent (the
# lifecycle scan already excludes giveaway/no-expiry/expired, and
# points keys identify as plan_code None). Off-server keys are listed
# with server_enabled false: enabling is refused, disabling always
# works.

def _auto_renew_eligible_keys(chat_id):
    from bot_app.services.lifecycle import scan_customer_keys
    from bot_app.services.outline import is_renewable_plan

    out = []
    for item in scan_customer_keys(chat_id, include_usage=False):
        plan = PLANS.get(item.get("plan_code") or "")
        if not plan or not is_renewable_plan(item.get("plan_code"), plan):
            continue
        out.append((item, plan))
    return out


@app_bp.route("/auto-renew", methods=["GET"])
def app_auto_renew_list():
    if _rate_limited(_client_bucket("auto_renew_list"), 60, memory_only=True):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    from bot_app.services.lifecycle import load_auto_renew

    # One KV load for the whole list (was one load per key).
    toggles = load_auto_renew().get(str(chat_id)) or {}
    keys = []
    for item, plan in _auto_renew_eligible_keys(chat_id):
        keys.append({
            "server_id": str(item["server"]),
            "key_id": str(item["key_id"]),
            "server_label": get_server_label(item["server"]),
            "plan_code": item["plan_code"],
            "plan_name": str(plan.get("name") or "").replace(" Plan", ""),
            "price_ks": int(plan.get("price") or 0),
            "expire_date": item["expire_date"],
            "days_left": item["days_left"],
            "enabled": bool((toggles.get(
                f"{item['server']}:{item['key_id']}") or {}).get("enabled")),
            "server_enabled": bool(item.get("server_enabled")),
        })
    return jsonify({"keys": keys})


@app_bp.route("/auto-renew", methods=["POST"])
def app_auto_renew_toggle():
    if _rate_limited(_client_bucket("auto_renew_toggle"), 30):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    body = request.get_json(silent=True) or {}
    server_id = str(body.get("server_id") or "").strip()
    key_id = str(body.get("key_id") or "").strip()
    enabled = body.get("enabled")
    if not server_id or not key_id or not isinstance(enabled, bool):
        return jsonify({"error": "invalid_request"}), 400

    # Ownership + same-plan re-validated against the live scan, so a
    # forged body cannot toggle someone else's key (same rule as the
    # Bot toggle handler).
    from bot_app.services.lifecycle import scan_customer_keys, set_auto_renew
    from bot_app.services.outline import is_renewable_plan

    item = next(
        (k for k in scan_customer_keys(chat_id, include_usage=False)
         if str(k["server"]) == server_id and str(k["key_id"]) == key_id),
        None)
    if item is None:
        return jsonify({"error": "key_not_found"}), 404
    plan = PLANS.get(item.get("plan_code") or "")
    if not plan or not is_renewable_plan(item.get("plan_code"), plan):
        return jsonify({"error": "plan_not_renewable"}), 400
    if enabled and not item.get("server_enabled"):
        return jsonify({"error": "server_off"}), 400

    set_auto_renew(chat_id, server_id, key_id, item["plan_code"], enabled,
                   expire_date=item["expire_date"])
    return jsonify({
        "success": True,
        "server_id": server_id,
        "key_id": key_id,
        "enabled": enabled,
        "plan_code": item["plan_code"],
        "price_ks": int(plan.get("price") or 0),
        "expire_date": item["expire_date"],
    })


@app_bp.route("/notifications", methods=["GET"])
def app_notifications():
    if _rate_limited(_client_bucket("notifications"), 60, memory_only=True):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    items, unread = list_app_notifications(chat_id)
    return jsonify({"notifications": items, "unread": unread})


@app_bp.route("/notifications/read", methods=["POST"])
def app_notifications_read():
    if _rate_limited(_client_bucket("notifications_read"), 60):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    mark_app_notifications_read(chat_id)
    return jsonify({"success": True})


# --- Support Chat -------------------------------------------------------------
# Customer side: the in-app chat screen (bearer-token auth, same as the
# rest of /api/app). Agent side: the Muse support agent (secret header).

def _support_display_name(chat_id) -> str:
    try:
        from bot_app.services.profiles import load_all_profiles
        profile = (load_all_profiles() or {}).get(str(chat_id)) or {}
        name = profile.get("full_name") or profile.get("username") or ""
        return str(name).strip()
    except Exception:
        return ""


@app_bp.route("/support/messages", methods=["GET"])
def app_support_messages():
    if _rate_limited(_client_bucket("support_messages"), 60, memory_only=True):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    from bot_app.services.support_chat import agent_typing, load_thread
    return jsonify({"messages": load_thread(chat_id),
                    "agent_typing": agent_typing(chat_id)})


@app_bp.route("/support/send", methods=["POST"])
def app_support_send():
    if _rate_limited(_client_bucket("support_send"), 30):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "empty_message"}), 400
    if len(text) > 1000:
        return jsonify({"error": "message_too_long"}), 400
    from bot_app.services.support_chat import customer_say
    name = _support_display_name(chat_id) or f"User {chat_id}"
    try:
        msg = customer_say(chat_id, name, text)
    except RuntimeError:
        return jsonify({"error": "service_unavailable"}), 503
    return jsonify({"success": True, "message": msg})


@app_bp.route("/support/clear", methods=["POST"])
def app_support_clear():
    if _rate_limited(_client_bucket("support_clear"), 10):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    from bot_app.services.support_chat import clear_thread
    clear_thread(chat_id)
    return jsonify({"success": True})


@app_bp.route("/support/send-photo", methods=["POST"])
def app_support_send_photo():
    if _rate_limited(_client_bucket("support_send_photo"), 10):
        return _rate_limit_response()
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    caption = str(data.get("caption") or "").strip()
    if len(caption) > 1000:
        return jsonify({"error": "message_too_long"}), 400
    try:
        image = base64.b64decode(str(data.get("image_b64") or ""), validate=True)
    except Exception:
        return jsonify({"error": "bad_image"}), 400
    if not image or len(image) > 3_500_000:
        return jsonify({"error": "bad_image"}), 400
    from bot_app.services.support_chat import customer_say_photo
    name = _support_display_name(chat_id) or f"User {chat_id}"
    try:
        msg = customer_say_photo(chat_id, name, image, caption)
    except RuntimeError:
        return jsonify({"error": "service_unavailable"}), 503
    if msg is None:
        return jsonify({"error": "photo_delivery_failed"}), 502
    return jsonify({"success": True, "message": msg})


def _support_photo_response(file_id):
    from bot_app.services.support_chat import fetch_photo_bytes
    data = fetch_photo_bytes(file_id or "")
    if not data:
        return jsonify({"error": "not_found"}), 404
    return Response(
        data,
        mimetype="image/jpeg",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@app_bp.route("/support/photo", methods=["GET"])
def app_support_photo():
    chat_id = _bearer_chat_id()
    if not chat_id:
        return jsonify({"error": "unauthorized"}), 401
    file_id = (request.args.get("file_id") or "").strip()
    if not file_id:
        return jsonify({"error": "not_found"}), 404
    # M7: a file_id is only servable when it belongs to the CALLER's
    # own support thread — any linked app user could otherwise fetch
    # another customer's support screenshots / slip photos by id.
    from bot_app.services.support_chat import load_thread
    try:
        thread = load_thread(chat_id)
    except Exception:
        thread = []
    if not any(isinstance(m, dict) and m.get("file_id") == file_id
               for m in (thread or [])):
        return jsonify({
            "error": "forbidden",
            "message": "This photo does not belong to your support thread.",
        }), 403
    return _support_photo_response(file_id)


@app_bp.route("/support/agent/photo", methods=["GET"])
def app_support_agent_photo():
    if not _agent_authorized():
        return jsonify({"error": "unauthorized"}), 401
    return _support_photo_response(request.args.get("file_id"))


def _agent_authorized() -> bool:
    secret = os.environ.get("SUPPORT_AGENT_SECRET") or ""
    if not secret:
        return False
    given = request.headers.get("X-Support-Agent-Secret") or ""
    return hmac.compare_digest(given, secret)


def _agent_full_queue_due() -> bool:
    """True when a backup queue read must bypass the pending index.

    The 5-minute backup cron used to download the whole slips blob
    (579 KB measured 2026-12-27) plus every support thread on every
    run, even when nothing waited — the single largest Supabase
    egress driver. It now checks the lightweight agent_pending_index
    first and only loads a full queue when the index says items wait.
    Integrity fallback so a stale index can never hide an item
    forever: ``?full=1`` forces the full read, and one 5-minute slot
    per hour (deterministic, no stored state) always reads full —
    worst case a stale-index item surfaces within the hour, and the
    index is maintained at both queue choke points so staleness is
    only a lost read-modify-write race.
    """
    if request.args.get("full") in ("1", "true", "yes"):
        return True
    return (int(time.time()) // 300) % 12 == 0


@app_bp.route("/support/agent/pending", methods=["GET"])
def app_support_agent_pending():
    if not _agent_authorized():
        return jsonify({"error": "unauthorized"}), 401
    from bot_app.services.agent_pending import read_index
    from bot_app.services.support_chat import owner_present, pending_threads
    idx = read_index()
    if idx is not None and not idx["support"] and not _agent_full_queue_due():
        return jsonify({"owner_present": owner_present(), "threads": [],
                        "source": "index"})
    return jsonify({"owner_present": owner_present(),
                    "threads": pending_threads(), "source": "full"})


@app_bp.route("/support/agent/reply", methods=["POST"])
def app_support_agent_reply():
    if not _agent_authorized():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    chat_id = str(data.get("chat_id") or "").strip()
    text = str(data.get("text") or "").strip()
    if not chat_id or not text:
        return jsonify({"error": "chat_id and text are required"}), 400
    if len(text) > 2000:
        return jsonify({"error": "message_too_long"}), 400
    from bot_app.services.support_chat import agent_reply
    status, msg = agent_reply(chat_id, text,
                              reply_to_ts=data.get("reply_to_ts"),
                              reply_to_id=data.get("reply_to_id"))
    if status == "lock_unavailable":
        # Fail-closed double-reply guard: retry shortly, do not
        # compose a second reply.
        return jsonify({"error": "lock_unavailable"}), 503
    if status == "owner_present":
        return jsonify({"error": "owner_present"}), 409
    if status == "already_answered":
        # Hook + backup both answered the same customer message;
        # the first reply already landed. Caller must not retry.
        return jsonify({"error": "already_answered",
                        "message": msg}), 409
    return jsonify({"success": True, "message": msg})


@app_bp.route("/support/agent/presence", methods=["POST"])
def app_support_agent_presence():
    if not _agent_authorized():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    from bot_app.services.support_chat import set_owner_present
    present = set_owner_present(bool(data.get("present")))
    return jsonify({"success": True, "owner_present": present})


@app_bp.route("/support/agent/typing", methods=["POST"])
def app_support_agent_typing():
    if not _agent_authorized():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    chat_id = str(data.get("chat_id") or "").strip()
    if not chat_id:
        return jsonify({"error": "chat_id is required"}), 400
    from bot_app.services.support_chat import agent_typing, set_agent_typing
    set_agent_typing(chat_id, bool(data.get("typing")))
    return jsonify({"success": True, "agent_typing": agent_typing(chat_id)})


@app_bp.route("/support/agent/escalate", methods=["POST"])
def app_support_agent_escalate():
    if not _agent_authorized():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    chat_id = str(data.get("chat_id") or "").strip()
    summary = str(data.get("summary") or "").strip()
    if not chat_id or not summary:
        return jsonify({"error": "chat_id and summary are required"}), 400
    from bot_app.services.support_chat import escalate
    if not escalate(chat_id, summary):
        return jsonify({"error": "lock_unavailable"}), 503
    return jsonify({"success": True})


@app_bp.route("/support/agent/promo-key", methods=["POST"])
def app_support_agent_promo_key():
    """Bot Update #18: issue the Facebook promo key (agent-only).

    Body: {"chat_id", "code", "name"?}. The code must match the live
    promo code; the service enforces one claim per account and the
    total cap, creates a 10 GB / 5-day key on the first enabled server, named after
    the customer, and returns the ss:// key for the agent to paste
    into the Support Chat thread.
    """
    if not _agent_authorized():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    chat_id = str(data.get("chat_id") or "").strip()
    code = str(data.get("code") or "").strip()
    name = str(data.get("name") or "").strip()
    if not chat_id:
        return jsonify({"error": "chat_id is required"}), 400
    from bot_app.services.promo import PROMO_CODE, claim_promo_key
    if code.upper() != PROMO_CODE:
        return jsonify({"ok": False, "error": "bad_code"}), 400
    res = claim_promo_key(chat_id, fallback_name=name)
    if res.get("ok"):
        return jsonify(res)
    status = {
        "already_claimed": 409,
        "cap_reached": 409,
        "busy": 409,
        "key_creation_failed": 502,
        "no_server_available": 503,
        "maintenance": 503,
    }.get(res.get("error"), 400)
    return jsonify(res), status


# --- slip auto-review agent (Bot Update #19) --------------------------------
# Mirrors the Support Chat presence model: while the owner is present
# he reviews slips himself and the agent stays out (the review
# endpoint refuses with 409); while he is away the agent may approve
# a pending slip through the same review_slip choke point the
# Telegram button and the dashboard use, recorded as "H&E Agent".

@app_bp.route("/agent/pending", methods=["GET"])
def app_agent_pending_combined():
    """Combined lightweight pending check for the agent watcher.

    One tiny index read (slip ids + support chat ids waiting)
    instead of loading both full queues every poll. The woken
    agent still reads the full queues before acting, so this only
    decides whether to wake — never what to approve or reply. The
    backup cron reads the same index first and loads a full queue
    only when items wait (plus an hourly integrity read). First
    call after deploy rebuilds the
    index from the full queues once.
    """
    if not _agent_authorized():
        return jsonify({"error": "unauthorized"}), 401
    from bot_app.services.agent_pending import read_index, store_index
    from bot_app.services.support_chat import owner_present
    idx = read_index()
    if idx is None:
        from bot_app.services.slips import pending_slips_for_agent
        from bot_app.services.support_chat import pending_threads
        slips = {str(s.get("id")): s.get("created_at") or ""
                 for s in pending_slips_for_agent()}
        support = {
            str(t.get("chat_id")): {
                "updated": t.get("updated") or 0,
                "count": len(t.get("messages") or []),
            }
            for t in pending_threads()
        }
        store_index(slips, support)
        idx = {"slips": slips, "support": support}
    return jsonify({
        "owner_present": owner_present(),
        "slips": {
            "count": len(idx["slips"]),
            "pending": [{"id": k, "created_at": v}
                        for k, v in sorted(idx["slips"].items())],
        },
        "support": {
            "count": len(idx["support"]),
            "pending": [{"chat_id": k, **(v if isinstance(v, dict) else {})}
                        for k, v in sorted(idx["support"].items())],
        },
    })


@app_bp.route("/agent/slips/pending", methods=["GET"])
def app_agent_slips_pending():
    if not _agent_authorized():
        return jsonify({"error": "unauthorized"}), 401
    from bot_app.services.agent_pending import read_index
    from bot_app.services.slips import pending_slips_for_agent
    from bot_app.services.support_chat import owner_present
    idx = read_index()
    if idx is not None and not idx["slips"] and not _agent_full_queue_due():
        return jsonify({"owner_present": owner_present(), "slips": [],
                        "source": "index"})
    slips = pending_slips_for_agent()
    # Hybrid fast-path backstop: an eligible slip that reached the agent
    # queue (owner was present at intake, now absent) is approved by the
    # backend instantly instead of waiting for the AI worker.
    if slips and not owner_present():
        from datetime import datetime as _dt
        from bot_app.services.slips import try_fast_path_approve
        from bot_app.timeutil import myanmar_now as _now
        remaining = []
        for _s in slips:
            _approved = False
            try:
                _age = (_now() - _dt.strptime(str(_s.get("created_at")),
                                              "%Y-%m-%d %H:%M:%S")).total_seconds()
            except Exception:
                _age = 0
            if _age >= 30:
                _res = try_fast_path_approve(str(_s.get("id")))
                _approved = bool(_res and _res.get("success"))
            if not _approved:
                remaining.append(_s)
        slips = remaining
    return jsonify({
        "owner_present": owner_present(),
        "slips": slips,
        "source": "full",
    })


@app_bp.route("/agent/slips/photo", methods=["GET"])
def app_agent_slips_photo():
    if not _agent_authorized():
        return jsonify({"error": "unauthorized"}), 401
    return _support_photo_response(request.args.get("file_id"))


@app_bp.route("/agent/slips/review", methods=["POST"])
def app_agent_slips_review():
    if not _agent_authorized():
        return jsonify({"error": "unauthorized"}), 401
    from bot_app.services.support_chat import owner_present
    if owner_present():
        return jsonify({"error": "owner_present"}), 409
    data = request.get_json(silent=True) or {}
    slip_id = str(data.get("slip_id") or "").strip()
    action = str(data.get("action") or "").strip().upper()
    reason = str(data.get("reason") or "").strip()
    if not slip_id or action not in ("APPROVE", "REJECT"):
        return jsonify({"error": "slip_id and a valid action are required"}), 400
    from bot_app.services.slips import review_slip
    res = review_slip(slip_id, action, reviewed_by="H&E Agent",
                      reason=reason)
    if not res.get("success"):
        return jsonify(res), res.get("code", 400)
    return jsonify(res)
