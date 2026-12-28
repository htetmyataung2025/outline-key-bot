"""In-app Support Chat: customer (native app) <-> admins (Telegram).

Flow
----
- The customer writes from the app (``POST /api/app/support/send``); the
  message is appended to their thread here and forwarded to every admin
  on Telegram with presence buttons attached.
- An admin answers with Telegram's *Reply* gesture on a forwarded
  message; the webhook routes that text back into the thread and the
  customer gets it in the app + as a phone notification.
- When the owner is away, the Muse support agent answers safe
  questions through the agent endpoints (``/api/app/support/agent/*``,
  secret-header auth). Presence is a handover flag: while the owner is
  marked present the agent stays out completely.

Storage (Redis KV, file fallback in dev/tests):
- ``support_thread:<chat_id>`` — list of {from, text, ts}, newest last,
  capped at ``_MAX_MSGS``. ``from`` is "user" | "admin" | "Muse".
- ``support_index`` — {chat_id: {name, updated, escalated}} thread index.
- ``support_fwd_map`` — {"<admin_chat>:<message_id>": customer chat_id}.
- ``support_presence`` — {"ts": epoch} owner-present marker (1 h TTL).

All functions are best-effort: a support failure must never break the
webhook or the money flows.
"""

import html
import time
import uuid

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot_app.config import ADMIN_CHAT_IDS
from bot_app.extensions import bot
from bot_app.storage.kv import (KvUnavailableError, clear_kv_cache,
                                kv_configured, redis_delete, redis_get,
                                redis_get_strict, redis_set, redis_set_nx)

_MAX_MSGS = 100
_MAX_FWD = 300
_PRESENCE_TTL_S = 60 * 60
_INDEX_KEY = "support_index"
_FWD_KEY = "support_fwd_map"
_PRESENCE_KEY = "support_presence"


def _now() -> int:
    return int(time.time())


def _thread_key(chat_id) -> str:
    return f"support_thread:{chat_id}"


# --- thread storage ---------------------------------------------------------

def load_thread(chat_id, strict=False) -> list:
    """Thread messages. ``strict=True`` (writers) raises
    KvUnavailableError on a KV outage in production instead of
    reading [] and overwriting the whole thread with one message
    (audit 2026-12-28)."""
    if strict and kv_configured():
        clear_kv_cache(_thread_key(chat_id))
        items = redis_get_strict(_thread_key(chat_id))
    else:
        items = redis_get(_thread_key(chat_id))
    return items if isinstance(items, list) else []


def _save_thread(chat_id, msgs) -> None:
    redis_set(_thread_key(chat_id), msgs[-_MAX_MSGS:])


def _load_index(strict=False) -> dict:
    if strict and kv_configured():
        clear_kv_cache(_INDEX_KEY)
        idx = redis_get_strict(_INDEX_KEY)
    else:
        idx = redis_get(_INDEX_KEY)
    return idx if isinstance(idx, dict) else {}


def _acquire_lock(key):
    lock = None
    for _ in range(60):  # ~3 s wait, was ~1 s
        lock = redis_set_nx(key, 15)
        if lock is not False:
            break
        time.sleep(0.05)
    return lock


def _touch_index(chat_id, name=None, escalated=None) -> None:
    lock = _acquire_lock("support_index_lock")
    if lock is False or (lock is None and kv_configured()):
        # Fail closed: an unlocked index read-modify-write can wipe
        # other customers' index entries (audit 2026-12-28). The
        # index is a display/pending aid; the thread itself is safe.
        return
    try:
        _touch_index_locked(chat_id, name, escalated)
    finally:
        if lock is True:
            redis_delete("support_index_lock")


def _touch_index_locked(chat_id, name=None, escalated=None) -> None:
    try:
        idx = _load_index(strict=True)
    except KvUnavailableError:
        return
    entry = idx.get(str(chat_id)) or {}
    if name:
        entry["name"] = name
    entry["updated"] = _now()
    if escalated is not None:
        entry["escalated"] = bool(escalated)
    idx[str(chat_id)] = entry
    redis_set(_INDEX_KEY, idx)


