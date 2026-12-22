"""Regression tests for the money-core audit fixes (Bot Update #31).

Covers C4/C5 (wallet lock + bonus-day term), H1/H2 (shop buy + stock
locks), H8/H9 (points/promo lock semantics), M2 (stock-cap merge),
M6 (server validation), M10 (promo lock TTL + repair ownership),
M14 (unique order ids), M21 (pending stock sales + reconciliation),
M22 (6-hour points cooldown). All file-backed and network-free.
"""

from types import SimpleNamespace

import pytest

from bot_app.config import ADMIN_CHAT_IDS, POINTS_CLAIM_COOLDOWN_H
from bot_app.handlers import shop
from bot_app.services import billing, points as P, promo, stock
from bot_app.timeutil import myanmar_now

UID = 999000222
ADMIN = ADMIN_CHAT_IDS[0]

_TWO_SERVERS = [
    {"id": "1", "name": "Server 1 (SG-1)", "api_url": "https://sg1.example.com/api"},
    {"id": "2", "name": "Server 2 (SG-2)", "api_url": "https://sg2.example.com/api"},
]


def _call(data, chat_id=UID, message_id=555):
    return SimpleNamespace(
        id="cb1", data=data,
        message=SimpleNamespace(chat=SimpleNamespace(id=chat_id), message_id=message_id),
    )


def _stub_settings(monkeypatch, value=None):
    from bot_app.services import settings as settings_svc

    monkeypatch.setattr(settings_svc, "get_system_settings", lambda: value if value is not None else {})


def _stub_shop_buy(monkeypatch, mock_bot, events):
    """Stub a successful starter buy on server 1; record the money path."""
    monkeypatch.setattr(shop, "get_configured_servers", lambda: _TWO_SERVERS)
    monkeypatch.setattr(shop, "is_user_subscribed", lambda cid: True)
    monkeypatch.setattr(shop, "touch_user", lambda *a: None)
    monkeypatch.setattr(shop, "get_user_balance", lambda cid: 100000)
    monkeypatch.setattr(shop, "get_server_label", lambda sid: f"Server {sid}")
    monkeypatch.setattr(shop, "stock_available", lambda *a: events.append(("stock_check",)) or True)
    monkeypatch.setattr(shop, "record_stock_sale", lambda *a: events.append(("record_stock",)))
    monkeypatch.setattr(shop, "save_sale_transaction", lambda *a, **k: events.append(("sale",)))
    monkeypatch.setattr(shop, "save_user_purchase_record", lambda *a, **k: events.append(("record",)))
    monkeypatch.setattr(shop, "save_key_mapping", lambda *a: None)
    monkeypatch.setattr(
        shop, "create_outline_key",
        lambda *a, **k: ("ss://fake-key", "Test 01.01.2027", "01.01.2027"),
    )

    def fake_debit(cid, delta, **kw):
        events.append(("debit", cid, delta))
        return (99000, None)

    monkeypatch.setattr(shop, "update_user_balance", fake_debit)


# ── C4: wallet lock ──────────────────────────────────────────────────────────
def test_wallet_lock_held_raises(isolated_state, monkeypatch):
    monkeypatch.setattr(billing, "redis_set_nx", lambda *a, **k: False)
    monkeypatch.setattr(billing, "kv_configured", lambda: True)
    with pytest.raises(RuntimeError, match="wallet_unavailable"):
        billing.update_user_balance(UID, 5000)


def test_wallet_lock_unreachable_kv_raises(isolated_state, monkeypatch):
    monkeypatch.setattr(billing, "redis_set_nx", lambda *a, **k: None)
    monkeypatch.setattr(billing, "kv_configured", lambda: True)
    with pytest.raises(RuntimeError, match="wallet_unavailable"):
        billing.update_user_balance(UID, 5000)


def test_wallet_lock_released_after_success(isolated_state, monkeypatch):
    seen = {"nx": [], "del": []}
    monkeypatch.setattr(billing, "redis_set_nx",
                        lambda key, *a, **kw: seen["nx"].append(key) or True)
    monkeypatch.setattr(billing, "redis_delete_if_value",
                        lambda k, v: seen["del"].append(k) or True)
    assert billing.update_user_balance(UID, 5000)[0] == 5000
    assert seen["nx"] == ["wallet_blob_lock", f"wallet_lock:{UID}"]
    assert seen["del"] == [f"wallet_lock:{UID}", "wallet_blob_lock"]


