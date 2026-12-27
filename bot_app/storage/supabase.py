"""Supabase REST API client via PostgREST.

Requires no heavy external dependencies; utilizes standard `requests` for fast
cold starts on serverless platforms and reliable free-tier cloud persistence.
"""

import os

from bot_app.helpers.http_session import get_session


def get_supabase_config() -> tuple[str, str]:
    """Retrieve validated Supabase URL and API Key from environment."""
    if os.environ.get("LOCAL_SANDBOX") == "1" or os.environ.get("DISABLE_REMOTE_DB") == "1":
        return "", ""
    url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    key = os.environ.get("SUPABASE_KEY", "").strip()
    return url, key


def is_supabase_configured() -> bool:
    """True if both Supabase URL and API key are provided."""
    url, key = get_supabase_config()
    return bool(url and key and url.startswith("http"))


def _headers() -> dict:
    _, key = get_supabase_config()
    headers = {
        "apikey": key,
        "Content-Type": "application/json",
        # return=minimal: never echo written rows back. The default
        # representation response re-downloaded every written value
        # (settings incl. the payment QR image) and counted against
        # the Supabase egress quota; no caller reads the echo.
        "Prefer": "return=minimal",
    }
    # New-style sb_secret_/sb_publishable_ keys are NOT JWTs: PostgREST
    # rejects them as a Bearer token. Send apikey only for sb_ keys
    # (live-verified on Spaceship 2026-12-28); legacy JWT keys keep both.
    if not key.startswith("sb_"):
        headers["Authorization"] = f"Bearer {key}"
    return headers


def supabase_get(table: str, params: dict | None = None, timeout: int = 5) -> list | None:
    """Fetch rows from a Supabase table."""
    if not is_supabase_configured():
        return None
    url, _ = get_supabase_config()
    try:
        resp = get_session().get(
            f"{url}/rest/v1/{table}",
            headers=_headers(),
            params=params or {},
            timeout=timeout,
        )
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        return None
    return None


def supabase_upsert(table: str, data: dict | list, on_conflict: str = "", timeout: int = 5) -> list | None:
    """Insert or update rows in a Supabase table."""
    if not is_supabase_configured():
        return None
    url, _ = get_supabase_config()
    headers = _headers()
    headers["Prefer"] = "resolution=merge-duplicates,return=minimal"
    params = {}
    if on_conflict:
        params["on_conflict"] = on_conflict

    try:
        resp = get_session().post(
            f"{url}/rest/v1/{table}",
            headers=headers,
            params=params,
            json=data,
            timeout=timeout,
        )
        if 200 <= resp.status_code < 300:
            # return=minimal => empty body on success. Report [] (the
            # old representation list, now empty) so callers can still
            # tell success (list) from failure (None).
            try:
                return resp.json() or []
            except Exception:
                return []
    except Exception:
        return None
    return None


def supabase_delete(table: str, params: dict, timeout: int = 5) -> bool:
    """Delete matching rows from a Supabase table."""
    if not is_supabase_configured() or not params:
        return False
    url, _ = get_supabase_config()
    try:
        resp = get_session().delete(
            f"{url}/rest/v1/{table}",
            headers=_headers(),
            params=params,
            timeout=timeout,
        )
        return 200 <= resp.status_code < 300
    except Exception:
        return False
