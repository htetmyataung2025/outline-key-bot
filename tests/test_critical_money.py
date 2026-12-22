"""Critical-money hardening: fail-closed KV/settings, exact bonus
refund, insufficient-balance backstop, global wallet blob lock,
promo server choice, bot points stock cap.

Network-free: KV/Outline/Telegram are monkeypatched, file state is
sandboxed by ``isolated_state``.
"""

import json
from types import SimpleNamespace

import pytest

from bot_app.config import ADMIN_CHAT_IDS, POINTS_STARTER_COST
from bot_app.handlers import points as points_handler
from bot_app.services import billing, promo, settings
from bot_app.services import points as points_service
from bot_app.storage import kv

UID = 999000222


# ── Exact bonus refund ────────────────────────────────────────────────

def _grants(uid=UID):
    return sorted(
        billing.load_expiring_credits().get(str(uid), []),
        key=lambda g: g["expire_at"])


def test_detailed_deduction_and_exact_refund_mixed(isolated_state):
    billing.update_user_balance(UID, 3000)                 # main
    billing.add_expiring_bonus_to_wallet(UID, 1500, 7)     # bonus, sooner
    billing.add_expiring_bonus_to_wallet(UID, 2500, 30)    # bonus, later
    before = [dict(g) for g in _grants()]
    assert billing.get_user_balance_breakdown(UID) == (3000, 4000, 7000)

    deduction = billing.update_user_balance_detailed(UID, -6000)
    assert deduction["bonus_used"] == 4000
    assert deduction["main_used"] == 2000
    assert deduction["bonus_days"] is None  # partly main-funded (C5)
    assert [g["amount"] for g in deduction["grants_consumed"]] == [1500, 2500]
    assert billing.get_user_balance_breakdown(UID) == (1000, 0, 1000)

    refund = billing.refund_deduction(UID, deduction)
    assert refund["ok"] is True
    assert refund["main_refunded"] == 2000
    assert refund["bonus_refunded"] == 4000
    # Bonus came back as the SAME grants (expiry/days/remaining),
    # not as permanent main-wallet money.
    assert billing.get_user_balance_breakdown(UID) == (3000, 4000, 7000)
    assert _grants() == before


def test_exact_refund_partial_grant_tops_up_survivor(isolated_state):
    billing.add_expiring_bonus_to_wallet(UID, 5000, 7)
    before = [dict(g) for g in _grants()]

    deduction = billing.update_user_balance_detailed(UID, -2000)
    assert deduction["main_used"] == 0
    assert deduction["bonus_used"] == 2000
    assert deduction["bonus_days"] == 7  # bonus covered the whole price
    assert _grants()[0]["remaining"] == 3000

    billing.refund_deduction(UID, deduction)
    assert _grants() == before
    assert billing.get_user_balance_breakdown(UID) == (0, 5000, 5000)


def test_refund_rejects_bonus_without_grant_record(isolated_state):
    with pytest.raises(ValueError):
        billing.refund_deduction(
            UID, {"main_used": 0, "bonus_used": 1000, "grants_consumed": []})


# ── Insufficient balance: raise, never clamp/undercharge ─────────────

def test_insufficient_total_with_bonus_raises_and_moves_nothing(isolated_state):
    billing.update_user_balance(UID, 1000)
    billing.add_expiring_bonus_to_wallet(UID, 1000, 7)
    with pytest.raises(RuntimeError, match="insufficient_balance"):
        billing.update_user_balance(UID, -3000)  # allow_bonus=True
    assert billing.get_user_balance_breakdown(UID) == (1000, 1000, 2000)


def test_insufficient_main_for_renewal_still_raises_main_code(isolated_state):
    billing.update_user_balance(UID, 1000)
    billing.add_expiring_bonus_to_wallet(UID, 5000, 7)
    with pytest.raises(RuntimeError, match="insufficient_main_balance"):
        billing.update_user_balance(UID, -3000, allow_bonus=False)
    assert billing.get_user_balance_breakdown(UID) == (1000, 5000, 6000)


def test_admin_exempt_from_insufficient_backstop(isolated_state):
    admin = ADMIN_CHAT_IDS[0]
    deduction = billing.update_user_balance_detailed(admin, -10000)
    assert deduction["main_used"] == 0
    assert deduction["bonus_used"] == 0
    assert deduction["new_balance"] == 999999999


