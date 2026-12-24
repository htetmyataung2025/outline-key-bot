"""Combined lightweight pending index (slip+support watcher)."""

import bot_app.services.agent_pending as ap


def _fake_kv(monkeypatch):
    store = {}
    monkeypatch.setattr(ap, "redis_get", lambda k: store.get(k))
    monkeypatch.setattr(ap, "redis_set",
                        lambda k, v: store.__setitem__(k, v))
    return store


def test_update_slips_keeps_only_pending(monkeypatch):
    _fake_kv(monkeypatch)
    ap.update_slips({
        "TP-1": {"id": "TP-1", "status": "PENDING",
                 "created_at": "2026-12-24 10:00:00"},
        "TP-2": {"id": "TP-2", "status": "APPROVED",
                 "created_at": "2026-12-24 09:00:00"},
        "TP-3": {"id": "TP-3", "status": "REJECTED",
                 "created_at": "2026-12-24 08:00:00"},
    })
    assert ap.read_index() == {
        "slips": {"TP-1": "2026-12-24 10:00:00"}, "support": {}}
    # Approving the last pending slip empties the slip half.
    ap.update_slips({"TP-1": {"id": "TP-1", "status": "APPROVED",
                              "created_at": "2026-12-24 10:00:00"}})
    assert ap.read_index()["slips"] == {}


def test_update_support_user_waits_agent_clears(monkeypatch):
    _fake_kv(monkeypatch)
    ap.update_support(123, "user", 1000, 1)
    assert ap.read_index()["support"] == {
        "123": {"updated": 1000, "count": 1}}
    ap.update_support(123, "user", 1010, 2)
    assert ap.read_index()["support"]["123"]["count"] == 2
    ap.update_support(123, "Muse", 1020, 3)
    assert ap.read_index()["support"] == {}
    ap.update_support(456, "user", 1030, 1)
    ap.clear_support(456)
    assert ap.read_index()["support"] == {}


def test_halves_do_not_clobber_each_other(monkeypatch):
    _fake_kv(monkeypatch)
    ap.update_support(123, "user", 1000, 1)
    ap.update_slips({"TP-1": {"id": "TP-1", "status": "PENDING",
                              "created_at": "2026-12-24 10:00:00"}})
    idx = ap.read_index()
    assert idx["support"] == {"123": {"updated": 1000, "count": 1}}
    assert idx["slips"] == {"TP-1": "2026-12-24 10:00:00"}


def test_read_index_none_before_bootstrap(monkeypatch):
    _fake_kv(monkeypatch)
    assert ap.read_index() is None


def test_combined_endpoint_auth_and_shape(client, monkeypatch):

    monkeypatch.setenv("SUPPORT_AGENT_SECRET", "test-secret")
    _fake_kv(monkeypatch)
    ap.update_slips({"TP-1": {"id": "TP-1", "status": "PENDING",
                              "created_at": "2026-12-24 10:00:00"}})
    ap.update_support(123, "user", 1000, 1)
    monkeypatch.setattr(
        "bot_app.services.support_chat.owner_present", lambda: False)

    assert client.get("/api/app/agent/pending").status_code == 401
    res = client.get("/api/app/agent/pending",
                     headers={"X-Support-Agent-Secret": "test-secret"})
    assert res.status_code == 200
    body = res.get_json()
    assert body["owner_present"] is False
    assert body["slips"] == {"count": 1, "pending": [
        {"id": "TP-1", "created_at": "2026-12-24 10:00:00"}]}
    assert body["support"] == {"count": 1, "pending": [
        {"chat_id": "123", "updated": 1000, "count": 1}]}