def _append_message_locked(chat_id, sender: str, text: str,
                           mtype: str = None, file_id: str = None,
                           extra: dict = None) -> dict:
    """Append assuming support_lock:<chat_id> is already held.

    Split out so agent_reply can check-then-append atomically under
    the same per-chat lock (double-reply guard, 2026-12-28).
    """
    # "mid" is unique per message: ts is second-resolution, so two
    # customer messages in the same second share a ts and cannot be
    # told apart by reply_to_ts alone (double-reply guard).
    msg = {"from": sender, "text": text, "ts": _now(),
           "mid": uuid.uuid4().hex[:16]}
    if mtype:
        msg["type"] = mtype
    if file_id:
        msg["file_id"] = file_id
    if extra:
        msg.update(extra)
    msgs = load_thread(chat_id, strict=True)
    msgs.append(msg)
    _save_thread(chat_id, msgs)
    return msg, msgs


def append_message(chat_id, sender: str, text: str, mtype: str = None,
                   file_id: str = None, extra: dict = None) -> dict:
    lock = _acquire_lock(f"support_lock:{chat_id}")
    if lock is False or (lock is None and kv_configured()):
        raise RuntimeError("support_lock_unavailable")
    try:
        msg, msgs = _append_message_locked(chat_id, sender, text,
                                           mtype, file_id, extra)
    finally:
        if lock is True:
            redis_delete(f"support_lock:{chat_id}")
    # Keep the agent watcher's lightweight pending index exact
    # (best-effort; never blocks the message).
    from bot_app.services.agent_pending import update_support
    update_support(chat_id, sender, msg["ts"], len(msgs[-_MAX_MSGS:]))
    if sender == "user":
        _touch_index(chat_id, escalated=False)
    else:
        _touch_index(chat_id)
    return msg


def clear_thread(chat_id) -> None:
    """Delete a customer's whole support thread (Bot Update #14).

    The app calls this when the customer leaves the Support Chat: the
    owner wants the history wiped on exit so every visit starts fresh.
    Removes the thread, its index entry and any admin forward-map
    entries pointing at it. Best-effort like everything in this module.
    """
    try:
        redis_delete(_thread_key(chat_id))
    except Exception:
        pass
    from bot_app.services.agent_pending import clear_support
    clear_support(chat_id)
    try:
        idx = _load_index()
        if str(chat_id) in idx:
            del idx[str(chat_id)]
            redis_set(_INDEX_KEY, idx)
    except Exception:
        pass
    try:
        fwd = redis_get(_FWD_KEY)
        if isinstance(fwd, dict):
            kept = {k: v for k, v in fwd.items() if str(v) != str(chat_id)}
            if len(kept) != len(fwd):
                redis_set(_FWD_KEY, kept)
    except Exception:
        pass


# --- owner presence (handover flag) -----------------------------------------

def owner_present() -> bool:
    data = redis_get(_PRESENCE_KEY)
    if not isinstance(data, dict):
        return False
    ts = data.get("ts")
    return isinstance(ts, (int, float)) and (_now() - int(ts)) < _PRESENCE_TTL_S


def owner_present_strict() -> bool:
    """Fail-closed presence for money fast-path: raises when the
    presence store cannot be read in a KV-configured environment
    (redis_get alone returns None on outage = 'absent')."""
    if not kv_configured():
        return owner_present()
    data = redis_get_strict(_PRESENCE_KEY)
    if not isinstance(data, dict):
        return False
    ts = data.get("ts")
    return isinstance(ts, (int, float)) and (_now() - int(ts)) < _PRESENCE_TTL_S


def set_owner_present(present: bool) -> bool:
    redis_set(_PRESENCE_KEY, {"ts": _now()} if present else {"ts": 0})
    return owner_present()


