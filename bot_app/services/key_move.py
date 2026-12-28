"""Move Outline keys between servers — one key, or a whole server.

``move_one_key`` is the single safety-critical path used by both the
Control Center per-key Move button and the bulk job below, so the two
can never drift apart:

* Per-key lock (``key_move_lock:{src}:{kid}``) — a double-click or a
  second admin cannot mint two copies; the loser gets 409.
* Target server must be On (an empty enabled list is the env-only/test
  setup, where creation itself fails if the target does not resolve).
* Remaining quota is preserved, not re-granted: Outline cannot set a
  used-bytes counter on a new key, so for a limited key the new limit
  is ``old_limit - used`` (live metrics). If usage cannot be read for
  a limited key the move fails closed — guessing used=0 would hand
  back quota the customer already spent. Unlimited stays unlimited.
  A data-full key (remaining 0) is refused.
* Name/expiry/chat/order are carried over; the purchase record is
  swapped to the new key (same helper as replacement, so the app
  auto-swaps My Keys) and the customer is DM'd the new key on
  Telegram + pushed into the app inbox, both best-effort. The old key
  is deleted only after the copy exists; a failed delete is reported,
  never silent, and its registry row is kept so the admin can still
  see/remove it.

The bulk job mirrors the broadcast engine: a resumable KV job with a
snapshot of the source server's keys, advanced in bounded chunks by
whoever calls (Control Center start/continue, page reopen), with
progress, cancel and resume. A second start while one is running is
refused, and a chunk lock stops two advancers minting in parallel.

The snapshot is built from the source server's LIVE ``/access-keys``
list, never from the registry alone: the registry also holds legacy
sales/order mirror rows (``sale_*`` / ``ord_*``, no access URL) and
stale rows for keys deleted on the server, and counting those once
showed 130 keys for a server that really had 53. Preview and start
both re-fetch live keys, mirror them into the registry (registering
any live key the registry missed, pruning stale rows), and then
count/move only non-phantom registry rows whose key id is live.
If the source server cannot be probed, both fail closed — a bulk
move must never be sized or started from stale registry data.
"""

import time
import uuid

import requests

_JOB_KEY = "bulk_key_move_job"
_LOCK_KEY = "bulk_key_move_lock"
_CHUNK_CAP = 25       # keys per advance (each move is several HTTP calls)
_BUDGET_S = 35.0      # stay well under Vercel's 60 s function wall
_MAX_FAILURES_KEPT = 50


def _sleep(seconds: float) -> None:
    """Indirection so tests can patch out real waiting."""
    time.sleep(seconds)


# ---------------------------------------------------------------------------
# One key
# ---------------------------------------------------------------------------

def _used_bytes(src, kid, api_url, metrics_cache):
    """Live used-bytes for one key; raises on any unreadable metrics.

    ``metrics_cache`` (dict, bulk path) fetches the source server's
    transfer metrics once per chunk instead of once per key.
    """
    if metrics_cache is not None and src in metrics_cache:
        by_user = metrics_cache[src]
    else:
        resp = requests.get(f"{api_url}/metrics/transfer",
                            verify=False, timeout=8)
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}")
        by_user = resp.json().get("bytesTransferredByUserId", {}) or {}
        if metrics_cache is not None:
            metrics_cache[src] = by_user
    return int(by_user.get(str(kid), 0))


