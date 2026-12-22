"""Critical-ops safety: key move, replacement claim, slip IDs /
duplicate-transaction credit guard, app idempotency pre-reserve.

Zero network: Outline HTTP, Telegram and KV are faked/monkeypatched.
"""

import re
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

import bot_app.handlers.keys as K
import bot_app.routes_admin as radmin
import bot_app.routes_app as ra
import bot_app.services.ocr as ocr
import bot_app.storage.kv as kv
from bot_app.services.billing import get_user_balance, update_user_balance
from bot_app.services.orders import load_all_user_history, save_user_purchase_record
from bot_app.services.registry import load_persistent_keys, save_persistent_key
from bot_app.services.slips import (
    generate_unique_slip_id,
    get_slip_by_id,
    load_all_slips,
    record_slip,
    review_slip,
)

ADMIN_ID = 111000111
CUST = 555000111
GB = 1000 ** 3


@pytest.fixture(autouse=True)
def _clear_rate_limits():
    with ra._memory_rl_lock:
        ra._memory_rl.clear()
    yield
    with ra._memory_rl_lock:
        ra._memory_rl.clear()


def _dict_kv(monkeypatch, module):
    store = {}

    def _set_nx(key, ttl, value="1"):
        if key in store:
            return False
        store[key] = value
        return True

    monkeypatch.setattr(module, "redis_get", lambda key: store.get(key),
                        raising=False)
    monkeypatch.setattr(module, "redis_set",
                        lambda key, value: store.__setitem__(key, value) or True,
                        raising=False)
    monkeypatch.setattr(module, "redis_delete",
                        lambda key: store.pop(key, None) is not None)
    monkeypatch.setattr(module, "redis_set_nx", _set_nx)
    return store


# ---------------------------------------------------------------------------
# Slip IDs: random, unique, never tx-derived
# ---------------------------------------------------------------------------

def test_slip_id_is_random_not_tx_last6(monkeypatch):
    monkeypatch.setattr(
        ocr, "parse_slip_ocr",
        lambda fp: "KBZ Pay\nTransaction No 01004334001975753480\nAmount 5,000 Ks")
    order_id, tx, tx_ref, amount, _probable = ocr.extract_slip_facts("p.jpg")
    assert tx == "753480"
    assert tx_ref == "01004334001975753480"
    assert order_id != "#753480"
    assert re.fullmatch(r"#[A-Z0-9]{6}", order_id)


def test_generate_unique_slip_id_avoids_taken():
    taken = {generate_unique_slip_id(set()) for _ in range(50)}
    for _ in range(50):
        assert generate_unique_slip_id(taken) not in taken


def test_record_slip_mints_id_and_renames_pending_collision(isolated_state):
    minted = record_slip(slip_id="", chat_id=CUST, amount=3000)
    assert re.fullmatch(r"#[A-Z0-9]{6}", minted["id"])

    record_slip(slip_id="#ABC123", chat_id=CUST, amount=4000)
    other = record_slip(slip_id="#ABC123", chat_id=555000222, amount=5000)
    # Another customer's pending slip is never wiped by an ID collision.
    assert other["id"] != "#ABC123"
    assert other.get("slip_id_changed") is True
    assert get_slip_by_id("#ABC123")["chat_id"] == str(CUST)
    assert len(load_all_slips()) == 3


# ---------------------------------------------------------------------------
# Duplicate transaction: flagged at record, second credit blocked at review
# ---------------------------------------------------------------------------

def test_duplicate_tx_flagged_and_second_credit_blocked(isolated_state, mock_bot):
    record_slip(slip_id="#AAAA11", chat_id=CUST, amount=5000,
                extracted_tx_id="753480",
                extracted_tx_ref="01004334001975753480")
    assert review_slip("#AAAA11", "APPROVE", reviewed_by=ADMIN_ID)["success"]
    assert get_user_balance(CUST) == 5000

    # Same receipt re-submitted by a different customer.
    dup = record_slip(slip_id="#BBBB22", chat_id=555000222, amount=5000,
                      extracted_tx_id="753480",
                      extracted_tx_ref="01004334001975753480")
    assert dup["tx_duplicate"] is True
    assert dup["duplicate_of_slip_id"] == "#AAAA11"

    result = review_slip("#BBBB22", "APPROVE", reviewed_by=ADMIN_ID)
    assert result["success"] is False
    assert result["error"] == "duplicate_transaction"
    assert result["code"] == 409
    assert get_user_balance(555000222) == 0  # never credited
    assert get_slip_by_id("#BBBB22")["status"] == "PENDING"  # admin rejects
    assert review_slip("#BBBB22", "REJECT", reviewed_by=ADMIN_ID)["success"]


