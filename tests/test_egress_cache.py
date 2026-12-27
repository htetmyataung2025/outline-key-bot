"""Supabase egress reduction: minimal write echoes, cache tiers, slices.

The free-plan egress quota was exceeded (7.49/5 GB) largely because
whole-customer-base JSONB blobs were re-downloaded on every display
read and echoed back on every write (``return=representation``).
These tests pin the fixes:

- writes ask PostgREST for ``return=minimal`` (no blob echo);
- large read-mostly history blobs cache 60 s in-process, money blobs
  stay at 20 s, and ``fresh=True`` bypasses the cache for writers;
- ``redis_get_field`` reads one customer's slice server-side, caches
  it, and is invalidated by writes/clears of the parent key;
- per-user display paths (purchase history, balance, points, app
  version, profile) use slices and fall back to whole-blob loaders;
- cached values are copies, so caller mutation cannot poison them.

All HTTP is mocked; no network, no real credentials.
"""

import time

from bot_app.storage import kv


class _FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else []

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, handler=None):
        self.calls = []
        self.handler = handler or (lambda m, u, h, p, j: _FakeResp())

    def _call(self, method, url, headers=None, params=None, payload=None):
        self.calls.append((method, url, headers or {}, params, payload))
        return self.handler(method, url, headers or {}, params, payload)

    def get(self, url, headers=None, params=None, timeout=None):
        return self._call("GET", url, headers, params)

    def post(self, url, headers=None, params=None, json=None, data=None, timeout=None):
        return self._call("POST", url, headers, params, json)

    def delete(self, url, headers=None, params=None, timeout=None):
        return self._call("DELETE", url, headers, params)


def _configure(monkeypatch, handler=None):
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "test-key")
    fake = _FakeSession(handler)
    monkeypatch.setattr(kv, "get_session", lambda: fake)
    kv.clear_kv_cache()
    kv._SB_DISABLED_UNTIL = 0.0
    return fake


# ── write echo ──────────────────────────────────────────────────────────────

def test_redis_set_asks_for_minimal_return(monkeypatch):
    fake = _configure(monkeypatch)
    assert kv.redis_set("sales_history", [{"a": 1}]) is True
    posts = [c for c in fake.calls if c[0] == "POST"
             and c[4] and c[4].get("key") == "sales_history"]
    assert posts, fake.calls
    assert posts[-1][2].get("Prefer") == "resolution=merge-duplicates,return=minimal"


def test_supabase_upsert_minimal_and_empty_body_is_success(monkeypatch):
    from bot_app.storage import supabase

    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "test-key")

    class _EmptyResp:
        status_code = 201

        def json(self):
            raise ValueError("no body")

    seen = {}

    class _Sess:
        def post(self, url, headers=None, params=None, json=None, timeout=None):
            seen["headers"] = headers
            return _EmptyResp()

    monkeypatch.setattr(supabase, "get_session", lambda: _Sess())
    assert supabase.supabase_upsert("system_settings", [{"key": "x", "value": 1}],
                                    on_conflict="key") == []
    assert seen["headers"]["Prefer"] == "resolution=merge-duplicates,return=minimal"


def test_settings_read_selects_only_key_value(monkeypatch):
    from bot_app.services import settings

    seen = {}

    def fake_get(table, params=None, timeout=5):
        seen["table"] = table
        seen["params"] = params
        return [{"key": "maintenance_mode", "value": True}]

    monkeypatch.setattr(settings, "is_supabase_configured", lambda: True)
    monkeypatch.setattr(settings, "supabase_get", fake_get)
    settings.invalidate_settings_cache(reset_fallback=True)
    try:
        result = settings.get_system_settings(force_refresh=True)
        assert result["maintenance_mode"] is True
        assert seen == {"table": "system_settings",
                        "params": {"select": "key,value"}}
    finally:
        settings.invalidate_settings_cache(reset_fallback=True)


# ── cache tiers / fresh / copy isolation ────────────────────────────────────

def test_history_blob_caches_60s_money_blob_20s(monkeypatch):
    def handler(method, url, headers, params, payload):
        return _FakeResp(200, [{"value": {"x": 1}, "expires_at": None}])

    _configure(monkeypatch, handler)
    before = time.time()
    kv.redis_get("sales_history")
    kv.redis_get("user_wallets_data")
    sales_ttl = kv._SB_CACHE["sales_history"][1] - before
    wallet_ttl = kv._SB_CACHE["user_wallets_data"][1] - before
    assert 59 < sales_ttl <= 60.5
    assert 19 < wallet_ttl <= 20.5


def test_fresh_bypasses_cache_and_refreshes_it(monkeypatch):
    values = [{"value": {"n": 1}, "expires_at": None}]

    def handler(method, url, headers, params, payload):
        return _FakeResp(200, list(values))

    fake = _configure(monkeypatch, handler)
    assert kv.redis_get("sales_history") == {"n": 1}
    values[0] = {"value": {"n": 2}, "expires_at": None}
    # Cached display read still serves the old copy, no network.
    calls = len(fake.calls)
    assert kv.redis_get("sales_history") == {"n": 1}
    assert len(fake.calls) == calls
    # Writer path forces a fresh read and refreshes the cache.
    assert kv.redis_get("sales_history", fresh=True) == {"n": 2}
    assert kv.redis_get("sales_history") == {"n": 2}


