"""Regression tests for the bot-side audit fixes (keys / Outline / registry /
admin), agent area B — findings C6, C7, C8, H3, H4, H5, H6, H10, M4, M12,
M13, M15, M16, M18, M19, M20, M23 (audit 2026-12-05).

Patterns follow the existing suite: mocked Outline HTTP (``requests``),
``mock_bot`` for Telegram, ``isolated_state`` for file-backed stores, zero
network.
"""

from datetime import datetime
from types import SimpleNamespace

import pytest

from bot_app.config import ADMIN_CHAT_IDS
from bot_app.handlers import keys as K
from bot_app.services import outline, registry as reg
from bot_app.services import settings as settings_svc

ADMIN = str(ADMIN_CHAT_IDS[0])
CUST = 720000999
GB = 1000 ** 3

_SERVERS = [
    {"id": 1, "name": "Server 1 (SG-1)", "api_url": "https://sg1.example.com/api"},
    {"id": 2, "name": "Server 2 (SG-2)", "api_url": "https://sg2.example.com/api"},
    {"id": 3, "name": "Server 3 (JP)", "api_url": "https://jp.example.com/api"},
    {"id": 4, "name": "Server 4 (US)", "api_url": "https://us.example.com/api"},
]


@pytest.fixture
def settings_stub(monkeypatch):
    monkeypatch.setattr(
        settings_svc, "get_system_settings",
        lambda force_refresh=False: {"servers": _SERVERS},
    )
    monkeypatch.setattr(settings_svc, "invalidate_settings_cache", lambda reset_fallback=False: None)
    import bot_app.config as cfg
    monkeypatch.setattr(cfg, "OUTLINE_API_URL_1", "")
    monkeypatch.setattr(cfg, "OUTLINE_API_URL_2", "")
    monkeypatch.setattr(cfg, "OUTLINE_API_URL_3", "")


class FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._p = payload or {}

    def json(self):
        return self._p


def _keys_and_metrics_get(keys, usage=None, metrics_status=200, keys_status=200):
    """Fake requests.get serving /access-keys and /metrics/transfer."""
    usage = usage or {}

    def fake_get(url, *a, **k):
        if url.endswith("/access-keys"):
            return FakeResp(keys_status, {"accessKeys": keys})
        if url.endswith("/metrics/transfer"):
            return FakeResp(metrics_status, {"bytesTransferredByUserId": usage})
        return FakeResp(404, {})

    return fake_get


def _alerts(mock_bot):
    return [
        args[1]
        for args, kw in mock_bot.calls["answer_callback"]
        if kw.get("show_alert") and len(args) > 1
    ]


# ---------------------------------------------------------------------------
# C6 — key replacement: create first, verify owner + live remaining GB,
# delete only after create succeeds, never silent on delete failure.
# ---------------------------------------------------------------------------

def _replace_call(exp_date, rem="10.0", msg_id=600):
    return SimpleNamespace(
        id="cb1", data=f"replace_srv1_2_k7_{CUST}_{rem}_{exp_date}",
        message=SimpleNamespace(chat=SimpleNamespace(id=int(ADMIN)), message_id=msg_id, text="req"),
    )


def _stub_replace_live(monkeypatch, key_name="Htet (720000999) 30.11.2026",
                       limit_bytes=100 * GB, used_bytes=30 * GB,
                       metrics_status=200):
    monkeypatch.setattr(K, "myanmar_now", lambda: datetime(2026, 10, 2))
    monkeypatch.setattr(K, "resolve_server_api_url", lambda sid: "https://s2.example.com/api")
    live_key = {"id": "k7", "name": key_name, "accessUrl": "ss://old",
                "dataLimit": {"bytes": limit_bytes}}
    monkeypatch.setattr(
        K.requests, "get",
        _keys_and_metrics_get([live_key], {"k7": used_bytes}, metrics_status=metrics_status))


def test_c6_create_first_then_delete_with_live_remaining_gb(isolated_state, mock_bot, monkeypatch):
    _stub_replace_live(monkeypatch)
    order = []
    monkeypatch.setattr(K.requests, "delete",
                        lambda *a, **k: order.append("delete") or SimpleNamespace(status_code=200))
    created = {}
    monkeypatch.setattr(K, "create_outline_key",
                        lambda *a, **k: order.append("create") or created.update(k) or ("ss://new#n", "n", "30.11.2026"))

    K.handle_admin_replace_callback(_replace_call("30.11.2026", msg_id=601))

    assert order == ["create", "delete"]
    # Live remaining: 100 GB limit - 30 GB used = 70 GB, NOT the callback's 10.0.
    assert created.get("custom_gb") == 70.0
    assert any(str(cid) == str(CUST) for cid, _t in mock_bot.calls["send_message"])


def test_c6_create_failure_keeps_old_key(isolated_state, mock_bot, monkeypatch):
    _stub_replace_live(monkeypatch)
    deleted = []
    monkeypatch.setattr(K.requests, "delete", lambda *a, **k: deleted.append(a))
    monkeypatch.setattr(K, "create_outline_key", lambda *a, **k: (None, None, None))

    K.handle_admin_replace_callback(_replace_call("30.11.2026", msg_id=602))

    assert deleted == []
    assert any("Key အဟောင်း မထိထားပါ" in t for t in _alerts(mock_bot))


