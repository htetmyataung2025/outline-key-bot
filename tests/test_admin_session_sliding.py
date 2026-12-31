"""Control Center 30-day sliding session renewal (owner 2026-12-31)."""

import base64
import hashlib
import hmac
import time

from bot_app.config import ADMIN_CHAT_IDS
from bot_app.helpers import auth


def _mint(admin_id: str, expiry: int, secret: str = "test-secret") -> str:
    payload = f"{admin_id}.{expiry}"
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    body = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    return f"sess.{body}.{sig}"


def test_session_ttl_is_30_days(monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET_KEY", "test-secret")
    admin_id = str(ADMIN_CHAT_IDS[0])
    token = auth.issue_admin_session(admin_id)
    exp = auth.admin_session_expiry(token)
    assert exp is not None
    assert abs(exp - (int(time.time()) + 30 * 24 * 3600)) <= 5
    assert auth.verify_admin_session(token, admin_id) is True


def test_fresh_token_not_refreshed(monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET_KEY", "test-secret")
    admin_id = str(ADMIN_CHAT_IDS[0])
    token = auth.issue_admin_session(admin_id)
    assert auth.refreshed_admin_session(token, admin_id) is None


def test_day_old_token_refreshed_to_30_days(monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET_KEY", "test-secret")
    admin_id = str(ADMIN_CHAT_IDS[0])
    # Minted 2 days ago under the 30-day TTL.
    old = _mint(admin_id, int(time.time()) + 28 * 24 * 3600)
    assert auth.verify_admin_session(old, admin_id) is True
    fresh = auth.refreshed_admin_session(old, admin_id)
    assert fresh and fresh != old
    assert auth.verify_admin_session(fresh, admin_id) is True
    assert auth.admin_session_expiry(fresh) > auth.admin_session_expiry(old)


def test_legacy_12h_token_upgraded(monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET_KEY", "test-secret")
    admin_id = str(ADMIN_CHAT_IDS[0])
    legacy = _mint(admin_id, int(time.time()) + 3600)  # 1h left of old 12h TTL
    assert auth.verify_admin_session(legacy, admin_id) is True
    fresh = auth.refreshed_admin_session(legacy, admin_id)
    assert fresh
    assert auth.admin_session_expiry(fresh) - int(time.time()) > 29 * 24 * 3600


def test_expired_and_tampered_still_rejected(monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET_KEY", "test-secret")
    admin_id = str(ADMIN_CHAT_IDS[0])
    expired = _mint(admin_id, int(time.time()) - 10)
    assert auth.verify_admin_session(expired, admin_id) is False
    assert auth.refreshed_admin_session(expired, admin_id) is None
    token = auth.issue_admin_session(admin_id)
    assert auth.verify_admin_session(token + "x", admin_id) is False
    assert auth.verify_admin_session(token, "999999") is False
