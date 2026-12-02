"""Tests for the Control Center server probe (bot_app/services/admin_telemetry).

Bot update #27 (2026-12-02): the probe waited only 3 s per Outline
management-API call, so a slow answer from SG-1's manager painted the server
OFFLINE (0 keys, 0 GB) in the Control Center even though the VPN data plane
was fine. The timeout is now SERVER_PROBE_TIMEOUT (5 s) — raised to 7 s in
#27, lowered to 5 s in bot update #29 because the owner found 7 s slow on
Refresh.
"""

import requests

from bot_app.services.admin_telemetry import SERVER_PROBE_TIMEOUT, get_server_metrics

API_URL = "https://sg1.example.com/api"


class FakeResponse:
    def __init__(self, status_code, json_data):
        self.status_code = status_code
        self._json = json_data

    def json(self):
        return self._json


def _healthy_get(calls):
    """A mock requests.get serving a healthy server, recording timeouts."""

    def mock_get(url, *args, **kwargs):
        calls.append((url, kwargs.get("timeout")))
        if "access-keys" in url:
            return FakeResponse(200, {"accessKeys": [{"id": "1"}, {"id": "2"}]})
        if "metrics/transfer" in url:
            return FakeResponse(200, {"bytesTransferredByUserId": {"1": 1000000000}})
        return FakeResponse(404, {})

    return mock_get


def test_probe_timeout_is_five_seconds(monkeypatch):
    """Both management-API calls wait SERVER_PROBE_TIMEOUT (5 s), not 3 s."""
    assert SERVER_PROBE_TIMEOUT == 5
    calls = []
    monkeypatch.setattr("requests.get", _healthy_get(calls))

    result = get_server_metrics(1, "SG-1", API_URL)

    assert result["is_active"] is True
    assert result["total_keys"] == 2
    assert result["total_transferred_gb"] == 1.0
    assert [timeout for _, timeout in calls] == [5, 5]
    assert all("access-keys" in url or "metrics/transfer" in url for url, _ in calls)


def test_probe_timeout_marks_server_offline(monkeypatch):
    """A management API slower than the timeout still reports offline."""
    def mock_get(url, *args, **kwargs):
        raise requests.exceptions.Timeout("timed out")

    monkeypatch.setattr("requests.get", mock_get)

    result = get_server_metrics(1, "SG-1", API_URL)

    assert result["is_active"] is False
    assert result["total_keys"] == 0
    assert result["total_transferred_gb"] == 0.0
    assert "error" in result


def test_non_200_access_keys_marks_server_offline(monkeypatch):
    monkeypatch.setattr(
        "requests.get", lambda url, *a, **k: FakeResponse(502, {})
    )

    result = get_server_metrics(1, "SG-1", API_URL)

    assert result["is_active"] is False
    assert result["error"] == "HTTP 502"


def test_metrics_failure_keeps_server_online(monkeypatch):
    """A failed metrics call must not hide a server whose keys list loads."""
    def mock_get(url, *args, **kwargs):
        if "access-keys" in url:
            return FakeResponse(200, {"accessKeys": [{"id": "1"}]})
        return FakeResponse(500, {})

    monkeypatch.setattr("requests.get", mock_get)

    result = get_server_metrics(1, "SG-1", API_URL)

    assert result["is_active"] is True
    assert result["total_keys"] == 1
    assert result["total_transferred_gb"] == 0.0


def test_unconfigured_server_reports_not_configured():
    result = get_server_metrics(1, "SG-1", "")

    assert result["is_active"] is False
    assert result["error"] == "Not configured"
    assert result["total_keys"] == 0
