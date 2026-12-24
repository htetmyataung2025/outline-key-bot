"""Bot Update #51: purchases cap, renew_key_id=new.

The Points-Reward-renews-as-Starter behaviour this file originally
pinned was superseded by the owner rule (2026-12-21): points keys
NEVER renew — see test_points_reward_key_never_renews below.
"""
from bot_app import routes_app
from bot_app.services import outline

GB = 1000 ** 3


def _rec(i, key=None):
    return {"order_id": str(i),
            "vpn_key": key or f"ss://aes-256-gcm:pw{i}@host.example.com:443#n"}


def test_purchases_keeps_latest_record_per_old_key():
    # Old Starter key record, then 60 newer records for other keys.
    records = [_rec(0, "ss://aes-256-gcm:old@host.example.com:443#Starter")]
    records += [_rec(i) for i in range(1, 61)]
    out = routes_app._select_purchase_records(records)
    ids = [r["order_id"] for r in out]
    assert "0" in ids  # older than last-50 but latest for its key
    assert ids[0] == "60"  # newest first
    assert len(out) <= 200


def test_purchases_cap_bounded():
    records = [_rec(i) for i in range(500)]
    out = routes_app._select_purchase_records(records)
    assert len(out) == 200
    assert out[0]["order_id"] == "499"


def test_normalize_plan_name_points_reward():
    assert outline.normalize_plan_name("Starter Plan (Points Reward)") == "starter"
    assert outline.normalize_plan_name("Starter Plan") == "starter"
    assert outline.normalize_plan_name("Ultimate VIP Plan") == "ultimate vip"
    assert outline.normalize_plan_name("Premium Plan") != \
        outline.normalize_plan_name("Pro Plan")


def test_points_reward_key_never_renews(monkeypatch):
    from datetime import timedelta
    from bot_app.config import PLANS
    from bot_app.timeutil import myanmar_now
    exp = (myanmar_now() + timedelta(days=10)).strftime("%d.%m.%Y")
    keys = [{"id": "k1", "name": f"User (123) {exp}",
             "accessUrl": "ss://x", "dataLimit": {"bytes": 25 * GB}}]

    class R:
        status_code = 200
        def __init__(self, p): self._p = p
        def json(self): return self._p

    monkeypatch.setattr(outline, "resolve_server_api_url",
                        lambda sid: "https://sg.example.com/api")
    monkeypatch.setattr(outline.requests, "get",
                        lambda url, **kw: R({"accessKeys": keys}))
    monkeypatch.setattr(outline, "_plan_name_for_key",
                        lambda cid, url: "Starter Plan (Points Reward)")
    monkeypatch.setattr(outline, "get_usage_by_server",
                        lambda ids=None, force=False: {})
    # Owner rule: a points key is NOT renewable as Starter (or any
    # plan), even when its name lost the [GW] marker via replacement.
    out = outline.get_user_plan_keys(123, "1", "starter", PLANS["starter"])
    assert out == []
    out2 = outline.get_user_plan_keys(123, "1", "premium", PLANS["premium"])
    assert out2 == []


def test_app_buy_renew_key_id_new_forces_new_key(
        client, mock_bot, isolated_state, monkeypatch):
    """Create-new: existing same-plan key must NOT trigger choose."""
    import bot_app.routes_app as ra
    from bot_app.services.billing import get_user_balance, update_user_balance
    monkeypatch.setattr(ra, "get_configured_servers",
                        lambda: [{"id": "1", "name": "SG-1",
                                  "api_url": "https://x"}])
    with ra._memory_rl_lock:
        ra._memory_rl.clear()
    uid = 888151
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ra, "get_user_plan_keys",
                        lambda c, s, code, plan: [{"id": "k1", "name": "Mine"}])
    monkeypatch.setattr(ra, "create_outline_key",
                        lambda *a, **k: ("ss://new#Mine", "Mine", "20.01.2027"))
    resp = client.post(
        "/api/app/buy",
        headers={"Authorization": f"Bearer {ra._make_app_token(uid)}"},
        json={"plan_code": "starter", "server": "1",
              "renew_key_id": "new", "idempotency_key": "r51-new"})
    body = resp.get_json()
    assert body["status"] == "ok", body
    assert body.get("vpn_key") or body.get("access_key") or body.get("key")
    assert get_user_balance(uid) == 4000