# --- agent typing indicator (Bot Update #24) --------------------------------
# The app shows a Messenger-style "typing…" bubble while the support agent
# composes a reply. The flag is a short-TTL timestamp: the agent sets it
# when it starts working on a thread, refreshes it if composing runs long,
# and clears it when the reply (or an escalation) lands — so a crashed run
# can never leave a customer staring at dots for more than the TTL.

_TYPING_KEY = "support_typing:"  # + chat_id -> {"ts": epoch}
_TYPING_TTL_S = 45


def set_agent_typing(chat_id, typing: bool) -> None:
    key = _TYPING_KEY + str(chat_id)
    if typing:
        redis_set(key, {"ts": _now()})
    else:
        redis_delete(key)


def agent_typing(chat_id) -> bool:
    data = redis_get(_TYPING_KEY + str(chat_id))
    if not isinstance(data, dict):
        return False
    ts = data.get("ts")
    return isinstance(ts, (int, float)) and (_now() - int(ts)) < _TYPING_TTL_S


# --- customer -> admins -------------------------------------------------------

def _presence_markup() -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("🙋 ရောက်ပြီ — Muse ရပ်", callback_data="sup_here"),
        InlineKeyboardButton("🤖 Muse ဆက်ဖြေ", callback_data="sup_away"),
    )
    return markup


def forward_to_admins(chat_id, name: str, text: str) -> None:
    """Forward a customer message to every admin; remember the message
    ids so an admin's Telegram Reply can be routed back to this thread."""
    header = (
        "💬 <b>Support Chat</b>\n"
        f"👤 {html.escape(name or '')} (<code>{chat_id}</code>)\n\n"
        f"{html.escape(text)}"
    )
    fwd = redis_get(_FWD_KEY)
    if not isinstance(fwd, dict):
        fwd = {}
    for aid in ADMIN_CHAT_IDS:
        try:
            res = bot.send_message(aid, header, parse_mode="HTML",
                                   reply_markup=_presence_markup())
            mid = getattr(res, "message_id", None)
            if mid:
                fwd[f"{aid}:{mid}"] = str(chat_id)
        except Exception:
            pass
    # Keep the map bounded (oldest entries drop out first).
    if len(fwd) > _MAX_FWD:
        fwd = dict(list(fwd.items())[-_MAX_FWD:])
    redis_set(_FWD_KEY, fwd)


def customer_say(chat_id, name: str, text: str) -> dict:
    chat_id = str(chat_id)
    msg = append_message(chat_id, "user", text)
    _touch_index(chat_id, name=name)
    try:
        forward_to_admins(chat_id, name, text)
    except Exception:
        pass
    return msg


def customer_say_photo(chat_id, name: str, image_bytes: bytes,
                       caption: str = "") -> dict | None:
    """Customer sends a photo (e.g. an error screenshot) from the app.

    Telegram hosts the image: the photo is forwarded to every admin and
    the Telegram file_id of the first successful send is stored in the
    thread, so the app and the agent can fetch the bytes back through
    the photo proxy endpoints. Returns the thread message, or None when
    the photo reached no admin (nothing is stored then, so the app can
    ask the customer to retry).
    """
    import io

    chat_id = str(chat_id)
    header = (
        "💬 <b>Support Chat</b>\n"
        f"👤 {html.escape(name or '')} (<code>{chat_id}</code>)\n\n"
        "📷 <i>ပုံ ပို့ထားပါတယ်</i>"
    )
    if caption:
        header += f"\n{html.escape(caption)}"
    fwd = redis_get(_FWD_KEY)
    if not isinstance(fwd, dict):
        fwd = {}
    file_id = None
    for aid in ADMIN_CHAT_IDS:
        try:
            bio = io.BytesIO(image_bytes)
            bio.name = "support-photo.jpg"
            res = bot.send_photo(aid, bio, caption=header, parse_mode="HTML",
                                 reply_markup=_presence_markup())
            photos = getattr(res, "photo", None) or []
            if photos and file_id is None:
                file_id = getattr(photos[-1], "file_id", None)
            mid = getattr(res, "message_id", None)
            if mid:
                fwd[f"{aid}:{mid}"] = str(chat_id)
        except Exception:
            pass
    if len(fwd) > _MAX_FWD:
        fwd = dict(list(fwd.items())[-_MAX_FWD:])
    redis_set(_FWD_KEY, fwd)
    if not file_id:
        return None
    msg = append_message(chat_id, "user", caption or "", mtype="photo",
                         file_id=file_id)
    _touch_index(chat_id, name=name)
    return msg


