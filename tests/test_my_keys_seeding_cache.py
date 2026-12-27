"""Just-bought key must seed My Keys (owner test buy 2026-12-28).

Root cause: the 60 s live-keys cache still held the pre-buy key list,
so GET /api/app/purchases dropped the new record as "deleted on
server". Fixes: create/renew invalidate the cache, and the
gone-filter never drops a purchase from the last 10 minutes
(cross-worker cache safety).
"""

from datetime import timedelta

from bot_app.routes_app import _purchase_is_recent
from bot_app.services import outline
from bot_app.timeutil import myanmar_now


def _stamp(dt):
    return dt.strftime("%d/%m/%Y (%I:%M %p)")


def test_recent_purchase_guard():
    now = myanmar_now()
    assert _purchase_is_recent({"timestamp": _stamp(now)}) is True
    assert _purchase_is_recent(
        {"timestamp": _stamp(now - timedelta(minutes=9))}) is True
    assert _purchase_is_recent(
        {"timestamp": _stamp(now - timedelta(minutes=11))}) is False
    assert _purchase_is_recent({"timestamp": "garbage"}) is False
    assert _purchase_is_recent({}) is False


def test_invalidate_live_keys_cache(monkeypatch):
    monkeypatch.setattr(outline, "_live_keys_cache",
                        {"1": {"ts": 0, "data": []},
                         "3": {"ts": 0, "data": []}})
    outline.invalidate_live_keys_cache("1")
    assert "1" not in outline._live_keys_cache
    assert "3" in outline._live_keys_cache
    outline.invalidate_live_keys_cache()
    assert outline._live_keys_cache == {}
