"""Tests for the per-key usage probe (bot_app/services/outline).

Bot update #28 (2026-12-02): the Keys page joins per-key data usage from the
Outline /metrics/transfer endpoint via fetch_transfer_metrics, which waited
only 3 s. SG-1's manager sometimes answers slower than that, so every Server 1
key showed "—" — and a failed (empty) fetch is cached for USAGE_CACHE_TTL, so
Refresh could not revive it either. The timeout is now METRICS_PROBE_TIMEOUT
(5 s), matching the overview probe (bot update #27) — raised to 7 s in #28,
lowered to 5 s in bot update #29 because the owner found 7 s slow on Refresh.
"""

import requests

from bot_app.services import outline as outline_svc
from bot_app.services.outline import METRICS_PROBE_TIMEOUT, fetch_transfer_metrics

API_URL = "https://sg1.example.com/api"


class FakeResponse:
    def __init__(self, status_code, json_data):
        self.status_code = status_code
        self._json = json_data

    def json(self):
        return self._json


def test_metrics_probe_timeout_is_five_seconds(monkeypatch):
    """The /metrics/transfer call waits METRICS_PROBE_TIMEOUT (5 s), not 3 s."""
    assert METRICS_PROBE_TIMEOUT == 5
    calls = []

    def mock_get(url, *args, **kwargs):
        calls.append(kwargs.get("timeout"))
        assert url == f"{API_URL}/metrics/transfer"
        return FakeResponse(200, {"bytesTransferredByUserId": {"719": 5000}})

    monkeypatch.setattr("requests.get", mock_get)

    assert fetch_transfer_metrics(API_URL) == {"719": 5000}
    assert calls == [5]


def test_metrics_probe_timeout_returns_empty(monkeypatch):
    """A management API slower than the timeout degrades to {} (shows "—")."""
    def mock_get(url, *args, **kwargs):
        raise requests.exceptions.Timeout("timed out")

    monkeypatch.setattr("requests.get", mock_get)

    assert fetch_transfer_metrics(API_URL) == {}


def test_metrics_probe_non_200_returns_empty(monkeypatch):
    monkeypatch.setattr(
        "requests.get", lambda url, *a, **k: FakeResponse(502, {})
    )

    assert fetch_transfer_metrics(API_URL) == {}


def test_metrics_probe_empty_url_returns_empty(monkeypatch):
    called = []
    monkeypatch.setattr("requests.get", lambda url, *a, **k: called.append(url))

    assert fetch_transfer_metrics("") == {}
    assert called == []


def test_get_usage_by_server_uses_five_second_timeout(monkeypatch):
    """The Keys-page usage join waits 5 s for the metrics call."""
    outline_svc._usage_cache.clear()
    monkeypatch.setattr(
        outline_svc,
        "get_configured_servers",
        lambda: [{"id": 1, "name": "SG-1", "api_url": API_URL}],
    )
    calls = []

    def mock_get(url, *args, **kwargs):
        calls.append(kwargs.get("timeout"))
        return FakeResponse(200, {"bytesTransferredByUserId": {"719": 132000000000}})

    monkeypatch.setattr("requests.get", mock_get)

    result = outline_svc.get_usage_by_server({"1"})

    assert result == {"1": {"719": 132000000000}}
    assert calls == [5]
    outline_svc._usage_cache.clear()
