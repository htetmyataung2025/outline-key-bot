"""Regression tests for the audit fixes (Bot Update #31, 2026-12-05).

Covers the app-API / user-API findings only: C1, H1, H2, M3, M6, M7,
M9, M11, M14, M17, H9, H10. Zero network: the Telegram bot is the
``mock_bot`` fixture (or the local ``BotStub`` for photo downloads),
Outline key creation is monkeypatched, and the Redis helpers used for
locks / idempotency are replaced with dict-backed fakes (the suite
runs with Upstash disabled).
"""

import base64
from types import SimpleNamespace

import pytest

import bot_app.routes_app as ra
import bot_app.routes_user as ru
from bot_app.services import support_chat as sc
from bot_app.services.billing import get_user_balance, update_user_balance
from bot_app.services.orders import (
    save_redeem_codes,
    save_user_purchase_record,
)


SERVERS = [
    {"id": "1", "name": "Server 1 (SG-1)", "api_url": "https://sandbox.local/s1"},
    {"id": "2", "name": "Server 2 (SG-2)", "api_url": "https://sandbox.local/s2"},
    {"id": "3", "name": "Server 3 (JP)", "api_url": "https://sandbox.local/s3"},
    {"id": "4", "name": "Server 4 (US)", "api_url": "https://sandbox.local/s4"},
]


@pytest.fixture(autouse=True)
def _clear_app_rate_limits():
    """The app API's in-memory rate limiter is module state; isolate tests."""
    with ra._memory_rl_lock:
        ra._memory_rl.clear()
    yield
    with ra._memory_rl_lock:
        ra._memory_rl.clear()


@pytest.fixture(autouse=True)
def _configured_servers(monkeypatch):
    """M6: buys require a configured server; the test env has none."""
    monkeypatch.setattr(ra, "get_configured_servers", lambda: list(SERVERS))
    monkeypatch.setattr(ru, "get_configured_servers", lambda: list(SERVERS))


def _dict_kv(monkeypatch, module):
    """Dict-backed stand-ins for a route module's Redis helpers."""
    store = {}

    def _get(key):
        return store.get(key)

    def _set(key, value):
        store[key] = value
        return True

    def _delete(key):
        store.pop(key, None)
        return True

    def _set_nx(key, ttl, value="1"):
        if key in store:
            return False
        store[key] = value
        return True

    monkeypatch.setattr(module, "redis_get", _get)
    monkeypatch.setattr(module, "redis_set", _set)
    monkeypatch.setattr(module, "redis_delete", _delete)
    monkeypatch.setattr(module, "redis_set_nx", _set_nx)
    return store


@pytest.fixture()
def fake_kv(monkeypatch):
    return _dict_kv(monkeypatch, ra)


@pytest.fixture()
def fake_kv_ru(monkeypatch):
    return _dict_kv(monkeypatch, ru)


def _auth(uid):
    return {"Authorization": f"Bearer {ra._make_app_token(uid)}"}


def _fake_key(*args, **kwargs):
    return ("ss://Y2hhY2hhMjA6bW9ja0tleUAxMjcuMC4wLjE6MTA4OQ==#Buyer 25.11.2027",
            "Buyer 25.11.2027", "25.11.2027")


def _ss_url(password, host="host1.example"):
    raw = base64.urlsafe_b64encode(
        f"chacha20-ietf-poly1305:{password}".encode()).decode()
    return f"ss://{raw}@{host}:443#Test"


# --- C1: app_buy renew_key_id ownership ---------------------------------------

def test_c1_renew_other_customers_key_forbidden(client, mock_bot, fake_kv,
                                                isolated_state, monkeypatch):
    uid = 777100
    update_user_balance(uid, 10000)
    # The caller's own Ultimate keys are id "7" only; "1" is someone else's.
    monkeypatch.setattr(ra, "get_user_plan_keys",
                        lambda chat_id, server, code, plan: [{"id": "7", "name": "Mine"}])
    renew_calls = []
    monkeypatch.setattr(ra, "renew_specific_key",
                        lambda *a, **k: renew_calls.append(a) or _fake_key())

    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "ultimate", "server": "1", "renew_key_id": "1",
        "idempotency_key": "c1-other",
    })
    assert resp.status_code == 404
    assert resp.get_json()["error"] == "renew_key_not_found"
    assert renew_calls == []  # never renewed
    assert get_user_balance(uid) == 10000  # no debit