def test_c6_delete_failure_is_reported_not_silent(isolated_state, mock_bot, monkeypatch):
    _stub_replace_live(monkeypatch)
    monkeypatch.setattr(K.requests, "delete", lambda *a, **k: SimpleNamespace(status_code=500))
    monkeypatch.setattr(K, "create_outline_key", lambda *a, **k: ("ss://new#n", "n", "30.11.2026"))

    K.handle_admin_replace_callback(_replace_call("30.11.2026", msg_id=603))

    # Customer still gets the new key, but the admin is told explicitly
    # the old key is still live.
    edits = [args[0] for args, _kw in mock_bot.calls["edit_message_text"]]
    assert any("WARNING" in e and "ဖျက်မရပါ" in e for e in edits), edits
    assert any("ဖျက်မရပါ" in t for t in _alerts(mock_bot))
    assert any(str(cid) == str(CUST) for cid, _t in mock_bot.calls["send_message"])


def test_c6_owner_mismatch_rejected(isolated_state, mock_bot, monkeypatch):
    _stub_replace_live(monkeypatch, key_name="Other (99999999999) 30.11.2026")
    created, deleted = [], []
    monkeypatch.setattr(K.requests, "delete", lambda *a, **k: deleted.append(a))
    monkeypatch.setattr(K, "create_outline_key", lambda *a, **k: created.append(k) or ("ss://n", "n", "x"))

    K.handle_admin_replace_callback(_replace_call("30.11.2026", msg_id=604))

    assert created == [] and deleted == []
    assert any("မကိုက်ပါ" in t for t in _alerts(mock_bot))


def test_c6_metrics_failure_rejected(isolated_state, mock_bot, monkeypatch):
    _stub_replace_live(monkeypatch, metrics_status=500)
    created, deleted = [], []
    monkeypatch.setattr(K.requests, "delete", lambda *a, **k: deleted.append(a))
    monkeypatch.setattr(K, "create_outline_key", lambda *a, **k: created.append(k) or ("ss://n", "n", "x"))

    K.handle_admin_replace_callback(_replace_call("30.11.2026", msg_id=605))

    assert created == [] and deleted == []
    assert any("စစ်ဆေးလို့မရပါ" in t for t in _alerts(mock_bot))


# ---------------------------------------------------------------------------
# H10 — unparseable expiry rejects the replacement before anything is created.
# ---------------------------------------------------------------------------

def test_h10_unparseable_expiry_creates_nothing(isolated_state, mock_bot, monkeypatch):
    monkeypatch.setattr(K, "myanmar_now", lambda: datetime(2026, 10, 2))
    created, deleted = [], []
    monkeypatch.setattr(K.requests, "delete", lambda *a, **k: deleted.append(a))
    monkeypatch.setattr(K, "create_outline_key", lambda *a, **k: created.append(k) or ("ss://n", "n", "x"))

    K.handle_admin_replace_callback(_replace_call("မသိရှိပါ", msg_id=606))

    assert created == [] and deleted == []
    assert any("ဖတ်မရပါ" in t for t in _alerts(mock_bot))


# ---------------------------------------------------------------------------
# C7 — name / data-limit PUTs are status-checked (retry once); on failure
# the just-created key is deleted (create) or the renewal is refused.
# ---------------------------------------------------------------------------

def _stub_create_env(monkeypatch, settings_stub):
    monkeypatch.setattr(outline, "myanmar_now", lambda: datetime(2026, 10, 2))
    monkeypatch.setattr(outline.requests, "get",
                        lambda url, **kw: FakeResp(200, {"accessKeys": []}))


def test_c7_create_name_put_failure_deletes_key(settings_stub, monkeypatch, isolated_state):
    _stub_create_env(monkeypatch, settings_stub)
    monkeypatch.setattr(outline.requests, "post",
                        lambda url, **kw: FakeResp(201, {"id": "nk", "accessUrl": "ss://new"}))
    monkeypatch.setattr(outline.requests, "put", lambda url, **kw: FakeResp(500, {}))
    deleted = []
    monkeypatch.setattr(outline.requests, "delete", lambda url, **kw: deleted.append(url))

    key, _name, _exp = outline.create_outline_key(
        "1", "TestUser", plan_info={"bytes": 25 * GB}, target_chat_id="7654321")

    assert key is None
    assert deleted == ["https://sg1.example.com/api/access-keys/nk"]


def test_c7_create_limit_put_failure_deletes_key(settings_stub, monkeypatch, isolated_state):
    _stub_create_env(monkeypatch, settings_stub)
    monkeypatch.setattr(outline.requests, "post",
                        lambda url, **kw: FakeResp(201, {"id": "nk", "accessUrl": "ss://new"}))

    def fake_put(url, **kw):
        return FakeResp(204, {}) if url.endswith("/name") else FakeResp(500, {})

    monkeypatch.setattr(outline.requests, "put", fake_put)
    deleted = []
    monkeypatch.setattr(outline.requests, "delete", lambda url, **kw: deleted.append(url))

    key, _name, _exp = outline.create_outline_key(
        "1", "TestUser", plan_info={"bytes": 25 * GB}, target_chat_id="7654321")

    assert key is None
    assert deleted == ["https://sg1.example.com/api/access-keys/nk"]


