"""Bulk key move: whole server -> target, resumable job.

Zero network: Outline HTTP, Telegram and KV are faked/monkeypatched.
"""

from types import SimpleNamespace

import bot_app.services.key_move as km
import bot_app.storage.kv as kv
from bot_app.services.orders import load_all_user_history, save_user_purchase_record
from bot_app.services.registry import load_persistent_keys, save_persistent_key

ADMIN_ID = 111000111
GB = 1000 ** 3


def _dict_kv(monkeypatch):
    store = {}

    def _set_nx(key, ttl, value="1"):
        if key in store:
            return False
        store[key] = value
        return True

    monkeypatch.setattr(kv, "redis_get", lambda key: store.get(key))
    monkeypatch.setattr(kv, "redis_set",
                        lambda key, value: store.__setitem__(key, value) or True)
    monkeypatch.setattr(kv, "redis_delete",
                        lambda key: store.pop(key, None) is not None)
    monkeypatch.setattr(kv, "redis_set_nx", _set_nx)
    return store


def _setup(monkeypatch, n=3, used=None, enabled=("1", "2")):
    """n keys on server 1 (customers 1001..), one key already on 2."""
    store = _dict_kv(monkeypatch)
    for i in range(1, n + 1):
        cust = 1000 + i
        save_persistent_key(
            server_num="1", key_id=str(i), name=f"Cust{i} ({cust}) 30.11.2027",
            access_url=f"ss://old{i}", limit_bytes=100 * GB,
            order_id=f"PD-ORD{i}", chat_id=str(cust))
        save_user_purchase_record(
            chat_id=cust, order_id=f"PD-ORD{i}", plan_name="Premium Plan",
            disp_gb="100 GB", months_count=1, price_str="4,000 Ks",
            server_num="1", expire_date="30.11.2027",
            vpn_key=f"ss://old{i}", plan_code="premium")
    save_persistent_key(
        server_num="2", key_id="99", name="Existing (2000) 30.11.2027",
        access_url="ss://keep", limit_bytes=50 * GB,
        order_id="PD-KEEP", chat_id="2000")

    monkeypatch.setattr("bot_app.services.outline.get_enabled_servers",
                        lambda: [{"id": i} for i in enabled])
    monkeypatch.setattr("bot_app.services.outline.get_server_api_url",
                        lambda sid: f"https://s{sid}.example.com/api")
    monkeypatch.setattr("bot_app.services.outline.get_server_label",
                        lambda sid: f"Server {sid}")
    # Live /access-keys on server 1 = the n saved keys (full Outline
    # shape, so the registry mirror sync keeps name/limit/expiry).
    live = {"1": [{"id": str(i), "name": f"Cust{i} ({1000 + i}) 30.11.2027",
                   "accessUrl": f"ss://old{i}",
                   "dataLimit": {"bytes": 100 * GB}}
                  for i in range(1, n + 1)],
            "2": [{"id": "99", "name": "Existing (2000) 30.11.2027",
                   "accessUrl": "ss://keep",
                   "dataLimit": {"bytes": 50 * GB}}]}
    monkeypatch.setattr(
        "bot_app.services.outline.get_live_keys_by_server",
        lambda server_ids=None, force=False: {
            str(s): live[str(s)] for s in (server_ids or live)
            if str(s) in live})
    created = []

    def fake_create(**kwargs):
        created.append(kwargs)
        return (f"ss://new{len(created)}", kwargs["user_name"], "30.11.2027")

    monkeypatch.setattr("bot_app.services.outline.create_outline_key",
                        fake_create)
    used = used or {}
    metrics_calls = []

    def fake_get(url, **kw):
        metrics_calls.append(url)
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"bytesTransferredByUserId":
                          {str(i): used.get(i, 10 * GB)
                           for i in range(1, n + 1)}})

    monkeypatch.setattr(km.requests, "get", fake_get)
    deleted = []
    monkeypatch.setattr(
        km.requests, "delete",
        lambda url, **kw: deleted.append(url)
        or SimpleNamespace(status_code=200))
    monkeypatch.setattr(km, "_sleep", lambda s: None)
    return store, created, deleted, metrics_calls


def _headers(make_telegram_init_data):
    return {"X-Telegram-Init-Data": make_telegram_init_data(user_id=ADMIN_ID)}


def test_preview_counts_and_touches_nothing(
        client, make_telegram_init_data, mock_bot, monkeypatch):
    _setup(monkeypatch, n=3)
    resp = client.post("/api/admin/keys/move-bulk/preview",
                       headers=_headers(make_telegram_init_data),
                       json={"server_id": "1", "target_server_id": "2"})
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()
    assert data["dry_run"] is True
    assert data["total"] == 3
    assert data["with_customer"] == 3
    assert data["limited"] == 3 and data["unlimited"] == 0
    assert len(data["sample"]) == 3
    assert len(load_persistent_keys()) == 4  # nothing moved
    assert mock_bot.calls["send_message"] == []