def test_c1_renew_own_key_allowed(client, mock_bot, fake_kv,
                                  isolated_state, monkeypatch):
    uid = 777101
    update_user_balance(uid, 10000)
    monkeypatch.setattr(ra, "get_user_plan_keys",
                        lambda chat_id, server, code, plan: [{"id": "9", "name": "Mine"}])
    monkeypatch.setattr(ra, "renew_specific_key",
                        lambda *a, **k: _fake_key())

    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "ultimate", "server": "1", "renew_key_id": "9",
        "idempotency_key": "c1-own",
    })
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "ok"
    assert get_user_balance(uid) == 0


def test_c1_renew_key_id_unknown_key_rejected_for_starter(
        client, fake_kv, isolated_state, monkeypatch):
    # Bot Update #49: starter renewals exist now; an unknown key id
    # still fails closed with no debit.
    uid = 777102
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ra, "get_user_plan_keys",
                        lambda chat_id, server, code, plan: [])
    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "starter", "server": "1", "renew_key_id": "1",
        "idempotency_key": "c1-nonult",
    })
    assert resp.status_code == 404
    assert resp.get_json()["error"] == "renew_key_not_found"
    assert get_user_balance(uid) == 5000


# --- H1: Mini App purchase lock + idempotency ---------------------------------

def test_h1_miniapp_buy_lock_busy_returns_409(client, make_telegram_init_data,
                                              isolated_state, monkeypatch):
    uid = 12345101
    init_data = make_telegram_init_data(user_id=uid)
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ru, "redis_set_nx", lambda key, ttl, value="1": False)
    resp = client.post("/api/user/purchase",
                       headers={"X-Telegram-Init-Data": init_data},
                       json={"plan_code": "starter", "server_id": "1"})
    assert resp.status_code == 409
    assert resp.get_json()["error"] == "purchase_in_progress"
    assert get_user_balance(uid) == 5000


def test_h1_miniapp_buy_lock_unavailable_fails_closed(
        client, make_telegram_init_data, isolated_state, monkeypatch):
    uid = 12345102
    init_data = make_telegram_init_data(user_id=uid)
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ru, "redis_set_nx", lambda key, ttl, value="1": None)
    monkeypatch.setattr(ru, "kv_configured", lambda: True)
    resp = client.post("/api/user/purchase",
                       headers={"X-Telegram-Init-Data": init_data},
                       json={"plan_code": "starter", "server_id": "1"})
    assert resp.status_code == 503
    assert resp.get_json()["error"] == "service_unavailable"
    assert get_user_balance(uid) == 5000


def test_h1_miniapp_buy_idempotent_replay(client, make_telegram_init_data,
                                          fake_kv_ru, isolated_state,
                                          monkeypatch):
    uid = 12345103
    init_data = make_telegram_init_data(user_id=uid)
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ru, "create_outline_key", _fake_key)
    payload = {"plan_code": "starter", "server_id": "1",
               "idempotency_key": "h1-replay"}
    resp = client.post("/api/user/purchase",
                       headers={"X-Telegram-Init-Data": init_data}, json=payload)
    assert resp.status_code == 200
    first = resp.get_json()
    resp = client.post("/api/user/purchase",
                       headers={"X-Telegram-Init-Data": init_data}, json=payload)
    assert resp.status_code == 200
    assert resp.get_json()["order_id"] == first["order_id"]
    assert get_user_balance(uid) == 4000  # charged once


def test_h1_miniapp_buy_idempotency_mismatch_is_new_purchase(
        client, make_telegram_init_data, fake_kv_ru, isolated_state,
        monkeypatch):
    uid = 12345104
    init_data = make_telegram_init_data(user_id=uid)
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ru, "create_outline_key", _fake_key)
    resp = client.post("/api/user/purchase",
                       headers={"X-Telegram-Init-Data": init_data},
                       json={"plan_code": "starter", "server_id": "1",
                             "idempotency_key": "h1-mismatch"})
    assert resp.status_code == 200
    first = resp.get_json()
    resp = client.post("/api/user/purchase",
                       headers={"X-Telegram-Init-Data": init_data},
                       json={"plan_code": "basic", "server_id": "1",
                             "idempotency_key": "h1-mismatch"})
    assert resp.status_code == 200
    assert resp.get_json()["order_id"] != first["order_id"]
    assert get_user_balance(uid) == 2000  # 5000 - 1000 - 2000


