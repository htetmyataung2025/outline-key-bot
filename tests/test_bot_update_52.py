"""Bot Update #52 critical App/backend fixes."""
import bot_app.routes_app as ra
from bot_app.services import outline
from bot_app.services.billing import get_user_balance, update_user_balance


def _auth(uid):
    return {"Authorization": f"Bearer {ra._make_app_token(uid)}"}


def _servers(monkeypatch):
    monkeypatch.setattr(ra, "get_configured_servers", lambda: [
        {"id": "1", "name": "SG-1"}, {"id": "3", "name": "JP"}])
    with ra._memory_rl_lock:
        ra._memory_rl.clear()


def test_action_buy_creates_new_and_response_fields(
        client, mock_bot, isolated_state, monkeypatch):
    _servers(monkeypatch)
    uid = 888152
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ra, "get_user_plan_keys",
                        lambda *a: [{"id": "k1", "name": "Mine"}])
    monkeypatch.setattr(ra, "create_outline_key",
                        lambda *a, **k: ("ss://new#Mine", "Mine", "20.01.2027"))
    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "starter", "server": "1", "action": "buy",
        "idempotency_key": "r52-action-buy"})
    body = resp.get_json()
    assert body["status"] == "ok", body
    assert body["server_id"] == "1" and "key_id" in body
    assert body["data_limit_bytes"] == 25 * 1000 ** 3
    assert body["data_used_bytes"] == 0
    assert body["balance_total_ks"] == 4000
    assert "balance_main_ks" in body and "balance_bonus_ks" in body
    assert get_user_balance(uid) == 4000


def test_no_action_still_choose(client, mock_bot, isolated_state, monkeypatch):
    _servers(monkeypatch)
    uid = 888153
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ra, "get_user_plan_keys",
                        lambda *a: [{"id": "k1", "name": "Mine"}])
    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "starter", "server": "1",
        "idempotency_key": "r52-choose"})
    assert resp.get_json()["status"] == "choose"
    assert get_user_balance(uid) == 5000


def test_create_key_zero_gb_refused_not_unlimited():
    assert outline.create_outline_key("1", "U", custom_gb=0) == (None, None, None)


def test_points_redeem_unknown_server_no_deduct(
        client, mock_bot, isolated_state, monkeypatch):
    _servers(monkeypatch)
    called = []
    monkeypatch.setattr(ra, "redeem_starter",
                        lambda cid: called.append(cid) or {"ok": True})
    resp = client.post("/api/app/points/redeem", headers=_auth(888154),
                       json={"server_id": "99"})
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "unknown_server"
    assert called == []


def test_points_redeem_stock_and_actual_server_idempotent(
        client, mock_bot, isolated_state, monkeypatch):
    _servers(monkeypatch)
    _kv = {}
    monkeypatch.setattr(ra, "redis_get", lambda k: _kv.get(k))
    monkeypatch.setattr(ra, "redis_set", lambda k, v: _kv.__setitem__(k, v))
    monkeypatch.setattr(ra, "stock_available", lambda s, p: False)
    called = []
    monkeypatch.setattr(ra, "redeem_starter",
                        lambda cid: called.append(cid) or {"ok": True})
    resp = client.post("/api/app/points/redeem", headers=_auth(888155),
                       json={"server_id": "3"})
    assert resp.get_json()["error"] == "server_stock_out"
    assert called == []

    monkeypatch.setattr(ra, "stock_available", lambda s, p: True)
    recorded = []
    monkeypatch.setattr(ra, "record_stock_sale",
                        lambda s, p: recorded.append(s))
    monkeypatch.setattr(ra, "redeem_starter",
                        lambda cid: {"ok": True, "new_balance": 100})
    monkeypatch.setattr(ra, "create_outline_key",
                        lambda *a, **k: ("ss://pts#Mine", "Mine", "20.01.2027"))
    payload = {"server_id": "3", "idempotency_key": "r52-redeem"}
    r1 = client.post("/api/app/points/redeem", headers=_auth(888155), json=payload)
    r2 = client.post("/api/app/points/redeem", headers=_auth(888155), json=payload)
    assert r1.get_json()["server_id"] == "3"
    assert r1.get_json()["server_label"]
    assert r2.get_json()["order_id"] == r1.get_json()["order_id"]
    assert recorded == ["3"]


def test_topup_requires_image(client, mock_bot, isolated_state, monkeypatch):
    _servers(monkeypatch)
    resp = client.post("/api/app/topup", headers=_auth(888156),
                       json={"amount": 2000, "method": "KBZ"})
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "image_required"


def test_plan_code_for_name():
    assert ra._plan_code_for_name("Starter Plan (Points Reward)") == "starter"
    assert ra._plan_code_for_name("Ultimate VIP Plan") == "ultimate"


def _replace_setup(monkeypatch, limit_bytes, used_bytes):
    from datetime import datetime
    from types import SimpleNamespace
    from bot_app.config import ADMIN_CHAT_IDS
    from bot_app.handlers import keys as K
    monkeypatch.setattr(K, "myanmar_now", lambda: datetime(2026, 10, 2))
    monkeypatch.setattr(K, "resolve_server_api_url",
                        lambda sid: "https://s2.example.com/api")
    live = {"id": "k7", "name": "Htet (720000999) 30.11.2026",
            "accessUrl": "ss://old"}
    if limit_bytes is not None:
        live["dataLimit"] = {"bytes": limit_bytes}

    class R:
        status_code = 200
        def __init__(self, p): self._p = p
        def json(self): return self._p

    def fake_get(url, *a, **k):
        if url.endswith("/access-keys"):
            return R({"accessKeys": [live]})
        return R({"bytesTransferredByUserId": {"k7": used_bytes}})

    monkeypatch.setattr(K.requests, "get", fake_get)
    call = SimpleNamespace(
        id="cb52", data="replace_srv1_2_k7_720000999_500_30.11.2026",
        message=SimpleNamespace(
            chat=SimpleNamespace(id=int(ADMIN_CHAT_IDS[0])),
            message_id=5201, text="req"))
    return K, call


def test_replacement_data_full_refused(isolated_state, mock_bot, monkeypatch):
    K, call = _replace_setup(monkeypatch, 100 * 1000 ** 3, 100 * 1000 ** 3)
    created = []
    monkeypatch.setattr(K, "create_outline_key",
                        lambda *a, **k: created.append(k) or ("ss://n", "n", "30.11.2026"))
    K.handle_admin_replace_callback(call)
    assert created == []


def test_replacement_unlimited_stays_unlimited(isolated_state, mock_bot, monkeypatch):
    from types import SimpleNamespace
    K, call = _replace_setup(monkeypatch, None, 0)
    call.message.message_id = 5202
    created = {}
    monkeypatch.setattr(K.requests, "delete",
                        lambda *a, **k: SimpleNamespace(status_code=200))
    monkeypatch.setattr(K, "create_outline_key",
                        lambda *a, **k: created.update(k) or ("ss://n", "n", "30.11.2026"))
    K.handle_admin_replace_callback(call)
    assert created.get("unlimited_data") is True
    assert created.get("custom_gb") is None