def move_one_key(src, kid, dst, admin_id, metrics_cache=None):
    """Move one key src -> dst. Returns ``(payload, http_status)``."""
    src, kid, dst = str(src or ""), str(kid or ""), str(dst or "")
    if not src or not kid or not dst or src == dst:
        return {"error": "server_id, key_id, target_server_id required"}, 400
    from bot_app.services.outline import (
        create_outline_key, get_enabled_servers, get_server_api_url,
        get_server_label,
    )
    from bot_app.services.registry import (
        clean_key_label, delete_persistent_key, is_phantom_registry_entry,
        load_persistent_keys,
    )
    from bot_app.storage import kv

    enabled_ids = {str(s.get("id")) for s in get_enabled_servers()}
    if enabled_ids and dst not in enabled_ids:
        return {
            "error": "target_server_disabled",
            "message": "Target server is Off / not available — key not moved.",
        }, 400

    lock_key = f"key_move_lock:{src}:{kid}"
    lock = kv.redis_set_nx(lock_key, 120)
    if lock is False:
        return {"error": "key_move_in_progress"}, 409
    if lock is None and kv.kv_configured():
        return {"error": "service_unavailable"}, 503
    try:
        entry = None
        for e in load_persistent_keys().values():
            if str(e.get("server")) == src and str(e.get("key_id")) == kid:
                entry = e
                break
        if not entry or is_phantom_registry_entry(entry):
            # Legacy sales/order mirror rows are not real Outline keys;
            # never mint a copy for one.
            return {"error": "key not found in registry"}, 404

        api_url = get_server_api_url(src)
        limit = entry.get("limit_bytes")
        used_bytes = 0
        remaining_bytes = None
        if limit:
            limit = int(limit)
            if not api_url:
                return {
                    "error": "usage_unavailable",
                    "message": "Cannot read used data from the source server — "
                               "key not moved (remaining quota must be preserved).",
                }, 502
            try:
                used_bytes = _used_bytes(src, kid, api_url, metrics_cache)
            except Exception:
                return {
                    "error": "usage_unavailable",
                    "message": "Cannot read used data from the source server — "
                               "key not moved (remaining quota must be preserved).",
                }, 502
            remaining_bytes = limit - used_bytes
            if remaining_bytes <= 0:
                return {
                    "error": "data_full",
                    "message": "Key has no remaining data — nothing to move.",
                    "used_bytes": used_bytes, "limit_bytes": limit,
                }, 400

        # Preserve the human label (strip the packed "(chat_id) date"
        # create_outline_key re-adds), the expiry (an unknown/no-expiry
        # key keeps the unknown marker instead of silently gaining a
        # fresh 30 days), the owner and the order id.
        base_name = clean_key_label(entry.get("name") or "") or "Moved Key"
        order_id = entry.get("order_id")
        result = create_outline_key(
            server_num=dst, user_name=base_name,
            custom_gb=(remaining_bytes / 1000 ** 3) if remaining_bytes else None,
            unlimited_data=not limit,
            target_chat_id=entry.get("chat_id") or None,
            custom_expire_date=entry.get("expire_date") or "မသိရှိပါ",
            order_id=order_id if order_id and order_id != "N/A" else None)
        if not result or not result[0]:
            return {"error": "failed to create key on target server"}, 502
        new_key = result[0]

        # Delete old only after the copy exists; verify the status.
        old_deleted = False
        if api_url:
            try:
                del_resp = requests.delete(f"{api_url}/access-keys/{kid}",
                                           verify=False, timeout=8)
                old_deleted = del_resp.status_code in (200, 204, 404)
            except Exception:
                old_deleted = False
        if old_deleted:
            delete_persistent_key(src, kid)

        # Auto Renew opt-in follows the moved key (audit 2026-12-28).
        if entry.get("chat_id"):
            try:
                from bot_app.services.lifecycle import carry_auto_renew
                from bot_app.utils import clean_ss_url
                _new_clean = clean_ss_url(new_key)
                for _e in load_persistent_keys().values():
                    if (str(_e.get("server")) == dst
                            and clean_ss_url(_e.get("access_url", ""))
                            == _new_clean):
                        carry_auto_renew(entry.get("chat_id"), src, kid,
                                         dst, _e.get("key_id"),
                                         expire_date=entry.get("expire_date"))
                        break
            except Exception:
                pass

        # Swap the purchase record to the new key/server in place so
        # App History / My Keys follow the move (best-effort).
        purchase_updated = False
        chat_id = entry.get("chat_id")
        if chat_id:
            try:
                from bot_app.services.orders import (
                    update_purchase_key_for_replacement,
                )
                purchase_updated = bool(update_purchase_key_for_replacement(
                    chat_id, entry.get("access_url", ""), new_key, dst))
            except Exception:
                purchase_updated = False

        # Notify the customer with the new key: Telegram DM + app inbox
        # (both best-effort — the move itself already succeeded).
        notified = False
        app_notified = False
        if chat_id:
            remaining_line = (
                "∞ Unlimited" if not limit
                else f"{remaining_bytes / 1000 ** 3:.2f} GB")
            expiry_line = entry.get("expire_date") or "မသိရှိပါ"
            try:
                from bot_app.services.app_notify import push_app_notification
                push_app_notification(
                    chat_id, "key_moved", "📡 Server အသစ်သို့ ပြောင်းပြီးပါပြီ",
                    f"Server အသစ်: {get_server_label(dst)}\n"
                    f"ကျန်ရှိသော Data: {remaining_line}\n"
                    f"သက်တမ်းကုန်ဆုံးရက်: {expiry_line}\n"
                    f"VPN Key အသစ်:\n{new_key}")
                app_notified = True
            except Exception:
                app_notified = False
            try:
                from bot_app.extensions import bot as _bot
                from bot_app.helpers.deeplink import get_key_delivery_markup
                _bot.send_message(
                    chat_id,
                    f"📡 <b>လူကြီးမင်း၏ VPN Key ကို Server အသစ်သို့ "
                    f"ပြောင်းပေးလိုက်ပါပြီခင်ဗျာ!</b>\n\n"
                    f"📡 <b>Server အသစ်:</b> {get_server_label(dst)}\n\n"
                    f"🧰 <b>ကျန်ရှိသော Data:</b> {remaining_line}\n\n"
                    f"⏰ <b>သက်တမ်းကုန်ဆုံးရက်:</b> {expiry_line}\n\n"
                    f"🔑 <b>VPN Key အသစ်:</b>\n\n<code>{new_key}</code>",
                    parse_mode="HTML",
                    reply_markup=get_key_delivery_markup(new_key))
                notified = True
            except Exception:
                notified = False

        try:
            from bot_app.services.slips import record_audit_log
            record_audit_log(
                admin_id=admin_id, action="KEY_MOVE",
                target_type="key", target_id=kid,
                details={"from": src, "to": dst, "used_bytes": used_bytes,
                         "remaining_bytes": remaining_bytes,
                         "old_key_deleted": old_deleted,
                         "purchase_updated": purchase_updated,
                         "customer_notified": notified,
                         "app_notified": app_notified})
        except Exception:
            pass
        payload = {
            "success": True, "new_key": new_key,
            "used_bytes": used_bytes,
            "old_limit_bytes": int(limit) if limit else None,
            "remaining_bytes": remaining_bytes,
            "new_limit_bytes": remaining_bytes,
            "old_key_deleted": old_deleted,
            "purchase_updated": purchase_updated,
            "customer_notified": notified,
            "app_notified": app_notified,
        }
        if not old_deleted:
            payload["warning"] = (
                "New key created, but the old key could not be deleted "
                "from the source server — delete it manually or the "
                "customer keeps both keys.")
        return payload, 200
    finally:
        if lock is True:
            kv.redis_delete(lock_key)


