"""Admin free key edit: exact date / ±days, total GB / ±GB / unlimited.

The live Outline key is the source of truth: every test mocks the
server probe, and the fail-closed tests prove nothing is written when
the server cannot be read or a PUT fails.
"""

import requests

from bot_app.services.orders import load_all_user_history, save_user_purchase_record
from bot_app.services.registry import load_persistent_keys, save_persistent_key
from bot_app.services.slips import load_audit_logs

ADMIN_ID = 111000111
GB = 1000 ** 3


class _Resp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


def _headers(make_telegram_init_data):
    return {"X-Telegram-Init-Data": make_telegram_init_data(user_id=ADMIN_ID)}


def _seed(key_id="42", name="Aung (123456789) 23.12.2026", limit_gb=50,
          chat_id="123456789"):
    save_persistent_key(server_num="1", key_id=key_id, name=name,
                        access_url=f"ss://key{key_id}#{name}",
                        limit_bytes=limit_gb * GB if limit_gb else None,
                        chat_id=chat_id)


def _mock_server(monkeypatch, *, key_id="42", name="Aung (123456789) 23.12.2026",
                 limit_gb=50, used_gb=37.4, put_status=204, delete_status=204,
                 name_put_status=204):
    monkeypatch.setattr("bot_app.services.outline.get_server_api_url",
                        lambda sid: "https://sg.example.com/api")
    calls = {"put": [], "delete": []}

    def fake_get(url, *a, **k):
        if "/metrics/transfer" in url:
            return _Resp(200, {"bytesTransferredByUserId":
                               {key_id: int(used_gb * GB)}})
        live = {"id": key_id, "name": name, "accessUrl": f"ss://key{key_id}"}
        if limit_gb is not None:
            live["dataLimit"] = {"bytes": int(limit_gb * GB)}
        return _Resp(200, {"accessKeys": [live]})

    def fake_put(url, *a, **k):
        calls["put"].append((url, k))
        if url.endswith("/name"):
            return _Resp(name_put_status)
        return _Resp(put_status)

    def fake_delete(url, *a, **k):
        calls["delete"].append(url)
        return _Resp(delete_status)

    monkeypatch.setattr("requests.get", fake_get)
    monkeypatch.setattr("requests.put", fake_put)
    monkeypatch.setattr("requests.delete", fake_delete)
    return calls


def test_edit_exact_date_and_total_gb(client, make_telegram_init_data, monkeypatch):
    _seed()
    save_user_purchase_record("123456789", "PD-OLD001", "Basic Plan", "50 GB",
                              1, "2,000 Ks", "1", "23.12.2026",
                              "ss://key42#Aung (123456789) 23.12.2026")
    calls = _mock_server(monkeypatch)

    resp = client.post("/api/admin/keys/1/42/edit", headers=_headers(make_telegram_init_data),
                       json={"expiry_mode": "date", "expiry_date": "2027-02-15",
                             "data_mode": "total_gb", "total_gb": 120})
    assert resp.status_code == 200, resp.json
    body = resp.json
    assert body["success"] is True
    assert body["new_expire_date"] == "15.02.2027"
    assert body["new_limit_bytes"] == 120 * GB
    assert body["purchase_updated"] is True

    # Outline: data-limit PUT exact bytes, name PUT trailing date replaced.
    limit_puts = [k for u, k in calls["put"] if u.endswith("/data-limit")]
    assert limit_puts[0]["json"] == {"limit": {"bytes": 120 * GB}}
    name_puts = [k for u, k in calls["put"] if u.endswith("/name")]
    assert name_puts[0]["data"] == {"name": "Aung (123456789) 15.02.2027"}

    entry = load_persistent_keys()["1_42"]
    assert entry["expire_date"] == "15.02.2027"
    assert entry["limit_bytes"] == 120 * GB
    assert entry["name"] == "Aung (123456789) 15.02.2027"
    assert entry["access_url"].endswith("#Aung (123456789) 15.02.2027")

    record = load_all_user_history()["123456789"][-1]
    assert record["expire_date"] == "15.02.2027"
    assert record["disp_gb"] == "120 GB"

    audits = [e for e in load_audit_logs() if e["action"] == "KEY_EDIT"]
    assert audits and audits[-1]["details"]["new_limit_bytes"] == 120 * GB
    assert "ss://" not in str(audits[-1]["details"])


