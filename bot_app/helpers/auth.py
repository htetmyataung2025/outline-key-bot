"""Authentication and cryptographic security helpers for Admin Control Center.

Supports:
1. Telegram Mini App HMAC-SHA256 validation of WebApp ``initData`` (kept for
   API clients and diagnostics; the dashboard itself no longer auto-logs in
   with it).
2. Dashboard login via Admin ID + secret password (``POST /api/admin/login``),
   then ``Authorization: Bearer <ADMIN_SECRET_KEY>`` + ``X-Admin-ID`` on every
   request. The ID must belong to ``ADMIN_CHAT_IDS``.
3. Flask route protection decorator ``@require_admin_api``.
"""

from functools import wraps
import base64
import hashlib
import hmac
import json
import os
import time
from urllib.parse import parse_qsl

from flask import g, jsonify, make_response, request

from bot_app.config import is_admin

def _tma_max_age_seconds() -> int:
    """Max accepted age of initData ``auth_date``. 0 (default) disables the check.

    Telegram does not refresh ``initData`` while a Mini App stays open, so a
    strict expiry would lock out an admin who leaves the dashboard tab loaded
    past the window. Enable deliberately via ``TMA_MAX_AGE_SECONDS`` once the
    client re-mints initData on re-auth (e.g. through a session token).
    """
    raw = os.environ.get("TMA_MAX_AGE_SECONDS", "").strip()
    try:
        value = int(raw)
    except ValueError:
        return 0
    return value if value > 0 else 0


def get_telegram_token() -> str:
    """Retrieve current Telegram bot token from environment or config."""
    return os.environ.get("TELEGRAM_TOKEN", "")


def get_admin_secret_key() -> str:
    """Retrieve desktop admin fallback secret key strictly from environment.

    Never fallback to a default password. If unset, desktop Bearer auth is disabled.
    """
    return os.environ.get("ADMIN_SECRET_KEY", "").strip()


# Owner decision 2026-12-31: 30-day session with sliding renewal, so the
# Control Center no longer logs the admin out every 12 hours. A token older
# than SESSION_REFRESH_AFTER_SECONDS is transparently re-minted on the next
# authenticated request (X-Session-Token response header).
SESSION_TTL_SECONDS = 30 * 24 * 3600
SESSION_REFRESH_AFTER_SECONDS = 24 * 3600


def issue_admin_session(admin_id: str) -> str:
    """Signed session token minted at login (30-day TTL, sliding renewal).

    The dashboard stores THIS in localStorage instead of the real
    ADMIN_SECRET_KEY password, so a leaked browser storage no longer
    hands over the permanent secret (2026-12-24 audit). Signed with
    the secret; rotating the secret revokes every session.
    """
    payload = f"{admin_id}.{int(time.time()) + SESSION_TTL_SECONDS}"
    sig = hmac.new(get_admin_secret_key().encode(), payload.encode(),
                   hashlib.sha256).hexdigest()
    body = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    return f"sess.{body}.{sig}"


def verify_admin_session(token: str, admin_id: str) -> bool:
    if not token.startswith("sess.") or not get_admin_secret_key():
        return False
    try:
        _, body, sig = token.split(".", 2)
        payload = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode()
        owner, exp = payload.rsplit(".", 1)
        expected = hmac.new(get_admin_secret_key().encode(), payload.encode(),
                            hashlib.sha256).hexdigest()
        return (hmac.compare_digest(sig, expected)
                and owner == str(admin_id)
                and int(exp) > int(time.time())
                and is_admin(owner))
    except Exception:
        return False


def admin_session_expiry(token: str) -> int | None:
    """Expiry epoch inside a session token payload, or None if unparseable.

    Only meaningful after verify_admin_session() has accepted the token —
    this reads the payload without checking the signature.
    """
    try:
        _, body, _sig = token.split(".", 2)
        payload = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode()
        _owner, exp = payload.rsplit(".", 1)
        return int(exp)
    except Exception:
        return None


def refreshed_admin_session(token: str, admin_id: str) -> str | None:
    """Sliding renewal: fresh token when the current one is >1 day old.

    Token age is derived from its expiry (issued = expiry - TTL at mint
    time). Legacy 12-hour tokens have far less than TTL-1day remaining, so
    they are upgraded to a 30-day token on first use after deploy.
    Returns None when no refresh is due or the token is not a session.
    Caller must have verified the token first.
    """
    exp = admin_session_expiry(token)
    if exp is None:
        return None
    remaining = exp - int(time.time())
    if remaining <= 0:
        return None
    if remaining > SESSION_TTL_SECONDS - SESSION_REFRESH_AFTER_SECONDS:
        return None
    return issue_admin_session(admin_id)


