"""Regression tests for the coordinator's merge-time fixes (audit #31).

Covers the two gaps found while merging the five fix agents' work, plus the
phantom guard the keys agent flagged for the key-detail lookup:

- M42 (backend half): ``next_server_id`` survives ``save_system_settings`` /
  ``get_system_settings`` instead of being silently dropped by the six-key
  whitelist in ``bot_app/services/settings.py``.
- M22 (leftover): ``admin_telemetry._reward_velocity`` falls back to a 6-hour
  points cooldown, not 4, when ``claim_cooldown_h`` is absent.
- M13/H5 (routes_app): the ``telegram_id`` + ``key_name`` key-detail lookup
  skips phantom/legacy registry rows (server "?", ``ord_`` id, "N/A" URL)
  instead of letting one shadow the customer's real key.

Zero network; follows the existing fixture patterns.
"""

import base64

import bot_app.routes_app as ra


def _ss_url(password, host="host1.example"):
    raw = base64.urlsafe_b64encode(
        f"chacha20-ietf-poly1305:{password}".encode()).decode()
    return f"ss://{raw}@{host}:443#Test"


def _entry(server, key_id, name, password, chat_id, host="host1.example"):
    return {
        "server": server, "key_id": key_id, "name": name,
        "access_url": _ss_url(password, host),
        "limit_bytes": 25_000_000_000, "expire_date": "25.11.2027",
        "chat_id": chat_id,
    }


# --- M42: next_server_id persists through settings save/load ----------------------


def test_m42_next_server_id_default_is_max_plus_one(monkeypatch):
    """Defaults derive the counter from the configured servers."""
    import bot_app.config as cfg_mod
    from bot_app.services import settings as settings_svc

    monkeypatch.setattr(cfg_mod, "OUTLINE_API_URL_1", "https://x:1")
    monkeypatch.setattr(cfg_mod, "OUTLINE_API_URL_2", "https://x:2")
    monkeypatch.setattr(cfg_mod, "OUTLINE_API_URL_3", "")
    settings_svc.invalidate_settings_cache(reset_fallback=True)
    defaults = settings_svc._get_default_settings()
    assert defaults["next_server_id"] == 3


def test_m42_next_server_id_survives_save_and_load(monkeypatch):
    """KV-only mode: a saved counter loads back, and a later save that
    omits it preserves the stored value instead of resetting it."""
    from bot_app.services import settings as settings_svc

    store: dict = {}
    monkeypatch.setattr(settings_svc, "is_supabase_configured", lambda: False)
    monkeypatch.setattr(settings_svc, "redis_set", lambda k, v: (store.__setitem__(k, v), True)[1])
    monkeypatch.setattr(settings_svc, "redis_get", lambda k: store.get(k))

    settings_svc.invalidate_settings_cache(reset_fallback=True)
    settings_svc.save_system_settings({"next_server_id": 7}, updated_by="Tester")
    settings_svc.invalidate_settings_cache(reset_fallback=True)
    loaded = settings_svc.get_system_settings(force_refresh=True)
    assert loaded["next_server_id"] == 7

    # A dashboard save that does not mention the counter keeps it.
    settings_svc.save_system_settings({"required_channel": "@x"}, updated_by="Tester")
    settings_svc.invalidate_settings_cache(reset_fallback=True)
    loaded = settings_svc.get_system_settings(force_refresh=True)
    assert loaded["next_server_id"] == 7


# --- M22: telemetry cooldown fallback is 6h ---------------------------------------


def test_m22_reward_velocity_falls_back_to_six_hour_cooldown(monkeypatch):
    """With no claim_cooldown_h in the points config, the velocity estimate
    must use 6h (4 claims/day), not the old 4h (6 claims/day)."""
    import bot_app.config as cfg_mod
    from bot_app.services import admin_telemetry as tel

    monkeypatch.setattr(cfg_mod, "points_settings", lambda: {
        "reward_table": [[0, 10, 1]],  # EV 5 points per claim
        "starter_cost": 5000,
        # claim_cooldown_h deliberately absent -> fallback applies
    })
    ev, days = tel._reward_velocity()
    assert ev == 5
    # 6h fallback: 4 claims/day * 5 pts = 20/day -> ceil(5000/20) = 250.
    # The old 4h fallback would give 6 claims/day -> 167 days.
    assert days == 250


# --- M13/H5: key-detail owner+name lookup skips phantom rows ----------------------


def test_m13_key_detail_owner_name_skips_phantom(client, isolated_state, monkeypatch):
    """A legacy/phantom registry row (server '?', ord_ id, 'N/A' URL) with
    the same owner and cleaned label must not shadow the real key."""
    phantom = {
        "server": "?", "key_id": "ord_9", "name": "Buyer (777150) 25.11.2027",
        "access_url": "N/A", "limit_bytes": 25_000_000_000,
        "expire_date": "25.11.2027", "chat_id": "777150",
    }
    real = _entry("1", "71", "Buyer (777150) 25.11.2027", "pw-real", "777150")
    # Phantom listed FIRST: without the guard it would win as matches[0].
    entries = {"ord_9": phantom, "k71": real}
    monkeypatch.setattr(ra, "load_persistent_keys", lambda: entries)
    monkeypatch.setattr(ra, "_live_used_bytes", lambda s, k: 0)
    resp = client.post("/api/app/key-detail", json={
        "telegram_id": "777150", "key_name": "Buyer",
    })
    assert resp.status_code == 200
    assert resp.get_json()["key_id"] == "71"