def test_cached_values_are_copies(monkeypatch):
    def handler(method, url, headers, params, payload):
        return _FakeResp(200, [{"value": {"u1": [1]}, "expires_at": None}])

    _configure(monkeypatch, handler)
    first = kv.redis_get("user_purchases_data")
    first["u1"].append(99)
    first["evil"] = True
    assert kv.redis_get("user_purchases_data") == {"u1": [1]}

    written = {"u2": [2]}
    assert kv.redis_set("user_purchases_data", written) is True
    written["u2"].append(99)
    assert kv.redis_get("user_purchases_data") == {"u2": [2]}


# ── per-field slice reads ───────────────────────────────────────────────────

def test_get_field_extracts_slice_and_caches(monkeypatch):
    def handler(method, url, headers, params, payload):
        assert params["select"] == 'slice:value->"12345",expires_at'
        return _FakeResp(200, [{"slice": [{"order_id": "PD-1"}],
                                "expires_at": None}])

    fake = _configure(monkeypatch, handler)
    ok, value = kv.redis_get_field("user_purchases_data", "12345")
    assert ok is True and value == [{"order_id": "PD-1"}]
    calls = len(fake.calls)
    ok, value = kv.redis_get_field("user_purchases_data", "12345")
    assert ok is True and value == [{"order_id": "PD-1"}]
    assert len(fake.calls) == calls  # slice cache hit, no network


def test_get_field_missing_row_or_field_is_ok_none(monkeypatch):
    _configure(monkeypatch, lambda *a: _FakeResp(200, []))
    assert kv.redis_get_field("points_data", "999") == (True, None)
    _configure(monkeypatch,
               lambda *a: _FakeResp(200, [{"slice": None, "expires_at": None}]))
    assert kv.redis_get_field("points_data", "999") == (True, None)


def test_get_field_failure_signals_fallback(monkeypatch):
    _configure(monkeypatch, lambda *a: _FakeResp(500, []))
    assert kv.redis_get_field("points_data", "999") == (False, None)
    # Unsafe field names never reach the query string.
    assert kv.redis_get_field("points_data", 'x",evil') == (False, None)
    monkeypatch.delenv("SUPABASE_URL")
    monkeypatch.delenv("SUPABASE_KEY")
    assert kv.redis_get_field("points_data", "999") == (False, None)


def test_write_and_clear_invalidate_slice_cache(monkeypatch):
    slices = [[{"slice": 100, "expires_at": None}]]

    def handler(method, url, headers, params, payload):
        if method == "GET":
            return _FakeResp(200, list(slices[0]))
        return _FakeResp(201, [])

    fake = _configure(monkeypatch, handler)
    assert kv.redis_get_field("user_wallets_data", "7") == (True, 100)
    slices[0] = [{"slice": 250, "expires_at": None}]
    # A write through this process drops the slice: next read re-fetches.
    assert kv.redis_set("user_wallets_data", {"7": 250}) is True
    # (whole-blob write-through cache now answers the slice: 250)
    assert kv.redis_get_field("user_wallets_data", "7") == (True, 250)
    kv.clear_kv_cache("user_wallets_data")
    calls = len(fake.calls)
    assert kv.redis_get_field("user_wallets_data", "7") == (True, 250)
    assert len(fake.calls) > calls  # really re-fetched after clear


def test_get_field_served_from_whole_blob_cache(monkeypatch):
    def handler(method, url, headers, params, payload):
        return _FakeResp(200, [{"value": {"7": 42, "8": 1},
                                "expires_at": None}])

    fake = _configure(monkeypatch, handler)
    assert kv.redis_get("user_wallets_data") == {"7": 42, "8": 1}
    calls = len(fake.calls)
    assert kv.redis_get_field("user_wallets_data", "7") == (True, 42)
    assert len(fake.calls) == calls


# ── per-user display paths ──────────────────────────────────────────────────

def test_combined_records_uses_slice_and_skips_key_orders(monkeypatch):
    from bot_app.services import orders, registry

    own = [{"order_id": "PD-1", "vpn_key": "ss://x", "server": "1"}]
    monkeypatch.setattr(orders, "redis_get_field",
                        lambda k, f: (True, list(own)))
    monkeypatch.setattr(orders, "load_all_user_history",
                        lambda fresh=False: (_ for _ in ()).throw(
                            AssertionError("whole purchases blob read")))
    monkeypatch.setattr(orders, "load_sales_history",
                        lambda fresh=False: [{"chat_id": "5",
                                              "order_id": "PD-1",
                                              "server": "1"}])
    monkeypatch.setattr(registry, "load_persistent_keys",
                        lambda fresh=False: {})
    monkeypatch.setattr(orders, "load_key_orders",
                        lambda fresh=False: (_ for _ in ()).throw(
                            AssertionError("key_orders read unnecessarily")))
    records = orders.get_user_combined_purchase_records("5")
    assert [r["order_id"] for r in records] == ["PD-1"]