def test_c7_create_put_retry_once_succeeds(settings_stub, monkeypatch, isolated_state):
    _stub_create_env(monkeypatch, settings_stub)
    monkeypatch.setattr(outline.requests, "post",
                        lambda url, **kw: FakeResp(201, {"id": "nk", "accessUrl": "ss://new"}))
    attempts = {"name": 0}

    def fake_put(url, **kw):
        if url.endswith("/name"):
            attempts["name"] += 1
            return FakeResp(500, {}) if attempts["name"] == 1 else FakeResp(204, {})
        return FakeResp(204, {})

    monkeypatch.setattr(outline.requests, "put", fake_put)
    deleted = []
    monkeypatch.setattr(outline.requests, "delete", lambda url, **kw: deleted.append(url))

    key, _name, _exp = outline.create_outline_key(
        "1", "TestUser", plan_info={"bytes": 25 * GB}, target_chat_id="7654321")

    assert key is not None
    assert attempts["name"] == 2
    assert deleted == []


def test_c7_renew_limit_put_failure_restores_name(settings_stub, monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "myanmar_now", lambda: datetime(2026, 10, 2))
    old_key = {"id": "k1", "name": "Htet (12345) 30.10.2026", "accessUrl": "ss://old"}
    monkeypatch.setattr(outline.requests, "get",
                        _keys_and_metrics_get([old_key], {"k1": 100 * GB}))
    puts = []

    def fake_put(url, **kw):
        puts.append((url, (kw.get("data") or {}).get("name")))
        return FakeResp(204, {}) if url.endswith("/name") else FakeResp(500, {})

    monkeypatch.setattr(outline.requests, "put", fake_put)

    result = outline.renew_specific_unlimited_key("1", "k1", months_count=1)

    assert result == (None, None, None)
    name_puts = [name for url, name in puts if url.endswith("/name")]
    # New name attempted, then the ORIGINAL name restored on limit failure.
    assert name_puts == ["Htet (12345) 29.11.2026", "Htet (12345) 30.10.2026"]


# ---------------------------------------------------------------------------
# C8 — failed metrics fetch fails the renewal / top-up; never used=0.
# ---------------------------------------------------------------------------

def test_c8_renew_metrics_failure_returns_none(settings_stub, monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "myanmar_now", lambda: datetime(2026, 10, 2))
    old_key = {"id": "k1", "name": "Htet (12345) 30.10.2026", "accessUrl": "ss://old"}
    monkeypatch.setattr(outline.requests, "get",
                        _keys_and_metrics_get([old_key], {"k1": 400 * GB}, metrics_status=500))
    puts = []
    monkeypatch.setattr(outline.requests, "put", lambda url, **kw: puts.append(url) or FakeResp(204, {}))

    assert outline.renew_specific_unlimited_key("1", "k1", months_count=1) == (None, None, None)
    assert puts == []  # no limit PUT computed from used=0


def test_c8_topup_metrics_failure_makes_no_put(monkeypatch):
    import bot_app.routes_admin as ra
    monkeypatch.setattr("bot_app.services.outline.get_server_api_url",
                        lambda sid: "https://sg1.example.com/api")
    monkeypatch.setattr("requests.get", lambda url, **kw: FakeResp(500, {}))
    puts = []
    monkeypatch.setattr("requests.put", lambda url, **kw: puts.append(url) or FakeResp(204, {}))

    out = ra._apply_data_topup("1", "77", 50)

    assert out["applied"] is False
    assert "error" in out
    assert puts == []


# ---------------------------------------------------------------------------
# H3 — renew_or_create: failed key-list fetch mints NOTHING; multiple
# matches fail instead of silently renewing the first.
# ---------------------------------------------------------------------------

def test_h3_key_list_failure_mints_nothing(settings_stub, monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "myanmar_now", lambda: datetime(2026, 10, 2))
    monkeypatch.setattr(outline.requests, "get", lambda url, **kw: FakeResp(500, {}))
    posted = []
    monkeypatch.setattr(outline.requests, "post", lambda url, **kw: posted.append(url) or FakeResp(201, {}))

    assert outline.renew_or_create_unlimited_key("1", "Aung", "999", months_count=1) == (None, None, None, False)
    assert posted == []


def test_h3_multiple_matches_fail_closed(settings_stub, monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "myanmar_now", lambda: datetime(2026, 10, 2))
    keys = [
        {"id": "k1", "name": "Aung (999) 01.01.2027", "accessUrl": "ss://one", "dataLimit": {"bytes": 500 * 1000**3}},
        {"id": "k2", "name": "Aung (999) 01.06.2027", "accessUrl": "ss://two", "dataLimit": {"bytes": 500 * 1000**3}},
    ]
    monkeypatch.setattr(outline.requests, "get", _keys_and_metrics_get(keys, {}))
    puts = []
    monkeypatch.setattr(outline.requests, "put", lambda url, **kw: puts.append(url) or FakeResp(204, {}))

    assert outline.renew_or_create_unlimited_key("1", "Aung", "999", months_count=1) == (None, None, None, False)
    assert puts == []


def test_h3_explicit_key_id_selects_one_of_many(settings_stub, monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "myanmar_now", lambda: datetime(2026, 10, 2))
    keys = [
        {"id": "k1", "name": "Aung (999) 01.01.2027", "accessUrl": "ss://one", "dataLimit": {"bytes": 500 * 1000**3}},
        {"id": "k2", "name": "Aung (999) 01.06.2027", "accessUrl": "ss://two", "dataLimit": {"bytes": 500 * 1000**3}},
    ]
    monkeypatch.setattr(outline.requests, "get", _keys_and_metrics_get(keys, {}))
    monkeypatch.setattr(outline.requests, "put", lambda url, **kw: FakeResp(204, {}))

    final_key, _name, _exp, renewed = outline.renew_or_create_unlimited_key(
        "1", "Aung", "999", months_count=1, key_id="k2")

    assert renewed is True
    assert final_key.startswith("ss://two#")