# --- H2: per-server stock lock -------------------------------------------------

def test_h2_app_buy_stock_lock_held_across_check_and_record(
        client, mock_bot, fake_kv, isolated_state, monkeypatch):
    uid = 777110
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ra, "create_outline_key", _fake_key)
    seen = {}

    real_available = ra.stock_available
    real_record = ra.record_stock_sale

    def _checked_available(server, plan):
        seen["available_held"] = f"stock_lock:{server}" in fake_kv
        return real_available(server, plan)

    def _checked_record(server, plan):
        seen["record_held"] = f"stock_lock:{server}" in fake_kv
        return real_record(server, plan)

    monkeypatch.setattr(ra, "stock_available", _checked_available)
    monkeypatch.setattr(ra, "record_stock_sale", _checked_record)

    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "starter", "server": "3", "idempotency_key": "h2-held",
    })
    assert resp.status_code == 200
    assert seen.get("available_held") is True
    assert seen.get("record_held") is True
    assert "stock_lock:3" not in fake_kv  # released afterwards


def test_h2_miniapp_buy_stock_lock_busy_returns_409(
        client, make_telegram_init_data, isolated_state, monkeypatch):
    uid = 12345105
    init_data = make_telegram_init_data(user_id=uid)
    update_user_balance(uid, 5000)

    def _set_nx(key, ttl, value="1"):
        return False if key.startswith("stock_lock:") else True

    monkeypatch.setattr(ru, "redis_set_nx", _set_nx)
    resp = client.post("/api/user/purchase",
                       headers={"X-Telegram-Init-Data": init_data},
                       json={"plan_code": "starter", "server_id": "3"})
    assert resp.status_code == 409
    assert resp.get_json()["error"] == "server_busy"
    assert get_user_balance(uid) == 5000


def test_h2_app_buy_admin_skips_stock_lock(client, mock_bot, fake_kv,
                                           isolated_state, monkeypatch):
    admin_id = 111000111  # ADMIN_CHAT_IDS in conftest env
    monkeypatch.setattr(ra, "create_outline_key", _fake_key)
    monkeypatch.setattr(ra, "stock_available", lambda server, plan: False)
    recorded = []
    monkeypatch.setattr(ra, "record_stock_sale",
                        lambda server, plan: recorded.append(server))

    resp = client.post("/api/app/buy", headers=_auth(admin_id), json={
        "plan_code": "starter", "server": "3", "idempotency_key": "h2-admin",
    })
    assert resp.status_code == 200
    assert recorded == []
    assert "stock_lock:3" not in fake_kv  # never acquired for admins


# --- M3: replace_key exact match only ------------------------------------------

def test_m3_miniapp_replace_key_substring_no_match(
        client, make_telegram_init_data, isolated_state, mock_bot):
    uid = 555666999
    init_data = make_telegram_init_data(user_id=uid)
    for order_id in ("#ABC123", "#ABC1234"):
        save_user_purchase_record(
            chat_id=uid, order_id=order_id, plan_name="Starter Plan",
            disp_gb="25 GB", months_count=1, price_str="1,000 Ks",
            server_num="1", expire_date="20.12.2027",
            vpn_key=f"ss://dummy-{order_id}",
        )
    # "ABC123" is a substring of "#ABC123" — it must NOT match either order.
    resp = client.post("/api/user/keys/ABC123/replace",
                       headers={"X-Telegram-Init-Data": init_data})
    assert resp.status_code == 404
    # The exact order id still matches.
    from urllib.parse import quote
    resp = client.post(f"/api/user/keys/{quote('#ABC123', safe='')}/replace",
                       headers={"X-Telegram-Init-Data": init_data})
    assert resp.status_code == 200
    assert resp.get_json()["success"] is True


# --- M6: unknown server ---------------------------------------------------------

def test_m6_app_buy_unknown_server_rejected(client, fake_kv, isolated_state):
    uid = 777120
    update_user_balance(uid, 5000)
    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "starter", "server": "99", "idempotency_key": "m6-app",
    })
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "unknown_server"
    assert get_user_balance(uid) == 5000