# ---------------------------------------------------------------------------
# Bulk job: every key on the source server -> target server
# ---------------------------------------------------------------------------

def _load_job():
    from bot_app.storage import kv
    try:
        job = kv.redis_get(_JOB_KEY)
    except Exception:
        return None
    return job if isinstance(job, dict) else None


def _save_job(job) -> None:
    from bot_app.storage import kv
    job["updated_at"] = int(time.time())
    try:
        kv.redis_set(_JOB_KEY, job)
    except Exception:
        pass


def get_bulk_job():
    """Latest bulk-move job in any status, or None."""
    return _load_job()


def get_active_bulk_job():
    job = _load_job()
    if job and job.get("status") == "running":
        return job
    return None


def _live_source_entries(src):
    """Registry entries for keys that exist on the source server NOW.

    Returns ``(entries, live_total, error)`` where ``error`` is an
    ``(payload, status)`` tuple (entries/live_total then None) when
    the live list cannot be fetched or mirrored — callers fail
    closed instead of trusting the registry, which contains legacy
    sales/order mirror rows and stale deleted-key rows on top of the
    real keys (the 130-vs-53 preview bug).

    The live list is mirrored into the registry first (the same sync
    the Keys page runs): live keys the registry never saw get
    registered so they are actually movable, and stale non-phantom
    rows for this server are pruned. Phantom mirror rows are kept in
    the registry for customer search but excluded here, as are
    duplicate registry rows for the same key id.
    """
    src = str(src)
    from bot_app.services.outline import get_live_keys_by_server
    from bot_app.services.registry import (
        is_phantom_registry_entry, load_persistent_keys,
        sync_keys_to_persistent_registry,
    )
    try:
        live_by_server = get_live_keys_by_server([src], force=True)
    except Exception:
        live_by_server = {}
    if src not in live_by_server:
        return None, None, ({
            "error": "source_server_unreachable",
            "message": "Source server ကို စစ်မရပါ — live key စာရင်း "
                       "မရဘဲ Bulk Move မစပါ။ Server ပြန်ရမှ "
                       "Preview ပြန်နှိပ်ပါ။",
        }, 502)
    live_keys = [k for k in (live_by_server.get(src) or [])
                 if isinstance(k, dict) and k.get("id") is not None]
    live_ids = {str(k["id"]) for k in live_keys}
    try:
        sync_keys_to_persistent_registry(src, live_keys)
    except Exception:
        return None, None, ({
            "error": "registry_sync_failed",
            "message": "Live key စာရင်းကို registry ထဲ sync လုပ်မရပါ — "
                       "ခဏနေမှ ပြန်စမ်းပါ။",
        }, 503)
    entries = []
    seen = set()
    for e in load_persistent_keys().values():
        kid = str(e.get("key_id") or "")
        if (str(e.get("server")) != src or not kid or kid in seen
                or kid not in live_ids or is_phantom_registry_entry(e)):
            continue
        seen.add(kid)
        entries.append(e)
    # Stable order so progress/resume is predictable.
    entries.sort(key=lambda e: (str(e.get("expire_date") or ""),
                                str(e.get("key_id"))))
    return entries, len(live_ids), None


