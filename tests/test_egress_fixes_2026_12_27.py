"""Supabase egress/log fixes (owner-approved 2026-12-27).

Pins: backup queue endpoints check the pending index before loading
whole blobs (hourly + ?full=1 integrity fallback), registry 60 s
cache tier, data-version no-bump for high-frequency keys, audit-log
cap, app_stats in-process check throttle, reminder scan throttle,
public-endpoint memory-only rate limit, CC pending-count endpoint.
All mocked; no network.
"""

from datetime import datetime

import bot_app.routes_app as ra
import bot_app.services.agent_pending as ap
from bot_app.storage import kv

SECRET = {"X-Support-Agent-Secret": "test-secret"}


# ── kv cache tier + version bump policy ──────────────────────────────
def test_registry_caches_60s_money_blobs_20s():
    assert kv._cache_ttl("persistent_keys_registry") == 60.0
    assert kv._cache_ttl("admin_slips_data") == 20.0
    assert kv._cache_ttl("user_wallets_data") == 20.0


def test_no_bump_high_frequency_keys():
    for key in ("app_notifs:123", "support_thread:123",
                "support_typing:123", "app_versions",
                "agent_pending_index", "support_presence",
                "app_buy:123", "app_topup:123:x", "miniapp_buy:123",
                "points_reminder_last_scan"):
        assert kv._should_bump_data_version(key) is False, key
    # Dashboard-visible money/queue signals still bump.
    for key in ("admin_slips_data", "support_index", "user_wallets_data",
                "points_data", "persistent_keys_registry",
                "sales_history", "admin_audit_logs"):
        assert kv._should_bump_data_version(key) is True, key


# ── backup queue endpoints: index first ──────────────────────────────
def _agent_env(monkeypatch, idx, due=False):
    monkeypatch.setenv("SUPPORT_AGENT_SECRET", "test-secret")
    monkeypatch.setattr(ap, "read_index", lambda: idx)
    monkeypatch.setattr(ra, "_agent_full_queue_due", lambda: due)
    monkeypatch.setattr(
        "bot_app.services.support_chat.owner_present", lambda: False)


def test_backup_slips_empty_index_skips_blob(client, monkeypatch):
    _agent_env(monkeypatch, {"slips": {}, "support": {}})
    monkeypatch.setattr(
        "bot_app.services.slips.pending_slips_for_agent",
        lambda: (_ for _ in ()).throw(AssertionError("blob read")))
    res = client.get("/api/app/agent/slips/pending", headers=SECRET)
    assert res.status_code == 200
    assert res.get_json() == {"owner_present": False, "slips": [],
                              "source": "index"}


def test_backup_support_empty_index_skips_threads(client, monkeypatch):
    _agent_env(monkeypatch, {"slips": {}, "support": {}})
    monkeypatch.setattr(
        "bot_app.services.support_chat.pending_threads",
        lambda: (_ for _ in ()).throw(AssertionError("threads read")))
    res = client.get("/api/app/support/agent/pending", headers=SECRET)
    assert res.status_code == 200
    assert res.get_json() == {"owner_present": False, "threads": [],
                              "source": "index"}


def test_backup_nonempty_index_reads_full_queue(client, monkeypatch):
    _agent_env(monkeypatch, {"slips": {"TP-1": "2026-12-27 10:00:00"},
                            "support": {"123": {"updated": 1, "count": 1}}})
    monkeypatch.setattr(
        "bot_app.services.slips.pending_slips_for_agent",
        lambda: [{"id": "TP-1"}])
    monkeypatch.setattr(
        "bot_app.services.support_chat.pending_threads",
        lambda: [{"chat_id": "123", "messages": []}])
    res = client.get("/api/app/agent/slips/pending", headers=SECRET)
    assert res.get_json()["slips"] == [{"id": "TP-1"}]
    assert res.get_json()["source"] == "full"
    res = client.get("/api/app/support/agent/pending", headers=SECRET)
    assert res.get_json()["threads"][0]["chat_id"] == "123"
    assert res.get_json()["source"] == "full"


def test_backup_integrity_due_and_missing_index_read_full(client, monkeypatch):
    # Hourly integrity slot: full read even when the index is empty.
    _agent_env(monkeypatch, {"slips": {}, "support": {}}, due=True)
    monkeypatch.setattr(
        "bot_app.services.slips.pending_slips_for_agent", lambda: [])
    res = client.get("/api/app/agent/slips/pending", headers=SECRET)
    assert res.get_json()["source"] == "full"
    # Index never built: full read (combined endpoint rebuilds it).
    _agent_env(monkeypatch, None)
    res = client.get("/api/app/agent/slips/pending", headers=SECRET)
    assert res.get_json()["source"] == "full"