def test_edit_add_days_and_add_gb_carryover(client, make_telegram_init_data, monkeypatch):
    _seed()
    calls = _mock_server(monkeypatch)  # 37.4 used / 50 limit

    resp = client.post("/api/admin/keys/1/42/edit", headers=_headers(make_telegram_init_data),
                       json={"expiry_mode": "add_days", "add_days": 10,
                             "data_mode": "add_gb", "add_gb": 25})
    assert resp.status_code == 200, resp.json
    assert resp.json["new_expire_date"] == "02.01.2027"
    # Leftover kept: max(50, 37.4) + 25 = 75, never used + 25.
    assert resp.json["new_limit_bytes"] == 75 * GB
    assert calls["put"]


def test_edit_subtract_days_and_gb(client, make_telegram_init_data, monkeypatch):
    _seed()
    _mock_server(monkeypatch)

    resp = client.post("/api/admin/keys/1/42/edit", headers=_headers(make_telegram_init_data),
                       json={"expiry_mode": "add_days", "add_days": -3,
                             "data_mode": "add_gb", "add_gb": -10})
    assert resp.status_code == 200, resp.json
    assert resp.json["new_expire_date"] == "20.12.2026"
    assert resp.json["new_limit_bytes"] == 40 * GB


def test_edit_unlimited_deletes_data_limit(client, make_telegram_init_data, monkeypatch):
    _seed()
    calls = _mock_server(monkeypatch)

    resp = client.post("/api/admin/keys/1/42/edit", headers=_headers(make_telegram_init_data),
                       json={"data_mode": "unlimited"})
    assert resp.status_code == 200, resp.json
    assert resp.json["new_limit_bytes"] is None
    assert calls["delete"] and calls["delete"][0].endswith("/access-keys/42/data-limit")
    assert load_persistent_keys()["1_42"]["limit_bytes"] is None


def test_edit_total_below_used_warns_but_applies(client, make_telegram_init_data, monkeypatch):
    _seed()
    _mock_server(monkeypatch)  # used 37.4 GB

    resp = client.post("/api/admin/keys/1/42/edit", headers=_headers(make_telegram_init_data),
                       json={"data_mode": "total_gb", "total_gb": 10})
    assert resp.status_code == 200, resp.json
    assert resp.json["new_limit_bytes"] == 10 * GB
    assert resp.json["warnings"]


def test_edit_validation(client, make_telegram_init_data, monkeypatch):
    _seed()
    _mock_server(monkeypatch)
    headers = _headers(make_telegram_init_data)
    for payload in (
        {},                                                     # nothing
        {"expiry_mode": "date", "expiry_date": "31.02.2027"},   # bad date
        {"expiry_mode": "add_days", "add_days": 0},
        {"expiry_mode": "add_days", "add_days": 1.5},
        {"data_mode": "total_gb", "total_gb": 0},
        {"data_mode": "total_gb", "total_gb": True},
        {"data_mode": "add_gb", "add_gb": -60},                 # below zero
        {"data_mode": "bogus"},
    ):
        resp = client.post("/api/admin/keys/1/42/edit", headers=headers, json=payload)
        assert resp.status_code == 400, (payload, resp.json)
    entry = load_persistent_keys()["1_42"]
    assert entry["expire_date"] == "23.12.2026"
    assert entry["limit_bytes"] == 50 * GB


def test_edit_add_gb_on_unlimited_rejected(client, make_telegram_init_data, monkeypatch):
    _seed(limit_gb=None)
    _mock_server(monkeypatch, limit_gb=None)
    resp = client.post("/api/admin/keys/1/42/edit", headers=_headers(make_telegram_init_data),
                       json={"data_mode": "add_gb", "add_gb": 10})
    assert resp.status_code == 400


