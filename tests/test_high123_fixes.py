"""High 1+2+3 fixes (owner audit 2026-12-28).

1. Admin Support photo-reply must not fall into the slip flow.
2. Renew/buy confirm double-tap must debit once (persistent claim).
3. Post-debit failure must refund, never propagate with money taken.
"""
from types import SimpleNamespace

from bot_app.handlers import shop, topup

UID = 999000444
ADMIN = 111000111
SERVERS = [{"id": "1", "name": "SG", "api_url": "https://sg.example.com/api"}]


def _call(data, message_id=700):
    return SimpleNamespace(
        id="cb1", data=data, from_user=None,
        message=SimpleNamespace(chat=SimpleNamespace(id=UID),
                                message_id=message_id),
    )


def _stub_shop(monkeypatch, events):
    from bot_app.services import settings as settings_svc
    monkeypatch.setattr(settings_svc, "get_system_settings", lambda **k: {})
    monkeypatch.setattr(shop, "get_enabled_servers", lambda: SERVERS)
    monkeypatch.setattr(shop, "get_configured_servers", lambda: SERVERS)
    monkeypatch.setattr(shop, "touch_user", lambda *a: None)
    monkeypatch.setattr(shop, "get_user_balance", lambda cid: 100000)
    monkeypatch.setattr(shop, "get_user_balance_breakdown",
                        lambda cid: (100000, 0, 100000))
    monkeypatch.setattr(shop, "get_server_label", lambda sid: "SG 🇸🇬")
    monkeypatch.setattr(
        shop, "update_user_balance_detailed",
        lambda *a, **k: events.append(("debit",)) or
        {"new_balance": 99000, "bonus_days": None})
    monkeypatch.setattr(
        shop, "create_outline_key",
        lambda *a, **k: events.append(("key",)) or ("ss://k", "n", "01.01.2027"))
    monkeypatch.setattr(
        shop, "renew_specific_key",
        lambda *a, **k: events.append(("renew",)) or ("ss://k", "n", "01.01.2027"))
    monkeypatch.setattr(shop, "get_user_plan_keys", lambda *a: [{"id": "7"}])
    monkeypatch.setattr(shop, "stock_available", lambda *a: True)
    monkeypatch.setattr(shop, "record_stock_sale", lambda *a: None)
    monkeypatch.setattr(shop, "save_sale_transaction", lambda *a, **k: None)
    monkeypatch.setattr(shop, "save_user_purchase_record", lambda *a, **k: None)
    monkeypatch.setattr(shop, "save_key_mapping", lambda *a: None)
    monkeypatch.setattr(shop, "_new_unique_order_id", lambda: "PD-TEST02")
    # KV claim/lock fake: set_nx succeeds once per key until deleted.
    held = set()

    def fake_nx(key, ttl, value="1"):
        if key in held:
            return False
        held.add(key)
        return True

    monkeypatch.setattr(shop, "redis_set_nx", fake_nx)
    monkeypatch.setattr(shop, "redis_delete", lambda key: held.discard(key))
    monkeypatch.setattr(shop, "kv_configured", lambda: True)
    return held


# ── 1. Admin support photo-reply ─────────────────────────────────────

def test_admin_support_photo_reply_not_slip(isolated_state, monkeypatch, mock_bot):
    from bot_app.services import support_chat
    sent = []
    monkeypatch.setattr(
        support_chat, "admin_reply_photo",
        lambda *a: sent.append(a) or True)
    monkeypatch.setattr(topup, "save_user_id", lambda *a: None)
    monkeypatch.setattr(topup, "touch_user", lambda *a: None)
    monkeypatch.setattr(
        topup, "extract_slip_facts_full",
        lambda *a: (_ for _ in ()).throw(AssertionError("slip flow reached")))
    msg = SimpleNamespace(
        chat=SimpleNamespace(id=ADMIN),
        from_user=SimpleNamespace(first_name="Admin", last_name="",
                                  username="admin"),
        photo=[SimpleNamespace(file_id="photo1")],
        caption="ဒီလိုလုပ်ပါ",
        reply_to_message=SimpleNamespace(message_id=555),
    )
    topup.handle_photo_messages(msg)
    assert sent and sent[0][1] == 555 and sent[0][2] == "photo1"


