"""Owner 2026-12-22: expiring reminders, server-down auto alert,
per-key Auto Renew. No network: bot + Outline + wallet mocked."""

from datetime import timedelta

import pytest

from bot_app.services import lifecycle
from bot_app.timeutil import myanmar_today


def _item(days_left=3, chat_id="555", server="3", key_id="7",
          plan_code="premium", enabled=True):
    exp = myanmar_today() + timedelta(days=days_left)
    return {
        "chat_id": chat_id, "server": server, "key_id": key_id,
        "name": f"Customer ({chat_id}) {exp:%d.%m.%Y}",
        "expire_date": exp.strftime("%d.%m.%Y"),
        "days_left": days_left, "plan_code": plan_code,
        "remaining_gb": 22.0, "unlimited_data": False,
        "server_enabled": enabled,
    }


@pytest.fixture()
def sent(monkeypatch):
    calls = []

    def fake_send(chat_id, text, *a, **kw):
        calls.append((str(chat_id), text, kw.get("reply_markup")))
        return None

    monkeypatch.setattr(lifecycle.bot, "send_message", fake_send)
    monkeypatch.setattr(
        "bot_app.services.app_notify.push_app_notification",
        lambda *a, **kw: None)
    return calls


# ── reminders ────────────────────────────────────────────────────────

def test_reminder_3d_and_1d_with_renew_button_deduped(isolated_state, sent):
    keys = [_item(3), _item(1, key_id="8"), _item(2, key_id="9"),
            _item(0, key_id="10")]
    assert lifecycle.run_expiry_reminders(keys)["reminders_sent"] == 2
    # second run: deduped, no spam
    assert lifecycle.run_expiry_reminders(keys)["reminders_sent"] == 0
    assert len(sent) == 2
    markup = sent[0][2]
    callbacks = [b.callback_data for row in markup.keyboard for b in row]
    assert "renew_choice_premium_3_7" in callbacks
    assert "autorenew_list" in callbacks


def test_reminder_off_server_has_no_renew_button(isolated_state, sent):
    lifecycle.run_expiry_reminders([_item(1, enabled=False)])
    callbacks = [b.callback_data for row in sent[0][2].keyboard for b in row]
    assert not any(c.startswith("renew_choice_") for c in callbacks)


# ── server down / recovery ───────────────────────────────────────────

def test_server_down_alert_dedupe_and_recovery(isolated_state, sent,
                                                monkeypatch):
    state = {"down": True}
    monkeypatch.setattr(
        "bot_app.services.settings.get_system_settings",
        lambda *a, **kw: {"server_alert_enabled": True})
    monkeypatch.setattr(
        "bot_app.services.outline.get_enabled_servers",
        lambda: [{"id": "3", "name": "JP", "api_url": "https://x"}])
    monkeypatch.setattr(
        "bot_app.services.outline.fetch_access_keys",
        lambda url: None if state["down"] else [])
    monkeypatch.setattr(
        "bot_app.services.outline.get_server_label", lambda sid: "JP 🇯🇵")
    store = {}
    monkeypatch.setattr(lifecycle, "redis_get", lambda k: store.get(k))
    monkeypatch.setattr(lifecycle, "redis_set",
                        lambda k, v: store.__setitem__(k, v) or True)
    monkeypatch.setattr(lifecycle, "clear_kv_cache", lambda *a: None)

    r1 = lifecycle.check_server_down_alerts()
    assert r1["alerted"] == ["JP 🇯🇵"] and len(sent) == len(lifecycle.ADMIN_CHAT_IDS)
    r2 = lifecycle.check_server_down_alerts()  # within 1h: deduped
    assert r2["alerted"] == [] and r2["down"] == ["JP 🇯🇵"]
    state["down"] = False
    r3 = lifecycle.check_server_down_alerts()
    assert r3["recovered"] == ["JP 🇯🇵"]


# ── auto renew ───────────────────────────────────────────────────────

