"""2026-12-24 audit round 2 (owner chose Bot first):

1. Points/promo keys never renew — incl. after an admin replacement
   re-mints the key without its [GW] name marker.
2. Maintenance blocks promo minting + replacement requests/approval.
3. Slip image hash catches a re-used receipt photo when OCR read no
   transaction reference.
4. App token revocation (lost phone): /unlinkapp + POST /auth/revoke.
"""
from datetime import datetime

import pytest

import bot_app.routes_app as ra
from bot_app.config import PLANS
from bot_app.services import outline, promo, settings as settings_svc, slips
from bot_app.services.orders import save_user_purchase_record

GB = 1000 ** 3
_SERVERS = [{"id": 1, "name": "Server 1 (SG-1)",
             "api_url": "https://sg1.example.com/api"}]


class FakeResp:
    status_code = 200

    def __init__(self, payload):
        self._p = payload

    def json(self):
        return self._p


@pytest.fixture
def settings_stub(monkeypatch):
    monkeypatch.setattr(settings_svc, "get_system_settings",
                        lambda force_refresh=False: {"servers": _SERVERS})
    monkeypatch.setattr(settings_svc, "invalidate_settings_cache",
                        lambda reset_fallback=False: None)
    import bot_app.config as cfg
    monkeypatch.setattr(cfg, "OUTLINE_API_URL_1", "")


# ── 1. points/promo replace loophole ─────────────────────────────────────

def test_replaced_points_key_still_not_renewable(
        settings_stub, monkeypatch, isolated_state):
    monkeypatch.setattr(outline, "myanmar_now",
                        lambda: datetime(2026, 12, 24))
    # Record swapped in place by a replacement: same order, new key,
    # plan name still says Points Reward.
    save_user_purchase_record(555, "PTS-ABC123",
                              "Starter Plan (Points Reward)", "25 GB", 1,
                              "0 Ks (Points)", "1", "10.01.2027",
                              "ss://pts@h:443#x", purchase_type="points")
    save_user_purchase_record(555, "PROMO-XYZ789",
                              "Free Promo (Facebook)", "10 GB", 1,
                              "0 Ks (Promo)", "1", "29.12.2026",
                              "ss://promo@h:443#x", purchase_type="promo")
    save_user_purchase_record(555, "PD-PAID01", "Starter Plan", "25 GB", 1,
                              "1,000 Ks", "1", "10.01.2027",
                              "ss://paid@h:443#x")
    keys = [
        # Replacement re-mint: NO [GW] marker in the name any more.
        {"id": "pts1", "name": "Aung (555) 10.01.2027",
         "accessUrl": "ss://pts@h:443", "dataLimit": {"bytes": 25 * GB}},
        {"id": "prm1", "name": "Aung (555) (2) 29.12.2026",
         "accessUrl": "ss://promo@h:443", "dataLimit": {"bytes": 10 * GB}},
        {"id": "paid1", "name": "Aung (555) (3) 10.01.2027",
         "accessUrl": "ss://paid@h:443", "dataLimit": {"bytes": 25 * GB}},
    ]

    def fake_get(url, **kw):
        if url.endswith("/access-keys"):
            return FakeResp({"accessKeys": keys})
        return FakeResp({"bytesTransferredByUserId": {}})

    monkeypatch.setattr(outline.requests, "get", fake_get)
    got = outline.get_user_plan_keys(555, "1", "starter",
                                     PLANS.get("starter"))
    assert [k["id"] for k in got] == ["paid1"]


# ── 2. maintenance: promo + replace ──────────────────────────────────────

def test_promo_mint_blocked_during_maintenance(monkeypatch):
    monkeypatch.setattr(promo, "redis_set_nx", lambda *a, **k: True)
    monkeypatch.setattr(promo, "redis_delete", lambda *a, **k: None)
    monkeypatch.setattr(promo, "_load_claims", lambda: {})
    monkeypatch.setattr(settings_svc, "maintenance_block_message",
                        lambda chat_id: "🔧 maintenance")
    created = []
    monkeypatch.setattr(promo, "create_outline_key",
                        lambda *a, **k: created.append(1))
    res = promo.claim_promo_key("123456")
    assert res["ok"] is False
    assert res["error"] == "maintenance"
    assert created == []