def test_h3_single_match_still_renews(settings_stub, monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "myanmar_now", lambda: datetime(2026, 10, 2))
    keys = [{"id": "k9", "name": "Aung (999) 20.10.2026", "accessUrl": "ss://u", "dataLimit": {"bytes": 500 * 1000**3}}]
    monkeypatch.setattr(outline.requests, "get", _keys_and_metrics_get(keys, {}))
    monkeypatch.setattr(outline.requests, "put", lambda url, **kw: FakeResp(204, {}))

    _key, _name, exp, renewed = outline.renew_or_create_unlimited_key("1", "Aung", "999", months_count=1)

    assert renewed is True
    assert exp == "19.11.2026"


# ---------------------------------------------------------------------------
# H4 — server-scoped extend route; old route requires server_id in body.
# ---------------------------------------------------------------------------

def _seed_extend_keys():
    reg.save_persistent_key(server_num="1", key_id="42", name="cust_a 01.01.2030",
                            access_url="ss://conf42a")
    reg.save_persistent_key(server_num="3", key_id="42", name="cust_b 01.01.2030",
                            access_url="ss://conf42b")


def _admin_headers(make_telegram_init_data):
    return {"X-Telegram-Init-Data": make_telegram_init_data(user_id=111000111)}


def test_h4_scoped_route_extends_only_that_server(client, make_telegram_init_data, monkeypatch):
    _seed_extend_keys()
    monkeypatch.setattr("bot_app.services.outline.get_server_api_url", lambda sid: None)

    resp = client.post("/api/admin/keys/3/42/extend", json={"add_days": 30},
                       headers=_admin_headers(make_telegram_init_data))

    assert resp.status_code == 200
    registry = reg.load_persistent_keys()
    assert registry["3_42"]["expire_date"] == "31/01/2030"
    assert registry["1_42"]["expire_date"] == "01.01.2030"


def test_h4_old_route_requires_server_id(client, make_telegram_init_data, monkeypatch):
    _seed_extend_keys()
    monkeypatch.setattr("bot_app.services.outline.get_server_api_url", lambda sid: None)

    resp = client.post("/api/admin/keys/42/extend", json={"add_days": 30},
                       headers=_admin_headers(make_telegram_init_data))

    assert resp.status_code == 400
    registry = reg.load_persistent_keys()
    assert registry["1_42"]["expire_date"] == "01.01.2030"
    assert registry["3_42"]["expire_date"] == "01.01.2030"


def test_h4_old_route_with_server_id_extends_that_server(client, make_telegram_init_data, monkeypatch):
    _seed_extend_keys()
    monkeypatch.setattr("bot_app.services.outline.get_server_api_url", lambda sid: None)

    resp = client.post("/api/admin/keys/42/extend", json={"add_days": 30, "server_id": "1"},
                       headers=_admin_headers(make_telegram_init_data))

    assert resp.status_code == 200
    registry = reg.load_persistent_keys()
    assert registry["1_42"]["expire_date"] == "31/01/2030"
    assert registry["3_42"]["expire_date"] == "01.01.2030"


# ---------------------------------------------------------------------------
# H6 — extend fails closed (502, registry untouched) when the server name
# PUT fails; succeeds only after the PUT succeeds.
# ---------------------------------------------------------------------------

def test_h6_name_put_failure_returns_502_registry_untouched(client, make_telegram_init_data, monkeypatch):
    reg.save_persistent_key(server_num="1", key_id="99", name="user 01.01.2030",
                            access_url="ss://conf99")
    monkeypatch.setattr("bot_app.services.outline.get_server_api_url",
                        lambda sid: "https://sg1.example.com/api")

    def fake_get(url, *a, **k):
        return FakeResp(200, {"accessKeys": [
            {"id": "99", "name": "user 01.01.2030", "accessUrl": "ss://conf99"}]})

    monkeypatch.setattr("requests.get", fake_get)
    monkeypatch.setattr("requests.put", lambda url, **kw: FakeResp(500, {}))

    resp = client.post("/api/admin/keys/1/99/extend", json={"add_days": 30},
                       headers=_admin_headers(make_telegram_init_data))

    assert resp.status_code == 502
    assert reg.load_persistent_keys()["1_99"]["expire_date"] == "01.01.2030"


def test_h6_name_put_success_updates_registry(client, make_telegram_init_data, monkeypatch):
    reg.save_persistent_key(server_num="1", key_id="99", name="user 01.01.2030",
                            access_url="ss://conf99")
    monkeypatch.setattr("bot_app.services.outline.get_server_api_url",
                        lambda sid: "https://sg1.example.com/api")

    def fake_get(url, *a, **k):
        return FakeResp(200, {"accessKeys": [
            {"id": "99", "name": "user 01.01.2030", "accessUrl": "ss://conf99"}]})

    monkeypatch.setattr("requests.get", fake_get)
    monkeypatch.setattr("requests.put", lambda url, **kw: FakeResp(204, {}))

    resp = client.post("/api/admin/keys/1/99/extend", json={"add_days": 30},
                       headers=_admin_headers(make_telegram_init_data))

    assert resp.status_code == 200
    entry = reg.load_persistent_keys()["1_99"]
    assert entry["expire_date"] == "31/01/2030"
    assert "31.01.2030" in entry["name"]