def test_first_of_two_pending_duplicates_approves_second_blocked(
        isolated_state, mock_bot):
    record_slip(slip_id="#CCCC33", chat_id=CUST, amount=3000,
                extracted_tx_id="111222", extracted_tx_ref="999111222")
    record_slip(slip_id="#DDDD44", chat_id=555000333, amount=3000,
                extracted_tx_id="111222", extracted_tx_ref="999111222")
    assert review_slip("#CCCC33", "APPROVE", reviewed_by=ADMIN_ID)["success"]
    blocked = review_slip("#DDDD44", "APPROVE", reviewed_by=ADMIN_ID)
    assert blocked["success"] is False
    assert blocked["error"] == "duplicate_transaction"
    assert get_user_balance(555000333) == 0


def test_rejected_original_does_not_block_resubmission(isolated_state, mock_bot):
    record_slip(slip_id="#EEEE55", chat_id=CUST, amount=2000,
                extracted_tx_id="333444", extracted_tx_ref="888333444")
    assert review_slip("#EEEE55", "REJECT", reviewed_by=ADMIN_ID)["success"]
    again = record_slip(slip_id="#FFFF66", chat_id=CUST, amount=2000,
                        extracted_tx_id="333444",
                        extracted_tx_ref="888333444")
    assert again["tx_duplicate"] is False
    assert review_slip("#FFFF66", "APPROVE", reviewed_by=ADMIN_ID)["success"]
    assert get_user_balance(CUST) == 2000


def test_different_full_ref_same_last6_still_credits(isolated_state, mock_bot):
    record_slip(slip_id="#GGGG77", chat_id=CUST, amount=4000,
                extracted_tx_id="123456", extracted_tx_ref="99123456")
    record_slip(slip_id="#HHHH88", chat_id=555000444, amount=4000,
                extracted_tx_id="123456", extracted_tx_ref="88123456")
    assert review_slip("#GGGG77", "APPROVE", reviewed_by=ADMIN_ID)["success"]
    assert review_slip("#HHHH88", "APPROVE", reviewed_by=ADMIN_ID)["success"]


# ---------------------------------------------------------------------------
# Replacement: atomic claim + enabled target
# ---------------------------------------------------------------------------

def _replace_call(msg_id, old_key="k7", target="srv1"):
    return SimpleNamespace(
        id=f"cb{msg_id}",
        data=f"replace_{target}_2_{old_key}_{CUST}_10.0_30.11.2027",
        message=SimpleNamespace(
            chat=SimpleNamespace(id=ADMIN_ID), message_id=msg_id, text="req"),
    )


def _stub_replace(monkeypatch, old_key="k7", enabled=("1",)):
    claims = _dict_kv(monkeypatch, K)
    monkeypatch.setattr(K, "myanmar_now", lambda: datetime(2026, 10, 2))
    monkeypatch.setattr(K, "resolve_server_api_url",
                        lambda sid: "https://s2.example.com/api")
    monkeypatch.setattr(K, "get_enabled_servers",
                        lambda: [{"id": i} for i in enabled])
    live = {"id": old_key, "name": f"Htet ({CUST}) 30.11.2027",
            "accessUrl": "ss://old", "dataLimit": {"bytes": 100 * GB}}

    def fake_get(url, **kw):
        if url.endswith("/access-keys"):
            return SimpleNamespace(status_code=200,
                                   json=lambda: {"accessKeys": [live]})
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"bytesTransferredByUserId": {old_key: 30 * GB}})

    monkeypatch.setattr(K.requests, "get", fake_get)
    monkeypatch.setattr(K.requests, "delete",
                        lambda *a, **k: SimpleNamespace(status_code=200))
    return claims


