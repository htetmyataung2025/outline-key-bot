"""GET /api/app/update — backend-proxied GitHub latest release.

The app must not call api.github.com directly (it excludes itself from
its own tunnel, so that call leaves via the Myanmar ISP where GitHub's
API is slow/blocked and rate-limited per shared CGNAT IP).
"""
from unittest.mock import MagicMock, patch

import pytest

import bot_app.routes_app as routes_app

RELEASE = {
    "tag_name": "v0.8.1",
    "draft": False,
    "prerelease": False,
    "body": "🎉 H&E VPN v0.8.1 ထွက်ပါပြီ!",
    "html_url": "https://github.com/htetmyataung2025/outline-key-bot/releases/tag/v0.8.1",
    "published_at": "2026-12-25T08:50:00Z",
    "assets": [
        {"name": "other.txt",
         "browser_download_url": "https://github.com/x/other.txt", "size": 5},
        {"name": "HE-VPN-v0.8.1.apk",
         "browser_download_url": "https://github.com/htetmyataung2025/outline-key-bot/releases/download/v0.8.1/HE-VPN-v0.8.1.apk",
         "size": 99358045},
    ],
}


@pytest.fixture(autouse=True)
def _cold_cache():
    routes_app._update_cache.update(payload=None, fetched_at=0.0)
    yield
    routes_app._update_cache.update(payload=None, fetched_at=0.0)


def _client():
    from flask import Flask
    app = Flask(__name__)
    app.register_blueprint(routes_app.app_bp)
    return app.test_client()


def _github(status=200, payload=None):
    resp = MagicMock(status_code=status)
    resp.json.return_value = RELEASE if payload is None else payload
    return patch.object(routes_app.requests, "get", return_value=resp)


def test_update_endpoint_public_and_normalised():
    with _github():
        r = _client().get("/api/app/update")
    assert r.status_code == 200
    body = r.get_json()
    assert body["version"] == "0.8.1"
    assert body["tag_name"] == "v0.8.1"
    assert body["release_notes"].startswith("🎉")
    assert body["apk_url"].endswith("/HE-VPN-v0.8.1.apk")
    assert body["apk_size_bytes"] == 99358045
    assert body["is_direct_apk"] is True
    assert "s-maxage=60" in r.headers["Cache-Control"]


def test_update_cached_upstream_called_once():
    with _github() as get:
        client = _client()
        assert client.get("/api/app/update").status_code == 200
        assert client.get("/api/app/update").status_code == 200
    assert get.call_count == 1


def test_update_stale_cache_on_upstream_failure():
    with _github():
        assert _client().get("/api/app/update").status_code == 200
    routes_app._update_cache["fetched_at"] = 0.0  # expire, keep payload
    with _github(status=403, payload={"message": "rate limit"}):
        r = _client().get("/api/app/update")
    assert r.status_code == 200
    assert r.get_json()["version"] == "0.8.1"


def test_update_cold_failure_is_502():
    with _github(status=403, payload={"message": "rate limit"}):
        r = _client().get("/api/app/update")
    assert r.status_code == 502
    assert r.get_json()["error"] == "update_unavailable"


def test_parse_rejects_draft_prerelease_and_bad_tag():
    assert routes_app._parse_latest_release({**RELEASE, "draft": True}) is None
    assert routes_app._parse_latest_release({**RELEASE, "prerelease": True}) is None
    assert routes_app._parse_latest_release({**RELEASE, "tag_name": "nightly"}) is None
    assert routes_app._parse_latest_release("junk") is None


def test_parse_falls_back_to_release_page_without_apk():
    out = routes_app._parse_latest_release({**RELEASE, "assets": []})
    assert out["apk_url"] == RELEASE["html_url"]
    assert out["is_direct_apk"] is False
    assert out["apk_size_bytes"] == 0