def check_admin_credentials(admin_id: str, password: str) -> tuple[int, str] | None:
    """Validate an Admin ID + password pair for the dashboard login form.

    The password is the shared ``ADMIN_SECRET_KEY``; the ID must additionally
    belong to ``ADMIN_CHAT_IDS``, so a leaked secret alone cannot grant access.
    The password is checked first — only holders of the correct secret may
    probe which Telegram IDs are admins.

    Returns ``(http_status, error_message)`` on failure, ``None`` when valid.
    """
    secret = get_admin_secret_key()
    if not secret:
        return 403, "Admin login is not enabled. Set ADMIN_SECRET_KEY in .env"
    if not hmac.compare_digest(password, secret):
        return 401, "Invalid admin password"
    if not admin_id.isdigit() or not is_admin(admin_id):
        return 403, "Forbidden: This Admin ID is not authorized"
    return None


def verify_telegram_init_data(init_data_raw: str, bot_token: str | None = None) -> dict | None:
    """Validate raw Telegram WebApp initData query string.

    Returns the parsed data dictionary (with 'user' parsed as a dict) if the
    HMAC-SHA256 signature is valid, or None if invalid or tampered.
    """
    if not init_data_raw:
        return None

    token = bot_token or get_telegram_token()
    if not token:
        return None

    try:
        parsed_items = dict(parse_qsl(init_data_raw, keep_blank_values=True))
        hash_check = parsed_items.pop("hash", None)
        if not hash_check:
            return None

        # Sort alphabetically and format as key=value separated by newlines
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed_items.items()))

        # Secret key is HMAC-SHA256 of bot token with key b"WebAppData"
        secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
        computed_hash = hmac.new(
            secret_key, data_check_string.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        if hmac.compare_digest(computed_hash.lower(), hash_check.lower()):
            max_age = _tma_max_age_seconds()
            if max_age:
                try:
                    issued_at = int(parsed_items.get("auth_date", "0"))
                except ValueError:
                    issued_at = 0
                if time.time() - issued_at > max_age:
                    return None
            if "user" in parsed_items and isinstance(parsed_items["user"], str):
                try:
                    parsed_items["user"] = json.loads(parsed_items["user"])
                except Exception:
                    pass
            return parsed_items
    except Exception:
        return None

    return None


def current_admin_id() -> str:
    """Actor ID for audit trails: the authenticated admin's Telegram ID.

    Returns "unknown" only when no admin profile is bound to the request —
    every ``@require_admin_api`` route binds one before the handler runs.
    """
    user = getattr(g, "admin_user", None)
    if isinstance(user, dict) and user.get("id") is not None:
        return str(user["id"])
    return "unknown"


def require_admin_api(f):
    """Flask decorator protecting Admin REST API endpoints.

    Requires either:
    - ``X-Telegram-Init-Data`` header with valid signature and admin user ID.
    - ``Authorization: Bearer <ADMIN_SECRET_KEY>`` header **plus**
      ``X-Admin-ID`` naming a registered admin — so every audited action is
      attributable to a real admin ID (no anonymous ``desktop_admin``).

    Attaches authenticated admin profile to ``flask.g.admin_user``.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        # 1. Check Telegram Mini App initData
        tma_init_data = request.headers.get("X-Telegram-Init-Data")
        if tma_init_data:
            verified_data = verify_telegram_init_data(tma_init_data)
            if not verified_data:
                return jsonify({"error": "Invalid or tampered Telegram session"}), 401

            user_obj = verified_data.get("user")
            user_id = user_obj.get("id") if isinstance(user_obj, dict) else None

            if not user_id or not is_admin(user_id):
                return jsonify({"error": "Forbidden: Admin privileges required"}), 403

            g.admin_user = user_obj
            return f(*args, **kwargs)

        # 2. Check Desktop Web Bearer token fallback (must name the admin)
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
            secret = get_admin_secret_key()
            if not secret:
                return jsonify({"error": "Desktop admin access is not enabled. Set ADMIN_SECRET_KEY in .env"}), 403
            admin_id = request.headers.get("X-Admin-ID", "").strip()
            # Session token (preferred) or legacy raw secret (kept for
            # already-logged-in dashboards; new logins mint sessions).
            session_ok = verify_admin_session(token, admin_id)
            if session_ok or hmac.compare_digest(token, secret):
                if not admin_id:
                    return jsonify({
                        "error": "X-Admin-ID header is required: log in via the Control Center (Admin ID + password)"
                    }), 403
                if not admin_id.isdigit() or not is_admin(admin_id):
                    return jsonify({"error": "Forbidden: This Admin ID is not authorized"}), 403
                g.admin_user = {"id": admin_id, "username": "Admin"}
                result = f(*args, **kwargs)
                if result is None:
                    # Blueprint before_request gate: auth passed, let the
                    # real view run. Stash sliding-renewal token for the
                    # blueprint after_request hook to attach.
                    fresh = (refreshed_admin_session(token, admin_id)
                             if session_ok else issue_admin_session(admin_id))
                    if fresh:
                        g.pending_session_token = fresh
                    return None
                response = make_response(result)
                # Sliding renewal (2026-12-31): hand back a fresh 30-day
                # token when the presented one is >1 day old (legacy 12h
                # tokens upgrade on first use). Raw-secret callers are
                # migrated to a session token the same way.
                fresh = (refreshed_admin_session(token, admin_id)
                         if session_ok else issue_admin_session(admin_id))
                if fresh:
                    response.headers["X-Session-Token"] = fresh
                return response
            # Failed bearer guesses count against the same per-IP
            # login limiter — endpoints must not be an unlimited
            # password oracle bypassing /login's rate limit.
            from bot_app.helpers.rate_limit import (
                client_ip_from_headers, register_login_attempt,
            )
            _count, exceeded = register_login_attempt(
                client_ip_from_headers(request.headers))
            if exceeded:
                return jsonify({"error": "Too many attempts. Try again later."}), 429
            return jsonify({"error": "Invalid admin token"}), 401

        # 3. Missing credentials
        return jsonify({"error": "Unauthorized: Missing authentication"}), 401

    return decorated_function


def current_user_id() -> str:
    """Actor ID for customer requests: the authenticated customer's Telegram ID."""
    user = getattr(g, "current_user", None)
    if isinstance(user, dict) and user.get("id") is not None:
        return str(user["id"])
    return getattr(g, "user_id", "unknown")


def authenticate_user():
    """Validates Telegram WebApp initData query string for customer requests.

    Returns HTTP 401 response on failure, or None on success.
    Binds g.current_user and g.user_id.
    """
    tma_init_data = request.headers.get("X-Telegram-Init-Data")
    if not tma_init_data:
        from bot_app.extensions import flask_app
        if os.environ.get("DEV_MODE") == "1" and not flask_app.config.get("TESTING"):
            from bot_app.config import ADMIN_CHAT_IDS
            dev_id = str(os.environ.get("DEV_CUSTOMER_ID") or (ADMIN_CHAT_IDS[0] if ADMIN_CHAT_IDS else "8777968077"))
            user_obj = {
                "id": int(dev_id) if dev_id.isdigit() else dev_id,
                "first_name": "Developer",
                "last_name": "",
                "username": "local_dev",
            }
            g.current_user = user_obj
            g.user_id = dev_id
            return None
        return jsonify({"error": "Unauthorized: Missing Telegram authentication"}), 401

    verified_data = verify_telegram_init_data(tma_init_data)
    if not verified_data:
        return jsonify({"error": "Invalid or tampered Telegram session"}), 401

    user_obj = verified_data.get("user")
    if not isinstance(user_obj, dict) or not user_obj.get("id"):
        return jsonify({"error": "Unauthorized: Missing user identity"}), 401

    user_id = str(user_obj["id"])
    g.current_user = user_obj
    g.user_id = user_id

    # Throttle user profile touch in memory so we do NOT write to Redis/disk on every single request
    global _PROFILE_TOUCH_CACHE
    if "_PROFILE_TOUCH_CACHE" not in globals():
        _PROFILE_TOUCH_CACHE = {}

    last_touch = _PROFILE_TOUCH_CACHE.get(user_id, 0)
    if time.time() - last_touch > 300:
        _PROFILE_TOUCH_CACHE[user_id] = time.time()
        try:
            from bot_app.services.profiles import save_user_profile
            from bot_app.services.orders import save_user_id
            save_user_id(user_id)
            save_user_profile(
                chat_id=user_id,
                username=user_obj.get("username", ""),
                first_name=user_obj.get("first_name", ""),
                last_name=user_obj.get("last_name", ""),
            )
        except Exception:
            pass

    return None


def require_user_api(f):
    """Flask decorator protecting Customer REST API endpoints (/api/user/*).

    Requires:
    - ``X-Telegram-Init-Data`` header with valid cryptographic HMAC-SHA256 signature.

    Attaches authenticated customer profile to ``flask.g.current_user`` and ``flask.g.user_id``.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        res = authenticate_user()
        if res is not None:
            return res
        return f(*args, **kwargs)

    return decorated_function