def test_app_replace_blocked_during_maintenance(client, monkeypatch):
    monkeypatch.setattr(settings_svc, "maintenance_block_message",
                        lambda chat_id: "🔧 maintenance")
    token = ra._make_app_token("555001")
    res = client.post("/api/app/keys/replace",
                      json={"order_id": "PD-X"},
                      headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 503
    assert res.get_json()["error"] == "maintenance"


# ── 3. slip image hash ───────────────────────────────────────────────────

def test_slip_image_hash_duplicate_flow(isolated_state, monkeypatch):
    img = b"fake-receipt-photo-bytes"
    h = slips.slip_image_hash(img)
    assert h and h == slips.slip_image_hash(bytes(img))
    assert slips.slip_image_hash(b"") == ""
    assert slips.slip_image_hash(None) == ""

    first = slips.record_slip(
        slip_id="TP-IMG001", chat_id="777001", amount=3000,
        image_hash=h)
    assert first["image_hash"] == h
    assert first["image_duplicate"] is False

    # Same customer re-sends the same photo while PENDING, OCR read
    # no tx reference and a different amount was picked: still a dup.
    dup = slips.find_pending_duplicate("777001", 9999, image_hash=h)
    assert dup is not None and dup["id"] == "TP-IMG001"

    # Another customer submits the same photo: recorded but flagged.
    second = slips.record_slip(
        slip_id="TP-IMG002", chat_id="777002", amount=3000,
        image_hash=h)
    assert second["image_duplicate"] is True
    assert second["duplicate_of_slip_id"] == "TP-IMG001"

    # Agent queue flags both copies.
    agent = {s["id"]: s for s in slips.pending_slips_for_agent()}
    assert agent["TP-IMG001"]["image_duplicate"] is True
    assert agent["TP-IMG002"]["image_duplicate"] is True

    # Approving the first is fine; the second copy can never credit.
    credited = []
    monkeypatch.setattr(slips, "update_user_balance",
                        lambda cid, amt: (credited.append((cid, amt)),
                                          (amt, amt))[1])
    monkeypatch.setattr(slips.bot, "send_message", lambda *a, **k: None)
    ok = slips.review_slip("TP-IMG001", "APPROVE", reviewed_by="Admin")
    assert ok["success"] is True
    blocked = slips.review_slip("TP-IMG002", "APPROVE",
                                reviewed_by="Admin")
    assert blocked["success"] is False
    assert blocked["error"] == "duplicate_image"
    assert credited == [("777001", 3000)]


def test_rejected_image_can_be_resubmitted(isolated_state, monkeypatch):
    h = slips.slip_image_hash(b"blurry-receipt")
    slips.record_slip(slip_id="TP-IMG010", chat_id="777010",
                      amount=1000, image_hash=h)
    monkeypatch.setattr(slips.bot, "send_message", lambda *a, **k: None)
    rej = slips.review_slip("TP-IMG010", "REJECT", reviewed_by="Admin",
                            reason="blurry")
    assert rej["success"] is True
    again = slips.record_slip(slip_id="TP-IMG011", chat_id="777010",
                              amount=1000, image_hash=h)
    assert again["image_duplicate"] is False


# ── 4. app token revocation ──────────────────────────────────────────────

def test_token_revoke_kills_old_and_allows_relink(monkeypatch):
    from bot_app.services import app_token_revoke as revoke_svc

    store = {}
    monkeypatch.setattr(revoke_svc, "redis_get",
                        lambda k: store.get(k))
    monkeypatch.setattr(revoke_svc, "redis_set",
                        lambda k, v: store.__setitem__(k, v) or True)

    old_token = ra._make_app_token("888001")
    assert ra._verify_app_token(old_token) == "888001"

    revoke_svc.revoke_app_tokens("888001")
    assert ra._verify_app_token(old_token) is None

    # Re-linking issues a fresh token that works (even same second).
    new_token = ra._make_app_token("888001")
    assert new_token != old_token
    assert ra._verify_app_token(new_token) == "888001"

    # Another account is unaffected.
    other = ra._make_app_token("888002")
    assert ra._verify_app_token(other) == "888002"


def test_auth_revoke_endpoint(client, monkeypatch):
    from bot_app.services import app_token_revoke as revoke_svc

    store = {}
    monkeypatch.setattr(revoke_svc, "redis_get",
                        lambda k: store.get(k))
    monkeypatch.setattr(revoke_svc, "redis_set",
                        lambda k, v: store.__setitem__(k, v) or True)

    token = ra._make_app_token("888010")
    res = client.post("/api/app/auth/revoke",
                      headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 200
    assert res.get_json()["revoked"] is True
    # The token that just revoked itself is now dead.
    res2 = client.get("/api/app/account",
                      headers={"Authorization": f"Bearer {token}"})
    assert res2.status_code == 401
    # No token at all -> 401, nothing revoked.
    assert client.post("/api/app/auth/revoke").status_code == 401