# ── 2. Confirm double-tap idempotency ────────────────────────────────

def test_renew_confirm_double_tap_debits_once(isolated_state, monkeypatch, mock_bot):
    events = []
    _stub_shop(monkeypatch, events)
    shop.handle_renew_confirm(_call("renewok_starter_1_7", message_id=710))
    shop.handle_renew_confirm(_call("renewok_starter_1_7", message_id=710))
    assert events.count(("debit",)) == 1
    assert events.count(("renew",)) == 1


def test_buy_confirm_double_tap_debits_once(isolated_state, monkeypatch, mock_bot):
    events = []
    _stub_shop(monkeypatch, events)
    shop.handle_buy_confirm(_call("buyok_starter_1", message_id=711))
    shop.handle_buy_confirm(_call("buyok_starter_1", message_id=711))
    assert events.count(("debit",)) == 1
    assert events.count(("key",)) == 1


def test_failed_confirm_can_retry_same_button(isolated_state, monkeypatch, mock_bot):
    events = []
    _stub_shop(monkeypatch, events)
    # First attempt: key creation fails -> refund, claim released.
    monkeypatch.setattr(shop, "renew_specific_key",
                        lambda *a, **k: (None, None, None))
    refunds = []
    monkeypatch.setattr(shop, "refund_deduction",
                        lambda *a: refunds.append(a))
    shop.handle_renew_confirm(_call("renewok_starter_1_7", message_id=712))
    assert len(refunds) == 1
    # Retry same button now succeeds.
    monkeypatch.setattr(
        shop, "renew_specific_key",
        lambda *a, **k: events.append(("renew",)) or ("ss://k", "n", "01.01.2027"))
    shop.handle_renew_confirm(_call("renewok_starter_1_7", message_id=712))
    assert events.count(("renew",)) == 1


# ── 3. Post-debit failure refunds ────────────────────────────────────

def test_renew_exception_after_debit_refunds(isolated_state, monkeypatch, mock_bot):
    events = []
    _stub_shop(monkeypatch, events)

    def boom(*a, **k):
        raise RuntimeError("outline down")

    monkeypatch.setattr(shop, "renew_specific_key", boom)
    refunds = []
    monkeypatch.setattr(shop, "refund_deduction",
                        lambda *a: refunds.append(a))
    shop.handle_renew_confirm(_call("renewok_starter_1_7", message_id=713))
    assert events.count(("debit",)) == 1
    assert len(refunds) == 1


def test_buy_exception_after_debit_refunds(isolated_state, monkeypatch, mock_bot):
    events = []
    _stub_shop(monkeypatch, events)

    def boom(*a, **k):
        raise RuntimeError("outline down")

    monkeypatch.setattr(shop, "create_outline_key", boom)
    refunds = []
    monkeypatch.setattr(shop, "refund_deduction",
                        lambda *a: refunds.append(a))
    shop.handle_buy_confirm(_call("buyok_starter_1", message_id=714))
    assert events.count(("debit",)) == 1
    assert len(refunds) == 1


def test_record_failure_still_delivers_key(isolated_state, monkeypatch, mock_bot):
    events = []
    _stub_shop(monkeypatch, events)

    def boom(*a, **k):
        raise RuntimeError("kv down")

    monkeypatch.setattr(shop, "save_sale_transaction", boom)
    monkeypatch.setattr(shop, "save_user_purchase_record", boom)
    refunds = []
    monkeypatch.setattr(shop, "refund_deduction",
                        lambda *a: refunds.append(a))
    shop.handle_buy_confirm(_call("buyok_starter_1", message_id=715))
    assert events.count(("key",)) == 1
    assert refunds == []
    texts = [a[0] for a, _k in mock_bot.calls["edit_message_text"]]
    assert any("ss://k" in t for t in texts)