def fetch_photo_bytes(file_id: str) -> bytes | None:
    """Download a support photo back from Telegram (best effort)."""
    if not file_id:
        return None
    try:
        info = bot.get_file(file_id)
        path = getattr(info, "file_path", None)
        if not path:
            return None
        data = bot.download_file(path)
        return bytes(data) if isinstance(data, (bytes, bytearray)) else None
    except Exception:
        return None


# --- admin -> customer --------------------------------------------------------

def admin_reply(admin_chat_id, reply_to_message_id, text: str) -> bool:
    """Route an admin's Telegram Reply back into the customer's thread.

    Returns True when the replied-to message was a support forward.
    """
    fwd = redis_get(_FWD_KEY)
    if not isinstance(fwd, dict):
        return False
    customer = fwd.get(f"{admin_chat_id}:{reply_to_message_id}")
    if not customer:
        return False
    append_message(customer, "admin", text)
    # An admin actively answering counts as being present.
    set_owner_present(True)
    # Support replies deliberately stay OUT of the app inbox: chat
    # back-and-forth would eat its 30-item cap and push out real
    # announcements (owner decision, 2026-11-20). The app detects new
    # support replies straight from the thread for its notification.
    return True


def admin_reply_photo(admin_chat_id, reply_to_message_id, file_id: str,
                      caption: str = "") -> bool:
    """Route an admin's Telegram photo Reply back into the thread."""
    fwd = redis_get(_FWD_KEY)
    if not isinstance(fwd, dict):
        return False
    customer = fwd.get(f"{admin_chat_id}:{reply_to_message_id}")
    if not customer:
        return False
    append_message(customer, "admin", caption or "", mtype="photo",
                   file_id=file_id)
    # An admin actively answering counts as being present.
    set_owner_present(True)
    return True


# --- Muse agent ---------------------------------------------------------------

