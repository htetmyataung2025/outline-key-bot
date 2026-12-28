"""Backend fixes 1-4 (owner 2026-12-28): renew lock, blob strict,
post-debit recovery, slip fast-path bounds."""
import pytest

from bot_app.services import billing, lifecycle, orders, outline, points
from bot_app.services.slips import fast_path_eligible


def _slip(amount=5000):
    return {
        "status": "PENDING", "amount": amount, "ocr_amount": amount,
        "selected_amount": amount, "extracted_tx_id": "123456",
        "ocr_receiver_ok": True, "ocr_brand": "KBZ", "method": "KBZ",
        "ocr_datetime": "2026-12-28 10:00:00",
        "created_at": "2026-12-28 10:01:00",
    }


def test_slip_fast_path_amount_cap():
    assert fast_path_eligible(_slip(20000)) is True
    assert fast_path_eligible(_slip(20001)) is False
    assert fast_path_eligible(_slip(100000)) is False


def test_manual_unlimited_never_ultimate(monkeypatch):
    monkeypatch.setattr(outline, "_plan_name_for_key",
                        lambda cid, url: None, raising=False)
    # lifecycle imports _plan_name_for_key from outline at call time
    assert lifecycle._plan_code_for_key("42", "ss://x", None) is None


def test_renew_lock_busy_refuses(monkeypatch):
    monkeypatch.setattr(outline, "redis_set_nx", lambda k, t, value="1": False)
    assert outline.renew_specific_key("1", "9", 1000) == (None, None, None)


def test_renew_expected_expiry_mismatch_refuses(monkeypatch):
    monkeypatch.setattr(outline, "redis_set_nx", lambda k, t, value="1": True)
    monkeypatch.setattr(outline, "redis_delete", lambda k: True)
    monkeypatch.setattr(outline, "resolve_server_api_url",
                        lambda s: "https://outline.test")

    class Resp:
        status_code = 200

        def __init__(self, payload):
            self._p = payload

        def json(self):
            return self._p

    def fake_get(url, **kw):
        if url.endswith("/access-keys"):
            return Resp({"accessKeys": [{
                "id": "9", "name": "User (42) 27.01.2027",
                "accessUrl": "ss://x", "dataLimit": {"bytes": 1000}}]})
        return Resp({"bytesTransferredByUserId": {"9": 0}})

    monkeypatch.setattr(outline.requests, "get", fake_get)
    # Stale Auto Renew expected the old expiry; key already renewed.
    out = outline.renew_specific_key(
        "1", "9", 1000, expected_expiry="28.12.2026")
    assert out == (None, None, None)


def test_orders_strict_load_fails_closed(monkeypatch):
    monkeypatch.setattr(orders, "kv_configured", lambda: True)

    def boom(key):
        raise orders.KvUnavailableError("down")

    monkeypatch.setattr(orders, "redis_get_strict", boom)
    with pytest.raises(RuntimeError):
        orders.load_orders(strict=True)
    # lenient display loader unchanged
    monkeypatch.setattr(orders, "redis_get", lambda k, fresh=False: None)
    assert orders.load_orders() == {}


def test_orders_writer_never_overwrites_on_kv_outage(monkeypatch):
    monkeypatch.setattr(orders, "kv_configured", lambda: True)
    monkeypatch.setattr(orders, "redis_set_nx",
                        lambda k, t, value="1": True)
    monkeypatch.setattr(orders, "redis_delete", lambda k: True)

    def boom(key):
        raise orders.KvUnavailableError("down")

    monkeypatch.setattr(orders, "redis_get_strict", boom)
    written = []
    monkeypatch.setattr(orders, "redis_set",
                        lambda k, v: written.append(k) or True)
    with pytest.raises(RuntimeError):
        orders.save_sale_transaction("1", 42, "starter", "Starter Plan",
                                     1, 1000, order_id="PD-TEST")
    assert written == []


def test_points_strict_load_fails_closed(monkeypatch):
    monkeypatch.setattr(points, "kv_configured", lambda: True)

    def boom(key):
        raise points.KvUnavailableError("down")

    monkeypatch.setattr(points, "redis_get_strict", boom)
    with pytest.raises(RuntimeError):
        points._load_points_strict()


def test_bonus_rollback_when_wallet_save_fails(monkeypatch):
    wallets = {"42": 1000}
    credits = {"42": [{"amount": 5000, "remaining": 5000, "days": 30,
                       "expire_at": "2099-01-01 00:00:00",
                       "expire_disp": "01.01.2099"}]}
    saved_credits = []

    monkeypatch.setattr(billing, "_wallet_locks",
                        lambda uid: _nullctx())
    monkeypatch.setattr(billing, "clear_kv_cache", lambda k=None: None)
    monkeypatch.setattr(billing, "load_all_wallets",
                        lambda: dict(wallets))
    import copy
    monkeypatch.setattr(billing, "load_expiring_credits",
                        lambda: copy.deepcopy(credits))
    monkeypatch.setattr(billing, "_save_expiring_credits",
                        lambda data: saved_credits.append(
                            copy.deepcopy(data)) or True)
    monkeypatch.setattr(billing, "_save_wallets", lambda data: False)

    with pytest.raises(RuntimeError):
        billing.update_user_balance_detailed(42, -6000, allow_bonus=True)
    # First save spent bonus, rollback save restored it exactly.
    assert len(saved_credits) == 2
    assert saved_credits[-1]["42"][0]["remaining"] == 5000


class _nullctx:
    def __enter__(self):
        return None

    def __exit__(self, *a):
        return False


def test_idem_store_retries(monkeypatch):
    from bot_app import routes_app
    calls = {"n": 0}

    def flaky(key, value):
        calls["n"] += 1
        return calls["n"] >= 3

    monkeypatch.setattr(routes_app, "redis_set", flaky)
    assert routes_app._idem_store("k", {}) is True
    assert calls["n"] == 3