def test_edit_unreachable_server_fails_closed(client, make_telegram_init_data, monkeypatch):
    _seed()
    monkeypatch.setattr("bot_app.services.outline.get_server_api_url",
                        lambda sid: "https://sg.example.com/api")

    def unreachable(url, *a, **k):
        raise requests.exceptions.ConnectionError("down")

    monkeypatch.setattr("requests.get", unreachable)
    monkeypatch.setattr("requests.put", unreachable)
    resp = client.post("/api/admin/keys/1/42/edit", headers=_headers(make_telegram_init_data),
                       json={"expiry_mode": "add_days", "add_days": 30,
                             "data_mode": "total_gb", "total_gb": 100})
    assert resp.status_code == 502
    entry = load_persistent_keys()["1_42"]
    assert entry["expire_date"] == "23.12.2026"
    assert entry["limit_bytes"] == 50 * GB


def test_edit_key_absent_on_server_404(client, make_telegram_init_data, monkeypatch):
    _seed()
    _mock_server(monkeypatch, key_id="999")  # live list has another key
    resp = client.post("/api/admin/keys/1/42/edit", headers=_headers(make_telegram_init_data),
                       json={"data_mode": "total_gb", "total_gb": 100})
    assert resp.status_code == 404
    assert load_persistent_keys()["1_42"]["limit_bytes"] == 50 * GB


def test_edit_phantom_row_refused(client, make_telegram_init_data, monkeypatch):
    save_persistent_key(server_num="1", key_id="sale_9", name="Basic Plan",
                        access_url="N/A")
    _mock_server(monkeypatch, key_id="sale_9")
    resp = client.post("/api/admin/keys/1/sale_9/edit",
                       headers=_headers(make_telegram_init_data),
                       json={"data_mode": "total_gb", "total_gb": 100})
    assert resp.status_code == 404


def test_edit_name_failure_rolls_back_data(client, make_telegram_init_data, monkeypatch):
    _seed()
    calls = _mock_server(monkeypatch, name_put_status=500)

    resp = client.post("/api/admin/keys/1/42/edit", headers=_headers(make_telegram_init_data),
                       json={"expiry_mode": "date", "expiry_date": "2027-02-15",
                             "data_mode": "total_gb", "total_gb": 120})
    assert resp.status_code == 502
    limit_puts = [k["json"]["limit"]["bytes"]
                  for u, k in calls["put"] if u.endswith("/data-limit")]
    assert limit_puts == [120 * GB, 50 * GB]  # applied, then rolled back
    entry = load_persistent_keys()["1_42"]
    assert entry["expire_date"] == "23.12.2026"
    assert entry["limit_bytes"] == 50 * GB


def test_edit_data_failure_writes_nothing(client, make_telegram_init_data, monkeypatch):
    _seed()
    calls = _mock_server(monkeypatch, put_status=500)

    resp = client.post("/api/admin/keys/1/42/edit", headers=_headers(make_telegram_init_data),
                       json={"expiry_mode": "date", "expiry_date": "2027-02-15",
                             "data_mode": "total_gb", "total_gb": 120})
    assert resp.status_code == 502
    assert not [u for u, _ in calls["put"] if u.endswith("/name")]
    assert load_persistent_keys()["1_42"]["limit_bytes"] == 50 * GB


def test_edit_dateless_key_gains_expiry(client, make_telegram_init_data, monkeypatch):
    _seed(name="VIP Aung (123456789)")
    calls = _mock_server(monkeypatch, name="VIP Aung (123456789)")

    resp = client.post("/api/admin/keys/1/42/edit", headers=_headers(make_telegram_init_data),
                       json={"expiry_mode": "date", "expiry_date": "2027-01-31"})
    assert resp.status_code == 200, resp.json
    name_puts = [k for u, k in calls["put"] if u.endswith("/name")]
    assert name_puts[0]["data"] == {"name": "VIP Aung (123456789) 31.01.2027"}


def test_edit_requires_admin(client, make_telegram_init_data):
    _seed()
    resp = client.post(
        "/api/admin/keys/1/42/edit",
        headers={"X-Telegram-Init-Data":
                 make_telegram_init_data(user_id=999888777, username="not_admin")},
        json={"data_mode": "total_gb", "total_gb": 100})
    assert resp.status_code in (401, 403)


