"""Bot Update #34: spent points must never resurrect from the /tmp file.

Regression: load_all_points merged the per-instance local file into the KV
data with higher-balance-wins. After a redeem deducted 5,000 in KV, a warm
instance whose local file still held the old balance merged it back and
re-saved it, refunding the redemption (owner observed 5,677 -> redeem ->
677 -> 5,677 again, 2026-12-18).
"""

import json

from bot_app.services import points as points_svc


def _write_local(tmp_path, monkeypatch, data):
    local = tmp_path / "points.json"
    local.write_text(json.dumps(data))
    monkeypatch.setattr(points_svc, "POINTS_FILE", str(local))
    return local


def test_kv_balance_wins_over_stale_local_file(tmp_path, monkeypatch):
    _write_local(tmp_path, monkeypatch, {"8208061144": {"points": 5677}})
    monkeypatch.setattr(points_svc, "kv_configured", lambda: True)
    monkeypatch.setattr(
        points_svc, "redis_get", lambda key: {"8208061144": {"points": 677}}
    )
    saved = []
    monkeypatch.setattr(points_svc, "save_all_points", lambda d: saved.append(d))

    data = points_svc.load_all_points()

    assert data["8208061144"]["points"] == 677
    assert saved == []  # loading must never write the stale balance back


def test_kv_unreachable_does_not_resurrect_local(tmp_path, monkeypatch):
    _write_local(tmp_path, monkeypatch, {"1": {"points": 5677}})
    monkeypatch.setattr(points_svc, "kv_configured", lambda: True)
    monkeypatch.setattr(points_svc, "redis_get", lambda key: None)

    assert points_svc.load_all_points() == {}


def test_local_file_still_used_without_kv(tmp_path, monkeypatch):
    _write_local(tmp_path, monkeypatch, {"1": {"points": 123}})
    monkeypatch.setattr(points_svc, "kv_configured", lambda: False)

    assert points_svc.load_all_points() == {"1": {"points": 123}}
