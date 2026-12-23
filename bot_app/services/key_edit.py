"""Admin free edit of one Outline key's name/owner, expiry and/or limit.

Owner request 2026-12-23: Control Center keys must be editable freely —
set an exact expiry date or add/subtract days, set an exact total GB or
add/subtract GB, or make the key data-unlimited; and the key's display
name and Telegram ID (owner) too. The existing extend path only ever
did "+30 days + preset GB", so this is a separate, stricter path:

* The LIVE Outline key is the source of truth. The server is probed
  first (``/access-keys`` + ``/metrics/transfer``); an unconfigured,
  unreachable or key-absent server fails closed (502/404) and nothing
  is written anywhere — never edit from the registry mirror alone.
* Phantom registry rows (``sale_*`` / ``ord_*`` mirrors) are refused.
* Outline has no transaction across the name PUT and the data-limit
  PUT/DELETE, so the data change is applied first and rolled back if
  the rename then fails (and vice versa for a persistence failure).
  A rollback that also fails is reported as a partial edit with the
  registry/purchase records updated to the state the server is
  actually in — never a silent divergence.
* Registry + newest purchase record are updated to match (expiry in
  the key name, ``expire_date``, ``limit_bytes``, ``disp_gb`` and the
  access-URL name fragment). Sales accounting is never touched.
* Name / Telegram ID edits rebuild the owner's canonical key name
  ``Name (chat_id) DD.MM.YYYY`` (preserving a 👑 admin crown, a
  ``[GW]`` giveaway marker and a ``(2)`` successive-key counter).
  Changing the Telegram ID changes the key's OWNER: the registry
  ``chat_id`` and the newest purchase record move to the new owner
  (older records stay as the previous owner's history), and the
  response warns about it. Clearing the ID (``""``) unassigns the key
  but never deletes/moves purchase history.
* Every successful (or partial) edit is audit-logged as ``KEY_EDIT``
  with old/new name, owner, expiry and limit. Access URLs are never
  logged.

Payload contract (POST /api/admin/keys/<server>/<key_id>/edit)::

    {"name": str,            # optional display name (no date / (id))
     "chat_id": str | int,   # optional Telegram ID, "" clears owner
     "expiry_mode": "keep" | "date" | "add_days",
     "expiry_date": "YYYY-MM-DD" | "DD.MM.YYYY",   # date mode
     "add_days": int,                              # add_days mode
     "data_mode": "keep" | "total_gb" | "add_gb" | "unlimited",
     "total_gb": number,                           # total_gb mode
     "add_gb": number}                             # add_gb mode

``add_gb`` follows the carry-over rule: a positive add raises the cap
to ``max(old limit, used) + add`` so leftover quota is never deleted;
a negative add subtracts from the old limit. ``total_gb`` sets the
lifetime cap exactly, even below current usage (the admin may mean
to cut a key off) — the response carries a warning in that case.
"""

import math
import re
from datetime import date, timedelta

import requests

GB_BYTES = 1000 ** 3
_MAX_DAYS = 3650          # ±10 years of day adjustment
_MAX_GB = 100000          # sanity ceiling, far above any real plan
_MIN_EXPIRY = date(2020, 1, 1)
_MAX_EXPIRY = date(2100, 12, 31)
_EXPIRY_MODES = ("keep", "date", "add_days")
_DATA_MODES = ("keep", "total_gb", "add_gb", "unlimited")


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def _parse_expiry_input(value):
    """Parse an admin-supplied expiry date, or return None."""
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"):
        try:
            from datetime import datetime
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _parse_stored_expiry(value):
    text = str(value or "").strip()
    for fmt in ("%d.%m.%Y", "%d/%m/%Y", "%Y-%m-%d", "%d.%m.%y"):
        try:
            from datetime import datetime
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _rename_with_expiry(name, new_expiry):
    """Key name with its trailing expiry date replaced (or appended).

    Only the TRAILING date is the expiry (audit M15) — a date-like
    fragment inside the display name is left alone. A name with no
    trailing date gains one, which is how a date-less (Unlimited Day)
    key becomes a dated key when the admin sets an expiry.
    """
    dotted = new_expiry.strftime("%d.%m.%Y")
    name = (name or "").strip()
    new_name, count = re.subn(r"\d{1,2}\.\d{1,2}\.(\d{4}|\d{2})\s*$",
                              dotted, name)
    if count:
        return new_name
    return f"{name} {dotted}".strip()