def test_combined_records_falls_back_when_slice_unavailable(monkeypatch):
    from bot_app.services import orders, registry

    monkeypatch.setattr(orders, "redis_get_field", lambda k, f: (False, None))
    monkeypatch.setattr(orders, "load_all_user_history",
                        lambda fresh=False: {"5": [{"order_id": "PD-2",
                                                    "vpn_key": "ss://y",
                                                    "server": "1"}]})
    monkeypatch.setattr(orders, "load_sales_history", lambda fresh=False: [])
    monkeypatch.setattr(registry, "load_persistent_keys",
                        lambda fresh=False: {})
    records = orders.get_user_combined_purchase_records("5")
    assert [r["order_id"] for r in records] == ["PD-2"]


def test_balance_breakdown_uses_slices(monkeypatch):
    from bot_app.services import billing

    def fake_field(key, field):
        if key == "user_wallets_data":
            return True, 3000
        return True, []  # no bonus grants

    monkeypatch.setattr(billing, "redis_get_field", fake_field)
    monkeypatch.setattr(billing, "load_all_wallets",
                        lambda: (_ for _ in ()).throw(AssertionError("whole")))
    monkeypatch.setattr(billing, "load_expiring_credits",
                        lambda: (_ for _ in ()).throw(AssertionError("whole")))
    assert billing.get_user_balance_breakdown("5") == (3000, 0, 3000)


def test_balance_breakdown_falls_back_to_strict_loaders(monkeypatch):
    from bot_app.services import billing

    monkeypatch.setattr(billing, "redis_get_field", lambda k, f: (False, None))
    monkeypatch.setattr(billing, "load_all_wallets", lambda: {"5": 700})
    monkeypatch.setattr(billing, "load_expiring_credits", lambda: {})
    assert billing.get_user_balance_breakdown("5") == (700, 0, 700)


def test_get_points_uses_slice(monkeypatch):
    from bot_app.services import points

    monkeypatch.setattr(points, "redis_get_field",
                        lambda k, f: (True, {"points": 1234}))
    monkeypatch.setattr(points, "load_all_points",
                        lambda: (_ for _ in ()).throw(AssertionError("whole")))
    assert points.get_points("5")["points"] == 1234


def test_record_seen_slice_throttle_and_fresh_write(monkeypatch):
    from bot_app.services import app_stats

    app_stats._seen_cache.clear()
    monkeypatch.setattr(app_stats, "redis_get_field",
                        lambda k, f: (True, {"v": "0.8.0", "ts": 1000}))
    monkeypatch.setattr(app_stats, "_load",
                        lambda fresh=False: (_ for _ in ()).throw(
                            AssertionError("whole blob read")))
    monkeypatch.setattr(app_stats, "redis_set",
                        lambda k, v: (_ for _ in ()).throw(
                            AssertionError("write despite throttle")))
    app_stats.record_seen("5", "0.8.0", now=1000 + 60)  # throttled: no-op

    # Version changed -> write path loads whole blob FRESH.
    seen = {}
    def fake_load(fresh=False):
        seen["fresh"] = fresh
        return {"5": {"v": "0.8.0", "ts": 1000}}

    monkeypatch.setattr(app_stats, "_load", fake_load)
    monkeypatch.setattr(app_stats, "redis_set",
                        lambda k, v: seen.setdefault("written", v) or True)
    app_stats.record_seen("5", "0.8.1", now=1000 + 60)
    assert seen["fresh"] is True
    assert seen["written"]["5"] == {"v": "0.8.1", "ts": 1060}


def test_save_user_profile_skips_unchanged_recent_write(monkeypatch):
    from bot_app.services import profiles

    now = profiles.myanmar_now().strftime("%Y-%m-%d %H:%M:%S")
    existing = {"chat_id": "5", "username": "u", "first_name": "A",
                "last_name": "", "full_name": "A",
                "first_seen": "2026-01-01 00:00:00", "last_seen": now}
    monkeypatch.setattr(profiles, "redis_get_field",
                        lambda k, f: (True, dict(existing)))
    monkeypatch.setattr(profiles, "load_all_profiles",
                        lambda fresh=False: (_ for _ in ()).throw(
                            AssertionError("whole blob read")))
    monkeypatch.setattr(profiles, "save_all_profiles",
                        lambda p: (_ for _ in ()).throw(
                            AssertionError("whole blob write")))
    result = profiles.save_user_profile("5", username="u", first_name="A")
    assert result["full_name"] == "A"
    assert result["last_seen"] == now


def test_save_user_id_cached_membership_costs_no_fresh_read(monkeypatch):
    from bot_app.services import orders

    calls = []

    def fake_get(key, fresh=False):
        calls.append(key)
        return ["5", "6"]

    monkeypatch.setattr(orders, "redis_get", fake_get)
    monkeypatch.setattr(orders, "redis_set",
                        lambda k, v: (_ for _ in ()).throw(
                            AssertionError("write for existing user")))
    orders.save_user_id("5")
    assert calls == ["all_users"]  # cached check only, no fresh reload