def test_m6_miniapp_buy_unknown_server_rejected(client, make_telegram_init_data,
                                                isolated_state):
    uid = 12345106
    init_data = make_telegram_init_data(user_id=uid)
    update_user_balance(uid, 5000)
    resp = client.post("/api/user/purchase",
                       headers={"X-Telegram-Init-Data": init_data},
                       json={"plan_code": "starter", "server_id": "VIP"})
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "unknown_server"
    assert get_user_balance(uid) == 5000


# --- M7: support photo belongs to the caller's thread ---------------------------

class _PhotoBotStub:
    def __init__(self):
        self._next_id = 1000

    def send_message(self, chat_id, text, **kwargs):
        self._next_id += 1
        return SimpleNamespace(message_id=self._next_id)

    def send_photo(self, chat_id, photo, caption=None, **kwargs):
        self._next_id += 1
        return SimpleNamespace(
            message_id=self._next_id,
            photo=[SimpleNamespace(file_id="file-small"),
                   SimpleNamespace(file_id="file-big")],
        )

    def get_file(self, file_id):
        return SimpleNamespace(file_path=f"photos/{file_id}.jpg")

    def download_file(self, file_path):
        return b"\xff\xd8fake-jpeg-bytes"


@pytest.fixture()
def _photo_store(monkeypatch):
    data = {}
    monkeypatch.setattr(sc, "redis_get", lambda key: data.get(key))
    monkeypatch.setattr(sc, "redis_set", lambda key, value: data.__setitem__(key, value))
    monkeypatch.setattr(sc, "redis_delete", lambda key: data.pop(key, None))
    monkeypatch.setattr(sc, "bot", _PhotoBotStub())
    return data


def test_m7_support_photo_other_customers_file_forbidden(
        client, _photo_store, isolated_state):
    import base64 as b64

    owner = 555000111
    other = 555000222
    payload = b64.b64encode(b"\xff\xd8img").decode()
    resp = client.post("/api/app/support/send-photo",
                       headers=_auth(owner),
                       json={"image_b64": payload, "caption": "error"})
    assert resp.status_code == 200
    file_id = resp.get_json()["message"]["file_id"]
    assert file_id == "file-big"

    # Another customer's token must not fetch the owner's photo.
    resp = client.get("/api/app/support/photo",
                      headers=_auth(other), query_string={"file_id": file_id})
    assert resp.status_code == 403
    # The owner can still fetch their own photo.
    resp = client.get("/api/app/support/photo",
                      headers=_auth(owner), query_string={"file_id": file_id})
    assert resp.status_code == 200
    assert resp.data == b"\xff\xd8fake-jpeg-bytes"
    # An id from nobody's thread is forbidden, not a silent 404 leak.
    resp = client.get("/api/app/support/photo",
                      headers=_auth(owner),
                      query_string={"file_id": "file-nobody"})
    assert resp.status_code == 403


# --- M9: key-detail ---------------------------------------------------------------

def _entry(server, key_id, name, password, chat_id, host="host1.example"):
    return {
        "server": server, "key_id": key_id, "name": name,
        "access_url": _ss_url(password, host),
        "limit_bytes": 25_000_000_000, "expire_date": "25.11.2027",
        "chat_id": chat_id,
    }


def test_m9_key_detail_drops_owner_uid(client, isolated_state, monkeypatch):
    entry = _entry("1", "42", "Buyer (777130) 25.11.2027", "pw-m9a", "777130")
    monkeypatch.setattr(ra, "load_persistent_keys", lambda: {"k42": entry})
    monkeypatch.setattr(ra, "_live_used_bytes", lambda s, k: 1000)
    resp = client.post("/api/app/key-detail",
                       json={"access_key": entry["access_url"]})
    assert resp.status_code == 200
    assert "owner_uid" not in resp.get_json()
    assert resp.get_json()["key_id"] == "42"