def validate_bulk_move(src, dst):
    """(error_payload, status) or (None, 200)."""
    if not src or not dst or str(src) == str(dst):
        return {"error": "server_id and a different target_server_id required"}, 400
    from bot_app.services.outline import get_enabled_servers
    enabled_ids = {str(s.get("id")) for s in get_enabled_servers()}
    if enabled_ids and str(dst) not in enabled_ids:
        return {
            "error": "target_server_disabled",
            "message": "Target server is Off / not available — nothing moved.",
        }, 400
    return None, 200


def bulk_preview(src, dst):
    """Dry-run: how many LIVE keys would move; no key is touched.

    (The registry mirror is refreshed from the live list, exactly
    like opening the Keys page — that is what makes the count match
    the server instead of the stale registry.)
    """
    src, dst = str(src or ""), str(dst or "")
    err, status = validate_bulk_move(src, dst)
    if err:
        return err, status
    from bot_app.services.outline import get_server_label
    entries, live_total, live_err = _live_source_entries(src)
    if live_err:
        return live_err
    return {
        "success": True, "dry_run": True,
        "server_id": src, "target_server_id": dst,
        "source_label": get_server_label(src),
        "target_label": get_server_label(dst),
        "total": len(entries),
        "live_total": live_total,
        "with_customer": sum(1 for e in entries if e.get("chat_id")),
        "unlimited": sum(1 for e in entries if not e.get("limit_bytes")),
        "limited": sum(1 for e in entries if e.get("limit_bytes")),
        "sample": [{"key_id": str(e.get("key_id")),
                    "name": e.get("name") or "",
                    "expire_date": e.get("expire_date") or ""}
                   for e in entries[:5]],
        "active_job": bulk_status(),
    }, 200


