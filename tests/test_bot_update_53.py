"""Bot Update #53: gone-key history cleanup + bonus NameError fix."""
from datetime import date, timedelta

from bot_app.services import orders

TODAY = date(2026, 12, 21)


def _rec(expire, **kw):
    r = {"order_id": kw.pop("order_id", "o1"), "expire_date": expire,
         "vpn_key": "ss://aes-256-gcm:pw@host.example.com:443#n",
         "disp_gb": "25 GB", "months": 1,
         "timestamp": "21/11/2026 (10:00 AM)"}
    r.update(kw)
    return r


def test_gone_only_more_than_a_day_past_expiry():
    # Expiry day itself and the day after are kept (server deletes the
    # day after expiry; app removes History expired >1 day).
    assert not orders.purchase_record_is_gone(_rec("21.12.2026"), TODAY)
    assert not orders.purchase_record_is_gone(_rec("20.12.2026"), TODAY)
    assert orders.purchase_record_is_gone(_rec("19.12.2026"), TODAY)
    assert orders.purchase_record_is_gone(_rec("01.11.2026"), TODAY)
    # Active / future expiry kept.
    assert not orders.purchase_record_is_gone(_rec("20.01.2027"), TODAY)


def test_gone_never_guesses_unknown_or_unlimited():
    assert not orders.purchase_record_is_gone(_rec("မသိရှိပါ"), TODAY)
    assert not orders.purchase_record_is_gone(_rec(None), TODAY)
    assert not orders.purchase_record_is_gone(
        _rec("01.01.2020", disp_gb="Unlimited"), TODAY)


def test_gone_legacy_sale_row_without_key_link():
    # Resurrected legacy sale: no key, no expiry, bought 2026-10-01
    # for 1 month -> latest possible expiry 2026-10-31, long gone.
    legacy = {"order_id": "s1", "expire_date": "မသိရှိပါ",
              "vpn_key": "N/A", "disp_gb": "25 GB", "months": 1,
              "timestamp": "2026-10-01 10:00:00"}
    assert orders.purchase_record_is_gone(legacy, TODAY)
    recent = dict(legacy, timestamp="2026-12-10 10:00:00")
    assert not orders.purchase_record_is_gone(recent, TODAY)


def test_cleanup_prunes_gone_keeps_active_unknown(isolated_state):
    # Replacement records are NOT exempt (owner #58): an expired
    # replacement record is gone like any other.
    import json
    from bot_app.storage.kv import clear_kv_cache
    history = {"111": [
        _rec("01.11.2026", order_id="gone"),
        _rec("20.01.2027", order_id="active"),
        _rec("01.11.2026", order_id="repl", replacement=True),
        _rec("မသိရှိပါ", order_id="unknown"),
    ], "222": [_rec("01.10.2026", order_id="gone2")]}
    with open(orders.USER_HISTORY_FILE, "w") as f:
        json.dump(history, f)
    clear_kv_cache()
    removed = orders.cleanup_expired_purchase_records(today=TODAY)
    assert removed == 3
    after = orders.load_all_user_history()
    kept_ids = [r["order_id"] for r in after["111"]]
    assert kept_ids == ["active", "unknown"]
    assert "222" not in after


def test_cleanup_no_write_when_nothing_gone(isolated_state):
    import json
    import os
    from bot_app.services import cleanup
    from bot_app.storage.kv import clear_kv_cache
    history = {"111": [_rec("20.01.2027")]}
    with open(orders.USER_HISTORY_FILE, "w") as f:
        json.dump(history, f)
    clear_kv_cache()
    assert orders.cleanup_expired_purchase_records(today=TODAY) == 0
    assert orders.load_all_user_history() == history
    assert not os.path.exists(cleanup.CLEANUP_BACKUP_FILE)


def test_app_purchases_excludes_gone_records(client, monkeypatch):
    import bot_app.routes_app as ra
    from bot_app.timeutil import myanmar_today
    today = myanmar_today()
    fmt = "%d.%m.%Y"
    records = [
        _rec((today - timedelta(days=10)).strftime(fmt), order_id="gone"),
        _rec((today - timedelta(days=1)).strftime(fmt), order_id="grace"),
        _rec((today + timedelta(days=30)).strftime(fmt), order_id="active"),
    ]
    monkeypatch.setattr(ra, "get_user_combined_purchase_records",
                        lambda cid, **kw: records)
    with ra._memory_rl_lock:
        ra._memory_rl.clear()
    resp = client.get(
        "/api/app/purchases",
        headers={"Authorization": f"Bearer {ra._make_app_token(888153)}"})
    assert resp.status_code == 200, resp.get_json()
    ids = [p["order_id"] for p in resp.get_json()["purchases"]]
    assert "gone" not in ids
    assert "grace" in ids and "active" in ids


def test_bonus_buy_non_sg1_returns_message_not_500(
        client, mock_bot, isolated_state, monkeypatch):
    """Regression: get_server_label(server_id) NameError -> 500."""
    import bot_app.routes_app as ra
    from bot_app.services import billing
    monkeypatch.setattr(ra, "get_configured_servers",
                        lambda: [{"id": "1", "name": "SG-1",
                                  "api_url": "https://x"},
                                 {"id": "2", "name": "SG-2",
                                  "api_url": "https://y"}])
    with ra._memory_rl_lock:
        ra._memory_rl.clear()
    uid = 888153
    billing.update_user_balance(uid, 5000)
    billing.add_expiring_bonus_to_wallet(uid, 1000, 30)
    resp = client.post(
        "/api/app/buy",
        headers={"Authorization": f"Bearer {ra._make_app_token(uid)}"},
        json={"plan_code": "starter", "server": "2",
              "renew_key_id": "new", "idempotency_key": "r53-bonus"})
    body = resp.get_json()
    assert resp.status_code == 400, body
    assert body["error"] == "redeem_credit_server"
    assert "Server 1" in body["message"] or "SG-1" in body["message"]
    # No money moved.
    assert billing.get_user_balance(uid) == 6000
