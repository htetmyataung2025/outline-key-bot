"""Supabase-backed KV client regression tests.

The store moved from Upstash Redis to Supabase PostgREST (cutover
2026-12-06): the same public functions (redis_set / redis_increment_with_
expiry / redis_delete) now talk to the ``kv_store`` table instead of the
Upstash REST API, configured by SUPABASE_URL / SUPABASE_KEY.

The behaviours pinned here are unchanged from the Redis client:
- redis_set must send the value in the JSON request body, never in the
  URL path. (The old client once put the JSON value into a GET command
  path; urllib's percent-encoding leaves '/' intact, so any state blob
  containing a '/' — e.g. a Telegram file_id or caption — made Upstash
  reject the write with "ERR syntax error", silently losing the update.)
- redis_increment_with_expiry must re-issue the TTL on every increment,
  so a crashed pair of calls can never leave a TTL-less key (permanent
  lockout) behind.
- redis_delete must remove the row and drop it from the read cache.

All HTTP is mocked: a FakeSession records calls and returns scripted
responses. No network, no real credentials, no live data.
"""

import json
import time

from bot_app.storage import kv


class _FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else []

    def json(self):
        return self._payload


class _FakeSession:
    """Records (method, url, params, json-body) and answers via `handler`."""

    def __init__(self, handler=None):
        self.calls = []
        self.handler = handler or (lambda method, url, params, payload: _FakeResp())

    def _call(self, method, url, params=None, payload=None, **kwargs):
        self.calls.append((method, url, params, payload))
        return self.handler(method, url, params, payload)

    def get(self, url, headers=None, params=None, timeout=None):
        return self._call("GET", url, params, None)

    def post(self, url, headers=None, params=None, json=None, data=None, timeout=None):
        return self._call("POST", url, params, json)

    def delete(self, url, headers=None, params=None, timeout=None):
        return self._call("DELETE", url, params, None)


def _configure_kv(monkeypatch, handler=None):
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "test-key")
    fake = _FakeSession(handler)
    monkeypatch.setattr(kv, "get_session", lambda: fake)
    kv.clear_kv_cache()
    kv._SB_DISABLED_UNTIL = 0.0
    return fake


def test_redis_set_posts_value_in_body_not_url(monkeypatch):
    fake = _configure_kv(monkeypatch)
    value = {"#257173": {"file_id": "AgAC/abc+def==", "cap": "x/y — dash"}}

    assert kv.redis_set("admin_slips_data", value) is True

    method, url, params, payload = fake.calls[-1]
    assert method == "POST"
    # The URL carries only the table name — no part of the value is in the path.
    assert url == "https://test.supabase.co/rest/v1/kv_store"
    assert params == {"on_conflict": "key"}
    # The raw JSON (with its '/' characters) travels in the body.
    assert payload == {"key": "admin_slips_data", "value": value, "expires_at": None}
    assert json.loads(json.dumps(payload["value"])) == value
    # The write stuck: a read is served from the write-through cache
    # (no new HTTP call — the version-bump calls before the write don't count).
    calls_after_write = len(fake.calls)
    assert kv.redis_get("admin_slips_data") == value
    assert len(fake.calls) == calls_after_write


def test_redis_set_reports_failure(monkeypatch):
    fake = _configure_kv(monkeypatch)
    fake.calls.clear()

    class _BadResp:
        status_code = 400

    fake.post = lambda *a, **k: _BadResp()
    assert kv.redis_set("some_key", {"a": 1}) is False


# ── Rate-limit primitives: INCR/EXPIRE/DEL (no data-version bump) ─────────

def test_redis_increment_with_expiry_incrs_and_refreshes_ttl(monkeypatch):
    fake = _configure_kv(monkeypatch)
    seen = []

    class _IncrResp:
        status_code = 200

        @staticmethod
        def json():
            return {"result": 2}

    def post(url, headers=None, params=None, json=None, timeout=None):
        seen.append((url, json))
        return _IncrResp()

    fake.post = post

    assert kv.redis_increment_with_expiry("login_rl:abc", 600) == 2
    assert seen[0][0] == "https://test.supabase.co/rest/v1/rpc/kv_incr"
    # The TTL rides along with every increment (the RPC stamps a fresh
    # expires_at), so a crashed pair of calls can never leave a TTL-less
    # key (permanent lockout) behind.
    assert seen[0][1] == {"p_key": "login_rl:abc", "p_amount": 1, "p_ttl_seconds": 600}
    assert kv.redis_increment_with_expiry("login_rl:abc", 600) == 2
    assert seen[1][1] == {"p_key": "login_rl:abc", "p_amount": 1, "p_ttl_seconds": 600}


def test_redis_increment_reports_unreachable_as_none(monkeypatch):
    fake = _configure_kv(monkeypatch)

    class _BadResp:
        status_code = 500

    fake.post = lambda *a, **k: _BadResp()
    assert kv.redis_increment_with_expiry("login_rl:abc", 600) is None


def test_redis_increment_and_delete_when_unconfigured(monkeypatch):
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_KEY", raising=False)
    monkeypatch.delenv("KV_REST_API_URL", raising=False)
    monkeypatch.delenv("KV_REST_API_TOKEN", raising=False)
    monkeypatch.delenv("KV_URL", raising=False)
    assert kv.redis_increment_with_expiry("login_rl:abc", 600) is None
    assert kv.redis_delete("login_rl:abc") is False


def test_redis_delete_posts_del_command(monkeypatch):
    fake = _configure_kv(monkeypatch)
    kv._SB_CACHE["login_rl:abc"] = ({"x": 1}, time.time() + 20)

    assert kv.redis_delete("login_rl:abc") is True

    method, url, params, payload = fake.calls[-1]
    assert method == "DELETE"
    assert url == "https://test.supabase.co/rest/v1/kv_store"
    assert params == {"key": "eq.login_rl:abc"}
    assert "login_rl:abc" not in kv._SB_CACHE