# ── Global blob lock + ownership tokens ───────────────────────────────

def test_global_and_per_user_locks_with_tokens(isolated_state, monkeypatch):
    acquired, released = [], []

    def fake_nx(key, ttl, value="1"):
        acquired.append((key, value))
        return True

    def fake_delete_if_value(key, value):
        released.append((key, value))
        return True

    monkeypatch.setattr(billing, "redis_set_nx", fake_nx)
    monkeypatch.setattr(billing, "redis_delete_if_value", fake_delete_if_value)

    assert billing.update_user_balance(UID, 5000)[0] == 5000
    # Global blob lock first, then per-user; each with its own token.
    assert [k for k, _ in acquired] == ["wallet_blob_lock", f"wallet_lock:{UID}"]
    assert acquired[0][1] != acquired[1][1]
    assert all(len(token) == 32 for _, token in acquired)
    # Released in reverse order, only with the matching token.
    assert released == [(f"wallet_lock:{UID}", acquired[1][1]),
                        ("wallet_blob_lock", acquired[0][1])]


def test_global_lock_held_fails_closed(isolated_state, monkeypatch):
    monkeypatch.setattr(billing, "redis_set_nx", lambda *a, **k: False)
    monkeypatch.setattr(billing, "_WALLET_BLOB_LOCK_RETRIES", 1)
    monkeypatch.setattr(billing, "_WALLET_BLOB_LOCK_RETRY_DELAY_S", 0)
    with pytest.raises(RuntimeError, match="wallet_unavailable"):
        billing.update_user_balance(UID, 5000)


# ── Fail-closed KV reads ──────────────────────────────────────────────

class _FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else []

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append(("GET", url, params))
        return self.handler("GET", url, params)

    def delete(self, url, headers=None, params=None, timeout=None):
        self.calls.append(("DELETE", url, params))
        return self.handler("DELETE", url, params)


def _configure_kv(monkeypatch, handler):
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "test-key")
    fake = _FakeSession(handler)
    monkeypatch.setattr(kv, "get_session", lambda: fake)
    kv.clear_kv_cache()
    kv._SB_DISABLED_UNTIL = 0.0
    return fake


def test_redis_get_strict_miss_vs_error(monkeypatch):
    _configure_kv(monkeypatch, lambda *a: _FakeResp(200, []))
    assert kv.redis_get_strict("user_wallets_data") is None  # genuine miss

    kv.clear_kv_cache()
    _configure_kv(monkeypatch, lambda *a: _FakeResp(500, []))
    with pytest.raises(kv.KvUnavailableError):
        kv.redis_get_strict("user_wallets_data")

    def boom(*a):
        raise ConnectionError("down")

    kv.clear_kv_cache()
    _configure_kv(monkeypatch, boom)
    with pytest.raises(kv.KvUnavailableError):
        kv.redis_get_strict("user_wallets_data")


def test_redis_get_strict_unconfigured_raises(monkeypatch):
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_KEY", raising=False)
    with pytest.raises(kv.KvUnavailableError):
        kv.redis_get_strict("user_wallets_data")


def test_redis_delete_if_value_filters_on_token(monkeypatch):
    fake = _configure_kv(
        monkeypatch, lambda *a: _FakeResp(200, [{"key": "wallet_blob_lock"}]))
    assert kv.redis_delete_if_value("wallet_blob_lock", "tok123") is True
    method, _url, params = fake.calls[-1]
    assert method == "DELETE"
    assert params == {"key": "eq.wallet_blob_lock",
                      "value": f"eq.{json.dumps('tok123')}"}

    # No row matched the token (someone else's lock): nothing deleted.
    _configure_kv(monkeypatch, lambda *a: _FakeResp(200, []))
    assert kv.redis_delete_if_value("wallet_blob_lock", "tok123") is False


def test_wallet_load_error_never_overwrites(isolated_state, monkeypatch):
    monkeypatch.setattr(billing, "kv_configured", lambda: True)
    monkeypatch.setattr(billing, "redis_set_nx", lambda *a, **k: True)
    monkeypatch.setattr(billing, "redis_delete_if_value", lambda *a, **k: True)

    def strict_boom(key):
        raise kv.KvUnavailableError("down")

    monkeypatch.setattr(billing, "redis_get_strict", strict_boom)
    writes = []
    monkeypatch.setattr(
        billing, "redis_set",
        lambda key, value: writes.append(key) or True)

    with pytest.raises(RuntimeError, match="wallet_unavailable"):
        billing.update_user_balance(UID, 5000)
    assert writes == []  # the empty-on-error blob was never written back