def test_wallet_persistence_failure_raises(isolated_state, monkeypatch):
    # Neither Redis (unconfigured → False) nor the file (bad path) persists.
    monkeypatch.setattr(billing, "redis_set", lambda *a, **k: False)
    monkeypatch.setattr(billing, "WALLET_FILE", "/nonexistent-dir/user_wallets.json")
    with pytest.raises(RuntimeError, match="wallet_unavailable"):
        billing.update_user_balance(UID, 5000)


# ── C5: bonus days only when the bonus covers the whole price ───────────────
def test_bonus_partial_does_not_shorten_term(isolated_state):
    billing.update_user_balance(UID, 9900)  # main wallet
    billing.add_expiring_bonus_to_wallet(UID, 100, 1)  # 1-day bonus
    bal, days = billing.update_user_balance(UID, -10000)
    assert bal == 0
    assert days is None  # 99% was real money → normal 1-month term


def test_bonus_full_cover_returns_min_days(isolated_state):
    billing.add_expiring_bonus_to_wallet(UID, 10000, 7)
    bal, days = billing.update_user_balance(UID, -10000)
    assert bal == 0
    assert days == 7


def test_bonus_full_cover_uses_shortest_grant(isolated_state):
    billing.add_expiring_bonus_to_wallet(UID, 100, 1)
    billing.add_expiring_bonus_to_wallet(UID, 9900, 7)
    _, days = billing.update_user_balance(UID, -10000)
    assert days == 1


# ── Owner rule (2026-12-05): bonus pays for NEW keys only — never renewals ──
def test_renewal_debit_ignores_bonus(isolated_state):
    billing.update_user_balance(UID, 10000)  # main wallet
    billing.add_expiring_bonus_to_wallet(UID, 10000, 7)
    bal, days = billing.update_user_balance(UID, -10000, allow_bonus=False)
    assert days is None
    assert bal == 10000  # main spent, bonus untouched
    _, bonus, _ = billing.get_user_balance_breakdown(UID)
    assert bonus == 10000


def test_renewal_debit_insufficient_main_raises(isolated_state):
    billing.update_user_balance(UID, 9000)  # main short of the price
    billing.add_expiring_bonus_to_wallet(UID, 10000, 7)
    with pytest.raises(RuntimeError, match="insufficient_main_balance"):
        billing.update_user_balance(UID, -10000, allow_bonus=False)
    # Nothing moved: no silent undercharge.
    assert billing.get_user_balance(UID) == 19000


def test_renewal_debit_admin_exempt(isolated_state):
    # Admins are unlimited: the main-balance backstop must not block them.
    billing.add_expiring_bonus_to_wallet(ADMIN, 10000, 7)
    bal, days = billing.update_user_balance(ADMIN, -10000, allow_bonus=False)
    assert days is None
    assert bal == 999999999
    _, bonus, _ = billing.get_user_balance_breakdown(ADMIN)
    assert bonus == 10000


# ── H1: shop buy lock ────────────────────────────────────────────────────────
def test_buy_lock_busy_no_debit(mock_bot, isolated_state, monkeypatch):
    monkeypatch.setattr(shop, "redis_set_nx", lambda *a, **k: False)
    monkeypatch.setattr(
        shop, "update_user_balance",
        lambda *a: (_ for _ in ()).throw(AssertionError("debit must not run")),
    )
    shop.handle_buy_with_wallet(_call("buywallet_starter_1", message_id=601))
    assert mock_bot.calls["answer_callback"]
    args, kwargs = mock_bot.calls["answer_callback"][-1]
    assert "လုပ်နေပါတယ်" in str(args) or "လုပ်နေပါတယ်" in str(kwargs)


def test_buy_lock_unreachable_kv_fails_closed(mock_bot, isolated_state, monkeypatch):
    monkeypatch.setattr(shop, "redis_set_nx", lambda *a, **k: None)
    monkeypatch.setattr(shop, "kv_configured", lambda: True)
    monkeypatch.setattr(
        shop, "update_user_balance",
        lambda *a: (_ for _ in ()).throw(AssertionError("debit must not run")),
    )
    shop.handle_buy_with_wallet(_call("buywallet_starter_1", message_id=602))
    assert mock_bot.calls["answer_callback"]
    args, kwargs = mock_bot.calls["answer_callback"][-1]
    assert "ခဏမရပါ" in str(args) or "ခဏမရပါ" in str(kwargs)


