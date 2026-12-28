"""Audit batch 2 (2026-12-28): diag lockdown, auto-renew record guard,
support fail-closed, slip uncredited scan, webhook dedupe, replacement
newest-record + carry, CC validation, state TTL, points 503-not-500,
reminder claim, HTML escape, /go expiry, manifest."""

import hashlib
import time
from types import SimpleNamespace

import pytest

CUSTOMER = 555000333


# ── 1. /diag ─────────────────────────────────────────────────────────

def test_diag_disabled_without_long_secret(client, monkeypatch):
    monkeypatch.delenv("DIAG_SECRET", raising=False)
    from bot_app.routes import diag_key
    assert diag_key() == ""
    # Old sha256(token)[:16] key must not work any more.
    from bot_app.config import TELEGRAM_TOKEN
    old = hashlib.sha256(TELEGRAM_TOKEN.encode()).hexdigest()[:16]
    resp = client.get(f"/diag?key={old}")
    assert b"Bot is running perfectly!" in resp.data
    monkeypatch.setenv("DIAG_SECRET", "too-short")
    assert diag_key() == ""


def test_diag_payload_has_no_urls_and_creates_no_key(client, monkeypatch):
    secret = "x" * 40
    monkeypatch.setenv("DIAG_SECRET", secret)
    calls = []

    class _Resp:
        status_code = 200

    import requests
    monkeypatch.setattr(requests, "get",
                        lambda url, **kw: calls.append(("get", url)) or _Resp())
    monkeypatch.setattr(requests, "post",
                        lambda url, **kw: calls.append(("post", url)) or _Resp())
    monkeypatch.setattr("bot_app.routes.outline_api_urls",
                        lambda: ["https://example.invalid:8443/SECRETKEY"])
    resp = client.get(f"/diag?key={secret}")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "SECRETKEY" not in body and "example.invalid" not in body
    assert [c[0] for c in calls] == ["get"]  # no test-key POST


# ── 5. webhook update_id dedupe ──────────────────────────────────────

def test_webhook_duplicate_update_id_skipped(client, mock_bot, monkeypatch):
    import bot_app.storage.kv as kv
    seen = set()

    def fake_nx(key, ttl, value="1"):
        if key in seen:
            return False
        seen.add(key)
        return True

    monkeypatch.setattr(kv, "redis_set_nx", fake_nx)
    upd = {"update_id": 987654,
           "message": {"message_id": 1,
                       "from": {"id": CUSTOMER, "is_bot": False,
                                "first_name": "Test"},
                       "chat": {"id": CUSTOMER, "type": "private"},
                       "date": 1700000000, "text": "/start"}}
    assert client.post("/webhook", json=upd).status_code == 200
    first = len(mock_bot.calls["reply_to"])
    resp = client.post("/webhook", json=upd)
    assert resp.get_json().get("duplicate") is True
    assert len(mock_bot.calls["reply_to"]) == first


# ── 3. support fail-closed / stale target / escalate dedupe ─────────

@pytest.fixture()
def support_store(monkeypatch):
    from bot_app.services import support_chat as sc
    data = {}
    monkeypatch.setattr(sc, "redis_get", lambda key: data.get(key))
    monkeypatch.setattr(sc, "redis_set",
                        lambda key, value: data.__setitem__(key, value))
    monkeypatch.setattr(sc, "redis_delete",
                        lambda key: data.pop(key, None))
    sent = []
    monkeypatch.setattr(sc, "bot", SimpleNamespace(
        send_message=lambda cid, text, **kw: sent.append((cid, text))))
    return SimpleNamespace(sc=sc, data=data, sent=sent)


def test_agent_reply_lock_contention_fail_closed(support_store, monkeypatch):
    sc = support_store.sc
    sc.customer_say(CUSTOMER, "Aung", "hello")
    monkeypatch.setattr(sc, "_acquire_lock", lambda key: False)
    status, _ = sc.agent_reply(CUSTOMER, "မင်္ဂလာပါ")
    assert status == "lock_unavailable"
    assert [m["from"] for m in sc.load_thread(CUSTOMER)] == ["user"]


def test_agent_reply_stale_target_does_not_bury_new_message(support_store):
    sc = support_store.sc
    sc.customer_say(CUSTOMER, "Aung", "first")
    mid1 = sc.load_thread(CUSTOMER)[-1]["mid"]
    sc.customer_say(CUSTOMER, "Aung", "second")
    status, _ = sc.agent_reply(CUSTOMER, "answer to first",
                               reply_to_id=mid1)
    assert status == "already_answered"
    # Newer message still pending (last is user), nothing appended.
    assert [m["from"] for m in sc.load_thread(CUSTOMER)] == ["user", "user"]