# ── Settings fail-closed ──────────────────────────────────────────────

@pytest.fixture()
def clean_settings():
    settings.invalidate_settings_cache(reset_fallback=True)
    yield
    settings.invalidate_settings_cache(reset_fallback=True)


def test_settings_read_error_no_last_known_forces_maintenance(
        clean_settings, monkeypatch):
    monkeypatch.setattr(settings, "is_supabase_configured", lambda: True)
    monkeypatch.setattr(settings, "supabase_get", lambda *a, **k: None)

    result = settings.get_system_settings()
    assert result["_settings_error"] is True
    assert result["_settings_stale"] is False
    assert result["maintenance_mode"] is True

    enabled, _message = settings.maintenance_status()
    assert enabled is True


def test_settings_read_error_serves_last_known(clean_settings, monkeypatch):
    monkeypatch.setattr(settings, "is_supabase_configured", lambda: True)
    servers = [{"id": 1, "name": "SG", "api_url": "https://x/1", "enabled": True},
               {"id": 2, "name": "SG-2", "api_url": "https://x/2", "enabled": False}]
    rows = [{"key": "servers", "value": servers},
            {"key": "maintenance_mode", "value": False}]
    monkeypatch.setattr(settings, "supabase_get", lambda *a, **k: rows)
    good = settings.get_system_settings()
    assert good["servers"] == servers
    assert "_settings_error" not in good

    # Backend dies: last-known (SG-2 still Off, maintenance still off)
    # is served flagged stale — defaults must not resurrect SG-2.
    monkeypatch.setattr(settings, "supabase_get", lambda *a, **k: None)
    stale = settings.get_system_settings(force_refresh=True)
    assert stale["_settings_error"] is True
    assert stale["_settings_stale"] is True
    assert stale["servers"] == servers
    enabled, _message = settings.maintenance_status()
    assert enabled is False

    # And a save during the outage refuses to clobber real settings.
    with pytest.raises(RuntimeError, match="settings_unavailable"):
        settings.save_system_settings({"maintenance_mode": True})


def test_settings_empty_table_seeds_defaults_not_error(
        clean_settings, monkeypatch):
    monkeypatch.setattr(settings, "is_supabase_configured", lambda: True)
    monkeypatch.setattr(settings, "supabase_get", lambda *a, **k: [])
    seeded = []
    monkeypatch.setattr(
        settings, "supabase_upsert",
        lambda table, rows, on_conflict="": seeded.append(rows))

    result = settings.get_system_settings()
    assert "_settings_error" not in result
    assert result["maintenance_mode"] is False
    assert seeded  # first-boot seed still happens for a genuine empty table


# ── Promo server choice ───────────────────────────────────────────────

@pytest.fixture()
def promo_store(monkeypatch):
    data = {}

    def _set_nx(key, ttl, value="1"):
        if key in data:
            return False
        data[key] = value
        return True

    monkeypatch.setattr(promo, "redis_get", lambda key: data.get(key))
    monkeypatch.setattr(promo, "redis_set",
                        lambda key, value: data.__setitem__(key, value))
    monkeypatch.setattr(promo, "redis_delete",
                        lambda key: data.pop(key, None))
    monkeypatch.setattr(promo, "redis_set_nx", _set_nx)
    monkeypatch.setattr(promo, "push_app_notification", lambda *a, **k: None)
    monkeypatch.setattr(promo, "save_user_purchase_record", lambda **k: None)
    monkeypatch.setattr(promo, "save_key_mapping", lambda *a, **k: None)
    monkeypatch.setattr(promo, "get_user_profile",
                        lambda cid: {"full_name": "Aung Khant"})
    monkeypatch.setattr(promo, "bot",
                        SimpleNamespace(send_message=lambda *a, **k: None))
    monkeypatch.setattr(promo, "get_key_delivery_markup", lambda k: None)
    monkeypatch.setattr(promo, "is_admin", lambda cid: False)
    created = []

    def _fake_create(server_num, user_name, **kwargs):
        created.append(server_num)
        return ("ss://fake-key#k", "Aung Khant [GW] 25.11.2026", "25.11.2026")

    monkeypatch.setattr(promo, "create_outline_key", _fake_create)
    return data, created