def test_renew_lock_busy_no_debit(mock_bot, isolated_state, monkeypatch):
    monkeypatch.setattr(shop, "redis_set_nx", lambda *a, **k: False)
    monkeypatch.setattr(
        shop, "update_user_balance",
        lambda *a: (_ for _ in ()).throw(AssertionError("debit must not run")),
    )
    shop.handle_renew_choice(_call("renew_choice_ultimate_1_new", message_id=603))
    assert mock_bot.calls["answer_callback"]


def test_buy_lock_released_after_success(mock_bot, isolated_state, monkeypatch):
    events = []
    nx_calls, del_calls = [], []
    monkeypatch.setattr(
        shop, "redis_set_nx",
        lambda key, *a, **kw: nx_calls.append(key) or True,
    )
    monkeypatch.setattr(shop, "redis_delete", lambda k: del_calls.append(k))
    _stub_shop_buy(monkeypatch, mock_bot, events)

    shop.handle_buy_with_wallet(_call("buywallet_starter_1", message_id=604))

    assert ("debit", UID, -1000) in events
    assert any("ဝယ်ယူမှု အောင်မြင်" in str(a) for a, _ in mock_bot.calls["edit_message_text"])
    assert f"shop_buy_lock:{UID}" in nx_calls
    assert f"shop_buy_lock:{UID}" in del_calls
    # Stock lock: acquired before the check, released after the record.
    assert "stock_lock:1" in nx_calls
    assert "stock_lock:1" in del_calls
    order = [e[0] for e in events]
    assert order.index("stock_check") < order.index("record_stock")
    # Stock lock released (impl finally) before the buy lock (wrapper finally).
    assert del_calls == ["stock_lock:1", f"shop_buy_lock:{UID}"]


def test_admin_buy_skips_stock_lock(mock_bot, isolated_state, monkeypatch):
    events = []
    nx_calls = []
    monkeypatch.setattr(
        shop, "redis_set_nx", lambda key, *a, **kw: nx_calls.append(key) or True,
    )
    monkeypatch.setattr(shop, "redis_delete", lambda k: None)
    _stub_shop_buy(monkeypatch, mock_bot, events)

    shop.handle_buy_with_wallet(_call("buywallet_starter_1", chat_id=ADMIN, message_id=605))

    assert not any(k.startswith("stock_lock:") for k in nx_calls)
    assert ("record_stock",) not in events  # admins neither check nor record
    assert ("debit", ADMIN, -1000) in events


# ── H2 (stock lock ordering) is covered by test_buy_lock_released_after_success.
# ── M2: settings caps merge over defaults ────────────────────────────────────
def test_caps_merge_settings_over_defaults(monkeypatch):
    _stub_settings(monkeypatch, {"server_stock_gb": {"3": 100}})
    assert stock.stock_cap_gb("3") == 100
    assert stock.stock_cap_gb("4") == 2500  # default survives a partial override


# ── M6: server id from callback data must be configured ─────────────────────
def test_buy_rejects_unknown_server(mock_bot, isolated_state, monkeypatch):
    monkeypatch.setattr(shop, "get_configured_servers", lambda: _TWO_SERVERS)
    monkeypatch.setattr(
        shop, "update_user_balance",
        lambda *a: (_ for _ in ()).throw(AssertionError("debit must not run")),
    )
    shop.handle_buy_with_wallet(_call("buywallet_starter_99", message_id=606))
    assert mock_bot.calls["answer_callback"]
    args, kwargs = mock_bot.calls["answer_callback"][-1]
    assert "Server မမှန်ကန်ပါ" in str(args) or "Server မမှန်ကန်ပါ" in str(kwargs)


def test_renew_rejects_unknown_server(mock_bot, isolated_state, monkeypatch):
    monkeypatch.setattr(shop, "get_configured_servers", lambda: _TWO_SERVERS)
    monkeypatch.setattr(
        shop, "update_user_balance",
        lambda *a: (_ for _ in ()).throw(AssertionError("debit must not run")),
    )
    shop.handle_renew_choice(_call("renew_choice_ultimate_99_new", message_id=607))
    assert mock_bot.calls["answer_callback"]