def test_edit_name_and_tg_id_moves_owner(client, make_telegram_init_data, monkeypatch):
    _seed()
    save_user_purchase_record("123456789", "PD-OLD001", "Basic Plan", "50 GB",
                              1, "2,000 Ks", "1", "23.12.2026",
                              "ss://key42#Aung (123456789) 23.12.2026")
    save_user_purchase_record("123456789", "PD-NEW002", "Basic Plan", "50 GB",
                              1, "2,000 Ks", "1", "23.12.2026",
                              "ss://key42#Aung (123456789) 23.12.2026")
    calls = _mock_server(monkeypatch)

    resp = client.post("/api/admin/keys/1/42/edit",
                       headers=_headers(make_telegram_init_data),
                       json={"name": "Aung Myat", "chat_id": "9876543210"})
    assert resp.status_code == 200, resp.json
    body = resp.json
    assert body["new_name"] == "Aung Myat (9876543210) 23.12.2026"
    assert body["old_chat_id"] == "123456789"
    assert body["new_chat_id"] == "9876543210"
    assert body["purchase_moved"] is True
    assert any("owner changed" in w for w in body["warnings"])

    name_puts = [k for u, k in calls["put"] if u.endswith("/name")]
    assert name_puts[0]["data"] == {"name": "Aung Myat (9876543210) 23.12.2026"}
    assert not [u for u, _ in calls["put"] if u.endswith("/data-limit")]

    entry = load_persistent_keys()["1_42"]
    assert entry["name"] == "Aung Myat (9876543210) 23.12.2026"
    assert entry["chat_id"] == "9876543210"
    assert entry["access_url"].endswith("#Aung Myat (9876543210) 23.12.2026")
    assert entry["expire_date"] == "23.12.2026"
    assert entry["limit_bytes"] == 50 * GB

    history = load_all_user_history()
    # Newest record moved to the new owner; the older one stays behind.
    assert [r["order_id"] for r in history["123456789"]] == ["PD-OLD001"]
    moved = history["9876543210"][-1]
    assert moved["order_id"] == "PD-NEW002"
    assert moved["vpn_key"].endswith("#Aung Myat (9876543210) 23.12.2026")

    audits = [e for e in load_audit_logs() if e["action"] == "KEY_EDIT"]
    assert audits[-1]["details"]["old_chat_id"] == "123456789"
    assert audits[-1]["details"]["new_chat_id"] == "9876543210"
    assert audits[-1]["details"]["purchase_moved"] is True
    assert "ss://" not in str(audits[-1]["details"])


def test_edit_name_only_keeps_owner_and_counter(client, make_telegram_init_data, monkeypatch):
    _seed(name="Aung (123456789) (2) 23.12.2026")
    calls = _mock_server(monkeypatch, name="Aung (123456789) (2) 23.12.2026")

    resp = client.post("/api/admin/keys/1/42/edit",
                       headers=_headers(make_telegram_init_data),
                       json={"name": "Ko Aung"})
    assert resp.status_code == 200, resp.json
    assert resp.json["new_name"] == "Ko Aung (123456789) (2) 23.12.2026"
    assert resp.json["new_chat_id"] == "123456789"
    assert resp.json["purchase_moved"] is False
    assert not resp.json["warnings"]
    name_puts = [k for u, k in calls["put"] if u.endswith("/name")]
    assert name_puts[0]["data"] == {"name": "Ko Aung (123456789) (2) 23.12.2026"}
    assert load_persistent_keys()["1_42"]["chat_id"] == "123456789"


def test_edit_tg_id_only_keeps_name_and_giveaway(client, make_telegram_init_data, monkeypatch):
    _seed(name="Promo Aung (123456789) [GW] 28.12.2026")
    _mock_server(monkeypatch, name="Promo Aung (123456789) [GW] 28.12.2026")

    resp = client.post("/api/admin/keys/1/42/edit",
                       headers=_headers(make_telegram_init_data),
                       json={"chat_id": 555444333})
    assert resp.status_code == 200, resp.json
    assert resp.json["new_name"] == "Promo Aung (555444333) [GW] 28.12.2026"
    assert load_persistent_keys()["1_42"]["chat_id"] == "555444333"