def test_promo_prefers_server_1_when_enabled(promo_store, monkeypatch):
    _data, created = promo_store
    monkeypatch.setattr(promo, "get_enabled_servers",
                        lambda: [{"id": 3}, {"id": 1}, {"id": 4}])
    res = promo.claim_promo_key(555000333)
    assert res["ok"] is True
    assert res["server"] == "1"
    assert created == ["1"]


def test_promo_uses_first_enabled_not_hardcoded_sg2(promo_store, monkeypatch):
    _data, created = promo_store
    # SG-1/SG-2 Off: only JP/US enabled — promo must mint there, not "2".
    monkeypatch.setattr(promo, "get_enabled_servers",
                        lambda: [{"id": 3}, {"id": 4}])
    res = promo.claim_promo_key(555000334)
    assert res["ok"] is True
    assert res["server"] == "3"
    assert created == ["3"]


def test_promo_no_enabled_server_fails_gracefully(promo_store, monkeypatch):
    data, created = promo_store
    monkeypatch.setattr(promo, "get_enabled_servers", lambda: [])
    monkeypatch.setattr(promo, "kv_configured", lambda: True)
    res = promo.claim_promo_key(555000335)
    assert res == {"ok": False, "error": "no_server_available"}
    assert created == []
    assert promo._load_claims() == {}  # claim not burned; can retry later
    assert data.get(promo._LOCK_KEY) is None  # lock released


# ── Bot points redeem: enabled server + stock cap ─────────────────────

def _points_call(data, chat_id=UID, message_id=777001):
    return SimpleNamespace(
        id="cb1", data=data,
        message=SimpleNamespace(chat=SimpleNamespace(id=chat_id),
                                message_id=message_id),
    )


def test_bot_points_redeem_disabled_server_no_sg1_fallback(
        isolated_state, mock_bot, monkeypatch):
    points_service.credit_points(UID, POINTS_STARTER_COST, "topup")
    monkeypatch.setattr(points_handler, "get_enabled_servers",
                        lambda: [{"id": 1}])
    created = []
    monkeypatch.setattr(
        points_handler, "create_outline_key",
        lambda *a, **k: created.append(a) or ("ss://k", "n", "01.01.2027"))

    # Server 2 is Off/unknown: refuse, never mint on SG-1 instead.
    points_handler.handle_points_redeem_do(
        _points_call("points_redeem_do:2", message_id=777101))
    assert created == []
    assert points_service.get_points(UID)["points"] == POINTS_STARTER_COST


def test_bot_points_redeem_stock_out_keeps_points(
        isolated_state, mock_bot, monkeypatch):
    points_service.credit_points(UID, POINTS_STARTER_COST, "topup")
    monkeypatch.setattr(points_handler, "get_enabled_servers",
                        lambda: [{"id": 3}])
    monkeypatch.setattr(points_handler, "stock_available",
                        lambda server_id, plan: False)
    created = []
    monkeypatch.setattr(
        points_handler, "create_outline_key",
        lambda *a, **k: created.append(a) or ("ss://k", "n", "01.01.2027"))

    points_handler.handle_points_redeem_do(
        _points_call("points_redeem_do:3", message_id=777102))
    assert created == []
    assert points_service.get_points(UID)["points"] == POINTS_STARTER_COST


def test_bot_points_redeem_records_stock_sale(
        isolated_state, mock_bot, monkeypatch):
    points_service.credit_points(UID, POINTS_STARTER_COST, "topup")
    monkeypatch.setattr(points_handler, "get_enabled_servers",
                        lambda: [{"id": 3}])
    monkeypatch.setattr(points_handler, "stock_available",
                        lambda server_id, plan: True)
    recorded = []
    monkeypatch.setattr(
        points_handler, "record_stock_sale",
        lambda server_id, plan: recorded.append(server_id))
    monkeypatch.setattr(
        points_handler, "create_outline_key",
        lambda *a, **k: ("ss://fake-key#Starter", "Starter", "27.10.2026"))

    points_handler.handle_points_redeem_do(
        _points_call("points_redeem_do:3", message_id=777103))
    assert recorded == ["3"]
    assert points_service.get_points(UID)["points"] == 0