def test_full_queue_due_hourly_slot_and_param(client, monkeypatch):
    monkeypatch.setenv("SUPPORT_AGENT_SECRET", "test-secret")
    monkeypatch.setattr(ap, "read_index",
                        lambda: {"slips": {}, "support": {}})
    monkeypatch.setattr(
        "bot_app.services.support_chat.owner_present", lambda: False)
    monkeypatch.setattr(
        "bot_app.services.slips.pending_slips_for_agent", lambda: [])
    # ?full=1 forces the integrity read regardless of the clock.
    res = client.get("/api/app/agent/slips/pending?full=1", headers=SECRET)
    assert res.get_json()["source"] == "full"
    # Deterministic hourly slot: first 5-minute slot of the hour.
    monkeypatch.setattr(ra.time, "time", lambda: 3600 * 5 + 60)
    with client.application.test_request_context():
        assert ra._agent_full_queue_due() is True
    monkeypatch.setattr(ra.time, "time", lambda: 3600 * 5 + 1800)
    with client.application.test_request_context():
        assert ra._agent_full_queue_due() is False


# ── audit log cap ────────────────────────────────────────────────────
def test_audit_log_capped_at_500(monkeypatch, isolated_state):
    from bot_app.services import slips

    store = {"admin_audit_logs": [{"n": i} for i in range(600)]}
    monkeypatch.setattr(slips, "redis_get", lambda k: store.get(k))
    monkeypatch.setattr(slips, "redis_set",
                        lambda k, v: store.__setitem__(k, v))
    slips.record_audit_log(111, "TEST", "user", "5", {})
    logs = store["admin_audit_logs"]
    assert len(logs) == 500
    assert logs[-1]["action"] == "TEST"
    assert logs[0]["n"] == 101  # oldest 101 dropped (600 + 1 - 500)


# ── app_stats in-process check throttle ──────────────────────────────
def test_record_seen_check_throttled_in_process(monkeypatch):
    from bot_app.services import app_stats

    app_stats._seen_cache.clear()
    calls = []
    monkeypatch.setattr(
        app_stats, "redis_get_field",
        lambda k, f: calls.append(f) or (True, {"v": "0.8.1", "ts": 1000}))
    monkeypatch.setattr(app_stats, "redis_set",
                        lambda k, v: (_ for _ in ()).throw(
                            AssertionError("write despite throttle")))
    app_stats.record_seen("5", "0.8.1", now=1060)
    app_stats.record_seen("5", "0.8.1", now=1120)   # warm: no slice read
    app_stats.record_seen("5", "0.8.1", now=1060 + 601)  # re-check
    assert calls == ["5", "5"]
    app_stats._seen_cache.clear()


# ── reminder scan throttle ───────────────────────────────────────────
def test_reminder_scan_throttled_by_marker(monkeypatch, isolated_state,
                                           mock_bot):
    from bot_app.services import points as P
    from bot_app.services import points_reminder as PR

    rec = P._default_record()
    rec.update({"points": 100, "last_claim_at": "2026-09-28 00:00:00",
                "reminder_sent": False})
    P.save_all_points({"777": rec})
    now = datetime(2026, 9, 28, 12, 0, 0)
    marker = {"points_reminder_last_scan": int(now.timestamp()) - 600}
    monkeypatch.setattr(PR, "redis_get", lambda k: marker.get(k))
    monkeypatch.setattr(PR, "redis_set",
                        lambda k, v: marker.__setitem__(k, v))
    result = PR.run_cooldown_reminders(now=now)
    assert result["throttled"] is True
    assert result["scanned"] == 0
    assert mock_bot.calls["send_message"] == []


# ── public rate limit: memory only ───────────────────────────────────
def test_public_rate_limit_memory_only_skips_kv(monkeypatch):
    monkeypatch.setattr(
        ra, "redis_increment_with_expiry",
        lambda *a: (_ for _ in ()).throw(AssertionError("KV RPC")))
    ra._memory_rl.clear()
    assert ra._rate_limited("plans:test", 2, memory_only=True) is False
    assert ra._rate_limited("plans:test", 2, memory_only=True) is False
    assert ra._rate_limited("plans:test", 2, memory_only=True) is True
    ra._memory_rl.clear()


# ── CC pending-count endpoint ────────────────────────────────────────
def test_pending_count_endpoint(client, make_telegram_init_data, monkeypatch):
    from bot_app.timeutil import myanmar_now

    today = myanmar_now().strftime("%d.%m.%Y")
    monkeypatch.setattr(ap, "read_index",
                        lambda: {"slips": {"TP-1": "", "TP-2": ""},
                                 "support": {}})
    monkeypatch.setattr(
        "bot_app.routes_admin.load_persistent_keys",
        lambda: {
            "1_a": {"server": "1", "key_id": "a", "expire_date": today,
                    "access_url": "ss://x"},
            "1_b": {"server": "1", "key_id": "b",
                    "expire_date": "01.01.2030", "access_url": "ss://y"},
        })
    # Unauthenticated is refused.
    assert client.get("/api/admin/pending-count").status_code in (401, 403)
    res = client.get(
        "/api/admin/pending-count",
        headers={"X-Telegram-Init-Data": make_telegram_init_data()})
    assert res.status_code == 200
    assert res.get_json() == {"pending_slips": 2,
                              "expiring_today_count": 1}