def test_escalate_atomic_dedupe_and_fail_closed(support_store, monkeypatch):
    sc = support_store.sc
    sc.customer_say(CUSTOMER, "Aung", "refund")
    assert sc.escalate(CUSTOMER, "refund") is True
    assert sc.escalate(CUSTOMER, "refund") is True
    alerts = [t for _, t in support_store.sent if "Escalation" in t]
    assert len(alerts) == len({cid for cid, t in support_store.sent
                               if "Escalation" in t})
    monkeypatch.setattr(sc, "_acquire_lock", lambda key: False)
    assert sc.escalate(999000111, "x") is False


# ── 4. slip uncredited scan ──────────────────────────────────────────

def test_scan_uncredited_approved_slips(isolated_state, monkeypatch):
    from bot_app.services import slips
    slips.save_all_slips({
        "TP-1": {"id": "TP-1", "chat_id": str(CUSTOMER), "amount": 3000,
                 "status": "APPROVED", "credited": False},
        "TP-2": {"id": "TP-2", "chat_id": str(CUSTOMER), "amount": 1000,
                 "status": "APPROVED", "credited": True},
        "TP-3": {"id": "TP-3", "chat_id": str(CUSTOMER), "amount": 1000,
                 "status": "APPROVED"},  # legacy: assumed credited
        "TP-4": {"id": "TP-4", "chat_id": str(CUSTOMER), "amount": 1000,
                 "status": "PENDING", "credited": False},
    })
    sent = []
    monkeypatch.setattr(slips.bot, "send_message",
                        lambda cid, text, **kw: sent.append(text))
    result = slips.scan_uncredited_approved_slips()
    assert result == {"uncredited": 1, "slip_ids": ["TP-1"]}
    assert sent and "TP-1" in sent[0]


# ── 6. replacement newest record + auto-renew carry ─────────────────

def test_replacement_updates_newest_purchase_record(isolated_state):
    from bot_app.services import orders
    for oid in ("PD-OLD", "PD-NEW"):
        orders.save_user_purchase_record(
            chat_id=CUSTOMER, order_id=oid, plan_name="Starter Plan",
            disp_gb="25 GB", months_count=1, price_str="1,000 Ks",
            server_num="1", expire_date="01.02.2027",
            vpn_key="ss://old#Name", plan_code="starter")
    assert orders.update_purchase_key_for_replacement(
        CUSTOMER, "ss://old#Name", "ss://new#Name", "JP") is True
    records = orders.load_all_user_history()[str(CUSTOMER)]
    assert records[0]["vpn_key"] == "ss://old#Name"      # history kept
    assert records[1]["vpn_key"] == "ss://new#Name"      # newest swapped
    assert records[1]["server"] == "JP"
    assert records[1].get("replacement") is True


def test_carry_auto_renew(isolated_state):
    from bot_app.services import lifecycle as lc
    lc.set_auto_renew(CUSTOMER, "1", "10", "starter", True,
                      expire_date="01.02.2027")
    assert lc.carry_auto_renew(CUSTOMER, "1", "10", "JP", "99",
                               expire_date="01.02.2027") is True
    assert lc.is_auto_renew_enabled(CUSTOMER, "JP", "99") is True
    assert lc.is_auto_renew_enabled(CUSTOMER, "1", "10") is False
    # No opt-in -> nothing carried.
    assert lc.carry_auto_renew(CUSTOMER, "1", "11", "JP", "100") is False


# ── 2. auto-renew record-save failure does not abort the run ────────

def test_auto_renew_record_failure_still_renewed_and_continues(
        isolated_state, monkeypatch):
    from bot_app.services import lifecycle as lc
    items = [
        {"chat_id": str(CUSTOMER), "server": "1", "key_id": "10",
         "days_left": 0, "expire_date": "28.12.2026",
         "plan_code": "starter", "server_enabled": True,
         "remaining_gb": 5.0, "unlimited_data": False},
        {"chat_id": "555000444", "server": "1", "key_id": "11",
         "days_left": 0, "expire_date": "28.12.2026",
         "plan_code": "starter", "server_enabled": True,
         "remaining_gb": 5.0, "unlimited_data": False},
    ]
    for it in items:
        lc.set_auto_renew(it["chat_id"], "1", it["key_id"], "starter",
                          True, expire_date="28.12.2026")

    def fake_one(item, entry):
        if item["key_id"] == "10":
            raise RuntimeError("blob_unavailable")
        return "renewed", {"order_id": "PD-X", "expire_date": "27.01.2027",
                           "amount": 1000, "vpn_key": "ss://k",
                           "new_balance": 0, "plan_name": "Starter Plan",
                           "server": "1"}

    monkeypatch.setattr(lc, "_auto_renew_one", fake_one)
    monkeypatch.setattr(lc.bot, "send_message", lambda *a, **kw: None)
    result = lc.run_auto_renewals(items)
    assert result == {"auto_renewed": 1, "auto_renew_failed": 1}