def test_m9_key_detail_empty_owner_forbidden_with_telegram_id(
        client, isolated_state, monkeypatch):
    entry = _entry("1", "43", "Legacy Key 25.11.2027", "pw-m9b", "")
    monkeypatch.setattr(ra, "load_persistent_keys", lambda: {"k43": entry})
    monkeypatch.setattr(ra, "_live_used_bytes", lambda s, k: 0)
    # No owner recorded: the telegram_id path must NOT skip the check.
    resp = client.post("/api/app/key-detail", json={
        "access_key": entry["access_url"], "telegram_id": "777131",
    })
    assert resp.status_code == 403


def test_m9_key_detail_ambiguous_password_404(client, isolated_state, monkeypatch):
    # Two keys sharing one password (like the sandbox keys) must not
    # resolve to an arbitrary first match.
    entries = {
        "k1": _entry("1", "51", "One (777132) 25.11.2027", "sandboxKey", "777132"),
        "k2": _entry("2", "52", "Two (777133) 25.11.2027", "sandboxKey", "777133"),
    }
    monkeypatch.setattr(ra, "load_persistent_keys", lambda: entries)
    monkeypatch.setattr(ra, "_live_used_bytes", lambda s, k: 0)
    resp = client.post("/api/app/key-detail",
                       json={"access_key": entries["k1"]["access_url"]})
    assert resp.status_code == 404
    assert resp.get_json()["error"] == "ambiguous_key"


def test_m9_key_detail_owner_name_disambiguated_by_server_and_key(
        client, isolated_state, monkeypatch):
    entries = {
        "k1": _entry("1", "61", "Buyer (777134) 25.11.2027", "pw-one", "777134"),
        "k2": _entry("2", "62", "Buyer (777134) 01.01.2028", "pw-two", "777134"),
    }
    monkeypatch.setattr(ra, "load_persistent_keys", lambda: entries)
    monkeypatch.setattr(ra, "_live_used_bytes", lambda s, k: 0)
    resp = client.post("/api/app/key-detail", json={
        "telegram_id": "777134", "key_name": "Buyer",
        "server": "2", "key_id": "62",
    })
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["server_id"] == "2"
    assert data["key_id"] == "62"


# --- M11: app_buy idempotency is exact-match + TTL --------------------------------

def test_m11_app_buy_idempotency_mismatch_is_new_purchase(
        client, mock_bot, fake_kv, isolated_state, monkeypatch):
    uid = 777140
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ra, "create_outline_key", _fake_key)
    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "starter", "server": "1", "idempotency_key": "m11-x",
    })
    assert resp.status_code == 200
    first = resp.get_json()
    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "basic", "server": "1", "idempotency_key": "m11-x",
    })
    assert resp.status_code == 200
    assert resp.get_json()["order_id"] != first["order_id"]
    assert get_user_balance(uid) == 2000  # 5000 - 1000 - 2000


def test_m11_app_buy_expired_idempotency_replays_as_new(
        client, mock_bot, fake_kv, isolated_state, monkeypatch):
    import time

    uid = 777141
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ra, "create_outline_key", _fake_key)
    fake_kv[f"app_buy:{uid}:m11-exp"] = {
        "status": "ok", "order_id": "#OLD123", "access_key": "ss://old",
        "plan_code": "starter", "server": "1",
        "_idem_plan_code": "starter", "_idem_server": "1", "_idem_amount": 1000,
        "_idem_expires_at": int(time.time()) - 10,  # already expired
    }
    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "starter", "server": "1", "idempotency_key": "m11-exp",
    })
    assert resp.status_code == 200
    assert resp.get_json()["order_id"] != "#OLD123"
    assert get_user_balance(uid) == 4000  # charged for the fresh purchase


# --- M14: unique order ids ---------------------------------------------------------

def test_m14_app_buy_order_id_retries_on_collision(
        client, mock_bot, fake_kv, isolated_state, monkeypatch):
    uid = 777150
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ra, "create_outline_key", _fake_key)
    monkeypatch.setattr(ra, "load_orders", lambda: {"#AAAAAA": {"x": 1}})
    monkeypatch.setattr(ra, "load_sales_history",
                        lambda: [{"order_id": "#BBBBBB"}])
    draws = iter([list("AAAAAA"), list("BBBBBB"), list("CCCCCC")])

    class _FakeRandom:
        def choices(self, alphabet, k=6):
            return next(draws)

    monkeypatch.setattr(ra, "_random", _FakeRandom())
    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "starter", "server": "1", "idempotency_key": "m14-app",
    })
    assert resp.status_code == 200
    assert resp.get_json()["order_id"] == "#CCCCCC"