_CHAT_ID_RE = re.compile(r"^[1-9]\d{4,14}$")
_MAX_NAME_LEN = 100


def _parse_key_name(name):
    """Split a canonical key name into its parts.

    ``Name 👑 (chat_id) [GW] (2) DD.MM.YYYY`` — every part optional.
    Returns dict(base, chat_id, counter, giveaway, crown, expiry).
    Only the trailing date is the expiry and only an 8–12 digit
    parenthesised number is the owner (the same rules the registry
    sync parsers use), so a ``(2)`` counter is never read as an ID.
    """
    text = (name or "").strip()
    expiry = None
    m = re.search(r"\d{1,2}\.\d{1,2}\.\d{2,4}\s*$", text)
    if m:
        expiry = _parse_stored_expiry(m.group(0))
        text = text[:m.start()].rstrip()
    counter = None
    m = re.search(r"\(\s*(\d{1,3})\s*\)\s*$", text)
    if m:
        counter = m.group(1)
        text = text[:m.start()].rstrip()
    giveaway = bool(re.search(r"\[gw\]\s*$", text, re.IGNORECASE))
    if giveaway:
        text = re.sub(r"\[gw\]\s*$", "", text, flags=re.IGNORECASE).rstrip()
    chat_id = ""
    m = re.search(r"\(\s*(\d{8,12})\s*\)\s*$", text)
    if m:
        chat_id = m.group(1)
        text = text[:m.start()].rstrip()
    crown = "👑" in text
    base = text.replace("👑", " ")
    base = re.sub(r"\s{2,}", " ", base).strip(" -–—·|")
    return {"base": base, "chat_id": chat_id, "counter": counter,
            "giveaway": giveaway, "crown": crown, "expiry": expiry}


def _build_key_name(base, chat_id, expiry, *, counter=None,
                    giveaway=False, crown=False):
    """Rebuild the owner's canonical ``Name (chat_id) DD.MM.YYYY``."""
    name = (base or "").strip()
    if crown:
        name = f"{name} 👑"
    if chat_id:
        name = f"{name} ({chat_id})"
    if giveaway:
        name = f"{name} [GW]"
    if counter:
        name = f"{name} ({counter})"
    if expiry:
        name = f"{name} {expiry.strftime('%d.%m.%Y')}"
    return name.strip()


def _with_name_fragment(access_url, name):
    base = str(access_url or "").split("#")[0]
    return f"{base}#{name}" if base and name else access_url


def _fmt_gb(limit_bytes):
    if limit_bytes is None:
        return "Unlimited"
    gb = limit_bytes / GB_BYTES
    return f"{gb:.2f}".rstrip("0").rstrip(".") + " GB"


