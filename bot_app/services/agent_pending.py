"""Combined lightweight pending index for the H&E Agent watcher.

The slip/support detector used to poll two full queue endpoints
(15 s + 30 s), each loading whole blobs from Supabase even when
nothing was waiting — a large share of Vercel CPU and Supabase
egress. This module maintains ONE small KV record:

    agent_pending_index = {
        "slips":   {slip_id: created_at, ...},          # PENDING only
        "support": {chat_id: {"updated": ts, "count": n}},  # last msg = user
    }

It is updated at the two choke points every queue change passes
through — ``slips.save_all_slips`` (authoritative pending set) and
``support_chat.append_message`` / ``clear_thread`` — so the 30 s
detector reads only this tiny record via
``GET /api/app/agent/pending`` and wakes the agent only when
something is actually waiting. The woken agent still reads the
full queues before acting, and the 5-minute backup cron checks this
index first, loading a full queue only when items wait plus one
hourly integrity read (``_agent_full_queue_due``), so a stale index
(e.g. a lost read-modify-write race between two simultaneous
support messages) can delay a wake by at most an hour — it can
never approve/reply twice
or skip the owner-present guard, which live in the full-queue
paths unchanged.

All updates are best-effort: an index failure must never break a
slip save or a support message.
"""

from bot_app.storage.kv import redis_get, redis_set

_INDEX_KEY = "agent_pending_index"


def _empty() -> dict:
    return {"slips": {}, "support": {}}


def read_index() -> dict | None:
    """The stored index, or None when it has never been built."""
    data = redis_get(_INDEX_KEY)
    if not isinstance(data, dict):
        return None
    slips = data.get("slips")
    support = data.get("support")
    return {
        "slips": slips if isinstance(slips, dict) else {},
        "support": support if isinstance(support, dict) else {},
    }


def store_index(slips: dict, support: dict) -> None:
    try:
        redis_set(_INDEX_KEY, {"slips": slips, "support": support})
    except Exception:
        pass


def update_slips(all_slips: dict) -> None:
    """Refresh the slip half from the authoritative slips blob.

    Called by ``save_all_slips`` on every write, so creates,
    approvals and rejections all keep the index exact.
    """
    try:
        pending = {
            str(s.get("id") or sid): s.get("created_at") or ""
            for sid, s in (all_slips or {}).items()
            if isinstance(s, dict)
            and str(s.get("status", "")).upper() == "PENDING"
        }
        idx = read_index() or _empty()
        if idx["slips"] != pending:
            idx["slips"] = pending
            store_index(idx["slips"], idx["support"])
    except Exception:
        pass


def update_support(chat_id, sender: str, ts: int, count: int) -> None:
    """Refresh one support thread's entry after a message lands.

    A customer (``user``) last message means waiting; an admin or
    Muse last message means answered, so the entry is removed.
    """
    try:
        idx = read_index() or _empty()
        cid = str(chat_id)
        if sender == "user":
            idx["support"][cid] = {"updated": int(ts), "count": int(count)}
        else:
            idx["support"].pop(cid, None)
        store_index(idx["slips"], idx["support"])
    except Exception:
        pass


def clear_support(chat_id) -> None:
    try:
        idx = read_index()
        if idx and str(chat_id) in idx["support"]:
            del idx["support"][str(chat_id)]
            store_index(idx["slips"], idx["support"])
    except Exception:
        pass