# ---------------------------------------------------------------------------
# H5 — registry fallback mirrors the live branch; sync prunes live-missing
# keys but never phantoms; save preserves only on None.
# ---------------------------------------------------------------------------

def _fallback_registry():
    return {
        "1_9": {"server": "1", "key_id": "9", "name": "Hsu (5097053231) 01.01.2027",
                "access_url": "ss://VVNEUkVUX1VTX1NFQ1JFVF9IZXJl@us.hma.qzz.io:443/?outline=1#Hsu",
                "limit_bytes": 25 * GB, "expire_date": "01.01.2027",
                "order_id": "N/A", "chat_id": "5097053231"},
        "1_7": {"server": "1", "key_id": "7", "name": "",
                "access_url": "ss://SlBfU0VDUkVUX0pQX0hlcmU@japan.hma.qzz.io:443/?outline=1",
                "limit_bytes": None, "expire_date": "မသိရှိပါ",
                "order_id": "N/A", "chat_id": ""},
    }


def test_h5_fallback_bare_ss_matches_nothing(monkeypatch):
    monkeypatch.setattr(outline, "server_num_for_api_url", lambda url: "1")
    monkeypatch.setattr(outline.requests, "get",
                        lambda url, **kw: (_ for _ in ()).throw(ConnectionError("down")))
    monkeypatch.setattr(outline, "load_persistent_keys", lambda: _fallback_registry())

    assert outline.fetch_key_from_server("https://sg1.example.com/api", "ss://")[0] is None
    assert outline.fetch_key_from_server("https://sg1.example.com/api", "ss://   ")[0] is None


def test_h5_fallback_empty_name_never_matches(monkeypatch):
    monkeypatch.setattr(outline, "server_num_for_api_url", lambda url: "1")
    monkeypatch.setattr(outline.requests, "get",
                        lambda url, **kw: (_ for _ in ()).throw(ConnectionError("down")))
    monkeypatch.setattr(outline, "load_persistent_keys", lambda: _fallback_registry())

    # "a" is a substring of nothing here; the empty-named key must not match.
    assert outline.fetch_key_from_server("https://sg1.example.com/api", "a")[0] is None
    # A wrong secret must not match the real key either.
    assert outline.fetch_key_from_server(
        "https://sg1.example.com/api",
        "ss://WRONGSECRET@us.hma.qzz.io:443/?outline=1#Hsu")[0] is None
    # The exact secret does match.
    key, _bt, _srv = outline.fetch_key_from_server(
        "https://sg1.example.com/api",
        "ss://VVNEUkVUX1VTX1NFQ1JFVF9IZXJl@us.hma.qzz.io:443/?outline=1#Hsu")
    assert key is not None and str(key["id"]) == "9"


def test_h5_sync_prunes_deleted_but_never_phantoms(isolated_state):
    import json
    from bot_app.storage.kv import redis_set
    from bot_app.storage.paths import PERSISTENT_KEYS_FILE

    registry = {
        "1_5": {"server": "1", "key_id": "5", "name": "gone 01.01.2027",
                "access_url": "ss://gone", "limit_bytes": 25 * GB,
                "expire_date": "01.01.2027", "order_id": "N/A", "chat_id": "111"},
        "1_ord_AB12": {"server": "1", "key_id": "ord_AB12", "name": "Starter Plan (777)",
                       "access_url": "N/A", "limit_bytes": None,
                       "expire_date": "2026-09-21", "order_id": "AB12", "chat_id": "777"},
        "1_sale_60": {"server": "1", "key_id": "sale_60", "name": "Basic Plan (555)",
                      "access_url": "N/A", "limit_bytes": None,
                      "expire_date": "2026-10-01", "order_id": "N/A", "chat_id": "555"},
    }
    redis_set("persistent_keys_registry", registry)
    with open(PERSISTENT_KEYS_FILE, "w") as f:
        json.dump(registry, f)

    reg.sync_keys_to_persistent_registry("1", [
        {"id": "6", "name": "live 01.01.2027", "accessUrl": "ss://live", "dataLimit": {}}])

    after = reg.load_persistent_keys()
    assert "1_5" not in after  # deleted on the server -> pruned
    assert "1_6" in after
    assert "1_ord_AB12" in after  # phantom legacy rows are never pruned
    assert "1_sale_60" in after


def test_h5_save_preserves_only_on_none(isolated_state):
    reg.save_persistent_key("1", "1", "User 01.01.2027", "ss://old", limit_bytes=500 * GB)
    # Explicit falsy-but-meaningful limit 0 overwrites the old 500 GB.
    reg.save_persistent_key("1", "1", "User 01.01.2027", "ss://old", limit_bytes=0)
    assert reg.load_persistent_keys()["1_1"]["limit_bytes"] == 0
    # Missing (None) preserves the stored value.
    reg.save_persistent_key("1", "1", "User 01.01.2027", "ss://old", limit_bytes=None)
    assert reg.load_persistent_keys()["1_1"]["limit_bytes"] == 0
    # Explicit empty access_url overwrites too.
    reg.save_persistent_key("1", "1", "User 01.01.2027", "", limit_bytes=None)
    assert reg.load_persistent_keys()["1_1"]["access_url"] == ""


# ---------------------------------------------------------------------------
# M4 — legacy sales link to registry keys by order only, never chat+server.
# ---------------------------------------------------------------------------

