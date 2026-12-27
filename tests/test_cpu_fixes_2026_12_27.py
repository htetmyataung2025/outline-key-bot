"""Vercel Active-CPU fixes (owner-approved 2026-12-27).

Pins: kv cache copy is a true deep copy (JSON fast path + deepcopy
fallback), icon assets are NOT imported at app startup, overview
telemetry memoises 30 s (force/reset bypass), read-only app poll
endpoints rate-limit in memory (no KV RPC) while credential/write
endpoints keep the shared counter, memory RL table prunes, purchases
live-fields reuse one registry snapshot and survive record filtering.
All mocked; no network.
"""

import subprocess
import sys

import bot_app.routes_app as ra
from bot_app.storage import kv


# ── kv _copy ─────────────────────────────────────────────────────────
def test_kv_copy_is_deep_and_detached():
    original = {"a": {"b": [1, 2, {"c": "x"}]}, "n": 5}
    copied = kv._copy(original)
    assert copied == original
    copied["a"]["b"][2]["c"] = "mutated"
    copied["a"]["b"].append(99)
    assert original["a"]["b"][2]["c"] == "x"
    assert original["a"]["b"] == [1, 2, {"c": "x"}]


def test_kv_copy_non_json_falls_back_to_deepcopy():
    original = {"when": object()}
    copied = kv._copy(original)
    assert copied is not original
    assert copied["when"] is not original["when"]  # deepcopy fallback ran
    assert kv._copy(5) == 5
    assert kv._copy("s") == "s"
    assert kv._copy(None) is None


# ── lazy icon assets ─────────────────────────────────────────────────
def test_icon_assets_not_imported_at_startup():
    code = (
        "import sys, bot_app\n"
        "assert 'bot_app.icon_assets' not in sys.modules, 'eager import'\n"
        "c = bot_app.app.test_client()\n"
        "r = c.get('/favicon.png')\n"
        "assert r.status_code == 200 and r.data[:4] == b'\\x89PNG', r.status_code\n"
        "assert 'bot_app.icon_assets' in sys.modules\n"
        "print('ok')\n"
    )
    out = subprocess.run([sys.executable, "-c", code],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert "ok" in out.stdout


# ── overview memo ────────────────────────────────────────────────────
def test_overview_memoised_until_force_or_reset(monkeypatch):
    import bot_app.services.admin_telemetry as at

    calls = {"n": 0}

    def fake_build(force_refresh=False):
        calls["n"] += 1
        return {"build": calls["n"]}

    monkeypatch.setattr(at, "_build_admin_overview_telemetry", fake_build)
    at.reset_telemetry_cache()
    try:
        assert at.get_admin_overview_telemetry() == {"build": 1}
        assert at.get_admin_overview_telemetry() == {"build": 1}
        assert calls["n"] == 1
        assert at.get_admin_overview_telemetry(force_refresh=True) == {"build": 2}
        assert at.get_admin_overview_telemetry() == {"build": 2}
        at.reset_telemetry_cache()
        assert at.get_admin_overview_telemetry() == {"build": 3}
    finally:
        at.reset_telemetry_cache()


# ── rate limiting: memory for read polls, shared for writes ─────────
def test_read_poll_rate_limit_skips_kv_rpc(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("KV RPC on a read-only poll endpoint")

    monkeypatch.setattr(ra, "redis_increment_with_expiry", boom)
    with ra._memory_rl_lock:
        ra._memory_rl.clear()
    try:
        for _ in range(60):
            assert ra._rate_limited("notifications:1.2.3.4", 60,
                                    memory_only=True) is False
        assert ra._rate_limited("notifications:1.2.3.4", 60,
                                memory_only=True) is True
    finally:
        with ra._memory_rl_lock:
            ra._memory_rl.clear()


def test_write_rate_limit_still_uses_shared_counter(monkeypatch):
    seen = {}

    def fake_incr(key, ttl):
        seen["key"] = key
        return 1

    monkeypatch.setattr(ra, "redis_increment_with_expiry", fake_incr)
    assert ra._rate_limited("buy:1.2.3.4", 30) is False
    assert seen["key"] == "app_api_rl:buy:1.2.3.4"


def test_memory_rate_limit_table_prunes_expired():
    import time

    with ra._memory_rl_lock:
        ra._memory_rl.clear()
        past = time.time() - 10
        for i in range(4100):
            ra._memory_rl[f"stale:{i}"] = (1, past)
    try:
        assert ra._rate_limited("account:9.9.9.9", 60,
                                memory_only=True) is False
        with ra._memory_rl_lock:
            assert len(ra._memory_rl) < 100
    finally:
        with ra._memory_rl_lock:
            ra._memory_rl.clear()


# ── purchases live fields: one registry snapshot, id-keyed ──────────
def test_live_fields_reuse_registry_and_survive_filtering(monkeypatch):
    monkeypatch.setattr(
        ra, "load_persistent_keys",
        lambda: (_ for _ in ()).throw(AssertionError("registry reload")))
    registry = {
        "k1": {"server": "1", "key_id": "42", "chat_id": "111",
               "access_url": "ss://YWVzLTI1Ni1nY206cHcxMjM=@h.example.com:443#x",
               "limit_bytes": 107374182400},
    }
    rec_old = {"vpn_key": "ss://YWVzLTI1Ni1nY206cHcxMjM=@h.example.com:443#x"}
    rec_new = {"vpn_key": "ss://YWVzLTI1Ni1nY206cHcxMjM=@h.example.com:443#x"}
    records = [rec_old, rec_new]
    fields = ra._live_purchase_key_fields(records, "111", registry=registry)
    # Only the newest record per key carries live fields.
    assert fields == {id(rec_new): ("42", 107374182400)}
    # Filtering the list afterwards keeps the mapping valid.
    records = [r for r in records if r is not rec_old]
    assert fields.get(id(records[0])) == ("42", 107374182400)
