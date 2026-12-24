"""Bot priority fixes 2026-12-24: slip duplicate credit, app-link
confirm, admin session, broadcast lock, Mini App parity helpers."""

import os

from bot_app.services import broadcast as B
from bot_app.services import slips as slips_svc
from bot_app.services.billing import get_user_balance
from bot_app.services.slips import get_slip_by_id, record_slip, review_slip

ADMIN_ID = 111000111
CUSTOMER_ID = 555444333


def test_slip_claim_save_failure_never_credits(isolated_state, monkeypatch):
    record_slip(slip_id="TP-CLAIM1", chat_id=CUSTOMER_ID, amount=5000)
    monkeypatch.setattr(slips_svc, "_persist_slip", lambda slip: False)
    result = review_slip("TP-CLAIM1", "APPROVE", reviewed_by=ADMIN_ID)
    assert result["success"] is False
    assert get_user_balance(CUSTOMER_ID) == 0
    assert get_slip_by_id("TP-CLAIM1")["status"] == "PENDING"


def test_slip_credit_failure_rolls_back_to_pending(isolated_state, monkeypatch):
    record_slip(slip_id="TP-CLAIM2", chat_id=CUSTOMER_ID, amount=5000)

    def boom(chat_id, amount):
        raise RuntimeError("wallet_unavailable")

    monkeypatch.setattr(slips_svc, "update_user_balance", boom)
    result = review_slip("TP-CLAIM2", "APPROVE", reviewed_by=ADMIN_ID)
    assert result["success"] is False
    assert get_slip_by_id("TP-CLAIM2")["status"] == "PENDING"


def test_slip_approve_credits_once_and_marks_credited(isolated_state):
    record_slip(slip_id="TP-CLAIM3", chat_id=CUSTOMER_ID, amount=5000)
    result = review_slip("TP-CLAIM3", "APPROVE", reviewed_by=ADMIN_ID)
    assert result["success"] is True
    assert get_user_balance(CUSTOMER_ID) == 5000
    stored = get_slip_by_id("TP-CLAIM3")
    assert stored["status"] == "APPROVED" and stored["credited"] is True
    again = review_slip("TP-CLAIM3", "APPROVE", reviewed_by=ADMIN_ID)
    assert again["success"] is False
    assert get_user_balance(CUSTOMER_ID) == 5000


def test_admin_session_token_roundtrip_and_tamper(monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET_KEY", "test-secret")
    from bot_app.config import ADMIN_CHAT_IDS
    from bot_app.helpers.auth import issue_admin_session, verify_admin_session

    admin_id = str(ADMIN_CHAT_IDS[0])
    token = issue_admin_session(admin_id)
    assert verify_admin_session(token, admin_id) is True
    assert verify_admin_session(token, "999999") is False
    assert verify_admin_session(token + "x", admin_id) is False
    assert verify_admin_session("test-secret", admin_id) is False


def test_broadcast_advance_lock_busy_sends_nothing(monkeypatch):
    store = {"broadcast_job": {
        "id": "job1", "kind": "text", "text": "hi", "photo_id": None,
        "app_body": "hi", "recipients": ["1", "2"], "cursor": 0,
        "sent": 0, "failed": 0, "blocked": 0, "app_sent": 0,
        "admin_id": "999", "status": "running", "summary_sent": False,
        "created_at": 0, "updated_at": 0,
    }}
    monkeypatch.setattr(B, "redis_get", lambda k: store.get(k))
    monkeypatch.setattr(B, "redis_set", lambda k, v: store.__setitem__(k, v) or True)
    monkeypatch.setattr(B, "redis_set_nx", lambda k, ttl, value="1": False)
    monkeypatch.setattr(B, "kv_configured", lambda: True)

    class StubBot:
        messages = []

        def send_message(self, uid, text, **kw):
            self.messages.append(uid)

    bot = StubBot()
    B.advance_broadcast(bot)
    assert bot.messages == []
    assert store["broadcast_job"]["cursor"] == 0


def test_miniapp_thai_server_meta(monkeypatch):
    from bot_app import routes_user

    monkeypatch.setattr(routes_user, "get_server_display_name", lambda sid: "Thai 🇹🇭")
    name, location, country, flag = routes_user._resolve_server_meta("5")
    assert (location, country, flag) == ("Bangkok", "TH", "🇹🇭")