def test_bulk_move_all_preserves_and_notifies(
        client, make_telegram_init_data, mock_bot, monkeypatch):
    _store, created, deleted, metrics_calls = _setup(monkeypatch, n=3)
    headers = _headers(make_telegram_init_data)

    # Confirm is mandatory.
    resp = client.post("/api/admin/keys/move-bulk", headers=headers,
                       json={"server_id": "1", "target_server_id": "2"})
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "confirm_required"

    resp = client.post("/api/admin/keys/move-bulk", headers=headers,
                       json={"server_id": "1", "target_server_id": "2",
                             "confirm": True})
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()
    assert data["status"] == "done"
    assert data["moved"] == 3 and data["failed"] == 0
    assert data["percent"] == 100
    assert data["notified"] == 3 and data["app_notified"] == 3
    # Remaining quota preserved (100-10=90), name/expiry/order carried.
    assert [c["custom_gb"] for c in created] == [90.0, 90.0, 90.0]
    assert [c["custom_expire_date"] for c in created] == ["30.11.2027"] * 3
    assert {c["order_id"] for c in created} == {"PD-ORD1", "PD-ORD2", "PD-ORD3"}
    assert all(c["server_num"] == "2" for c in created)
    # Metrics fetched once for the whole chunk, not per key.
    assert len(metrics_calls) == 1
    # Old keys deleted only after copies; target's own key untouched.
    assert len(deleted) == 3
    registry = load_persistent_keys()
    assert not any(str(e["server"]) == "1" for e in registry.values())
    assert "2_99" in registry
    # Purchase records swapped to the new server/key.
    for i in (1, 2, 3):
        record = load_all_user_history()[str(1000 + i)][0]
        assert record["server"] == "2"
        assert record["vpn_key"].startswith("ss://new")
    # Each customer DM'd their new key; admin got the summary.
    dms = {str(cid): text for cid, text in mock_bot.calls["send_message"]}
    for i in (1, 2, 3):
        assert "ss://new" in dms[str(1000 + i)]
    assert "Bulk Key Move" in dms[str(ADMIN_ID)]


def test_bulk_double_start_refused_and_cancel_resume(
        client, make_telegram_init_data, mock_bot, monkeypatch):
    _setup(monkeypatch, n=3)
    headers = _headers(make_telegram_init_data)
    job, created, err = km.start_bulk_move(ADMIN_ID, "1", "2")
    assert err is None
    assert created is True

    resp = client.post("/api/admin/keys/move-bulk", headers=headers,
                       json={"server_id": "1", "target_server_id": "2",
                             "confirm": True})
    assert resp.status_code == 409
    assert resp.get_json()["error"] == "bulk_move_in_progress"

    # Cancel before any chunk: continue is a no-op, nothing moved.
    resp = client.post("/api/admin/keys/move-bulk/cancel",
                       headers=headers, json={})
    assert resp.get_json()["status"] == "cancelled"
    resp = client.post("/api/admin/keys/move-bulk/continue",
                       headers=headers, json={})
    assert resp.get_json()["status"] == "cancelled"
    assert resp.get_json()["moved"] == 0

    # Resume drives it to completion.
    resp = client.post("/api/admin/keys/move-bulk/resume",
                       headers=headers, json={})
    data = resp.get_json()
    assert data["status"] == "done" and data["moved"] == 3


def test_bulk_chunk_lock_busy_and_partial_progress(
        client, make_telegram_init_data, mock_bot, monkeypatch):
    store, _created, _deleted, _m = _setup(monkeypatch, n=3)
    job, _created, err = km.start_bulk_move(ADMIN_ID, "1", "2")
    assert err is None

    # Another advancer holds the chunk lock: no parallel minting.
    store[km._LOCK_KEY] = "other"
    job2, busy = km.advance_bulk_move(job=job)
    assert busy is True and job2["cursor"] == 0
    del store[km._LOCK_KEY]

    # One key per chunk: progress persists, resume continues the rest.
    job, busy = km.advance_bulk_move(job=job, cap=1)
    assert busy is False
    assert job["status"] == "running" and job["cursor"] == 1
    assert km.bulk_status()["moved"] == 1
    job, _busy = km.advance_bulk_move()  # loads stored job
    assert job["status"] == "done" and job["moved"] == 3


def test_bulk_skips_data_full_and_reports_failures(
        client, make_telegram_init_data, mock_bot, monkeypatch):
    # Key 2 is data-full (used == limit): skipped, others move.
    _setup(monkeypatch, n=3, used={2: 100 * GB})
    headers = _headers(make_telegram_init_data)
    resp = client.post("/api/admin/keys/move-bulk", headers=headers,
                       json={"server_id": "1", "target_server_id": "2",
                             "confirm": True})
    data = resp.get_json()
    assert data["status"] == "done"
    assert data["moved"] == 2 and data["skipped"] == 1
    assert data["failed"] == 0
    assert data["failures"][0]["error"] == "data_full"
    # The data-full key stays on the source server.
    assert "1_2" in load_persistent_keys()