def test_m4_legacy_sale_without_order_link_shows_no_key(isolated_state):
    from bot_app.services.orders import get_user_combined_purchase_records, save_sale_transaction
    save_sale_transaction("1", "111", "starter", "Starter Plan", 1, 1000, order_id="#AAA")
    reg.save_persistent_key("1", "9", "Cust (111) 01.01.2027", "ss://aaa",
                            order_id=None, chat_id="111")

    records = get_user_combined_purchase_records("111")
    legacy = [r for r in records if r.get("order_id") == "#AAA"]
    assert len(legacy) == 1
    assert legacy[0]["vpn_key"] == "N/A"  # same chat+server, different order: no link


def test_m4_legacy_sale_links_by_order_id(isolated_state):
    from bot_app.services.orders import get_user_combined_purchase_records, save_sale_transaction
    save_sale_transaction("1", "111", "starter", "Starter Plan", 1, 1000, order_id="#AAA")
    reg.save_persistent_key("1", "9", "Cust (111) 01.01.2027", "ss://bbb",
                            order_id="#AAA", chat_id="111")

    records = get_user_combined_purchase_records("111")
    legacy = [r for r in records if r.get("order_id") == "#AAA"]
    assert len(legacy) == 1
    assert legacy[0]["vpn_key"] == "ss://bbb"


def test_m4_legacy_sale_links_via_key_orders_map(isolated_state):
    from bot_app.services.orders import (get_user_combined_purchase_records,
                                         map_key_to_order, save_sale_transaction)
    save_sale_transaction("1", "111", "starter", "Starter Plan", 1, 1000, order_id="#AAA")
    map_key_to_order("Cust (111) 01.01.2027", "#AAA")
    reg.save_persistent_key("1", "9", "Cust (111) 01.01.2027", "ss://ccc",
                            order_id=None, chat_id="111")

    records = get_user_combined_purchase_records("111")
    legacy = [r for r in records if r.get("order_id") == "#AAA"]
    assert len(legacy) == 1
    assert legacy[0]["vpn_key"] == "ss://ccc"


# ---------------------------------------------------------------------------
# M12 — key-number counter matches only the exact (chat_id) token.
# ---------------------------------------------------------------------------

def test_m12_name_substring_does_not_bleed_counter(monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "get_configured_servers", lambda: [])
    monkeypatch.setattr(outline, "load_persistent_keys", lambda: {
        "1_1": {"server": "1", "key_id": "1", "name": "Aung Thiha (222) (7) 01.01.2027",
                "access_url": "ss://x", "chat_id": "222"},
    })

    # "Aung" (chat 111) must NOT inherit "Aung Thiha" (chat 222)'s counter.
    assert outline.get_user_next_key_number("Aung", "111") == (0, 1)
    # The real owner still reads counter 7.
    assert outline.get_user_next_key_number("Aung Thiha", "222") == (7, 8)


# ---------------------------------------------------------------------------
# M13 — owner parsing uses the 8-12 digit pattern; legacy orders carry
# their real server, else "?".
# ---------------------------------------------------------------------------

def test_m13_sync_uses_8_12_digit_chat_id(isolated_state):
    reg.sync_keys_to_persistent_registry("1", [
        {"id": "7", "name": "Aung (2) (12345678901) 01.01.2027",
         "accessUrl": "ss://x", "dataLimit": {}}])
    assert reg.load_persistent_keys()["1_7"]["chat_id"] == "12345678901"


def test_m13_legacy_orders_no_longer_mirrored_into_registry(isolated_state):
    # Owner 2026-12-23: sale_/ord_ phantom mirrors are deleted and
    # never regenerated; orders_data itself stays for accounting.
    from bot_app.services.orders import load_orders, save_order
    save_order("ORD1", {"chat_id": "555", "user_name": "NoSrv", "date": "2026-01-01"})
    save_order("ORD2", {"chat_id": "556", "user_name": "Jp", "date": "2026-01-01", "server": "3"})
    assert reg.sync_legacy_redis_data_to_registry() == 0
    assert reg.load_persistent_keys() == {}
    assert set(load_orders()) == {"ORD1", "ORD2"}


# ---------------------------------------------------------------------------
# M15 — registry expiry: trailing date only; 2-digit years 24-40 only.
# ---------------------------------------------------------------------------

def test_m15_registry_trailing_date_and_year_window(isolated_state):
    reg.save_persistent_key("1", "1", "Born 01.01.1990 Htet 30.10.2026", "ss://x")
    assert reg.load_persistent_keys()["1_1"]["expire_date"] == "30.10.2026"
    reg.save_persistent_key("1", "2", "Htet 5.9.99", "ss://x")
    assert reg.load_persistent_keys()["1_2"]["expire_date"] == "မသိရှိပါ"
    reg.save_persistent_key("1", "3", "Htet 5.9.26", "ss://x")
    assert reg.load_persistent_keys()["1_3"]["expire_date"] == "5.9.26"


# ---------------------------------------------------------------------------
# M16 — exact chat-id / order-id matches rank first; registry-only rows
# not on a live server are demoted.
# ---------------------------------------------------------------------------

def test_m16_exact_chat_id_ranked_first(monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "get_configured_servers", lambda: _SERVERS[:1])
    keys = [
        {"id": "c", "name": "Carol 123456789011 fan 01.01.2027", "accessUrl": "ss://c"},
        {"id": "b", "name": "Bob (12345678901) 01.01.2027", "accessUrl": "ss://b"},
    ]
    monkeypatch.setattr(outline.requests, "get", _keys_and_metrics_get(keys, {}))
    monkeypatch.setattr(outline, "load_persistent_keys", lambda: {})
    monkeypatch.setattr(outline, "sync_keys_to_persistent_registry", lambda *a, **k: None)

    found, _markup = outline.search_users_by_query("12345678901")

    assert [k_id for _s, k_id, _n in found] == ["b", "c"]


