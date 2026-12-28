"""Slips storage and payment verification queue service."""

import hashlib
import logging
import json
import os
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta

from bot_app.timeutil import myanmar_now

from bot_app.extensions import bot
from bot_app.services.billing import update_user_balance
from bot_app.storage.kv import (KvUnavailableError, blob_lock,
    clear_kv_cache, kv_configured, redis_delete, redis_delete_if_value,
    redis_get, redis_get_strict, redis_set, redis_set_nx)
from bot_app.storage.paths import AUDIT_LOGS_FILE, SLIPS_FILE

logger = logging.getLogger(__name__)


def load_all_slips(strict=False) -> dict:
    """All slips. ``strict=True`` (writers) raises RuntimeError on a
    KV outage in production instead of reading {}/stale file data
    and writing it back over the real blob (audit 2026-12-28)."""
    if strict and kv_configured():
        clear_kv_cache("admin_slips_data")
        try:
            data = redis_get_strict("admin_slips_data")
        except KvUnavailableError as exc:
            raise RuntimeError("slips_unavailable") from exc
        return data if isinstance(data, dict) else {}
    data = redis_get("admin_slips_data")
    if data is not None and isinstance(data, dict):
        return data
    if os.path.exists(SLIPS_FILE):
        try:
            with open(SLIPS_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_all_slips(slips: dict) -> bool:
    """Persist slips; True only when the authoritative store took it.

    Callers moving money MUST check this: crediting first and then
    silently failing to mark APPROVED left the slip PENDING for a
    second credit (duplicate-credit audit, 2026-12-24).
    """
    redis_ok = bool(redis_set("admin_slips_data", slips))
    # Keep the agent watcher's lightweight pending index exact
    # (best-effort; never blocks the slip save).
    from bot_app.services.agent_pending import update_slips
    update_slips(slips)
    file_ok = False
    try:
        with open(SLIPS_FILE, "w") as f:
            json.dump(slips, f, indent=2)
        file_ok = True
    except Exception:
        pass
    clear_kv_cache("admin_slips_data")
    return redis_ok if kv_configured() else (redis_ok or file_ok)


@contextmanager
def _slips_blob_lock():
    """Serialise whole-blob slip read-modify-writes (record vs review).

    Two concurrent submissions (or a submission racing an approval)
    each loaded the whole blob and the later save wiped the other's
    record. Token-owned, retries ~5 s, fail-closed in production.
    """
    token = uuid.uuid4().hex
    lock = None
    for attempt in range(51):
        try:
            lock = redis_set_nx("slips_blob_lock", 30, value=token)
        except TypeError:
            lock = redis_set_nx("slips_blob_lock", 30)
        if lock is not False:
            break
        if attempt < 50:
            time.sleep(0.1)
    if lock is False or (lock is None and kv_configured()):
        raise RuntimeError("slips_unavailable")
    try:
        yield
    finally:
        if lock is True:
            try:
                redis_delete_if_value("slips_blob_lock", token)
            except Exception:
                pass


def _persist_slip(slip: dict) -> bool:
    """Write ONE slip record into a freshly loaded blob under the blob
    lock, so a review can never wipe a slip recorded while it ran."""
    try:
        with _slips_blob_lock():
            slips = load_all_slips(strict=True)
            slips[str(slip.get("id"))] = slip
            return save_all_slips(slips)
    except RuntimeError:
        return False


# Bot Update #33: duplicate-slip guard. A customer re-submitting the
# same receipt while the first copy is still PENDING used to create a
# brand-new pending slip (and a fresh admin alert) every time —
# duplicate detection only ran at agent-review time (2026-12-12: one
# 3,000 Ks KBZ slip submitted four times, four pending records).
# Intakes now ask find_pending_duplicate() BEFORE alerting admins, and
# record_slip() itself refuses a second pending record as a race
# backstop. The customer is told immediately that the slip they
# already sent is being checked.
DUPLICATE_PENDING_MESSAGE = (
    "တင်ပြီးသား စလစ် စစ်ဆေးနေဆဲပါ ခင်ဗျာ၊ ထပ်တင်စရာမလိုပါ။ "
    "စစ်ဆေးပြီးတာနဲ့ Wallet ထဲ ထည့်ပေးပါမယ် ခင်ဗျာ။"
)
DUPLICATE_AMOUNT_WINDOW_MINUTES = 15


def _same_transaction(tx_ref_full: str, tx_ref: str, slip: dict) -> bool:
    """True when the incoming OCR reference is the stored slip's payment.

    Full references decide when both sides have one (audit M5: two
    different payments can share their last six digits). Otherwise the
    last-6 decides — app / Mini App slips never store a full reference,
    and this check only ever compares against the SAME customer's
    pending slip, so a last-6 match means the same receipt sent again.
    """
    stored_full = (slip.get("extracted_tx_ref") or "").strip()
    if tx_ref_full and stored_full:
        return tx_ref_full == stored_full
    stored_last6 = (slip.get("extracted_tx_id") or "").strip()
    return bool(tx_ref) and tx_ref == stored_last6


def slip_image_hash(image_bytes) -> str:
    """SHA-256 of the slip photo bytes ("" when no bytes).

    Duplicate detection used to rely on the OCR transaction reference
    alone — when OCR read no reference, the same receipt photo could
    be re-submitted (even by another customer) and nothing flagged
    it. The hash catches a byte-identical re-upload on every intake
    (Bot photo download / App base64 / Mini App file upload). A
    re-screenshot or re-compressed copy hashes differently, so this
    complements — never replaces — the transaction checks.
    """
    if not image_bytes:
        return ""
    try:
        return hashlib.sha256(bytes(image_bytes)).hexdigest()
    except Exception:
        return ""


def find_pending_duplicate(chat_id, amount, tx_ref_full="", tx_ref="",
                           image_hash="") -> dict | None:
    """Bot Update #33: the customer's still-PENDING slip that makes a
    new submission a duplicate, or ``None``.

    A submission is a duplicate when the same customer already has a
    PENDING slip that is either the same payment (same transaction
    reference, any age — it is still being checked) or the same amount
    submitted within the last ``DUPLICATE_AMOUNT_WINDOW_MINUTES``
    minutes (the re-tap / re-send case OCR read no reference from).
    Once that slip is approved or rejected, new submissions flow
    normally again, so a genuine second payment is only ever delayed
    until the first one is reviewed. Admins are exempt so the owner
    can test freely.
    """
    from bot_app.config import ADMIN_CHAT_IDS

    if str(chat_id) in [str(aid) for aid in ADMIN_CHAT_IDS]:
        return None
    tx_ref_full = (tx_ref_full or "").strip()
    tx_ref = (tx_ref or "").strip()
    image_hash = (image_hash or "").strip()
    now = myanmar_now()
    for slip in load_all_slips().values():
        if str(slip.get("chat_id")) != str(chat_id):
            continue
        if str(slip.get("status", "")).upper() != "PENDING":
            continue
        if _same_transaction(tx_ref_full, tx_ref, slip):
            return slip
        # Same photo bytes re-sent while still PENDING — duplicate
        # even when OCR read no transaction reference at all.
        if image_hash and (slip.get("image_hash") or "") == image_hash:
            return slip
        if int(slip.get("amount", 0) or 0) != int(amount or 0):
            continue
        try:
            created = datetime.strptime(
                str(slip.get("created_at") or ""), "%Y-%m-%d %H:%M:%S"
            )
        except ValueError:
            # Age unreadable, but the slip IS pending — still being
            # checked, so the duplicate reply stays truthful.
            return slip
        if now - created <= timedelta(minutes=DUPLICATE_AMOUNT_WINDOW_MINUTES):
            return slip
    return None


def generate_unique_slip_id(existing_ids=None, tx_ref_full="", tx_ref="") -> str:
    """A Top-Up ID no stored slip already uses (owner 2026-12-22).

    ``TP-`` + transaction last 7 digits when OCR read a reference,
    with a ``-2``, ``-3`` … suffix when that ID is already taken;
    ``TP-`` + 7 random alphanumerics when there is no reference.
    """
    from bot_app.services.ids import unique_topup_id
    taken = set(existing_ids) if existing_ids is not None else set(load_all_slips())
    return unique_topup_id(taken, tx_ref_full=tx_ref_full, tx_ref=tx_ref)


def find_duplicate_transaction(tx_ref_full="", tx_ref="", exclude_slip_id=None,
                               statuses=("PENDING", "APPROVED")) -> dict | None:
    """An existing slip (any customer) for the same payment, or ``None``.

    Same transaction reference — full reference when both sides have
    one, last-6 otherwise (see ``_same_transaction``) — on a slip in
    one of ``statuses``. Used to flag a re-used receipt at record time
    and to block a second credit at review time: one bank transaction
    must only ever credit one wallet once, whoever submits it. A
    REJECTED original does not count, so a customer whose slip was
    rejected (blurry photo, wrong amount picked) can legitimately
    submit the same receipt again.
    """
    tx_ref_full = (tx_ref_full or "").strip()
    tx_ref = (tx_ref or "").strip()
    if not tx_ref_full and not tx_ref:
        return None
    wanted = {str(s).upper() for s in statuses}
    for slip in load_all_slips().values():
        if exclude_slip_id is not None and str(slip.get("id")) == str(exclude_slip_id):
            continue
        if str(slip.get("status", "")).upper() not in wanted:
            continue
        if _same_transaction(tx_ref_full, tx_ref, slip):
            return slip
    return None


def find_duplicate_image(image_hash="", exclude_slip_id=None,
                         statuses=("PENDING", "APPROVED")) -> dict | None:
    """An existing slip (any customer) with the SAME photo bytes.

    The image-hash twin of find_duplicate_transaction: catches a
    re-used receipt photo when OCR read no transaction reference.
    A REJECTED original does not count (legitimate resubmission).
    """
    image_hash = (image_hash or "").strip()
    if not image_hash:
        return None
    wanted = {str(s).upper() for s in statuses}
    for slip in load_all_slips().values():
        if exclude_slip_id is not None and str(slip.get("id")) == str(exclude_slip_id):
            continue
        if str(slip.get("status", "")).upper() not in wanted:
            continue
        if (slip.get("image_hash") or "") == image_hash:
            return slip
    return None


def record_slip(*args, **kwargs) -> dict:
    with _slips_blob_lock():
        return _record_slip_locked(*args, **kwargs)


def _record_slip_locked(
    slip_id: str,
    chat_id: int | str,
    amount: int,
    username: str = "",
    image_url: str = "",
    file_id: str = "",
    extracted_tx_id: str = "",
    admin_messages: list | None = None,
    admin_caption: str = "",
    method: str = "KBZ",
    ocr_amount: int | None = None,
    selected_amount: int | None = None,
    unverified_photo: bool = False,
    extracted_tx_ref: str = "",
    image_hash: str = "",
    ocr_receiver_ok: bool = False,
    ocr_datetime: str | None = None,
    ocr_brand: str = "",
) -> dict:
    slips = load_all_slips(strict=True)
    # No ID supplied: mint TP-<tx last 7> (random TP- fallback).
    if not str(slip_id or "").strip():
        slip_id = generate_unique_slip_id(
            slips.keys(), tx_ref_full=extracted_tx_ref, tx_ref=extracted_tx_id)
    slip_id_changed = False
    # Audit C2: never overwrite a slip that is already decided. A reused
    # slip photo (same #<tx-last-6> id) used to wipe the original APPROVED
    # record and re-queue it as PENDING for a second credit. Return the
    # existing record UNCHANGED, flagged on the returned dict only, so
    # the caller can tell the customer the slip was already processed.
    # A still-PENDING record keeps the old overwrite behaviour (a
    # resubmission updates the queued slip) — but only for the SAME
    # customer: a pending ID belonging to someone else is an ID
    # collision, so this slip is recorded under a fresh unique ID
    # (flagged ``slip_id_changed``) instead of wiping theirs.
    existing = slips.get(str(slip_id))
    if existing is not None and str(existing.get("chat_id")) != str(chat_id):
        # TP-<tx last 7> collision with ANOTHER customer's slip (or a
        # re-used receipt): record under the -2 suffixed ID instead of
        # wiping / shadowing theirs, whatever its status. The
        # duplicate-transaction flag below still marks a re-used
        # receipt and review refuses a second credit.
        slip_id = generate_unique_slip_id(
            slips.keys(), tx_ref_full=extracted_tx_ref, tx_ref=extracted_tx_id)
        slip_id_changed = True
        existing = None
    if existing is not None and str(existing.get("status", "")).upper() != "PENDING":
        duplicate = dict(existing)
        duplicate["duplicate_of_existing"] = True
        return duplicate
    # Bot Update #33 backstop: a NEW slip id that duplicates the same
    # customer's still-PENDING slip is not recorded — the intakes check
    # first and reply before alerting admins; this catches intake
    # races (double-tap, bot + app at once). A still-PENDING record
    # under the SAME id keeps the overwrite behaviour above, so it is
    # excluded here. The existing pending record is returned unchanged,
    # flagged on the returned dict only.
    if existing is None:
        pending_dup = find_pending_duplicate(
            chat_id, amount,
            tx_ref_full=extracted_tx_ref, tx_ref=extracted_tx_id,
            image_hash=image_hash,
        )
        if pending_dup is not None:
            duplicate = dict(pending_dup)
            duplicate["duplicate_pending"] = True
            return duplicate
    # Duplicate-transaction flag: the same payment already sits on a
    # PENDING/APPROVED slip (possibly another customer's — a re-used
    # receipt). The slip is still recorded so an admin can see and
    # reject it, but it is flagged here and review_slip refuses to
    # credit it if the original was already approved.
    tx_duplicate_of = find_duplicate_transaction(
        tx_ref_full=extracted_tx_ref, tx_ref=extracted_tx_id,
        exclude_slip_id=str(slip_id),
    )
    # Same-photo flag: byte-identical receipt already on a
    # PENDING/APPROVED slip (any customer). Recorded + flagged like
    # the tx duplicate; review refuses a second credit when the
    # original photo was already approved.
    image_duplicate_of = find_duplicate_image(
        image_hash=image_hash, exclude_slip_id=str(slip_id),
    )
    now = myanmar_now()
    slip_record = {
        "id": str(slip_id),
        "chat_id": str(chat_id),
        "amount": int(amount),
        "username": username or "Unknown",
        "image_url": image_url,
        "file_id": file_id,
        "extracted_tx_id": extracted_tx_id,
        # Audit M5: the FULL transaction reference when OCR read one
        # (``extracted_tx_id`` holds only the last 6 digits, for display
        # and slip-id use). Duplicate detection counts by this value.
        "extracted_tx_ref": extracted_tx_ref or "",
        # Bot Update #20: the amount OCR read off the slip photo and the
        # amount the customer originally selected, kept for audit whenever
        # intake auto-filled the recorded amount from the slip itself.
        "ocr_amount": ocr_amount,
        "selected_amount": selected_amount,
        # Bot Update #21: True when the customer overrode the slip-photo
        # gate ("this IS a real slip") — OCR could not verify the photo,
        # so a human must check it before approving.
        "unverified_photo": bool(unverified_photo),
        # Hybrid fast-path facts (2026-12-28): receiver/date/brand as
        # read by OCR at intake. Defaults fail closed for old records.
        "ocr_receiver_ok": bool(ocr_receiver_ok),
        "ocr_datetime": ocr_datetime or None,
        "ocr_brand": str(ocr_brand or "").upper(),
        "method": str(method or "KBZ").upper(),
        "status": "PENDING",  # PENDING, APPROVED, REJECTED
        "reviewed_by": None,
        "reviewed_at": None,
        "review_reason": None,
        "created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        # Telegram notifications sent to admin chats for this slip
        # ([{"chat_id": ..., "message_id": ...}]) plus the original caption,
        # so a dashboard-side review can edit those messages too.
        "admin_messages": _merge_admin_messages(
            (existing or {}).get("admin_messages"), admin_messages),
        "admin_caption": admin_caption,
        "tx_duplicate": tx_duplicate_of is not None,
        "image_hash": (image_hash or "").strip(),
        "image_duplicate": image_duplicate_of is not None,
        "duplicate_of_slip_id": (
            str(tx_duplicate_of.get("id")) if tx_duplicate_of
            else (str(image_duplicate_of.get("id"))
                  if image_duplicate_of else None)
        ),
    }
    slips[str(slip_id)] = slip_record
    save_all_slips(slips)
    if slip_id_changed:
        returned = dict(slip_record)
        returned["slip_id_changed"] = True
        return returned
    return slip_record


def get_lifetime_topups_by_user() -> dict:
    """Map ``chat_id`` -> total APPROVED top-up amount (lifetime real money paid in).

    Sums the ``amount`` of every slip whose status is ``APPROVED``; PENDING and
    REJECTED slips do not count. This is the customer's lifetime "Total Spent"
    figure — real bank/wallet top-ups only, not admin manual credits or promo
    redeem codes, which are separate wallet adjustments.
    """
    totals: dict[str, int] = {}
    for slip in load_all_slips().values():
        if slip.get("status") == "APPROVED":
            uid = str(slip.get("chat_id"))
            totals[uid] = totals.get(uid, 0) + int(slip.get("amount", 0) or 0)
    return totals


def get_slips_list(status: str | None = None) -> list:
    slips = load_all_slips()
    result = list(slips.values())
    if status:
        target_status = status.upper()
        result = [s for s in result if s.get("status") == target_status]
    # Sort newest first
    result.sort(key=lambda s: s.get("created_at", ""), reverse=True)
    return result


def get_slip_by_id(slip_id: str) -> dict | None:
    slips = load_all_slips()
    return slips.get(str(slip_id))


def _tx_duplicate_key(slip: dict) -> str:
    """Key duplicate detection counts by (audit M5).

    The full extracted reference when the slip has one; the last-6 id
    only for older records (app/Mini App slips) that never stored a
    full reference.
    """
    full = (slip.get("extracted_tx_ref") or "").strip()
    if full:
        return full
    return (slip.get("extracted_tx_id") or "").strip()


def pending_slips_for_agent() -> list:
    """PENDING slips enriched for the auto-review agent (Bot Update #19).

    ``tx_duplicate`` is computed across ALL recorded slips (any status):
    a transaction reference that appears on more than one slip means a
    re-used slip — the most common top-up fraud — even when the first
    copy was rejected. Counted by the FULL reference (audit M5), so two
    different payments that merely share their last six digits are not
    flagged. Oldest first, so the agent works the queue in arrival
    order.
    """
    slips = load_all_slips()
    tx_counts: dict = {}
    image_counts: dict = {}
    for s in slips.values():
        key = _tx_duplicate_key(s)
        if key:
            tx_counts[key] = tx_counts.get(key, 0) + 1
        img = (s.get("image_hash") or "").strip()
        if img:
            image_counts[img] = image_counts.get(img, 0) + 1
    out = []
    for s in reversed(get_slips_list("PENDING")):
        tx = (s.get("extracted_tx_id") or "").strip()
        out.append({
            "id": s.get("id"),
            "chat_id": s.get("chat_id"),
            "username": s.get("username"),
            "amount": s.get("amount"),
            "method": s.get("method"),
            "file_id": s.get("file_id"),
            "image_url": s.get("image_url"),
            "extracted_tx_id": tx,
            "extracted_tx_ref": (s.get("extracted_tx_ref") or "").strip(),
            "ocr_amount": s.get("ocr_amount"),
            "selected_amount": s.get("selected_amount"),
            "unverified_photo": bool(s.get("unverified_photo")),
            "ocr_receiver_ok": bool(s.get("ocr_receiver_ok")),
            "ocr_datetime": s.get("ocr_datetime"),
            "ocr_brand": s.get("ocr_brand") or "",
            "tx_duplicate": bool(_tx_duplicate_key(s)) and tx_counts.get(_tx_duplicate_key(s), 0) > 1,
            # Same photo bytes on another slip — agent must not
            # auto-approve (duplicate check fails), owner decides.
            "image_duplicate": bool((s.get("image_hash") or "").strip())
            and image_counts.get((s.get("image_hash") or "").strip(), 0) > 1,
            "created_at": s.get("created_at"),
        })
    return out


def load_audit_logs() -> list:
    logs = redis_get("admin_audit_logs")
    if logs is not None and isinstance(logs, list):
        return logs
    if os.path.exists(AUDIT_LOGS_FILE):
        try:
            with open(AUDIT_LOGS_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return []


def record_audit_log(admin_id: str | int, action: str, target_type: str, target_id: str, details: dict | None = None):
    try:
        with blob_lock("admin_audit_logs"):
            _record_audit_log_locked(admin_id, action, target_type,
                                     target_id, details)
    except Exception:
        pass


def _record_audit_log_locked(admin_id, action, target_type, target_id,
                             details=None):
    try:
        if kv_configured():
            clear_kv_cache("admin_audit_logs")
            logs = redis_get_strict("admin_audit_logs") or []
        else:
            logs = redis_get("admin_audit_logs") or []
        if not logs and os.path.exists(AUDIT_LOGS_FILE):
            with open(AUDIT_LOGS_FILE, "r") as f:
                logs = json.load(f)
        now = myanmar_now()
        log_entry = {
            "admin_id": str(admin_id),
            "action": action,
            "target_type": target_type,
            "target_id": str(target_id),
            "details": details or {},
            "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
        }
        logs.append(log_entry)
        # Cap the blob at the newest 500 entries: it had grown to
        # 1.19 MB (measured 2026-12-27) and every admin action /
        # customer-detail view re-downloads it whole (Supabase
        # egress). Older entries drop off; the display only ever
        # shows recent audit history per customer.
        logs = logs[-500:]
        redis_set("admin_audit_logs", logs)
        with open(AUDIT_LOGS_FILE, "w") as f:
            json.dump(logs, f, indent=2)
    except Exception:
        pass


def _merge_admin_messages(old, new):
    merged, seen = [], set()
    for entry in list(old or []) + list(new or []):
        if not isinstance(entry, dict):
            continue
        key = (str(entry.get("chat_id")), str(entry.get("message_id")))
        if key in seen or entry.get("message_id") is None:
            continue
        seen.add(key); merged.append(entry)
    return merged


def _edit_admin_message(entry, caption, badge, slip_id="", reply_markup=None):
    """Edit one admin alert; log failures and always try removing buttons."""
    text = f"{caption}\n\n{badge}" if caption and badge else (caption or badge)
    chat_id, message_id = entry.get("chat_id"), entry.get("message_id")
    try:
        bot.edit_message_caption(chat_id=chat_id, message_id=message_id,
            caption=text, parse_mode="HTML", reply_markup=reply_markup)
        return True
    except Exception as exc:
        logger.warning("slip admin caption edit failed slip=%s chat=%s message=%s error=%r",
                       slip_id, chat_id, message_id, exc)
    try:
        bot.edit_message_text(chat_id=chat_id, message_id=message_id,
            text=text, parse_mode="HTML", reply_markup=reply_markup)
        return True
    except Exception as exc:
        logger.warning("slip admin text edit failed slip=%s chat=%s message=%s error=%r",
                       slip_id, chat_id, message_id, exc)
    if reply_markup is None:
        try:
            bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id,
                                          reply_markup=None)
            return True
        except Exception as exc:
            logger.warning("slip admin markup removal failed slip=%s chat=%s message=%s error=%r",
                           slip_id, chat_id, message_id, exc)
    return False


def retire_admin_alerts(admin_messages, caption, badge, slip_id=""):
    """Neutralise just-sent alerts that record_slip did not attach to a slip
    (duplicate race / already-decided), so no stale Approve button remains."""
    for entry in admin_messages or []:
        _edit_admin_message(entry, entry.get("caption") or caption, badge,
                            slip_id=slip_id, reply_markup=None)


def rewrite_admin_alerts(admin_messages, caption, reply_markup, slip_id=""):
    for entry in admin_messages or []:
        _edit_admin_message(entry, caption, "", slip_id=slip_id,
                            reply_markup=reply_markup)


def update_slip_admin_alert(slip_id, admin_messages, admin_caption):
    """Persist corrected alert ids/caption after a slip-id collision rename."""
    with _slips_blob_lock():
        slips = load_all_slips(strict=True); slip = slips.get(str(slip_id))
        if not slip:
            logger.warning("slip admin alert update missing slip=%s", slip_id)
            return False
        slip["admin_messages"] = _merge_admin_messages(
            slip.get("admin_messages"), admin_messages)
        slip["admin_caption"] = admin_caption
        return save_all_slips(slips)


def _sync_admin_messages(slip: dict, badge: str):
    """Append verdict badge and drop buttons on every stored admin alert."""
    caption = slip.get("admin_caption") or ""
    messages = slip.get("admin_messages") or []
    if not messages:
        logger.warning("slip admin sync has no stored messages slip=%s", slip.get("id"))
    for entry in messages:
        _edit_admin_message(entry, entry.get("caption") or caption, badge,
                            slip_id=slip.get("id", ""), reply_markup=None)


def _alert_uncredited_slip(slip: dict) -> None:
    from bot_app.config import ADMIN_CHAT_IDS
    text = (
        "🚨 <b>Slip APPROVED ဖြစ်ပြီး ငွေ မဝင်သေးပါ</b>\n\n"
        f"🧾 Top-Up ID: <code>{slip.get('id')}</code>\n"
        f"👤 Customer ID: <code>{slip.get('chat_id')}</code>\n"
        f"💵 ပမာဏ: <b>{int(slip.get('amount') or 0):,} MMK</b>\n\n"
        "Wallet credit မအောင်မြင်ဘဲ Slip က APPROVED အဖြစ် ကျန်နေပါသည် — "
        "Customer wallet ကို စစ်ပြီး ကိုယ်တိုင် ထည့်ပေးပါ / ပြင်ပေးပါခင်ဗျာ။"
    )
    for aid in ADMIN_CHAT_IDS:
        try:
            bot.send_message(aid, text, parse_mode="HTML")
        except Exception:
            pass


def scan_uncredited_approved_slips() -> dict:
    """Daily recovery scan: APPROVED slips with credited=False.

    These are claim-first approvals whose wallet credit failed and
    whose rollback also failed (or the process died mid-credit).
    They never auto re-credit (double-money risk if the credit
    actually landed); admins are alerted each daily run until the
    slip is fixed by hand. Legacy slips without the field are
    assumed credited.
    """
    stuck = [slip for slip in load_all_slips().values()
             if str(slip.get("status", "")).upper() == "APPROVED"
             and slip.get("credited") is False]
    for slip in stuck:
        _alert_uncredited_slip(slip)
    return {"uncredited": len(stuck),
            "slip_ids": [str(slip.get("id")) for slip in stuck]}


def review_slip(slip_id: str, action: str, reviewed_by: str | int = "Admin", reason: str = "") -> dict:
    """Review one slip (APPROVE or REJECT) — the single choke point for
    the dashboard, the Telegram approve button and the auto-review agent.

    Audit C3 / H9: the whole review runs under a per-slip
    ``slip_review_lock:{slip_id}`` (TTL 60s) so two admins (or two
    copies of the same admin alert) can never approve the same slip
    twice. Lock semantics (shared contract): ``False`` → a review is
    already in progress (409); ``None`` with KV configured → the lock
    service is down, fail closed (503); ``None`` without KV (dev/tests)
    → proceed. The lock is released in ``finally`` only when acquired.

    Audit C3: APPROVE credits the wallet FIRST and only marks the slip
    APPROVED after the credit returns successfully. Crediting used to
    happen after the APPROVED save (and wallet failures were swallowed),
    so a Redis outage left a slip permanently APPROVED with the money
    never arriving and no way to re-approve. If the credit raises
    ``RuntimeError("wallet_unavailable")`` the slip stays PENDING.
    """
    lock_key = f"slip_review_lock:{slip_id}"
    lock = redis_set_nx(lock_key, 60)
    if lock is False:
        return {"success": False, "error": "review_in_progress", "code": 409}
    if lock is None and kv_configured():
        return {"success": False, "error": "service_unavailable", "code": 503}
    acquired = lock is True
    # Per-transaction lock on APPROVE: two DIFFERENT slips carrying the
    # same payment hold different per-slip locks, so without this both
    # could pass the duplicate-credit check before either is marked
    # APPROVED and credit twice. Same lock semantics as above.
    tx_lock_key = None
    tx_acquired = False
    try:
        if str(action).upper() == "APPROVE":
            peek = load_all_slips().get(str(slip_id)) or {}
            tx_key = _tx_duplicate_key(peek)
            # Same-photo slips with no OCR reference need the same
            # mutual exclusion, keyed by the image hash.
            img_key = (peek.get("image_hash") or "").strip()
            if tx_key or img_key:
                tx_lock_key = (f"slip_tx_lock:{tx_key}" if tx_key
                               else f"slip_img_lock:{img_key}")
                tx_lock = redis_set_nx(tx_lock_key, 60)
                if tx_lock is False:
                    return {"success": False, "error": "review_in_progress",
                            "code": 409}
                if tx_lock is None and kv_configured():
                    return {"success": False, "error": "service_unavailable",
                            "code": 503}
                tx_acquired = tx_lock is True
        try:
            return _review_slip_locked(slip_id, action, reviewed_by, reason)
        except RuntimeError:
            return {"success": False, "error": "service_unavailable",
                    "code": 503}
    finally:
        if tx_acquired and tx_lock_key:
            redis_delete(tx_lock_key)
        if acquired:
            redis_delete(lock_key)


def _review_slip_locked(slip_id: str, action: str, reviewed_by: str | int = "Admin", reason: str = "") -> dict:
    slips = load_all_slips(strict=True)
    slip = slips.get(str(slip_id))
    if not slip:
        return {"success": False, "error": "Slip not found", "code": 404}

    current_status = slip.get("status", "PENDING")
    if current_status != "PENDING":
        return {
            "success": False,
            "error": f"Slip is already {current_status}",
            "status": current_status,
            "code": 400,
        }

    action_upper = action.upper()
    now = myanmar_now()
    chat_id = slip.get("chat_id")
    amount = slip.get("amount", 0)

    if action_upper == "APPROVE":
        # 0. Duplicate-credit guard: the same bank transaction must
        # never credit twice. If another slip carrying this payment
        # (full tx reference, last-6 fallback) is already APPROVED —
        # whoever submitted it — refuse and leave this slip PENDING
        # for the admin to reject. Approving the FIRST copy while a
        # duplicate is still PENDING is fine; the second copy is the
        # one blocked here.
        already_approved = find_duplicate_transaction(
            tx_ref_full=slip.get("extracted_tx_ref") or "",
            tx_ref=slip.get("extracted_tx_id") or "",
            exclude_slip_id=str(slip_id),
            statuses=("APPROVED",),
        )
        if already_approved is not None:
            return {
                "success": False,
                "error": "duplicate_transaction",
                "message": (
                    "ဒီ Transaction ကို အရင် Approve လုပ်ပြီး ငွေထည့်ပြီးသား "
                    f"ဖြစ်ပါတယ် (Slip {already_approved.get('id')}) — "
                    "နှစ်ခါ ငွေမထည့်ပါ။ ဒီ Slip ကို Reject လုပ်ပေးပါ။"
                ),
                "duplicate_of_slip_id": str(already_approved.get("id")),
                "code": 409,
            }
        # 0b. Same-photo guard: the identical receipt photo already
        # approved (whoever submitted it) must never credit twice —
        # this is the case OCR read no transaction reference from.
        approved_image = find_duplicate_image(
            image_hash=slip.get("image_hash") or "",
            exclude_slip_id=str(slip_id),
            statuses=("APPROVED",),
        )
        if approved_image is not None:
            return {
                "success": False,
                "error": "duplicate_image",
                "message": (
                    "ဒီပြေစာပုံကို အရင် Approve လုပ်ပြီး ငွေထည့်ပြီးသား "
                    f"ဖြစ်ပါတယ် (Slip {approved_image.get('id')}) — "
                    "နှစ်ခါ ငွေမထည့်ပါ။ ဒီ Slip ကို Reject လုပ်ပေးပါ။"
                ),
                "duplicate_of_slip_id": str(approved_image.get("id")),
                "code": 409,
            }
        # 1. CLAIM first: mark APPROVED (credited=False) and persist,
        # checking the save actually landed. Crediting first meant a
        # failed APPROVED save left the slip PENDING and a re-approve
        # credited twice. Now a crash/failure after the claim can at
        # worst leave an APPROVED-but-uncredited slip (visible via
        # credited=False, never auto re-credited) — never double money.
        slip["status"] = "APPROVED"
        slip["credited"] = False
        slip["reviewed_by"] = str(reviewed_by)
        slip["reviewed_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
        slip["review_reason"] = reason or "Payment approved"
        if not _persist_slip(slip):
            slip["status"] = "PENDING"
            return {"success": False, "error": "service_unavailable", "code": 503}

        # 2. Credit the wallet. On failure roll the claim back to
        # PENDING so it can be reviewed again once the wallet is back.
        try:
            new_balance, _ = update_user_balance(chat_id, amount)
        except Exception:
            slip["status"] = "PENDING"
            slip["credited"] = False
            if not _persist_slip(slip):
                # Claim rollback failed: slip stays APPROVED +
                # credited=False in the store. Alert admins NOW and
                # let the daily scan keep surfacing it — previously
                # this was silent and the customer never got money
                # (audit 2026-12-28).
                slip["status"] = "APPROVED"
                _alert_uncredited_slip(slip)
            return {"success": False, "error": "wallet_unavailable", "code": 503}
        slip["credited"] = True
        _persist_slip(slip)  # best-effort; APPROVED already blocks re-credit

        # 3. Reflect the verdict on the admin Telegram notifications
        _sync_admin_messages(slip, f"✅ <b>APPROVED (+{amount:,} MMK)</b>")

        # 4. Loyalty points: a real customer payment earns points and flips the
        # redeem gate (has_topped_up). Single choke point → covers both the
        # Telegram approve button and the dashboard review. Best-effort: a points
        # failure must never block the money credit or the approval itself.
        pts_granted = 0
        try:
            from bot_app.config import points_enabled
            from bot_app.services.points import credit_points, topup_points_for

            if points_enabled():
                pts_granted, _pts_discarded, _pts_balance = credit_points(
                    chat_id, topup_points_for(amount), "topup"
                )
        except Exception:
            pts_granted = 0

        points_line = (
            f"🎁 ရရှိသော Points: <b>+{pts_granted:,}</b>\n\n" if pts_granted > 0 else ""
        )

        # 5. Send Telegram notification to user
        user_noti = (
            f"🎉 <b>ငွေဖြည့်သွင်းမှု အောင်မြင်ပါသည်!</b>\n\n"
            f"🧾 Top-Up ID: <code>{slip_id}</code>\n\n"
            f"💵 ဖြည့်သွင်းငွေ: <b>+{amount:,} MMK</b>\n\n"
            f"💳 လက်ရှိ Wallet လက်ကျန်ငွေ: <b>{new_balance:,} MMK</b>\n\n"
            f"{points_line}"
            f"'🛍️ Plan များဝယ်ရန်' Menu မှတစ်ဆင့် VPN Key များကို အချိန်မရွေး စိတ်ကြိုက် ချက်ချင်း ဝယ်ယူနိုင်ပါပြီခင်ဗျာ!"
        )
        try:
            bot.send_message(chat_id, user_noti, parse_mode="HTML")
        except Exception:
            pass

        # 6. Record audit log
        record_audit_log(
            admin_id=reviewed_by,
            action="SLIP_APPROVE",
            target_type="slip",
            target_id=slip_id,
            details={"chat_id": chat_id, "amount": amount, "new_balance": new_balance,
                     "points_granted": pts_granted},
        )

        # App inbox: mirror the Telegram DM into the H&E VPN app's
        # notification list (best-effort, never blocks the credit).
        try:
            from bot_app.services.app_notify import push_app_notification
            push_app_notification(
                chat_id, "topup_approved",
                "ငွေဖြည့်သွင်းမှု အောင်မြင်ပါပြီ 🎉",
                f"+{amount:,} MMK · လက်ကျန် {new_balance:,} MMK",
            )
        except Exception:
            pass

        return {"success": True, "action": "APPROVED", "new_balance": new_balance, "slip": slip}

    elif action_upper == "REJECT":
        slip["status"] = "REJECTED"
        slip["reviewed_by"] = str(reviewed_by)
        slip["reviewed_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
        slip["review_reason"] = reason or "Payment rejected"
        if not _persist_slip(slip):
            slip["status"] = "PENDING"
            return {"success": False, "error": "service_unavailable", "code": 503}

        # Reflect the verdict on the admin Telegram notifications
        reject_badge = f"❌ <b>REJECTED</b>\n{reason}" if reason else "❌ <b>REJECTED</b>"
        _sync_admin_messages(slip, reject_badge)

        # Send Telegram notification to user
        reject_msg = (
            f"⚠️ <b>ငွေလွှဲပြေစာအား ပယ်ချပါသည်</b>\n\n"
            f"🧾 Top-Up ID: <code>{slip_id}</code>\n"
            f"အကြောင်းပြချက်: {reason or 'ပြေစာအချက်အလက် မကိုက်ညီပါ'}\n\n"
            f"အကူအညီလိုအပ်ပါက Admin ထံ တိုက်ရိုက် ဆက်သွယ်ပေးပါခင်ဗျာ။"
        )
        try:
            bot.send_message(chat_id, reject_msg, parse_mode="HTML")
        except Exception:
            pass

        record_audit_log(
            admin_id=reviewed_by,
            action="SLIP_REJECT",
            target_type="slip",
            target_id=slip_id,
            details={"chat_id": chat_id, "reason": reason},
        )

        try:
            from bot_app.services.app_notify import push_app_notification
            push_app_notification(
                chat_id, "topup_rejected",
                "ငွေလွှဲပြေစာ ပယ်ချခံရပါသည် ⚠️",
                reason or "ပြေစာအချက်အလက် မကိုက်ညီပါ",
            )
        except Exception:
            pass

        return {"success": True, "action": "REJECTED", "slip": slip}

    return {"success": False, "error": f"Invalid action: {action}", "code": 400}


# ---------------------------------------------------------------------------
# Hybrid slip fast-path (2026-12-28, owner approved "လုပ်"): when OCR
# clearly passes EVERY check, the backend approves instantly through the
# existing review_slip() path instead of waiting minutes for the AI
# worker. Any doubt -> slip stays PENDING for AI/owner. Never rejects.
# Owner-present rule preserved: no fast-path while the owner is present
# (he reviews himself); intake calls it immediately when he is absent,
# and the agent pending list re-checks slips older than the 30 s grace
# as a backstop.
# ---------------------------------------------------------------------------

_METHOD_BRANDS = {
    "KBZ": "KBZ", "KBZ PAY": "KBZ", "KBZPAY": "KBZ", "KPAY": "KBZ",
    "WAVE": "WAVE", "WAVE PAY": "WAVE", "WAVEPAY": "WAVE",
    "AYA": "AYA", "AYA PAY": "AYA", "AYAPAY": "AYA",
    "CB": "CB", "CB PAY": "CB", "CBPAY": "CB",
    "UAB": "UAB", "UAB PAY": "UAB", "UABPAY": "UAB",
}


# Fake-slip loss bound (2026-12-28 audit): OCR text can be fabricated,
# there is no bank-side verification, so instant approval is capped.
# Above the cap / velocity limits the slip simply stays PENDING for
# AI/owner — never rejected, speed kept for normal top-ups (plans max
# 10,000 Ks; observed top-ups 1,000-10,000 Ks).
FAST_PATH_MAX_AMOUNT = 20000
FAST_PATH_MAX_PER_DAY = 3
FAST_PATH_MAX_TOTAL_PER_DAY = 30000


def fast_path_eligible(slip: dict, *, now=None) -> bool:
    """True ONLY when every OCR/record check clearly passes."""
    if not slip or str(slip.get("status", "")).upper() != "PENDING":
        return False
    if slip.get("unverified_photo"):
        return False
    amount = slip.get("amount")
    ocr_amount = slip.get("ocr_amount")
    if not amount or ocr_amount is None or int(ocr_amount) != int(amount):
        return False
    if int(amount) > FAST_PATH_MAX_AMOUNT:
        return False  # big top-up: AI/owner path, never instant
    # Customer-selected amount must agree too when recorded: OCR amount
    # auto-correction alone is not an all-match.
    selected = slip.get("selected_amount")
    if selected is not None and int(selected) != int(amount):
        return False
    if not (slip.get("extracted_tx_id") or "").strip():
        return False
    if slip.get("tx_duplicate") or slip.get("image_duplicate"):
        return False
    if not slip.get("ocr_receiver_ok"):
        return False
    brand = str(slip.get("ocr_brand") or "").upper()
    method_brand = _METHOD_BRANDS.get(str(slip.get("method") or "").upper().strip())
    if not brand or not method_brand or brand != method_brand:
        return False
    # Slip date/time: within 24 h before submission, not future >1 h.
    ocr_dt_raw = slip.get("ocr_datetime")
    created_raw = slip.get("created_at")
    if not ocr_dt_raw or not created_raw:
        return False
    try:
        ocr_dt = datetime.strptime(str(ocr_dt_raw), "%Y-%m-%d %H:%M:%S")
        created = datetime.strptime(str(created_raw), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False
    if ocr_dt > created + timedelta(hours=1):
        return False
    if ocr_dt < created - timedelta(hours=24):
        return False
    return True


def try_fast_path_approve(slip_id: str) -> dict | None:
    """Approve via review_slip() when eligible and owner absent.

    Returns the review result on approval attempt, None when the slip
    simply stays PENDING for AI/owner. Never rejects."""
    try:
        from bot_app.services.support_chat import owner_present_strict
        if owner_present_strict():
            return None
    except Exception:
        return None  # fail closed: presence unknown -> AI/owner path
    slip = get_slip_by_id(slip_id)
    if not fast_path_eligible(slip or {}):
        return None
    # Velocity race (audit 2026-12-28): the count check and the
    # approval must be atomic per customer, or parallel submissions
    # each see "2 of 3 used" and all instant-approve past the bound.
    # Serialise on a per-customer lock (wait briefly — the holder is
    # one review_slip call), then re-read + re-check inside it.
    lock_key = f"slip_fastpath_lock:{slip.get('chat_id')}"
    lock = None
    deadline = time.time() + 5.0
    while True:
        lock = redis_set_nx(lock_key, 60)
        if lock is not False or time.time() >= deadline:
            break
        time.sleep(0.15)
    if lock is False or (lock is None and kv_configured()):
        return None  # busy/down: stays PENDING for AI/owner
    try:
        return _fast_path_approve_locked(slip_id)
    finally:
        if lock is True:
            redis_delete(lock_key)


def _fast_path_approve_locked(slip_id: str) -> dict | None:
    """Velocity check + approval; caller holds the per-customer lock."""
    # Fresh read: a cached blob could miss the approval the previous
    # lock holder just made and under-count the velocity bound.
    clear_kv_cache("admin_slips_data")
    slip = get_slip_by_id(slip_id)
    if not fast_path_eligible(slip or {}):
        return None
    # Velocity bound: at most 3 instant approvals / 30,000 Ks per
    # customer per 24 h; beyond that AI/owner reviews (PENDING).
    try:
        cutoff = myanmar_now() - timedelta(hours=24)
        recent = []
        for other in load_all_slips().values():
            if str(other.get("chat_id")) != str(slip.get("chat_id")):
                continue
            if str(other.get("status", "")).upper() != "APPROVED":
                continue
            if "fast-path" not in str(other.get("review_reason") or ""):
                continue
            try:
                reviewed = datetime.strptime(
                    str(other.get("reviewed_at")), "%Y-%m-%d %H:%M:%S")
            except (TypeError, ValueError):
                continue
            if reviewed >= cutoff:
                recent.append(other)
        if len(recent) >= FAST_PATH_MAX_PER_DAY:
            return None
        if (sum(int(o.get("amount") or 0) for o in recent)
                + int(slip.get("amount") or 0)
                > FAST_PATH_MAX_TOTAL_PER_DAY):
            return None
    except Exception:
        return None  # fail closed to AI/owner path
    result = review_slip(slip_id, "APPROVE", reviewed_by="H&E Agent",
                         reason="Hybrid OCR fast-path: all checks passed")
    logger.info("slip fast-path slip=%s success=%s", slip_id,
                bool(result and result.get("success")))
    return result