def test_replacement_second_admin_cannot_mint(isolated_state, mock_bot, monkeypatch):
    claims = _stub_replace(monkeypatch)
    created = []
    monkeypatch.setattr(
        K, "create_outline_key",
        lambda *a, **k: created.append(k) or ("ss://new#n", "n", "30.11.2027"))

    K.handle_admin_replace_callback(_replace_call(9001))
    K.handle_admin_replace_callback(_replace_call(9002))  # other admin's copy

    assert len(created) == 1
    assert "replace_claim:2:k7" in claims  # held after mint


def test_replacement_claim_released_on_failure(isolated_state, mock_bot, monkeypatch):
    claims = _stub_replace(monkeypatch, old_key="k8")
    outcomes = iter([(None, None, None), ("ss://new#n", "n", "30.11.2027")])
    monkeypatch.setattr(K, "create_outline_key", lambda *a, **k: next(outcomes))

    K.handle_admin_replace_callback(_replace_call(9011, old_key="k8"))
    assert claims == {}  # released: retry allowed
    K.handle_admin_replace_callback(_replace_call(9012, old_key="k8"))
    assert "replace_claim:2:k8" in claims


def test_replacement_target_server_must_be_enabled(
        isolated_state, mock_bot, monkeypatch):
    claims = _stub_replace(monkeypatch, old_key="k9", enabled=("2",))
    created = []
    monkeypatch.setattr(
        K, "create_outline_key",
        lambda *a, **k: created.append(k) or ("ss://new#n", "n", "30.11.2027"))

    K.handle_admin_replace_callback(_replace_call(9021, old_key="k9"))
    assert created == []
    assert claims == {}  # released for a retry to an On server


# ---------------------------------------------------------------------------
# Key Move
# ---------------------------------------------------------------------------

def _move_setup(client, make_telegram_init_data, monkeypatch, limit=100 * GB,
                used=30 * GB, metrics_status=200, enabled=("1", "2")):
    headers = {"X-Telegram-Init-Data": make_telegram_init_data(user_id=ADMIN_ID)}
    save_persistent_key(
        server_num="1", key_id="7", name=f"Alice ({CUST}) 30.11.2027",
        access_url="ss://old", limit_bytes=limit, order_id="#ORD1",
        chat_id=str(CUST))
    claims = _dict_kv(monkeypatch, kv)
    monkeypatch.setattr("bot_app.services.outline.get_enabled_servers",
                        lambda: [{"id": i} for i in enabled])
    monkeypatch.setattr("bot_app.services.outline.get_server_api_url",
                        lambda sid: "https://s1.example.com/api")
    monkeypatch.setattr("bot_app.services.outline.get_server_label",
                        lambda sid: f"Server {sid}")
    created = {}

    def fake_create(**kwargs):
        created.update(kwargs)
        return ("ss://new#Alice", "Alice", "30.11.2027")

    monkeypatch.setattr("bot_app.services.outline.create_outline_key", fake_create)
    monkeypatch.setattr(
        radmin.requests, "get",
        lambda url, **kw: SimpleNamespace(
            status_code=metrics_status,
            json=lambda: {"bytesTransferredByUserId": {"7": used}}))
    deleted = []
    monkeypatch.setattr(
        radmin.requests, "delete",
        lambda url, **kw: deleted.append(url) or SimpleNamespace(status_code=200))
    return headers, claims, created, deleted


def _move(client, headers, dst="2"):
    return client.post("/api/admin/keys/move", headers=headers, json={
        "server_id": "1", "key_id": "7", "target_server_id": dst})


def test_key_move_preserves_remaining_and_notifies(
        client, make_telegram_init_data, mock_bot, monkeypatch):
    headers, claims, created, deleted = _move_setup(
        client, make_telegram_init_data, monkeypatch)
    save_user_purchase_record(
        chat_id=CUST, order_id="#ORD1", plan_name="Premium Plan",
        disp_gb="100 GB", months_count=1, price_str="4,000 Ks",
        server_num="1", expire_date="30.11.2027", vpn_key="ss://old",
        plan_code="premium")

    resp = _move(client, headers)
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()
    assert data["success"] is True
    assert data["remaining_bytes"] == 70 * GB
    assert data["used_bytes"] == 30 * GB
    assert data["old_key_deleted"] is True
    assert data["purchase_updated"] is True
    assert data["customer_notified"] is True
    # New limit = old remaining (70 GB), not the full 100 GB re-granted.
    assert created["custom_gb"] == 70.0
    assert created["unlimited_data"] is False
    assert created["user_name"] == "Alice"
    assert created["custom_expire_date"] == "30.11.2027"
    assert created["order_id"] == "#ORD1"
    assert deleted and deleted[0].endswith("/access-keys/7")
    assert "1_7" not in load_persistent_keys()
    record = load_all_user_history()[str(CUST)][0]
    assert record["vpn_key"] == "ss://new#Alice"
    assert record["server"] == "2"
    assert any(str(cid) == str(CUST) and "ss://new#Alice" in text
               for cid, text in mock_bot.calls["send_message"])
    assert claims == {}  # move lock released