def _validate(data):
    """Return (plan, error_payload). Plan keys are all optional."""
    if not isinstance(data, dict):
        return None, ({"error": "JSON body required"}, 400)
    expiry_mode = data.get("expiry_mode", "keep")
    data_mode = data.get("data_mode", "keep")
    if expiry_mode not in _EXPIRY_MODES:
        return None, ({"error": f"expiry_mode must be one of {_EXPIRY_MODES}"}, 400)
    if data_mode not in _DATA_MODES:
        return None, ({"error": f"data_mode must be one of {_DATA_MODES}"}, 400)
    identity_edit = "name" in data or "chat_id" in data
    if expiry_mode == "keep" and data_mode == "keep" and not identity_edit:
        return None, ({"error": "Nothing to change — choose a name, expiry or data edit"}, 400)

    plan = {"expiry_mode": expiry_mode, "data_mode": data_mode}
    if "name" in data:
        name = data.get("name")
        if not isinstance(name, str):
            return None, ({"error": "name must be text"}, 400)
        name = re.sub(r"\s+", " ", name).strip()
        if not name or len(name) > _MAX_NAME_LEN:
            return None, ({"error": f"name must be 1–{_MAX_NAME_LEN} characters",
                           "message": "နာမည် ထည့်ပါ (အရှည်ဆုံး စာလုံး 100)"}, 400)
        if any(ord(c) < 32 for c in name) or "#" in name:
            return None, ({"error": "name contains invalid characters"}, 400)
        # The (chat_id), counter and expiry are rebuilt by the server —
        # accepting them inside the display name would duplicate them.
        if re.search(r"\(\s*\d{8,12}\s*\)", name) \
                or re.search(r"\d{1,2}\.\d{1,2}\.\d{2,4}\s*$", name) \
                or re.search(r"\(\s*\d{1,3}\s*\)\s*$", name) \
                or re.search(r"\[gw\]", name, re.IGNORECASE):
            return None, ({"error": "name must be the display name only — "
                                    "Telegram ID and expiry have their own fields",
                           "message": "နာမည်ပဲ ထည့်ပါ — TG ID နဲ့ သက်တမ်းရက်က သီးသန့်နေရာမှာ ထည့်ရပါမယ်"}, 400)
        plan["name"] = name
    if "chat_id" in data:
        raw_chat = data.get("chat_id")
        if isinstance(raw_chat, bool) or raw_chat is None \
                or not isinstance(raw_chat, (str, int)):
            return None, ({"error": "chat_id must be a Telegram numeric ID",
                           "message": "TG ID က ဂဏန်းပဲ ဖြစ်ရပါမယ်"}, 400)
        chat_id = str(raw_chat).strip()
        if chat_id and not _CHAT_ID_RE.match(chat_id):
            return None, ({"error": "chat_id must be a Telegram numeric ID",
                           "message": "TG ID က ဂဏန်းပဲ ဖြစ်ရပါမယ် (ဥပမာ 1234567890)"}, 400)
        plan["chat_id"] = chat_id
    if expiry_mode == "date":
        new_expiry = _parse_expiry_input(data.get("expiry_date"))
        if new_expiry is None:
            return None, ({"error": "expiry_date must be YYYY-MM-DD"}, 400)
        if not (_MIN_EXPIRY <= new_expiry <= _MAX_EXPIRY):
            return None, ({"error": "expiry_date is out of range"}, 400)
        plan["new_expiry"] = new_expiry
    elif expiry_mode == "add_days":
        add_days = data.get("add_days")
        if not isinstance(add_days, int) or isinstance(add_days, bool) \
                or add_days == 0 or abs(add_days) > _MAX_DAYS:
            return None, ({"error": f"add_days must be a non-zero integer within ±{_MAX_DAYS}"}, 400)
        plan["add_days"] = add_days

    if data_mode == "total_gb":
        total_gb = data.get("total_gb")
        if not _is_number(total_gb) or total_gb <= 0 or total_gb > _MAX_GB:
            return None, ({"error": f"total_gb must be > 0 and ≤ {_MAX_GB}"}, 400)
        plan["total_gb"] = float(total_gb)
    elif data_mode == "add_gb":
        add_gb = data.get("add_gb")
        if not _is_number(add_gb) or add_gb == 0 or abs(add_gb) > _MAX_GB:
            return None, ({"error": f"add_gb must be non-zero within ±{_MAX_GB}"}, 400)
        plan["add_gb"] = float(add_gb)
    return plan, None


def _apply_data_limit(api_url, key_id, new_limit_bytes):
    """PUT a byte cap, or DELETE the cap when new_limit_bytes is None
    (Outline's remove-data-limit call). True only on 200/201/204."""
    try:
        if new_limit_bytes is None:
            resp = requests.delete(
                f"{api_url}/access-keys/{key_id}/data-limit",
                verify=False, timeout=8)
        else:
            resp = requests.put(
                f"{api_url}/access-keys/{key_id}/data-limit",
                json={"limit": {"bytes": int(new_limit_bytes)}},
                verify=False, timeout=8)
    except Exception:
        return False
    return resp.status_code in (200, 201, 204)


def _apply_name(api_url, key_id, name):
    for _attempt in range(2):
        try:
            resp = requests.put(
                f"{api_url}/access-keys/{key_id}/name",
                data={"name": name}, verify=False, timeout=6)
        except Exception:
            continue
        if resp.status_code in (200, 201, 204):
            return True
    return False


