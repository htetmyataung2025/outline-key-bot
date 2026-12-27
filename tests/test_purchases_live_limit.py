"""Purchases: newest record per key carries live registry limit/key_id.

Renewed Ultimate records each say "500 GB" while the live cumulative
limit is 1000 GB; History Add / auto-restore must seed 1000 GB at once
instead of waiting for a key-detail refresh.
"""
from datetime import timedelta

GB = 1_000_000_000
KEY = "ss://aes-256-gcm:pw1@sg1.example.com:443#Ultimate"


def _rec(order_id, expire, **kw):
    r = {"order_id": order_id, "expire_date": expire, "vpn_key": KEY,
         "disp_gb": "500 GB", "months": 1, "server": "1",
         "plan_name": "Ultimate VIP", "timestamp": "21/12/2026 (10:00 AM)"}
    r.update(kw)
    return r


def _entry(**kw):
    e = {"server": "1", "key_id": "42", "name": "Htet (888153) 19.02.2027",
         "access_url": KEY, "limit_bytes": 1000 * GB,
         "expire_date": "19.02.2027", "chat_id": "888153"}
    e.update(kw)
    return e


def _get(client, monkeypatch, records, registry):
    import bot_app.routes_app as ra
    monkeypatch.setattr(ra, "get_user_combined_purchase_records",
                        lambda cid, **kw: records)
    monkeypatch.setattr(ra, "load_persistent_keys", lambda: registry)
    with ra._memory_rl_lock:
        ra._memory_rl.clear()
    resp = client.get(
        "/api/app/purchases",
        headers={"Authorization": f"Bearer {ra._make_app_token(888153)}"})
    assert resp.status_code == 200, resp.get_json()
    return {p["order_id"]: p for p in resp.get_json()["purchases"]}


def _dates():
    from bot_app.timeutil import myanmar_today
    today = myanmar_today()
    return ((today + timedelta(days=30)).strftime("%d.%m.%Y"),
            (today + timedelta(days=60)).strftime("%d.%m.%Y"))


def test_newest_record_gets_cumulative_limit_older_gets_null(
        client, monkeypatch):
    d30, d60 = _dates()
    records = [_rec("orig", d30), _rec("renew", d60)]
    out = _get(client, monkeypatch, records, {"1:42": _entry()})
    assert out["renew"]["key_id"] == "42"
    assert out["renew"]["limit_bytes"] == 1000 * GB
    assert out["renew"]["data_limit_bytes"] == 1000 * GB
    assert out["orig"]["key_id"] is None
    assert out["orig"]["limit_bytes"] is None


def test_other_owners_registry_entry_never_matched(client, monkeypatch):
    _, d60 = _dates()
    out = _get(client, monkeypatch, [_rec("renew", d60)],
               {"1:42": _entry(chat_id="999999")})
    assert out["renew"]["key_id"] is None
    assert out["renew"]["limit_bytes"] is None


def test_unlimited_limit_is_null_but_key_id_present(client, monkeypatch):
    _, d60 = _dates()
    out = _get(client, monkeypatch, [_rec("renew", d60)],
               {"1:42": _entry(limit_bytes=0)})
    assert out["renew"]["key_id"] == "42"
    assert out["renew"]["limit_bytes"] is None


def test_registry_failure_never_breaks_history(client, monkeypatch):
    import bot_app.routes_app as ra
    _, d60 = _dates()
    monkeypatch.setattr(ra, "get_user_combined_purchase_records",
                        lambda cid, **kw: [_rec("renew", d60)])
    monkeypatch.setattr(
        ra, "load_persistent_keys",
        lambda: (_ for _ in ()).throw(RuntimeError("kv down")))
    with ra._memory_rl_lock:
        ra._memory_rl.clear()
    resp = client.get(
        "/api/app/purchases",
        headers={"Authorization": f"Bearer {ra._make_app_token(888153)}"})
    assert resp.status_code == 200
    assert resp.get_json()["purchases"][0]["limit_bytes"] is None