def test_m14_miniapp_buy_order_id_avoids_known_ids(
        client, make_telegram_init_data, isolated_state, monkeypatch):
    uid = 12345107
    init_data = make_telegram_init_data(user_id=uid)
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ru, "create_outline_key", _fake_key)
    monkeypatch.setattr(ru, "load_orders", lambda: {"#AAAAAA": {"x": 1}})
    monkeypatch.setattr(ru, "load_sales_history",
                        lambda: [{"order_id": "#BBBBBB"}])
    resp = client.post("/api/user/purchase",
                       headers={"X-Telegram-Init-Data": init_data},
                       json={"plan_code": "starter", "server_id": "1"})
    assert resp.status_code == 200
    order_id = resp.get_json()["order_id"]
    assert order_id not in ("#AAAAAA", "#BBBBBB")
    assert order_id.startswith("#") and len(order_id) == 7


# --- M17: shared redeem-code lock ---------------------------------------------------

def _seed_shared_code(remaining=5000):
    save_redeem_codes({
        "SHARED50": {
            "amount": 0,
            "validity_days": 3,
            "mode": "shared",
            "remaining": remaining,
            "claimed_users": [],
            "expires_at": "30.12.2027",
            "created_at": "01.01.2026",
        }
    })


def test_m17_shared_redeem_lock_busy_returns_try_again(
        client, make_telegram_init_data, isolated_state, monkeypatch):
    from bot_app.services.orders import load_redeem_codes

    uid = 12345108
    init_data = make_telegram_init_data(user_id=uid)
    _seed_shared_code()
    monkeypatch.setattr(ru, "redis_set_nx", lambda key, ttl, value="1": False)
    resp = client.post("/api/user/redeem-code",
                       headers={"X-Telegram-Init-Data": init_data},
                       json={"code": "shared50"})
    assert resp.status_code == 409
    assert resp.get_json()["error"] == "try_again"
    assert load_redeem_codes()["SHARED50"]["remaining"] == 5000


def test_m17_shared_redeem_lock_unavailable_fails_closed(
        client, make_telegram_init_data, isolated_state, monkeypatch):
    from bot_app.services.orders import load_redeem_codes

    uid = 12345109
    init_data = make_telegram_init_data(user_id=uid)
    _seed_shared_code()
    monkeypatch.setattr(ru, "redis_set_nx", lambda key, ttl, value="1": None)
    monkeypatch.setattr(ru, "kv_configured", lambda: True)
    resp = client.post("/api/user/redeem-code",
                       headers={"X-Telegram-Init-Data": init_data},
                       json={"code": "shared50"})
    assert resp.status_code == 503
    assert load_redeem_codes()["SHARED50"]["remaining"] == 5000


def test_m17_shared_redeem_success_deducts_once(
        client, make_telegram_init_data, isolated_state, mock_bot):
    from bot_app.services.orders import load_redeem_codes

    uid = 12345110
    init_data = make_telegram_init_data(user_id=uid)
    _seed_shared_code(remaining=5000)
    resp = client.post("/api/user/redeem-code",
                       headers={"X-Telegram-Init-Data": init_data},
                       json={"code": "shared50"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["awarded_amount"] in (1000, 2000, 3000)
    code = load_redeem_codes()["SHARED50"]
    assert code["remaining"] == 5000 - data["awarded_amount"]
    assert str(uid) in code["claimed_users"]


# --- H9: lock service down fails closed ---------------------------------------------

def test_h9_app_buy_lock_unavailable_fails_closed(
        client, fake_kv, isolated_state, monkeypatch):
    uid = 777160
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ra, "redis_set_nx", lambda key, ttl, value="1": None)
    monkeypatch.setattr(ra, "kv_configured", lambda: True)
    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "starter", "server": "1", "idempotency_key": "h9-buy",
    })
    assert resp.status_code == 503
    assert resp.get_json()["error"] == "service_unavailable"
    assert get_user_balance(uid) == 5000


