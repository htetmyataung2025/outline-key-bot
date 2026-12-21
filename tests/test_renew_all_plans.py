"""Bot Update #49: every normal plan renews its own key (Bot + App API).

Same-plan only, before expiry incl. expiry day, GB carry-over
max(old limit, used)+quota, days +30 with remaining carried, bonus
never pays a renewal, manual/HMA excluded.
"""
from datetime import datetime

import pytest

import bot_app.routes_app as ra
from bot_app.config import PLANS
from bot_app.services import outline, settings as settings_svc
from bot_app.services.billing import get_user_balance, update_user_balance
from bot_app.services.orders import save_user_purchase_record

_SERVERS = [{"id": 1, "name": "Server 1 (SG-1)",
             "api_url": "https://sg1.example.com/api"}]
GB = 1000 ** 3


@pytest.fixture
def settings_stub(monkeypatch):
    monkeypatch.setattr(settings_svc, "get_system_settings",
                        lambda force_refresh=False: {"servers": _SERVERS})
    monkeypatch.setattr(settings_svc, "invalidate_settings_cache",
                        lambda reset_fallback=False: None)
    import bot_app.config as cfg
    monkeypatch.setattr(cfg, "OUTLINE_API_URL_1", "")


class FakeResp:
    status_code = 200

    def __init__(self, payload):
        self._p = payload

    def json(self):
        return self._p


def _keys_get(keys, metrics=None):
    def fake_get(url, **kw):
        if url.endswith("/access-keys"):
            return FakeResp({"accessKeys": keys})
        if url.endswith("/metrics/transfer"):
            return FakeResp({"bytesTransferredByUserId": metrics or {}})
        return FakeResp({})
    return fake_get


def test_is_renewable_plan_excludes_manual_and_hma():
    assert outline.is_renewable_plan("starter", PLANS.get("starter"))
    assert outline.is_renewable_plan("ultimate", PLANS.get("ultimate"))
    assert not outline.is_renewable_plan(
        "custom_1m", {"name": "Custom", "manual": True})
    assert not outline.is_renewable_plan(
        "hma_x", {"name": "HMA Plan", "manual": False})


def test_get_user_plan_keys_same_plan_only_and_expiry_day(
        settings_stub, monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "myanmar_now",
                        lambda: datetime(2026, 12, 21))
    save_user_purchase_record(555, "#A1", "Premium Plan", "100 GB", 1,
                              "4,000 Ks", "1", "21.12.2026",
                              "ss://prem@h:443#x")
    save_user_purchase_record(555, "#A2", "Starter Plan", "25 GB", 1,
                              "1,000 Ks", "1", "10.01.2027",
                              "ss://star@h:443#x")
    keys = [
        # Premium, expires TODAY -> still renewable
        {"id": "p1", "name": "Aung (555) 21.12.2026",
         "accessUrl": "ss://prem@h:443", "dataLimit": {"bytes": 100 * GB}},
        # Starter key must not appear for Premium
        {"id": "s1", "name": "Aung (555) (2) 10.01.2027",
         "accessUrl": "ss://star@h:443", "dataLimit": {"bytes": 25 * GB}},
        # Expired yesterday -> excluded
        {"id": "p0", "name": "Aung (555) (3) 20.12.2026",
         "accessUrl": "ss://prem@h:443", "dataLimit": {"bytes": 100 * GB}},
        # Someone else's key
        {"id": "x1", "name": "Bo (777) 10.01.2027",
         "accessUrl": "ss://prem@h:443", "dataLimit": {"bytes": 100 * GB}},
    ]
    monkeypatch.setattr(outline.requests, "get", _keys_get(keys))
    got = outline.get_user_plan_keys(555, "1", "premium",
                                     PLANS.get("premium"))
    assert [k["id"] for k in got] == ["p1"]


def test_renew_specific_key_carryover_premium(
        settings_stub, monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "myanmar_now",
                        lambda: datetime(2026, 12, 21))
    puts = {}

    def fake_put(url, **kw):
        if url.endswith("/data-limit"):
            puts["limit"] = kw.get("json", {}).get("limit", {}).get("bytes")
        return FakeResp({})

    keys = [{"id": "p1", "name": "Aung (555) 21.12.2026",
             "accessUrl": "ss://prem@h:443",
             "dataLimit": {"bytes": 100 * GB}}]
    monkeypatch.setattr(outline.requests, "get",
                        _keys_get(keys, {"p1": 60 * GB}))
    monkeypatch.setattr(outline.requests, "put", fake_put)
    _k, _n, exp = outline.renew_specific_key("1", "p1", 100 * GB)
    # Expiry day + 30; total max(100,60)+100 = 200 GB (used 60, left 140)
    assert exp == "20.01.2027"
    assert puts["limit"] == 200 * GB


def test_renew_specific_key_refuses_expired(
        settings_stub, monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "myanmar_now",
                        lambda: datetime(2026, 12, 22))
    keys = [{"id": "p1", "name": "Aung (555) 21.12.2026",
             "accessUrl": "ss://prem@h:443",
             "dataLimit": {"bytes": 100 * GB}}]
    monkeypatch.setattr(outline.requests, "get", _keys_get(keys))
    assert outline.renew_specific_key("1", "p1", 100 * GB) == (None, None, None)


# --- App API ---------------------------------------------------------------

def _auth(uid):
    return {"Authorization": f"Bearer {ra._make_app_token(uid)}"}


@pytest.fixture(autouse=True)
def _app_servers(monkeypatch):
    monkeypatch.setattr(ra, "get_configured_servers",
                        lambda: [{"id": "1", "name": "SG-1",
                                  "api_url": "https://x"}])
    with ra._memory_rl_lock:
        ra._memory_rl.clear()


def test_app_buy_starter_choose_then_renew(
        client, mock_bot, isolated_state, monkeypatch):
    uid = 888100
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ra, "get_user_plan_keys",
                        lambda c, s, code, plan: [
                            {"id": "k1", "name": "Mine 10.01.2027",
                             "server": "1", "expire_date": "10.01.2027"}])
    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "starter", "server": "1",
        "idempotency_key": "r49-choose"})
    assert resp.get_json()["status"] == "choose"
    assert get_user_balance(uid) == 5000  # no debit yet

    calls = []
    monkeypatch.setattr(ra, "renew_specific_key",
                        lambda srv, kid, b, **k: calls.append((srv, kid, b))
                        or ("ss://k#Mine", "Mine", "09.02.2027"))
    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "starter", "server": "1", "renew_key_id": "k1",
        "idempotency_key": "r49-renew"})
    assert resp.get_json()["status"] == "ok"
    assert calls == [("1", "k1", 25 * GB)]
    assert get_user_balance(uid) == 4000


def test_app_buy_renew_bonus_cannot_pay(
        client, mock_bot, isolated_state, monkeypatch):
    uid = 888101
    # 500 main + 1000 bonus: renewal (1000) must fail on main alone.
    update_user_balance(uid, 500)
    from bot_app.services.billing import add_expiring_bonus_to_wallet
    add_expiring_bonus_to_wallet(uid, 1000, 30)
    monkeypatch.setattr(ra, "get_user_plan_keys",
                        lambda c, s, code, plan: [{"id": "k1", "name": "M"}])
    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "starter", "server": "1", "renew_key_id": "k1",
        "idempotency_key": "r49-bonus"})
    assert resp.status_code == 402