def _mock_renew_env(monkeypatch, main_bal=10000):
    monkeypatch.setattr(
        "bot_app.services.settings.maintenance_block_message",
        lambda chat_id: None)
    monkeypatch.setattr(
        "bot_app.services.outline.get_user_plan_keys",
        lambda chat_id, server, code, plan: [{"id": "7"}, {"id": "8"}])
    monkeypatch.setattr(
        "bot_app.services.billing.get_user_balance_breakdown",
        lambda chat_id: (main_bal, 5000, main_bal + 5000))
    monkeypatch.setattr(
        "bot_app.services.stock.stock_available", lambda s, p: True)
    recorded = {}
    monkeypatch.setattr(
        "bot_app.services.stock.record_stock_sale",
        lambda s, p: recorded.setdefault("stock", []).append(s))
    monkeypatch.setattr(
        "bot_app.services.orders.save_sale_transaction",
        lambda *a, **kw: recorded.setdefault("sale", []).append(a))
    monkeypatch.setattr(
        "bot_app.services.orders.save_user_purchase_record",
        lambda **kw: recorded.setdefault("purchase", []).append(kw))
    return recorded


def test_auto_renew_expiry_day_main_only_carryover(isolated_state, sent,
                                                   monkeypatch):
    recorded = _mock_renew_env(monkeypatch)
    deducted = {}

    def fake_deduct(chat_id, amount, allow_bonus=True):
        deducted["amount"] = amount
        deducted["allow_bonus"] = allow_bonus
        return {"new_balance": 6000, "main_used": 4000, "bonus_used": 0}

    monkeypatch.setattr(
        "bot_app.services.billing.update_user_balance_detailed", fake_deduct)
    new_exp = (myanmar_today() + timedelta(days=30)).strftime("%d.%m.%Y")
    monkeypatch.setattr(
        "bot_app.services.outline.renew_specific_key",
        lambda *a, **kw: ("ss://key", "name", new_exp))

    lifecycle.set_auto_renew("555", "3", "7", "premium", True)
    # same-plan second key NOT opted in -> untouched
    result = lifecycle.run_auto_renewals(
        [_item(0, key_id="7"), _item(0, key_id="8")])
    assert result == {"auto_renewed": 1, "auto_renew_failed": 0}
    assert deducted == {"amount": -4000, "allow_bonus": False}
    assert recorded["stock"] == ["3"] and len(recorded["sale"]) == 1
    assert any("Auto Renew အောင်မြင်ပါပြီ" in t for _c, t, _m in sent)
    # toggle stays on for next cycle with new expiry
    entry = lifecycle.auto_renew_entry("555", "3", "7")
    assert entry["enabled"] and entry["expire_date"] == new_exp


def test_auto_renew_insufficient_notifies_once_retries(isolated_state, sent,
                                                       monkeypatch):
    _mock_renew_env(monkeypatch, main_bal=100)  # bonus 5000 must not count
    lifecycle.set_auto_renew("555", "3", "7", "premium", True)
    r1 = lifecycle.run_auto_renewals([_item(0)])
    r2 = lifecycle.run_auto_renewals([_item(0)])
    assert r1["auto_renew_failed"] == 1 and r2["auto_renew_failed"] == 1
    notices = [t for _c, t, _m in sent if "မလုံလောက်ပါ" in t]
    assert len(notices) == 1  # retry silent, notice once per expiry


def test_auto_renew_not_before_expiry_day(isolated_state, sent, monkeypatch):
    _mock_renew_env(monkeypatch)
    lifecycle.set_auto_renew("555", "3", "7", "premium", True)
    assert lifecycle.run_auto_renewals([_item(1)]) == {
        "auto_renewed": 0, "auto_renew_failed": 0}
    assert sent == []


def test_auto_renew_off_server_blocked(isolated_state, sent, monkeypatch):
    _mock_renew_env(monkeypatch)
    lifecycle.set_auto_renew("555", "3", "7", "premium", True)
    r = lifecycle.run_auto_renewals([_item(0, enabled=False)])
    assert r["auto_renew_failed"] == 1
    assert any("ပိတ်ထား" in t for _c, t, _m in sent)


def test_toggle_is_per_key(isolated_state):
    lifecycle.set_auto_renew("555", "3", "7", "premium", True)
    lifecycle.set_auto_renew("555", "3", "8", "premium", False)
    lifecycle.set_auto_renew("555", "4", "7", "premium", True)
    assert lifecycle.is_auto_renew_enabled("555", "3", "7")
    assert not lifecycle.is_auto_renew_enabled("555", "3", "8")
    assert lifecycle.is_auto_renew_enabled("555", "4", "7")
    assert not lifecycle.is_auto_renew_enabled("999", "3", "7")