def test_m16_registry_only_row_demoted(monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "get_configured_servers", lambda: _SERVERS[:1])
    keys = [{"id": "live", "name": "Zed querymatch 01.01.2027", "accessUrl": "ss://l"}]
    monkeypatch.setattr(outline.requests, "get", _keys_and_metrics_get(keys, {}))
    monkeypatch.setattr(outline, "sync_keys_to_persistent_registry", lambda *a, **k: None)
    monkeypatch.setattr(outline, "load_persistent_keys", lambda: {
        "1_stale": {"server": "1", "key_id": "stale", "name": "Yan querymatch 01.01.2027",
                    "access_url": "ss://s", "order_id": "N/A", "chat_id": "4242424242"},
    })

    found, _markup = outline.search_users_by_query("querymatch")

    assert [k_id for _s, k_id, _n in found] == ["live", "stale"]


# ---------------------------------------------------------------------------
# M18 — renew_specific fallback name keeps the (chat_id) token.
# ---------------------------------------------------------------------------

def test_m18_renew_specific_fallback_keeps_chat_id(settings_stub, monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "myanmar_now", lambda: datetime(2026, 10, 2))
    old_key = {"id": "k1", "name": "Hsu (12345678901)", "accessUrl": "ss://old"}
    monkeypatch.setattr(outline.requests, "get", _keys_and_metrics_get([old_key], {}))
    names = []

    def fake_put(url, **kw):
        if url.endswith("/name"):
            names.append((kw.get("data") or {}).get("name"))
        return FakeResp(204, {})

    monkeypatch.setattr(outline.requests, "put", fake_put)

    _key, updated_name, _exp = outline.renew_specific_unlimited_key("1", "k1", months_count=1)

    assert updated_name == "Hsu (12345678901) 01.11.2026"
    assert names == ["Hsu (12345678901) 01.11.2026"]


# ---------------------------------------------------------------------------
# M19 — registry lock: busy / unavailable raises; dev (no KV) proceeds.
# ---------------------------------------------------------------------------

def test_m19_registry_lock_busy_raises(monkeypatch, isolated_state):
    monkeypatch.setattr(reg, "redis_set_nx", lambda *a, **k: False)
    with pytest.raises(RuntimeError, match="registry_lock_busy"):
        reg.save_persistent_key("1", "1", "User 01.01.2027", "ss://x")


def test_m19_registry_lock_unavailable_raises_when_kv_configured(monkeypatch, isolated_state):
    monkeypatch.setattr(reg, "redis_set_nx", lambda *a, **k: None)
    monkeypatch.setattr(reg, "kv_configured", lambda: True)
    with pytest.raises(RuntimeError, match="registry_lock_unavailable"):
        reg.save_persistent_key("1", "1", "User 01.01.2027", "ss://x")


def test_m19_registry_lock_released_after_save(monkeypatch, isolated_state):
    deleted = []
    monkeypatch.setattr(reg, "redis_set_nx", lambda *a, **k: True)
    monkeypatch.setattr(reg, "redis_delete", lambda k: deleted.append(k) or True)
    reg.save_persistent_key("1", "1", "User 01.01.2027", "ss://x")
    assert deleted == ["registry_lock"]


# ---------------------------------------------------------------------------
# M20 — empty usage results are not cached.
# ---------------------------------------------------------------------------

def test_m20_empty_usage_not_cached(settings_stub, monkeypatch):
    outline._usage_cache.clear()
    calls = {"n": 0}

    def fake_metrics(api_url, timeout=5):
        calls["n"] += 1
        # First round (one probe per server) fails empty; later probes succeed.
        return {} if calls["n"] <= 4 else {"k1": 123}

    monkeypatch.setattr(outline, "fetch_transfer_metrics", fake_metrics)

    assert outline.get_usage_by_server() == {"1": {}, "2": {}, "3": {}, "4": {}}
    assert outline.get_usage_by_server() == {"1": {"k1": 123}, "2": {"k1": 123},
                                             "3": {"k1": 123}, "4": {"k1": 123}}
    # 4 (first round, all empty) + 4 (second round re-probes, since an
    # empty result is never cached) = 8.
    assert calls["n"] == 8


def test_m20_nonempty_usage_is_cached(settings_stub, monkeypatch):
    outline._usage_cache.clear()
    calls = {"n": 0}

    def fake_metrics(api_url, timeout=5):
        calls["n"] += 1
        return {"k1": 5}

    monkeypatch.setattr(outline, "fetch_transfer_metrics", fake_metrics)

    outline.get_usage_by_server()
    outline.get_usage_by_server()
    assert calls["n"] == 4  # second call served from cache


# ---------------------------------------------------------------------------
# M23 — quota scales by custom_days/30 (BEHAVIOUR CHANGE — see SUMMARY.md).
# ---------------------------------------------------------------------------