def test_edit_clear_tg_id_unassigns_but_keeps_history(client, make_telegram_init_data, monkeypatch):
    _seed()
    save_user_purchase_record("123456789", "PD-OLD001", "Basic Plan", "50 GB",
                              1, "2,000 Ks", "1", "23.12.2026",
                              "ss://key42#Aung (123456789) 23.12.2026")
    _mock_server(monkeypatch)

    resp = client.post("/api/admin/keys/1/42/edit",
                       headers=_headers(make_telegram_init_data),
                       json={"chat_id": ""})
    assert resp.status_code == 200, resp.json
    assert resp.json["new_name"] == "Aung 23.12.2026"
    assert resp.json["new_chat_id"] == ""
    assert resp.json["purchase_moved"] is False
    assert any("unassigned" in w for w in resp.json["warnings"])
    assert load_persistent_keys()["1_42"]["chat_id"] == ""
    # History is not deleted or moved when the owner is cleared.
    assert load_all_user_history()["123456789"][-1]["order_id"] == "PD-OLD001"


def test_edit_identity_validation(client, make_telegram_init_data, monkeypatch):
    _seed()
    calls = _mock_server(monkeypatch)
    headers = _headers(make_telegram_init_data)
    for payload in (
        {"name": ""},
        {"name": "   "},
        {"name": "Aung (9876543210)"},          # ID belongs in chat_id
        {"name": "Aung 23.12.2026"},            # date belongs in expiry
        {"name": "Aung (2)"},                   # counter is preserved
        {"name": "A" * 101},
        {"name": 123},
        {"chat_id": "abc123"},
        {"chat_id": "123"},                     # too short for a TG ID
        {"chat_id": "+959123456789"},
        {"chat_id": True},
        {"name": "Aung", "chat_id": "123456789"},  # no actual change
    ):
        resp = client.post("/api/admin/keys/1/42/edit", headers=headers, json=payload)
        assert resp.status_code == 400, (payload, resp.json)
    assert not calls["put"]
    entry = load_persistent_keys()["1_42"]
    assert entry["name"] == "Aung (123456789) 23.12.2026"
    assert entry["chat_id"] == "123456789"


def test_edit_identity_rename_failure_rolls_back_data(client, make_telegram_init_data, monkeypatch):
    _seed()
    calls = _mock_server(monkeypatch, name_put_status=500)

    resp = client.post("/api/admin/keys/1/42/edit",
                       headers=_headers(make_telegram_init_data),
                       json={"name": "Aung Myat", "chat_id": "9876543210",
                             "data_mode": "total_gb", "total_gb": 120})
    assert resp.status_code == 502
    limit_puts = [k["json"]["limit"]["bytes"]
                  for u, k in calls["put"] if u.endswith("/data-limit")]
    assert limit_puts == [120 * GB, 50 * GB]
    entry = load_persistent_keys()["1_42"]
    assert entry["name"] == "Aung (123456789) 23.12.2026"
    assert entry["chat_id"] == "123456789"
    assert entry["limit_bytes"] == 50 * GB


def test_edit_identity_unreachable_fails_closed(client, make_telegram_init_data, monkeypatch):
    _seed()
    monkeypatch.setattr("bot_app.services.outline.get_server_api_url",
                        lambda sid: "https://sg.example.com/api")

    def unreachable(url, *a, **k):
        raise requests.exceptions.ConnectionError("down")

    monkeypatch.setattr("requests.get", unreachable)
    monkeypatch.setattr("requests.put", unreachable)
    resp = client.post("/api/admin/keys/1/42/edit",
                       headers=_headers(make_telegram_init_data),
                       json={"name": "Aung Myat", "chat_id": "9876543210"})
    assert resp.status_code == 502
    entry = load_persistent_keys()["1_42"]
    assert entry["name"] == "Aung (123456789) 23.12.2026"
    assert entry["chat_id"] == "123456789"