def test_h9_app_buy_lock_busy_returns_409(client, fake_kv, isolated_state,
                                          monkeypatch):
    uid = 777161
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ra, "redis_set_nx", lambda key, ttl, value="1": False)
    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "starter", "server": "1", "idempotency_key": "h9-busy",
    })
    assert resp.status_code == 409
    assert resp.get_json()["error"] == "purchase_in_progress"
    assert get_user_balance(uid) == 5000


def test_h9_points_redeem_lock_unavailable_fails_closed(
        client, fake_kv, isolated_state, monkeypatch):
    import bot_app.config as cfg
    from bot_app.services.points import credit_points

    monkeypatch.setattr(cfg, "points_enabled", lambda: True)
    uid = 777162
    credit_points(uid, 6000, source="topup")
    monkeypatch.setattr(ra, "redis_set_nx", lambda key, ttl, value="1": None)
    monkeypatch.setattr(ra, "kv_configured", lambda: True)
    resp = client.post("/api/app/points/redeem", headers=_auth(uid))
    assert resp.status_code == 503
    assert resp.get_json()["error"] == "service_unavailable"


def test_h9_app_buy_wallet_unavailable_503_no_key(
        client, mock_bot, fake_kv, isolated_state, monkeypatch):
    uid = 777163
    update_user_balance(uid, 5000)
    created = []
    monkeypatch.setattr(ra, "create_outline_key",
                        lambda *a, **k: created.append(1) or _fake_key())

    def _debit_only(chat_id, amount_delta, **kw):
        if amount_delta < 0:
            raise RuntimeError("wallet_unavailable")
        return update_user_balance(chat_id, amount_delta)

    monkeypatch.setattr(ra, "update_user_balance", _debit_only)
    resp = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "starter", "server": "1", "idempotency_key": "h9-wallet",
    })
    assert resp.status_code == 503
    assert resp.get_json()["error"] == "wallet_unavailable"
    assert created == []  # no key minted
    assert get_user_balance(uid) == 5000


def test_h9_miniapp_buy_wallet_unavailable_503_no_key(
        client, make_telegram_init_data, isolated_state, monkeypatch):
    uid = 12345111
    init_data = make_telegram_init_data(user_id=uid)
    update_user_balance(uid, 5000)
    created = []
    monkeypatch.setattr(ru, "create_outline_key",
                        lambda *a, **k: created.append(1) or _fake_key())

    def _debit_only(chat_id, amount_delta, **kw):
        if amount_delta < 0:
            raise RuntimeError("wallet_unavailable")
        return update_user_balance(chat_id, amount_delta)

    monkeypatch.setattr(ru, "update_user_balance", _debit_only)
    resp = client.post("/api/user/purchase",
                       headers={"X-Telegram-Init-Data": init_data},
                       json={"plan_code": "starter", "server_id": "1"})
    assert resp.status_code == 503
    assert resp.get_json()["error"] == "wallet_unavailable"
    assert created == []  # no key minted
    assert get_user_balance(uid) == 5000


# --- H10: key replacement needs a parseable expiry -----------------------------------

def test_h10_app_key_replace_unknown_expiry_400(
        client, mock_bot, isolated_state):
    uid = 777170
    save_user_purchase_record(
        chat_id=uid, order_id="#H10X", plan_name="Starter Plan",
        disp_gb="25 GB", months_count=1, price_str="1,000 Ks",
        server_num="1", expire_date="မသိရှိပါ",
        vpn_key="ss://cmVwbGFjZW1lbnQta2V5",
    )
    resp = client.post("/api/app/keys/replace", headers=_auth(uid),
                       json={"order_id": "#H10X"})
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "unknown_expiry"
    assert mock_bot.calls["send_message"] == []  # no admin alert sent


def test_h10_app_key_replace_known_expiry_ok(client, mock_bot, isolated_state):
    uid = 777171
    save_user_purchase_record(
        chat_id=uid, order_id="#H10OK", plan_name="Starter Plan",
        disp_gb="25 GB", months_count=1, price_str="1,000 Ks",
        server_num="1", expire_date="25.12.2027",
        vpn_key="ss://cmVwbGFjZW1lbnQta2V5",
    )
    resp = client.post("/api/app/keys/replace", headers=_auth(uid),
                       json={"order_id": "#H10OK"})
    assert resp.status_code == 200
    assert resp.get_json()["success"] is True
    assert mock_bot.calls["send_message"], "admin was not notified"