def start_bulk_move(admin_id, src, dst):
    """Create a job unless one is already running.

    Returns ``(job, created, error)`` — an in-flight job comes back
    with ``created=False`` so the caller refuses the double start and
    shows the running progress instead; ``error`` is an
    ``(payload, status)`` tuple when the source server's live key
    list cannot be fetched (no job is created from stale registry
    data). The snapshot is re-derived from live keys at start time,
    not reused from an earlier preview. Keys that fail stay on the
    source server, so starting again after completion naturally
    retries only what is left.
    """
    existing = get_active_bulk_job()
    if existing:
        return existing, False, None
    entries, _live_total, live_err = _live_source_entries(src)
    if live_err:
        return None, False, live_err
    job = {
        "id": uuid.uuid4().hex[:12],
        "server_id": str(src), "target_server_id": str(dst),
        "items": [{"key_id": str(e.get("key_id")),
                   "name": e.get("name") or "",
                   "chat_id": str(e.get("chat_id") or ""),
                   "expire_date": e.get("expire_date") or ""}
                  for e in entries],
        "cursor": 0, "moved": 0, "failed": 0, "skipped": 0,
        "notified": 0, "app_notified": 0, "old_delete_failed": 0,
        "failures": [],
        "admin_id": str(admin_id),
        "status": "running", "summary_sent": False,
        "created_at": int(time.time()), "updated_at": int(time.time()),
        "finished_at": None,
    }
    _save_job(job)
    return job, True, None


def bulk_status(job=None) -> dict:
    """Public progress snapshot (no full item list)."""
    if job is None:
        job = _load_job()
    if not job:
        return {"status": "idle", "total": 0, "cursor": 0, "moved": 0,
                "failed": 0, "skipped": 0, "notified": 0,
                "app_notified": 0, "old_delete_failed": 0,
                "remaining": 0, "percent": 0, "elapsed_s": 0,
                "eta_s": None, "failures": []}
    total = len(job.get("items", []))
    cursor = min(total, int(job.get("cursor", 0) or 0))
    left = max(0, total - cursor)
    now = int(time.time())
    created = int(job.get("created_at", now) or now)
    end = int(job.get("finished_at", now) or now) \
        if job.get("status") != "running" else now
    elapsed = max(0, end - created)
    eta = None
    if job.get("status") == "running" and left:
        rate = (cursor / elapsed) if cursor and elapsed else (1 / 1.5)
        eta = int(round(left / rate)) if rate else None
    elif left == 0:
        eta = 0
    from bot_app.services.outline import get_server_label
    return {
        "id": job.get("id"), "status": job.get("status", "idle"),
        "server_id": job.get("server_id"),
        "target_server_id": job.get("target_server_id"),
        "source_label": get_server_label(job.get("server_id")),
        "target_label": get_server_label(job.get("target_server_id")),
        "total": total, "cursor": cursor,
        "moved": int(job.get("moved", 0) or 0),
        "failed": int(job.get("failed", 0) or 0),
        "skipped": int(job.get("skipped", 0) or 0),
        "notified": int(job.get("notified", 0) or 0),
        "app_notified": int(job.get("app_notified", 0) or 0),
        "old_delete_failed": int(job.get("old_delete_failed", 0) or 0),
        "remaining": left,
        "percent": round(cursor * 100 / total, 1) if total else 100,
        "elapsed_s": elapsed, "eta_s": eta,
        "created_at": created,
        "updated_at": int(job.get("updated_at", created) or created),
        "finished_at": job.get("finished_at"),
        "failures": (job.get("failures") or [])[-_MAX_FAILURES_KEPT:],
    }


def cancel_bulk_move():
    """Stop the running job; already-moved keys stay moved."""
    job = _load_job()
    if not job or job.get("status") != "running":
        return job
    job["status"] = "cancelled"
    job["finished_at"] = int(time.time())
    _save_job(job)
    return job


def resume_bulk_move():
    """Re-arm a cancelled job so continue can drive it again."""
    job = _load_job()
    if not job or job.get("status") != "cancelled":
        return job
    job["status"] = "running"
    job["finished_at"] = None
    _save_job(job)
    return job