# ── M10: promo lock TTL + repair ownership ───────────────────────────────────
def test_promo_lock_ttl_covers_slow_key_creation():
    assert promo._LOCK_TTL_S == 120


def test_promo_repair_requires_same_chat(monkeypatch):
    entry = {
        "name": "Someone (123456789) 01.01.2027",
        "chat_id": "999",
        "access_url": "ss://other-key",
        "server": "2",
        "expire_date": "01.01.2027",
        "order_id": "PROMO-X",
    }
    monkeypatch.setattr(promo, "load_persistent_keys", lambda: {"2_9": entry})
    monkeypatch.setattr(promo, "load_all_user_history", lambda: {})
    monkeypatch.setattr(promo, "save_user_purchase_record", lambda **k: None)
    claim = {"key_name": entry["name"], "expire_date": "01.01.2027", "order_id": "PROMO-X"}
    assert promo._repair_claim("111", claim) == ""  # another customer's key
    assert promo._repair_claim("999", claim) == "ss://other-key"


def test_promo_claim_lock_unreachable_fails_closed(monkeypatch):
    monkeypatch.setattr(promo, "redis_set_nx", lambda *a, **k: None)
    monkeypatch.setattr(promo, "kv_configured", lambda: True)
    res = promo.claim_promo_key("123")
    assert res == {"ok": False, "error": "service_unavailable"}


def test_promo_claim_lock_busy(monkeypatch):
    monkeypatch.setattr(promo, "redis_set_nx", lambda *a, **k: False)
    res = promo.claim_promo_key("123")
    assert res == {"ok": False, "error": "busy"}


# ── M14: unique order ids ────────────────────────────────────────────────────
def test_unique_order_id_avoids_collisions(monkeypatch):
    monkeypatch.setattr(shop, "load_orders", lambda: {"PD-ABC123": {}})
    monkeypatch.setattr(shop, "load_sales_history", lambda: [{"order_id": "PD-ABC123"}])
    seq = iter("ABC123XYZ789")
    from bot_app.services import ids as ids_svc
    monkeypatch.setattr(ids_svc.secrets, "choice", lambda chars: next(seq))
    assert shop._new_unique_order_id() == "PD-XYZ789"


def test_unique_order_id_fallback_grows(monkeypatch):
    # Every 6-char draw collides -> the random part grows to 8 chars.
    monkeypatch.setattr(shop, "load_orders", lambda: {"PD-ABC123": {}})
    monkeypatch.setattr(shop, "load_sales_history", lambda: [{"order_id": "PD-ABC123"}])
    draws = iter("ABC123" * 8 + "ABCDEFGH")
    from bot_app.services import ids as ids_svc
    monkeypatch.setattr(ids_svc.secrets, "choice", lambda chars: next(draws))
    assert shop._new_unique_order_id() == "PD-ABCDEFGH"


# ── M21: pending stock sales + reconciliation ────────────────────────────────
def test_record_stock_sale_queues_pending_on_redis_failure(isolated_state, monkeypatch):
    _stub_settings(monkeypatch)
    monkeypatch.setattr(stock, "kv_configured", lambda: True)
    monkeypatch.setattr(stock, "redis_incrby_with_expiry", lambda *a, **k: None)
    assert stock.record_stock_sale("3", {"bytes": 500 * 1000**3}) is None
    pending = stock._load_pending_stock()
    assert len(pending) == 1
    assert pending[0]["server"] == "3" and pending[0]["gb"] == 500
    assert pending[0]["month"] == myanmar_now().strftime("%Y-%m")


def test_reconcile_stock_counter_applies_delta(isolated_state, monkeypatch):
    _stub_settings(monkeypatch)
    counter = {"v": 0}

    def fake_incrby(key, amount, ttl):
        counter["v"] += amount
        return counter["v"]

    monkeypatch.setattr(stock, "redis_incrby_with_expiry", fake_incrby)
    stock._queue_pending_stock("3", 500)
    now = myanmar_now().strftime("%Y-%m-%d %H:%M:%S")
    from bot_app.services import orders as orders_svc

    monkeypatch.setattr(
        orders_svc, "load_sales_history",
        lambda: [{"server": "3", "plan_code": "ultimate", "timestamp": now}],
    )
    assert stock.reconcile_stock_counter("3") == 500
    assert counter["v"] == 500
    assert stock._load_pending_stock() == []