# ── 8. state TTL ─────────────────────────────────────────────────────

def test_broadcast_state_expires(isolated_state, monkeypatch):
    from bot_app.services import states
    states.set_broadcast_state(111000111, True)
    assert states.get_broadcast_state(111000111) is True
    real_time = time.time
    monkeypatch.setattr(states.time, "time",
                        lambda: real_time() + 901)
    assert states.get_broadcast_state(111000111) is False


def test_legacy_state_without_ts_is_expired(isolated_state):
    from bot_app.services import states
    states._save_states("admin_broadcast_state",
                        states.BROADCAST_STATE_FILE,
                        {"111000111": True})
    assert states.get_broadcast_state(111000111) is False


def test_topup_state_roundtrip(isolated_state):
    from bot_app.services import states
    states.set_topup_state(CUSTOMER, 5000)
    assert states.get_topup_state(CUSTOMER) == 5000
    states.set_topup_state(CUSTOMER, None)
    assert states.get_topup_state(CUSTOMER) is None


# ── 11. points claim/redeem KV blip -> service_unavailable ──────────

def test_points_claim_strict_failure_is_not_500(isolated_state, monkeypatch):
    from bot_app.services import points
    monkeypatch.setattr(points, "_load_points_strict",
                        lambda: (_ for _ in ()).throw(
                            RuntimeError("points_unavailable")))
    assert points.try_claim(CUSTOMER) == {
        "ok": False, "error": "service_unavailable"}
    result = points.redeem_starter(CUSTOMER)
    assert result["ok"] is False
    assert result["error"] == "service_unavailable"


# ── 12. reminder run claim ───────────────────────────────────────────

def test_reminder_run_claim_blocks_concurrent(isolated_state, monkeypatch):
    from bot_app.services import points_reminder as pr
    monkeypatch.setattr(pr, "redis_set_nx", lambda *a, **kw: False)
    result = pr.run_cooldown_reminders()
    assert result["throttled"] is True and result["reminded"] == 0


# ── 13. HTML escape ──────────────────────────────────────────────────

def test_welcome_and_payment_reason_escaped():
    from bot_app.helpers.payment_text import build_admin_topup_notice
    from bot_app.texts import welcome_text
    assert "<b>x</b>" not in welcome_text("<b>x</b>")
    assert "&lt;b&gt;x&lt;/b&gt;" in welcome_text("<b>x</b>")
    notice = build_admin_topup_notice(1000, 2000, "<script>1</script>")
    assert "<script>" not in notice


# ── Low: /go expiry + manifest ───────────────────────────────────────

def test_go_token_v2_expiry_and_legacy(isolated_state, monkeypatch):
    from bot_app.helpers import deeplink
    token = deeplink.make_go_token("1", "777")
    assert deeplink.verify_go_token(token) == ("1", "777")
    real_time = time.time
    monkeypatch.setattr(deeplink.time, "time",
                        lambda: real_time() + 91 * 86400)
    assert deeplink.verify_go_token(token) is None


def test_manifest_content_type(client):
    resp = client.get("/manifest.webmanifest")
    assert resp.status_code == 200
    assert resp.mimetype == "application/manifest+json"
    assert resp.get_json()["name"] == "Control Center"


# ── 7. CC validation (unit-level amount parser) ─────────────────────

def test_parse_adjust_amount():
    from bot_app.routes_admin import _parse_adjust_amount
    assert _parse_adjust_amount(5000) == 5000
    assert _parse_adjust_amount("5000") == 5000
    assert _parse_adjust_amount("abc") is None
    assert _parse_adjust_amount(1.5) is None
    assert _parse_adjust_amount(True) is None
    assert _parse_adjust_amount(0) is None
    assert _parse_adjust_amount(-5) is None
    assert _parse_adjust_amount(10 ** 12) is None
    assert _parse_adjust_amount(None) is None