def edit_one_key(server_id, key_id, data, admin_id):
    """Edit one key. Returns ``(payload, http_status)``."""
    server_id, key_id = str(server_id or ""), str(key_id or "")
    plan, error = _validate(data)
    if error:
        return error

    from bot_app.services.outline import get_server_api_url
    from bot_app.services.registry import (is_phantom_registry_entry,
                                           load_persistent_keys,
                                           update_persistent_key_fields)
    from bot_app.storage import kv

    # Per-key lock, shared with key move: an edit and a move (or two
    # edits) of the same key must never interleave their PUTs.
    lock_key = f"key_move_lock:{server_id}:{key_id}"
    lock = kv.redis_set_nx(lock_key, 120)
    if lock is False:
        return {"error": "key_edit_in_progress",
                "message": "ဒီ key ကို ပြင်နေဆဲ / ပြောင်းနေဆဲပါ — ခဏနေမှ ပြန်စမ်းပါ"}, 409
    if lock is None and kv.kv_configured():
        return {"error": "service_unavailable"}, 503
    try:
        entry = None
        for candidate in load_persistent_keys().values():
            if str(candidate.get("server")) == server_id \
                    and str(candidate.get("key_id")) == key_id:
                entry = candidate
                break
        if not entry or is_phantom_registry_entry(entry):
            return {"error": "Key not found in registry"}, 404

        api_url = get_server_api_url(server_id)
        if not api_url:
            return {"error": f"Server {server_id} is not configured",
                    "message": "Server မချိတ်ထားလို့ key ကို ပြင်မရပါ"}, 502

        # Live source of truth — fail closed on any unreadable probe.
        try:
            keys_resp = requests.get(f"{api_url}/access-keys",
                                     verify=False, timeout=6)
            metrics_resp = requests.get(f"{api_url}/metrics/transfer",
                                        verify=False, timeout=6)
        except Exception:
            return {"error": "source_server_unreachable",
                    "message": "Server ကို ဆက်သွယ်မရလို့ key ကို မပြင်ပါ"}, 502
        if keys_resp.status_code != 200 or metrics_resp.status_code != 200:
            return {"error": "source_server_unreachable",
                    "message": "Server ကို ဆက်သွယ်မရလို့ key ကို မပြင်ပါ"}, 502
        live = None
        for candidate in keys_resp.json().get("accessKeys", []) or []:
            if str(candidate.get("id")) == key_id:
                live = candidate
                break
        if live is None:
            return {"error": "Key not found on server",
                    "message": "ဒီ key က server ပေါ်မှာ မရှိတော့ပါ"}, 404
        used_bytes = int((metrics_resp.json().get("bytesTransferredByUserId")
                          or {}).get(key_id, 0))
        old_name = live.get("name", "") or entry.get("name", "")
        old_limit = (live.get("dataLimit") or {}).get("bytes")
        old_limit = int(old_limit) if old_limit is not None else None
        old_expiry = _parse_stored_expiry(entry.get("expire_date")) \
            or _parse_stored_expiry(
                re.search(r"\d{1,2}\.\d{1,2}\.\d{2,4}\s*$", old_name)
                .group(0) if re.search(r"\d{1,2}\.\d{1,2}\.\d{2,4}\s*$",
                                       old_name) else None)

        # ── Resolve the requested end state ──────────────────────────
        new_expiry = old_expiry
        if plan["expiry_mode"] == "date":
            new_expiry = plan["new_expiry"]
        elif plan["expiry_mode"] == "add_days":
            from bot_app.timeutil import myanmar_today
            base = old_expiry or myanmar_today()
            new_expiry = base + timedelta(days=plan["add_days"])
            if not (_MIN_EXPIRY <= new_expiry <= _MAX_EXPIRY):
                return {"error": "Resulting expiry date is out of range"}, 400
        expiry_changed = plan["expiry_mode"] != "keep" \
            and new_expiry != old_expiry

        # ── Identity (display name / Telegram owner) ─────────────────
        parts = _parse_key_name(old_name)
        old_chat_id = str(entry.get("chat_id") or "").strip() \
            or parts["chat_id"]
        identity_edit = "name" in plan or "chat_id" in plan
        new_chat_id = plan["chat_id"] if "chat_id" in plan \
            else (parts["chat_id"] or old_chat_id) if identity_edit \
            else old_chat_id
        chat_changed = new_chat_id != old_chat_id
        if identity_edit:
            base_name = plan.get("name") or parts["base"]
            if not base_name:
                return {"error": "name is required — this key has no display name",
                        "message": "နာမည် ထည့်ပေးပါ"}, 400
            # Crown follows the (new) owner; an unassigned key keeps
            # whatever marker it already had.
            if new_chat_id:
                from bot_app.config import ADMIN_CHAT_IDS
                crown = new_chat_id in [str(a) for a in ADMIN_CHAT_IDS]
            else:
                crown = parts["crown"]
            new_name = _build_key_name(
                base_name, new_chat_id,
                new_expiry if plan["expiry_mode"] != "keep"
                else (parts["expiry"] or old_expiry),
                counter=parts["counter"], giveaway=parts["giveaway"],
                crown=crown)
        else:
            new_name = _rename_with_expiry(old_name, new_expiry) \
                if plan["expiry_mode"] != "keep" else old_name
        name_changed = new_name != old_name
        # Registry owner may lag the name (or vice versa); filling it
        # in is a real change even when the Outline name is identical.
        registry_chat_changed = identity_edit and \
            str(entry.get("chat_id") or "").strip() != new_chat_id

        new_limit = old_limit
        if plan["data_mode"] == "total_gb":
            new_limit = int(round(plan["total_gb"] * GB_BYTES))
        elif plan["data_mode"] == "add_gb":
            if old_limit is None:
                return {"error": "Key is unlimited — set a total GB instead of adding",
                        "message": "Unlimited key ဖြစ်နေလို့ GB ထည့်လို့မရပါ — စုစုပေါင်း GB သတ်မှတ်ပါ"}, 400
            add_bytes = int(round(plan["add_gb"] * GB_BYTES))
            if add_bytes > 0:
                new_limit = max(old_limit, used_bytes) + add_bytes
            else:
                new_limit = old_limit + add_bytes
            if new_limit <= 0:
                return {"error": "Resulting data limit must be > 0 GB"}, 400
        elif plan["data_mode"] == "unlimited":
            new_limit = None
        data_changed = plan["data_mode"] != "keep" and new_limit != old_limit

        if not expiry_changed and not name_changed and not data_changed \
                and not registry_chat_changed:
            return {"error": "No change — the key already has these values",
                    "message": "ပြောင်းစရာ မရှိပါ — အခု တန်ဖိုးအတိုင်းပဲ ဖြစ်နေပါတယ်"}, 400

        warnings = []
        if new_limit is not None and new_limit < used_bytes:
            warnings.append(
                "New total GB is below data already used — the key will "
                "be data-full until the limit is raised.")
        if chat_changed and new_chat_id:
            warnings.append(
                f"⚠️ Key owner changed: TG ID {old_chat_id or '—'} → "
                f"{new_chat_id}. History/restore/renew now belong to "
                "the new owner.")
        elif chat_changed:
            warnings.append(
                "⚠️ Key owner cleared — the key is unassigned. "
                "Purchase history stays with the previous owner.")

        # ── Apply on Outline: data first, then name, with rollback ──
        data_applied = False
        if data_changed:
            if not _apply_data_limit(api_url, key_id, new_limit):
                return {"error": "Could not update the data limit on the server; key not edited",
                        "message": "Server မှာ GB ပြင်မရလို့ key ကို မပြင်ပါ"}, 502
            data_applied = True
        name_applied = False
        if name_changed:
            if not _apply_name(api_url, key_id, new_name):
                rolled_back = _apply_data_limit(api_url, key_id, old_limit) \
                    if data_applied else True
                if rolled_back:
                    return {"error": "Could not rename the key on the server; edit rolled back",
                            "message": "Server မှာ နာမည်/သက်တမ်းရက် ပြင်မရလို့ အကုန် ပြန်ထားလိုက်ပါပြီ"}, 502
                # Partial: data changed, name/owner/expiry did not.
                # Persist the truth (new limit, old identity) plainly.
                return _persist_and_report(
                    server_id, key_id, entry, admin_id, plan,
                    old_name=old_name, new_name=old_name,
                    old_chat_id=old_chat_id, new_chat_id=old_chat_id,
                    old_expiry=old_expiry, new_expiry=old_expiry,
                    old_limit=old_limit, new_limit=new_limit,
                    used_bytes=used_bytes, warnings=warnings,
                    partial="Data limit was changed but the rename "
                            "failed and could not be rolled back.")
            name_applied = True

        try:
            return _persist_and_report(
                server_id, key_id, entry, admin_id, plan,
                old_name=old_name, new_name=new_name,
                old_chat_id=old_chat_id, new_chat_id=new_chat_id,
                old_expiry=old_expiry, new_expiry=new_expiry,
                old_limit=old_limit, new_limit=new_limit,
                used_bytes=used_bytes, warnings=warnings)
        except Exception:
            # Outline changed but our records did not: try to put the
            # server back exactly as it was.
            rolled_back = True
            if name_applied:
                rolled_back = _apply_name(api_url, key_id, old_name) \
                    and rolled_back
            if data_applied:
                rolled_back = _apply_data_limit(api_url, key_id, old_limit) \
                    and rolled_back
            if rolled_back:
                return {"error": "Could not save the edit; server change rolled back",
                        "message": "မှတ်တမ်း သိမ်းမရလို့ server ကိုပါ ပြန်ထားလိုက်ပါပြီ"}, 502
            return {"error": "partial_edit",
                    "message": "Server မှာ ပြင်ပြီးပေမယ့် မှတ်တမ်း သိမ်းမရပါ — "
                               "Keys စာရင်းကို Sync လုပ်ပြီး ပြန်စစ်ပါ",
                    "new_name": new_name,
                    "new_chat_id": new_chat_id,
                    "new_expire_date": new_expiry.strftime("%d.%m.%Y")
                    if new_expiry else None,
                    "new_limit_bytes": new_limit}, 502
    finally:
        if lock is True:
            kv.redis_delete(lock_key)