def test_key_move_lock_busy_409(client, make_telegram_init_data, mock_bot,
                                monkeypatch):
    headers, claims, created, _deleted = _move_setup(
        client, make_telegram_init_data, monkeypatch)
    claims["key_move_lock:1:7"] = "1"  # another admin is moving it
    resp = _move(client, headers)
    assert resp.status_code == 409
    assert created == {}


def test_key_move_usage_unreadable_fails_closed(
        client, make_telegram_init_data, mock_bot, monkeypatch):
    headers, _claims, created, _deleted = _move_setup(
        client, make_telegram_init_data, monkeypatch, metrics_status=500)
    resp = _move(client, headers)
    assert resp.status_code == 502
    assert resp.get_json()["error"] == "usage_unavailable"
    assert created == {}
    assert "1_7" in load_persistent_keys()  # old key untouched


def test_key_move_target_disabled_and_unlimited(
        client, make_telegram_init_data, mock_bot, monkeypatch):
    headers, _claims, created, _deleted = _move_setup(
        client, make_telegram_init_data, monkeypatch, enabled=("1",))
    resp = _move(client, headers)
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "target_server_disabled"
    assert created == {}


def test_key_move_unlimited_stays_unlimited(
        client, make_telegram_init_data, mock_bot, monkeypatch):
    headers, _claims, created, _deleted = _move_setup(
        client, make_telegram_init_data, monkeypatch, limit=None)
    # Usage must not even be consulted for an unlimited key.
    monkeypatch.setattr(radmin.requests, "get",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
    resp = _move(client, headers)
    assert resp.status_code == 200, resp.get_json()
    assert created["unlimited_data"] is True
    assert created["custom_gb"] is None
    assert resp.get_json()["remaining_bytes"] is None


# ---------------------------------------------------------------------------
# App idempotency pre-reserve (buy / topup / redeem)
# ---------------------------------------------------------------------------

SERVERS = [{"id": str(i), "name": f"Server {i}",
            "api_url": f"https://sandbox.local/s{i}"} for i in (1, 2, 3, 4)]


def _auth(uid):
    return {"Authorization": f"Bearer {ra._make_app_token(uid)}"}


def _buy_setup(monkeypatch):
    store = _dict_kv(monkeypatch, ra)
    monkeypatch.setattr(ra, "get_enabled_servers", lambda: list(SERVERS))
    created = []
    monkeypatch.setattr(
        ra, "create_outline_key",
        lambda *a, **k: created.append(k) or (
            "ss://Y2hhY2hhMjA6bW9ja0tleUAxMjcuMC4wLjE6MTA4OQ==#Buyer 25.11.2027",
            "Buyer 25.11.2027", "25.11.2027"))
    return store, created


def _buy(client, uid, idem, **extra):
    return client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "starter", "server": "1", "idempotency_key": idem,
        **extra})


def test_buy_replay_while_pending_409_no_charge(client, mock_bot, monkeypatch):
    store, created = _buy_setup(monkeypatch)
    uid = 777200
    update_user_balance(uid, 5000)
    store[f"app_buy:{uid}:pend1"] = {
        "_idem_status": "pending",
        "_idem_expires_at": int(time.time()) + 300,
    }
    resp = _buy(client, uid, "pend1")
    assert resp.status_code == 409
    assert resp.get_json()["error"] == "purchase_in_progress"
    assert resp.get_json()["idempotency_pending"] is True
    assert created == []
    assert get_user_balance(uid) == 5000