def agent_reply(chat_id, text: str, reply_to_ts=None,
                reply_to_id=None) -> tuple:
    """Post a reply as the Muse support agent.

    Returns ("ok", msg) | ("owner_present", None) |
    ("already_answered", last_msg).

    Double-reply guard (2026-12-28): the 10 s hook and the 5 min
    backup cron can both read the same pending thread and both
    compose a reply; without a guard both POSTs appended (owner
    screenshot: same answer at 17:25 and 17:26). The check and the
    append now happen atomically under the per-chat support lock:
    a reply is accepted only while the thread's last message is
    still an unanswered customer message, and — when the caller
    passes ``reply_to_id``/``reply_to_ts`` (the customer message
    it is answering) — only if no earlier agent reply already
    carries that id/ts. The losing caller gets
    "already_answered" and must not retry.
    """
    if owner_present():
        return "owner_present", None
    chat_id = str(chat_id)
    try:
        reply_to_ts = int(reply_to_ts) if reply_to_ts else None
    except (TypeError, ValueError):
        reply_to_ts = None
    lock = _acquire_lock(f"support_lock:{chat_id}")
    if lock is False or (lock is None and kv_configured()):
        # Fail closed (audit 2026-12-28): proceeding unlocked under
        # contention is exactly how hook+backup double-replied.
        # Caller gets 503 and retries; the customer msg stays pending.
        return "lock_unavailable", None
    try:
        try:
            msgs = load_thread(chat_id, strict=True)
        except KvUnavailableError:
            return "lock_unavailable", None
        if not msgs or msgs[-1].get("from") != "user":
            return "already_answered", (msgs[-1] if msgs else None)
        # Stale target: the customer sent ANOTHER message after the
        # one this reply answers. Appending now would bury that
        # newer message (thread would look answered). Refuse so the
        # agent re-reads and answers the latest, covering both.
        if reply_to_id and msgs[-1].get("mid") != reply_to_id:
            return "already_answered", msgs[-1]
        if reply_to_ts and not reply_to_id \
                and msgs[-1].get("ts") != reply_to_ts:
            return "already_answered", msgs[-1]
        if reply_to_id and any(
                m.get("from") == "Muse"
                and m.get("reply_to_id") == reply_to_id for m in msgs):
            return "already_answered", msgs[-1]
        if reply_to_ts and not reply_to_id and any(
                m.get("from") == "Muse"
                and m.get("reply_to_ts") == reply_to_ts for m in msgs):
            return "already_answered", msgs[-1]
        target_ts = reply_to_ts or msgs[-1].get("ts")
        extra = {}
        if target_ts:
            extra["reply_to_ts"] = target_ts
        target_id = reply_to_id or msgs[-1].get("mid")
        if target_id:
            extra["reply_to_id"] = target_id
        msg, msgs = _append_message_locked(
            chat_id, "Muse", text, extra=extra or None)
    finally:
        if lock is True:
            redis_delete(f"support_lock:{chat_id}")
    from bot_app.services.agent_pending import update_support
    update_support(chat_id, "Muse", msg["ts"], len(msgs[-_MAX_MSGS:]))
    _touch_index(chat_id)
    set_agent_typing(chat_id, False)
    # No inbox push here either — see admin_reply (30-item inbox cap).
    note = (
        "🤖 <b>H&E Agent ဖြေပြီး</b>\n"
        f"👤 Customer: <code>{chat_id}</code>\n\n"
        f"{html.escape(text)}"
    )
    for aid in ADMIN_CHAT_IDS:
        try:
            bot.send_message(aid, note, parse_mode="HTML")
        except Exception:
            pass
    return "ok", msg


def escalate(chat_id, summary: str) -> bool:
    """Hand a thread to the owner unanswered (money/complaint cases).

    Returns True when this call alerted (or the thread was already
    escalated), False when the dedupe lock/store was unavailable —
    the caller must retry rather than assume the owner was told.
    Dedupe check+set is atomic under the index lock (audit
    2026-12-28: it used to run outside the lock, so hook+backup
    both passed the check and both alerted). A new customer message
    resets the flag, so a genuinely new escalation still goes through.
    """
    chat_id = str(chat_id)
    set_agent_typing(chat_id, False)
    lock = _acquire_lock("support_index_lock")
    if lock is False or (lock is None and kv_configured()):
        return False
    try:
        try:
            idx = _load_index(strict=True)
        except KvUnavailableError:
            return False
        if (idx.get(chat_id) or {}).get("escalated"):
            return True
        entry = idx.get(chat_id) or {}
        entry["updated"] = _now()
        entry["escalated"] = True
        idx[chat_id] = entry
        redis_set(_INDEX_KEY, idx)
    finally:
        if lock is True:
            redis_delete("support_index_lock")
    note = (
        "🚨 <b>Support Escalation</b>\n"
        f"👤 Customer: <code>{chat_id}</code>\n\n"
        f"{html.escape(summary)}"
    )
    for aid in ADMIN_CHAT_IDS:
        try:
            bot.send_message(aid, note, parse_mode="HTML")
        except Exception:
            pass
    return True


def pending_threads() -> list:
    """Threads whose last message is an unanswered customer message."""
    idx = _load_index()
    out = []
    for cid, meta in idx.items():
        msgs = load_thread(cid)
        if not msgs or msgs[-1].get("from") != "user":
            continue
        out.append({
            "chat_id": cid,
            "name": (meta or {}).get("name", ""),
            "updated": (meta or {}).get("updated"),
            "escalated": bool((meta or {}).get("escalated")),
            "messages": msgs,
        })
    out.sort(key=lambda t: t.get("updated") or 0)
    return out
