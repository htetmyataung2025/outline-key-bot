"""Bot buy/renew confirm step (owner 2026-12-24).

Tapping buy/renew shows a confirm screen and must NOT debit; only
buyok_/renewok_ run the debit flow; buycancel debits nothing.
"""
from types import SimpleNamespace

from bot_app.handlers import shop

UID = 999000333
SERVERS = [{"id": "1", "name": "SG", "api_url": "https://sg.example.com/api"}]


def _call(data, message_id=700):
    return SimpleNamespace(
        id="cb1", data=data, from_user=None,
        message=SimpleNamespace(chat=SimpleNamespace(id=UID), message_id=message_id),
    )


def _stub(monkeypatch, events, main=100000, total=100000):
    from bot_app.services import settings as settings_svc
    monkeypatch.setattr(settings_svc, "get_system_settings", lambda **k: {})
    monkeypatch.setattr(shop, "get_enabled_servers", lambda: SERVERS)
    monkeypatch.setattr(shop, "get_configured_servers", lambda: SERVERS)
    monkeypatch.setattr(shop, "touch_user", lambda *a: None)
    monkeypatch.setattr(shop, "get_user_balance", lambda cid: total)
    monkeypatch.setattr(shop, "get_user_balance_breakdown", lambda cid: (main, total - main, total))
    monkeypatch.setattr(shop, "get_server_label", lambda sid: "SG 🇸🇬")
    monkeypatch.setattr(shop, "update_user_balance_detailed",
                        lambda *a, **k: events.append(("debit",)) or {"new_balance": 99000, "bonus_days": None})
    monkeypatch.setattr(shop, "create_outline_key", lambda *a, **k: events.append(("key",)) or ("ss://k", "n", "01.01.2027"))
    monkeypatch.setattr(shop, "renew_specific_key", lambda *a, **k: events.append(("renew",)) or ("ss://k", "n", "01.01.2027"))
    monkeypatch.setattr(shop, "stock_available", lambda *a: True)
    monkeypatch.setattr(shop, "record_stock_sale", lambda *a: None)
    monkeypatch.setattr(shop, "save_sale_transaction", lambda *a, **k: None)
    monkeypatch.setattr(shop, "save_user_purchase_record", lambda *a, **k: None)
    monkeypatch.setattr(shop, "save_key_mapping", lambda *a: None)
    monkeypatch.setattr(shop, "_new_unique_order_id", lambda: "PD-TEST01")


def _markup_datas(mock_bot):
    datas = []
    for args, kwargs in mock_bot.calls["edit_message_text"]:
        mk = kwargs.get("reply_markup")
        if mk:
            for row in mk.keyboard:
                datas += [b.callback_data for b in row]
    return datas


def _last_text(mock_bot):
    return mock_bot.calls["edit_message_text"][-1][0][0]


def test_buy_button_shows_confirm_no_debit(isolated_state, monkeypatch, mock_bot):
    events = []
    _stub(monkeypatch, events)
    shop.handle_buy_with_wallet(_call("buywallet_starter_1"))
    assert events == []
    assert "buyok_starter_1_1000" in _markup_datas(mock_bot)
    assert "buycancel" in _markup_datas(mock_bot)
    text = _last_text(mock_bot)
    assert "🔑 Key" in text and "New Key" not in text and "1,000" in text


def test_renew_button_shows_confirm_no_debit(isolated_state, monkeypatch, mock_bot):
    events = []
    _stub(monkeypatch, events)
    monkeypatch.setattr(shop, "get_user_plan_keys", lambda *a: [{"id": "7"}])
    shop.handle_renew_choice(_call("renew_choice_starter_1_7"))
    assert events == []
    assert "renewok_starter_1_7_1000" in _markup_datas(mock_bot)
    text = _last_text(mock_bot)
    assert "Renew" in text


def test_cancel_no_debit(isolated_state, monkeypatch, mock_bot):
    events = []
    _stub(monkeypatch, events)
    shop.handle_buy_cancel(_call("buycancel"))
    assert events == []


def test_confirm_buy_debits(isolated_state, monkeypatch, mock_bot):
    events = []
    _stub(monkeypatch, events)
    shop.handle_buy_confirm(_call("buyok_starter_1", message_id=701))
    assert ("debit",) in events and ("key",) in events


def test_confirm_renew_debits_main_only(isolated_state, monkeypatch, mock_bot):
    events = []
    _stub(monkeypatch, events, main=500, total=100000)  # bonus-rich, main-poor
    monkeypatch.setattr(shop, "get_user_plan_keys", lambda *a: [{"id": "7"}])
    shop.handle_renew_choice(_call("renew_choice_starter_1_7", message_id=702))
    assert events == []  # blocked at confirm screen, no debit
    assert "renewok_starter_1_7_1000" not in _markup_datas(mock_bot)
