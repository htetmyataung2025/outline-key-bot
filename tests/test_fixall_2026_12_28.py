"""Fix-all batch 2026-12-28: points/support/reject/bonus/price/routes."""
import time
from types import SimpleNamespace

from bot_app.services import points, states
from bot_app.services.slips import fast_path_eligible


def test_redeem_save_fail_no_key(isolated_state, monkeypatch):
    monkeypatch.setattr(points, "load_all_points", lambda: {
        "42": {**points._default_record(), "points": 9000,
               "has_topped_up": True}})
    monkeypatch.setattr(points, "save_all_points", lambda data: False)
    res = points.redeem_starter(42)
    assert res["ok"] is False and res["error"] == "service_unavailable"


def test_save_all_points_reports_failure(monkeypatch):
    monkeypatch.setattr(points, "kv_configured", lambda: True)
    monkeypatch.setattr(points, "redis_set", lambda k, v: False)
    assert points.save_all_points({}) is False
    monkeypatch.setattr(points, "redis_set", lambda k, v: True)
    assert points.save_all_points({}) is True


def test_reject_state_ttl(isolated_state):
    states.set_admin_reject_state(111, {"slip_id": "TP-1", "ts": int(time.time()) - 601})
    assert states.get_admin_reject_state(111) is None
    states.set_admin_reject_state(111, {"slip_id": "TP-2"})
    assert states.get_admin_reject_state(111)["slip_id"] == "TP-2"
    states.clear_all_states(111)
    assert states.get_admin_reject_state(111) is None


def test_bonus_allowance(monkeypatch):
    from bot_app.handlers import shop
    monkeypatch.setattr(shop, "get_user_balance_breakdown",
                        lambda cid: (1000, 5000, 6000))
    assert shop._bonus_allowance(1, "3", 4000, False, False) == (False, True)
    monkeypatch.setattr(shop, "get_user_balance_breakdown",
                        lambda cid: (9000, 5000, 14000))
    assert shop._bonus_allowance(1, "3", 4000, False, False) == (False, False)
    assert shop._bonus_allowance(1, "1", 4000, False, False) == (True, False)
    assert shop._bonus_allowance(1, "3", 4000, False, True) == (False, False)


def test_confirm_price():
    from bot_app.handlers import shop
    call = SimpleNamespace(_expected_amount=4000)
    assert shop._expected_amount_ok(call, 4000) is True
    assert shop._expected_amount_ok(call, 5000) is False
    assert shop._expected_amount_ok(SimpleNamespace(), 5000) is True


def test_wave_fast_path_brand_match():
    slip = {
        "status": "PENDING", "amount": 5000, "ocr_amount": 5000,
        "selected_amount": 5000, "extracted_tx_id": "123456",
        "ocr_receiver_ok": True, "ocr_brand": "WAVE", "method": "WAVE",
        "ocr_datetime": "2026-12-28 10:00:00",
        "created_at": "2026-12-28 10:01:00",
    }
    assert fast_path_eligible(slip) is True
    assert fast_path_eligible({**slip, "method": "KBZ"}) is False


def test_owner_present_strict_raises(monkeypatch):
    from bot_app.services import support_chat

    class Boom(Exception):
        pass

    monkeypatch.setattr(support_chat, "kv_configured", lambda: True)
    monkeypatch.setattr(support_chat, "redis_get_strict",
                        lambda k: (_ for _ in ()).throw(Boom()))
    try:
        support_chat.owner_present_strict()
        assert False, "must raise"
    except Boom:
        pass


def test_routes_unknown_api_favicon_app():
    from bot_app.extensions import flask_app
    client = flask_app.test_client()
    assert client.get("/api/nope-unknown").status_code == 404
    r = client.get("/favicon.png")
    assert r.status_code == 200 and "image/png" in r.content_type
    r = client.get("/app")
    assert r.status_code in (301, 302, 307, 308)
    assert r.headers.get("Location", "").endswith("/app/")