def test_bulk_target_disabled_refused(
        client, make_telegram_init_data, mock_bot, monkeypatch):
    _setup(monkeypatch, n=2, enabled=("1",))
    headers = _headers(make_telegram_init_data)
    resp = client.post("/api/admin/keys/move-bulk/preview",
                       headers=headers,
                       json={"server_id": "1", "target_server_id": "2"})
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "target_server_disabled"
    resp = client.post("/api/admin/keys/move-bulk", headers=headers,
                       json={"server_id": "1", "target_server_id": "2",
                             "confirm": True})
    assert resp.status_code == 400
    assert km.get_bulk_job() is None


def test_preview_counts_live_keys_only_not_registry_rows(
        client, make_telegram_init_data, mock_bot, monkeypatch):
    """Regression (SG-2 showed 130, server had 53): legacy sales/order
    mirror rows and stale deleted-key rows in the registry must not
    be counted or moved — only keys live on the source server."""
    _store, created, _deleted, _m = _setup(monkeypatch, n=3)
    # Phantom mirrors + a stale row for a key deleted on the server,
    # all on server 1, none of them live.
    save_persistent_key(
        server_num="1", key_id="sale_7", name="Premium Plan (1001)",
        access_url="N/A", limit_bytes=None, order_id="PD-OLD", chat_id="1001")
    save_persistent_key(
        server_num="1", key_id="ord_PD-OLD2", name="Cust (1002)",
        access_url="N/A", limit_bytes=None, order_id="PD-OLD2", chat_id="1002")
    save_persistent_key(
        server_num="1", key_id="777", name="Gone (1003) 30.11.2027",
        access_url="ss://gone", limit_bytes=None,
        order_id="PD-GONE", chat_id="1003")
    headers = _headers(make_telegram_init_data)

    resp = client.post("/api/admin/keys/move-bulk/preview",
                       headers=headers,
                       json={"server_id": "1", "target_server_id": "2"})
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()
    assert data["total"] == 3 and data["live_total"] == 3
    assert data["limited"] == 3 and data["unlimited"] == 0
    assert {s["key_id"] for s in data["sample"]} == {"1", "2", "3"}

    # Starting moves only the 3 live keys; phantom mirrors stay put
    # in the registry (customer search still needs them).
    resp = client.post("/api/admin/keys/move-bulk", headers=headers,
                       json={"server_id": "1", "target_server_id": "2",
                             "confirm": True})
    data = resp.get_json()
    assert data["status"] == "done"
    assert data["total"] == 3 and data["moved"] == 3
    assert len(created) == 3
    registry = load_persistent_keys()
    assert "1_sale_7" in registry and "1_ord_PD-OLD2" in registry
    assert "1_777" not in registry  # stale row pruned by live sync


def test_preview_registers_live_key_missing_from_registry(
        client, make_telegram_init_data, mock_bot, monkeypatch):
    """A key that exists on the server but was never registered is
    counted (total == live server count) and movable."""
    _setup(monkeypatch, n=2)
    live = [{"id": str(i), "name": f"Cust{i} ({1000 + i}) 30.11.2027",
             "accessUrl": f"ss://old{i}", "dataLimit": {"bytes": 100 * GB}}
            for i in (1, 2)]
    live.append({"id": "50", "name": "Unregistered (1050) 30.11.2027",
                 "accessUrl": "ss://old50",
                 "dataLimit": {"bytes": 25 * GB}})
    monkeypatch.setattr(
        "bot_app.services.outline.get_live_keys_by_server",
        lambda server_ids=None, force=False: {"1": live})
    headers = _headers(make_telegram_init_data)
    resp = client.post("/api/admin/keys/move-bulk/preview",
                       headers=headers,
                       json={"server_id": "1", "target_server_id": "2"})
    data = resp.get_json()
    assert data["total"] == 3 and data["live_total"] == 3
    assert "1_50" in load_persistent_keys()


def test_preview_and_start_fail_closed_when_source_unreachable(
        client, make_telegram_init_data, mock_bot, monkeypatch):
    """No live list -> no preview count and no job, never a stale
    registry count."""
    _setup(monkeypatch, n=3)
    monkeypatch.setattr(
        "bot_app.services.outline.get_live_keys_by_server",
        lambda server_ids=None, force=False: {})
    headers = _headers(make_telegram_init_data)
    resp = client.post("/api/admin/keys/move-bulk/preview",
                       headers=headers,
                       json={"server_id": "1", "target_server_id": "2"})
    assert resp.status_code == 502
    assert resp.get_json()["error"] == "source_server_unreachable"
    resp = client.post("/api/admin/keys/move-bulk", headers=headers,
                       json={"server_id": "1", "target_server_id": "2",
                             "confirm": True})
    assert resp.status_code == 502
    assert resp.get_json()["error"] == "source_server_unreachable"
    assert km.get_bulk_job() is None
    assert mock_bot.calls["send_message"] == []