def test_buy_success_stores_result_and_replays(client, mock_bot, monkeypatch):
    store, created = _buy_setup(monkeypatch)
    uid = 777201
    update_user_balance(uid, 5000)
    first = _buy(client, uid, "ok1", renew_key_id="new")
    assert first.status_code == 200, first.get_json()
    assert store[f"app_buy:{uid}:ok1"]["status"] == "ok"
    second = _buy(client, uid, "ok1", renew_key_id="new")
    assert second.status_code == 200
    assert second.get_json()["order_id"] == first.get_json()["order_id"]
    assert len(created) == 1
    assert get_user_balance(uid) == 4000  # charged once


def test_buy_failure_clears_reservation_for_retry(client, mock_bot, monkeypatch):
    store, created = _buy_setup(monkeypatch)
    uid = 777202
    resp = _buy(client, uid, "retry1", renew_key_id="new")  # balance 0
    assert resp.status_code == 402
    assert f"app_buy:{uid}:retry1" not in store  # reservation cleared
    update_user_balance(uid, 5000)
    resp = _buy(client, uid, "retry1", renew_key_id="new")
    assert resp.status_code == 200, resp.get_json()
    assert len(created) == 1


def test_buy_choose_clears_reservation(client, mock_bot, monkeypatch):
    store, created = _buy_setup(monkeypatch)
    uid = 777203
    update_user_balance(uid, 5000)
    monkeypatch.setattr(
        ra, "get_user_plan_keys",
        lambda chat_id, server, code, plan: [
            {"id": "7", "name": "Mine", "server": "1",
             "expire_date": "25.11.2027"}])
    resp = _buy(client, uid, "choose1")
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "choose"
    assert f"app_buy:{uid}:choose1" not in store
    resp = _buy(client, uid, "choose1", renew_key_id="new")
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["status"] == "ok"


def test_topup_and_redeem_pending_409(client, mock_bot, monkeypatch):
    store = _dict_kv(monkeypatch, ra)
    uid = 777204
    marker = {"_idem_status": "pending",
              "_idem_expires_at": int(time.time()) + 300}
    store[f"app_topup:{uid}:t1"] = dict(marker)
    resp = client.post("/api/app/topup", headers=_auth(uid), json={
        "amount": 5000, "method": "KBZ", "idempotency_key": "t1",
        "image_base64": "iVBORw0KGgo="})
    assert resp.status_code == 409
    assert resp.get_json()["error"] == "topup_in_progress"

    store[f"app_redeem:{uid}:r1"] = dict(marker)
    resp = client.post("/api/app/points/redeem", headers=_auth(uid),
                       json={"server_id": "1", "idempotency_key": "r1"})
    assert resp.status_code == 409
    assert resp.get_json()["error"] == "redeem_in_progress"


def test_topup_failure_clears_reservation(client, mock_bot, monkeypatch):
    store = _dict_kv(monkeypatch, ra)
    uid = 777205
    resp = client.post("/api/app/topup", headers=_auth(uid), json={
        "amount": 100, "method": "KBZ", "idempotency_key": "t2"})
    assert resp.status_code == 400  # below minimum
    assert f"app_topup:{uid}:t2" not in store


def test_buy_idem_mismatch_and_expired_marker(client, mock_bot, monkeypatch):
    store, created = _buy_setup(monkeypatch)
    uid = 777206
    update_user_balance(uid, 10000)
    first = _buy(client, uid, "mix1", renew_key_id="new")
    assert first.status_code == 200
    # Same key, different plan: a new purchase (M11), not a replay.
    second = client.post("/api/app/buy", headers=_auth(uid), json={
        "plan_code": "basic", "server": "1", "renew_key_id": "new",
        "idempotency_key": "mix1"})
    assert second.status_code == 200, second.get_json()
    assert second.get_json()["order_id"] != first.get_json()["order_id"]
    assert len(created) == 2

    # An expired pending marker (crashed request) does not block retry.
    store[f"app_buy:{uid}:stale1"] = {
        "_idem_status": "pending",
        "_idem_expires_at": int(time.time()) - 10,
    }
    resp = _buy(client, uid, "stale1", renew_key_id="new")
    assert resp.status_code == 200, resp.get_json()
    assert store[f"app_buy:{uid}:stale1"]["status"] == "ok"