def test_reconcile_keeps_pending_when_redis_down(isolated_state, monkeypatch):
    _stub_settings(monkeypatch)
    monkeypatch.setattr(stock, "redis_incrby_with_expiry", lambda *a, **k: None)
    stock._queue_pending_stock("3", 500)
    assert stock.reconcile_stock_counter("3") is None
    assert len(stock._load_pending_stock()) == 1


def test_stock_used_gb_reconciles_pending(isolated_state, monkeypatch):
    _stub_settings(monkeypatch)
    counter = {"v": 0}

    def fake_incrby(key, amount, ttl):
        counter["v"] += amount
        return counter["v"]

    monkeypatch.setattr(stock, "redis_incrby_with_expiry", fake_incrby)
    stock._queue_pending_stock("3", 500)
    now = myanmar_now().strftime("%Y-%m-%d %H:%M:%S")
    from bot_app.services import orders as orders_svc

    monkeypatch.setattr(
        orders_svc, "load_sales_history",
        lambda: [{"server": "3", "plan_code": "ultimate", "timestamp": now}],
    )
    assert stock.stock_used_gb("3") == 500
    assert stock._load_pending_stock() == []


# ── M22: 6-hour points cooldown ─────────────────────────────────────────────
def test_points_cooldown_default_is_six_hours(monkeypatch):
    assert POINTS_CLAIM_COOLDOWN_H == 6
    _stub_settings(monkeypatch)
    from bot_app.config import points_settings

    assert points_settings()["claim_cooldown_h"] == 6


# ── H8/H9: points lock semantics ─────────────────────────────────────────────
def test_try_claim_lock_unreachable_fails_closed(isolated_state, monkeypatch):
    monkeypatch.setattr(P, "redis_set_nx", lambda *a, **k: None)
    monkeypatch.setattr(P, "kv_configured", lambda: True)
    assert P.try_claim(UID) == {"ok": False, "error": "service_unavailable"}


def test_redeem_lock_busy_returns_error(isolated_state, monkeypatch):
    P.credit_points(UID, 10000, "topup")
    monkeypatch.setattr(P, "redis_set_nx", lambda *a, **k: False)
    res = P.redeem_starter(UID)
    assert res["ok"] is False and res["error"] == "redeem_in_progress"
    assert P.get_points(UID)["points"] == 10000  # nothing deducted


def test_redeem_lock_unreachable_fails_closed(isolated_state, monkeypatch):
    P.credit_points(UID, 10000, "topup")
    monkeypatch.setattr(P, "redis_set_nx", lambda *a, **k: None)
    # Bot Update #34: KV is authoritative when configured, so the seeded
    # balance must be served from KV, not the local file.
    seeded = P.load_all_points()
    monkeypatch.setattr(P, "kv_configured", lambda: True)
    monkeypatch.setattr(P, "redis_get", lambda key: seeded)
    res = P.redeem_starter(UID)
    assert res["ok"] is False and res["error"] == "service_unavailable"
    assert P.get_points(UID)["points"] == 10000


def test_credit_points_lock_unreachable_raises(isolated_state, monkeypatch):
    monkeypatch.setattr(P, "redis_set_nx", lambda *a, **k: None)
    monkeypatch.setattr(P, "kv_configured", lambda: True)
    with pytest.raises(RuntimeError, match="points_unavailable"):
        P.credit_points(UID, 100, "topup")


def test_points_lock_released_after_redeem(isolated_state, monkeypatch):
    P.credit_points(UID, 10000, "topup")
    seen = {"nx": [], "del": []}
    monkeypatch.setattr(P, "redis_set_nx",
                        lambda key, *a, **kw: seen["nx"].append(key) or True)
    monkeypatch.setattr(P, "redis_delete", lambda k: seen["del"].append(k))
    assert P.redeem_starter(UID)["ok"] is True
    assert seen["nx"] == [f"points_lock:{UID}"]
    assert seen["del"] == [f"points_lock:{UID}"]