def test_m23_renew_scales_quota_by_custom_days(settings_stub, monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "myanmar_now", lambda: datetime(2026, 10, 2))
    old_key = {"id": "k1", "name": "Htet (12345) 30.10.2026", "accessUrl": "ss://old"}
    monkeypatch.setattr(outline.requests, "get",
                        _keys_and_metrics_get([old_key], {"k1": 100 * GB}))
    limits = []

    def fake_put(url, **kw):
        if url.endswith("/data-limit"):
            limits.append((kw.get("json") or {}).get("limit", {}).get("bytes"))
        return FakeResp(204, {})

    monkeypatch.setattr(outline.requests, "put", fake_put)

    outline.renew_specific_unlimited_key("1", "k1", months_count=1, custom_days=15)

    # 100 GB used + 500 GB * 15/30 = 350 GB total cap.
    assert limits == [100 * GB + 250 * GB]


def test_m23_renew_full_quota_when_no_custom_days(settings_stub, monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "myanmar_now", lambda: datetime(2026, 10, 2))
    old_key = {"id": "k1", "name": "Htet (12345) 30.10.2026", "accessUrl": "ss://old"}
    monkeypatch.setattr(outline.requests, "get",
                        _keys_and_metrics_get([old_key], {"k1": 100 * GB}))
    limits = []

    def fake_put(url, **kw):
        if url.endswith("/data-limit"):
            limits.append((kw.get("json") or {}).get("limit", {}).get("bytes"))
        return FakeResp(204, {})

    monkeypatch.setattr(outline.requests, "put", fake_put)

    outline.renew_specific_unlimited_key("1", "k1", months_count=1)

    assert limits == [100 * GB + 500 * GB]


def test_m23_create_scales_plan_quota(settings_stub, monkeypatch, isolated_state):
    _stub_create_env(monkeypatch, settings_stub)
    monkeypatch.setattr(outline.requests, "post",
                        lambda url, **kw: FakeResp(201, {"id": "nk", "accessUrl": "ss://new"}))
    limits = []

    def fake_put(url, **kw):
        if url.endswith("/data-limit"):
            limits.append((kw.get("json") or {}).get("limit", {}).get("bytes"))
        return FakeResp(204, {})

    monkeypatch.setattr(outline.requests, "put", fake_put)

    outline.create_outline_key("1", "TestUser", plan_info={"bytes": 100 * GB},
                               target_chat_id="7654321", custom_days=15)
    assert limits == [50 * GB]

    outline.create_outline_key("1", "TestUser", plan_info={"bytes": 100 * GB},
                               target_chat_id="7654321", custom_days=None)
    assert limits == [50 * GB, 100 * GB]


# ---------------------------------------------------------------------------
# Owner rule (2026-12-05): renewal carries the remaining quota over.
# Used 300 of 500 GB + 1-month renewal (500 GB) -> Total 1000 GB, Used
# 300 GB, Remaining 700 GB (data check shows exactly that).
# ---------------------------------------------------------------------------

def test_renew_carries_remaining_quota(settings_stub, monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "myanmar_now", lambda: datetime(2026, 10, 2))
    old_key = {"id": "k1", "name": "Htet (12345) 30.10.2026", "accessUrl": "ss://old",
               "dataLimit": {"bytes": 500 * GB}}
    monkeypatch.setattr(outline.requests, "get",
                        _keys_and_metrics_get([old_key], {"k1": 300 * GB}))
    limits = []

    def fake_put(url, **kw):
        if url.endswith("/data-limit"):
            limits.append((kw.get("json") or {}).get("limit", {}).get("bytes"))
        return FakeResp(204, {})

    monkeypatch.setattr(outline.requests, "put", fake_put)

    outline.renew_specific_unlimited_key("1", "k1", months_count=1)

    # Old limit 500 + new 500 = 1000 GB total cap (not used 300 + 500).
    assert limits == [1000 * GB]


def test_renew_carries_remaining_with_scaled_short_term(settings_stub, monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "myanmar_now", lambda: datetime(2026, 10, 2))
    old_key = {"id": "k1", "name": "Htet (12345) 30.10.2026", "accessUrl": "ss://old",
               "dataLimit": {"bytes": 500 * GB}}
    monkeypatch.setattr(outline.requests, "get",
                        _keys_and_metrics_get([old_key], {"k1": 300 * GB}))
    limits = []

    def fake_put(url, **kw):
        if url.endswith("/data-limit"):
            limits.append((kw.get("json") or {}).get("limit", {}).get("bytes"))
        return FakeResp(204, {})

    monkeypatch.setattr(outline.requests, "put", fake_put)

    outline.renew_specific_unlimited_key("1", "k1", months_count=1, custom_days=7)

    # Old limit 500 + scaled new quota 500 * 7/30 (~116.67) = ~616.67 GB.
    assert limits == [500 * GB + int(round(500 * GB * 7 / 30))]


def test_renew_over_limit_key_gets_fresh_quota_on_used(settings_stub, monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "myanmar_now", lambda: datetime(2026, 10, 2))
    old_key = {"id": "k1", "name": "Htet (12345) 30.10.2026", "accessUrl": "ss://old",
               "dataLimit": {"bytes": 500 * GB}}
    monkeypatch.setattr(outline.requests, "get",
                        _keys_and_metrics_get([old_key], {"k1": 600 * GB}))
    limits = []

    def fake_put(url, **kw):
        if url.endswith("/data-limit"):
            limits.append((kw.get("json") or {}).get("limit", {}).get("bytes"))
        return FakeResp(204, {})

    monkeypatch.setattr(outline.requests, "put", fake_put)

    outline.renew_specific_unlimited_key("1", "k1", months_count=1)

    # Used past the limit: max(500, 600) + 500 = 1100 GB.
    assert limits == [1100 * GB]
