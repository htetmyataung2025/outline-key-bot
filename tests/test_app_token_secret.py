"""M8 migration (Bot Update #32, 2026-12-05): app-token signing moves from
the Telegram bot token to a dedicated APP_API_SECRET, with a dual-secret
transition so already-linked apps keep working until their 180-day tokens
expire. Pure-function tests: no network, no client needed.
"""

import hashlib
import hmac
import time

import bot_app.routes_app as ra


OLD_SECRET = "test-telegram-token-abc"
NEW_SECRET = "test-app-api-secret-xyz"
UID = 777200


def _sign(secret, chat_id, issued):
    payload = f"{chat_id}.{issued}"
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def test_old_telegram_signed_token_still_verifies(monkeypatch):
    monkeypatch.setattr(ra, "TELEGRAM_TOKEN", OLD_SECRET)
    monkeypatch.setenv("APP_API_SECRET", NEW_SECRET)
    token = _sign(OLD_SECRET, UID, int(time.time()))
    assert ra._verify_app_token(token) == str(UID)


def test_new_secret_token_verifies(monkeypatch):
    monkeypatch.setattr(ra, "TELEGRAM_TOKEN", OLD_SECRET)
    monkeypatch.setenv("APP_API_SECRET", NEW_SECRET)
    token = _sign(NEW_SECRET, UID, int(time.time()))
    assert ra._verify_app_token(token) == str(UID)


def test_wrong_secret_rejected(monkeypatch):
    monkeypatch.setattr(ra, "TELEGRAM_TOKEN", OLD_SECRET)
    monkeypatch.setenv("APP_API_SECRET", NEW_SECRET)
    token = _sign("someone-elses-secret", UID, int(time.time()))
    assert ra._verify_app_token(token) is None


def test_issue_uses_new_secret_once_set(monkeypatch):
    monkeypatch.setattr(ra, "TELEGRAM_TOKEN", OLD_SECRET)
    monkeypatch.setenv("APP_API_SECRET", NEW_SECRET)
    token = ra._make_app_token(UID)
    assert ra._verify_app_token(token) == str(UID)
    # The issued signature is the NEW secret's, not the Telegram token's.
    chat_id, issued, sig = token.split(".")
    expect = hmac.new(NEW_SECRET.encode(), f"{chat_id}.{issued}".encode(),
                      hashlib.sha256).hexdigest()
    assert sig == expect


def test_issue_falls_back_to_telegram_token_when_unset(monkeypatch):
    monkeypatch.setattr(ra, "TELEGRAM_TOKEN", OLD_SECRET)
    monkeypatch.delenv("APP_API_SECRET", raising=False)
    token = ra._make_app_token(UID)
    assert ra._verify_app_token(token) == str(UID)
    chat_id, issued, sig = token.split(".")
    expect = hmac.new(OLD_SECRET.encode(), f"{chat_id}.{issued}".encode(),
                      hashlib.sha256).hexdigest()
    assert sig == expect