def _persist_and_report(server_id, key_id, entry, admin_id, plan, *,
                        old_name, new_name, old_chat_id, new_chat_id,
                        old_expiry, new_expiry,
                        old_limit, new_limit, used_bytes, warnings,
                        partial=None):
    """Write registry + purchase record to match the server, audit, reply.

    Raises only when the registry write itself fails (the caller then
    attempts an Outline rollback); a missing purchase record is normal
    for admin/manual keys and is reported, not an error.
    """
    from bot_app.services.registry import update_persistent_key_fields

    access_url = _with_name_fragment(entry.get("access_url", ""), new_name)
    identity_edit = "name" in plan or "chat_id" in plan
    updated = update_persistent_key_fields(
        server_id, key_id, name=new_name, access_url=access_url,
        limit_bytes=new_limit,
        expire_date=new_expiry.strftime("%d.%m.%Y") if new_expiry else None,
        # Only an identity edit may rewrite the owner; an expiry/GB
        # edit must never silently reassign (or clear) it.
        chat_id=new_chat_id if identity_edit and partial is None else ...)
    if updated is None:
        raise RuntimeError("registry row vanished during edit")

    purchase = {"updated": False, "moved": False}
    try:
        from bot_app.services.orders import (map_key_to_order,
                                             update_purchase_record_for_key_edit)
        purchase = update_purchase_record_for_key_edit(
            old_chat_id or None, entry.get("access_url", ""),
            expire_date=(new_expiry.strftime("%d.%m.%Y")
                         if new_expiry and plan["expiry_mode"] != "keep"
                         else None),
            disp_gb=_fmt_gb(new_limit) if plan["data_mode"] != "keep" else None,
            new_vpn_key=access_url,
            # Owner change moves the newest record; clearing the
            # owner leaves history where it is (helper enforces).
            new_chat_id=new_chat_id if identity_edit and partial is None
            else None)
        # key_orders is keyed by key name — keep the order lookup
        # working under the new name after a rename.
        order_id = str(entry.get("order_id") or "")
        if new_name != old_name and order_id and order_id != "N/A":
            map_key_to_order(new_name, order_id)
    except Exception:
        purchase = {"updated": False, "moved": False}
    purchase_updated = bool(purchase.get("updated"))

    try:
        from bot_app.services.slips import record_audit_log
        record_audit_log(
            admin_id=admin_id, action="KEY_EDIT", target_type="key",
            target_id=str(key_id),
            details={
                "server": str(server_id),
                "chat_id": new_chat_id,
                "old_chat_id": old_chat_id,
                "new_chat_id": new_chat_id,
                "old_name": old_name,
                "new_name": new_name,
                "expiry_mode": plan["expiry_mode"],
                "data_mode": plan["data_mode"],
                "old_expire_date": old_expiry.strftime("%d.%m.%Y") if old_expiry else None,
                "new_expire_date": new_expiry.strftime("%d.%m.%Y") if new_expiry else None,
                "old_limit_bytes": old_limit,
                "new_limit_bytes": new_limit,
                "used_bytes": used_bytes,
                "purchase_updated": purchase_updated,
                "purchase_moved": bool(purchase.get("moved")),
                "partial": partial,
            })
    except Exception:
        pass

    payload = {
        "success": partial is None,
        "partial": partial,
        "key": updated,
        "old_name": old_name,
        "new_name": new_name,
        "old_chat_id": old_chat_id,
        "new_chat_id": new_chat_id,
        "old_expire_date": old_expiry.strftime("%d.%m.%Y") if old_expiry else None,
        "new_expire_date": new_expiry.strftime("%d.%m.%Y") if new_expiry else None,
        "old_limit_bytes": old_limit,
        "new_limit_bytes": new_limit,
        "used_bytes": used_bytes,
        "purchase_updated": purchase_updated,
        "purchase_moved": bool(purchase.get("moved")),
        "warnings": warnings,
    }
    return payload, 502 if partial else 200
