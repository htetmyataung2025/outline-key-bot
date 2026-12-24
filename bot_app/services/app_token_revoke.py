"""App token revocation (2026-12-24 audit).

App tokens never expire (owner rule), which left no way to cut off a
lost/stolen phone: its token kept working forever. Revocation stores
a per-account ``revoked_before`` epoch in KV; token verification
rejects any token issued at or before it. A fresh link afterwards
issues a token with a later timestamp and works normally — the
account itself, wallet and keys are untouched.

Reads go through the KV in-process cache (20 s, misses cached too),
so verification does not add a Supabase round-trip per request; a
revoke takes effect everywhere within that cache window. On a KV
outage the read returns None and verification fails OPEN (existing
tokens keep working, as before this feature) — the revoke simply
takes effect once KV answers again.
"""

import time

from bot_app.storage.kv import redis_get, redis_set


def _key(chat_id) -> str:
    return f"app_token_revoked_before:{chat_id}"


def revoked_before(chat_id) -> int:
    """Epoch before/at which issued tokens are revoked (0 = none)."""
    try:
        value = redis_get(_key(chat_id))
        return int(value or 0)
    except Exception:
        return 0


def revoke_app_tokens(chat_id) -> int:
    """Revoke every app token issued so far for ``chat_id``.

    Returns the revoked-before epoch stored. Raises RuntimeError when
    the KV write does not land, so callers never tell the customer
    "done" while the old token still works.
    """
    epoch = int(time.time())
    if not redis_set(_key(chat_id), epoch):
        raise RuntimeError("token_revoke_unavailable")
    return epoch