def advance_bulk_move(job=None, budget_s: float = _BUDGET_S,
                      cap: int = _CHUNK_CAP):
    """Move the next chunk. Returns ``(job, busy)``.

    ``busy=True`` means another request holds the chunk lock and is
    already moving keys — the caller just reports progress. Cancel is
    honoured between keys. Safe to call from anywhere: a no-op when
    no job is running.
    """
    if job is None:
        job = get_active_bulk_job()
    if not job or job.get("status") != "running":
        return job, False
    from bot_app.storage import kv
    lock = kv.redis_set_nx(_LOCK_KEY, 120, value=job.get("id") or "1")
    if lock is False:
        return job, True
    if lock is None and kv.kv_configured():
        return job, True  # lock service down: never move unlocked
    metrics_cache = {}
    try:
        items = job.get("items", [])
        deadline = time.monotonic() + budget_s
        processed = 0
        while (job["cursor"] < len(items) and processed < cap
               and time.monotonic() < deadline):
            stored = _load_job()
            if (stored and stored.get("id") == job.get("id")
                    and stored.get("status") == "cancelled"):
                job["status"] = "cancelled"
                job["finished_at"] = stored.get("finished_at") \
                    or int(time.time())
                break
            item = items[job["cursor"]]
            payload, status = move_one_key(
                job["server_id"], item["key_id"],
                job["target_server_id"], job.get("admin_id"),
                metrics_cache=metrics_cache)
            if status == 200 and payload.get("success"):
                job["moved"] += 1
                if payload.get("customer_notified"):
                    job["notified"] += 1
                if payload.get("app_notified"):
                    job["app_notified"] += 1
                if not payload.get("old_key_deleted"):
                    job["old_delete_failed"] += 1
            elif payload.get("error") in ("data_full",
                                          "key not found in registry"):
                # Nothing left to move / already gone — not a failure
                # the admin can retry into success.
                job["skipped"] += 1
                job["failures"].append({
                    "key_id": item["key_id"], "name": item.get("name", ""),
                    "error": payload.get("error"), "skipped": True})
            else:
                job["failed"] += 1
                job["failures"].append({
                    "key_id": item["key_id"], "name": item.get("name", ""),
                    "error": payload.get("message")
                             or payload.get("error") or f"HTTP {status}"})
            job["failures"] = job["failures"][-_MAX_FAILURES_KEPT:]
            job["cursor"] += 1
            processed += 1
            _save_job(job)  # cursor durable after every key
            _sleep(0.05)
        if job.get("status") == "running" \
                and job["cursor"] >= len(items):
            job["status"] = "done"
            job["finished_at"] = int(time.time())
        _save_job(job)
        if job["status"] == "done":
            _finalize(job)
        return job, False
    finally:
        if lock is True:
            kv.redis_delete(_LOCK_KEY)


def _finalize(job) -> None:
    """Admin summary DM + audit log, once."""
    if job.get("summary_sent"):
        return
    job["summary_sent"] = True
    _save_job(job)
    total = len(job.get("items", []))
    try:
        from bot_app.extensions import bot as _bot
        from bot_app.services.outline import get_server_label
        _bot.send_message(
            job["admin_id"],
            (
                "✅ <b>Bulk Key Move ပြီးပါပြီ!</b>\n\n"
                f"📡 {get_server_label(job['server_id'])} → "
                f"{get_server_label(job['target_server_id'])}\n"
                f"🔑 ပြောင်းပြီး: <b>{job.get('moved', 0)} / {total}</b>\n"
                f"📨 Telegram ပို့ပြီး: <b>{job.get('notified', 0)}</b> · "
                f"📱 App Noti: <b>{job.get('app_notified', 0)}</b>\n"
                f"⏭ ကျော်သွား (data ကုန်/မရှိ): <b>{job.get('skipped', 0)}</b>\n"
                f"❌ မအောင်မြင်: <b>{job.get('failed', 0)}</b>"
                + (f"\n⚠️ Key အဟောင်း မဖျက်နိုင်တာ: "
                   f"<b>{job.get('old_delete_failed', 0)}</b> ခု — "
                   f"ကိုယ်တိုင် ဖျက်ပေးပါ"
                   if job.get("old_delete_failed") else "")
            ),
            parse_mode="HTML",
        )
    except Exception:
        pass
    try:
        from bot_app.services.slips import record_audit_log
        record_audit_log(
            job["admin_id"], "KEY_MOVE_BULK", "server",
            str(job.get("server_id")),
            {"to": job.get("target_server_id"), "total": total,
             "moved": job.get("moved", 0), "failed": job.get("failed", 0),
             "skipped": job.get("skipped", 0),
             "notified": job.get("notified", 0),
             "old_delete_failed": job.get("old_delete_failed", 0)})
    except Exception:
        pass
