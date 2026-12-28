"""Orders, plans, mappings, sales, redeem codes, purchase history."""

import json
import os
import re
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from bot_app.timeutil import myanmar_now, myanmar_today

from bot_app.config import PLANS
from bot_app.storage.kv import (
    KvUnavailableError, clear_kv_cache, kv_configured, redis_delete,
    redis_get, redis_get_field, redis_get_strict, redis_set, redis_set_nx,
)
from bot_app.storage.paths import (ADMIN_MSG_MAP_FILE, KEY_ORDERS_FILE, MAPPING_FILE,
                             ORDERS_FILE, REDEEM_FILE, REPLACEMENT_MSG_MAP_FILE,
                             SALES_FILE, STATE_FILE, USER_HISTORY_FILE)


# Whole-blob write guard (2026-12-28 audit): every blob below holds ALL
# customers in one KV value, so concurrent read-modify-writes lost each
# other's records, and a KV read failure read as {} / [] and was then
# written back over the real blob. Writers now (a) serialise on a
# per-blob lock and (b) load strict — a KV outage raises
# RuntimeError("blob_unavailable") and nothing is written. Display
# readers keep the lenient loaders.
@contextmanager
def _blob_lock(key):
    lock_key = f"blob_lock:{key}"
    lock = None
    # ~8 s wait (was ~2 s): a legitimate buy/renew queued behind a
    # slow blob writer must not fail closed (audit 2026-12-28).
    for attempt in range(54):
        lock = redis_set_nx(lock_key, 30)
        if lock is not False:
            break
        time.sleep(0.15)
    if lock is False or (lock is None and kv_configured()):
        raise RuntimeError("blob_unavailable")
    try:
        yield
    finally:
        if lock is True:
            redis_delete(lock_key)


def _load_blob(key, file_path, default, fresh=False, strict=False):
    if strict and kv_configured():
        clear_kv_cache(key)
        try:
            data = redis_get_strict(key)
        except KvUnavailableError as exc:
            raise RuntimeError("blob_unavailable") from exc
        return data if isinstance(data, type(default)) else type(default)()
    data = redis_get(key, fresh=fresh)
    if data is not None:
        return data
    if file_path and os.path.exists(file_path):
        try:
            with open(file_path, 'r') as f:
                return json.load(f)
        except Exception:
            pass
    return type(default)()


def load_all_user_history(fresh=False, strict=False):
    # Read-modify-write callers clear_kv_cache() first (or pass
    # fresh=True): the 60 s display cache must never feed a
    # whole-blob overwrite (see kv._CACHE_TTL_BY_KEY).
    return _load_blob("user_purchases_data", USER_HISTORY_FILE, {},
                      fresh=fresh, strict=strict)

PURCHASE_TYPE_LABELS = {
    "renewal": "♻️ Renew",
    "auto_renew": "🔁 Auto Renew",
    "new": "🔑 Key",
    "points": "🎁 Points Key",
    "promo": "🎁 Promo Key",
    "manual": "⚡ Manual Plan",
    "replacement": "🔄 Replacement",
    "unknown": "🔑 Key",
}


def purchase_type_fields(is_renewal=False, purchase_type=None):
    """Canonical renew/new marker stored on every purchase/sale record.

    Owner 2026-12-24: an admin sale alert / history row must say whether
    the customer renewed an existing key or bought a new one. Both
    stores (sales_history + user_purchases_data) carry the same fields
    so Bot, App, Mini App, Auto Renew and Control Center all agree.
    """
    if purchase_type is None:
        purchase_type = "renewal" if is_renewal else "new"
    if purchase_type in ("renewal", "auto_renew"):
        is_renewal = True
    return {
        "is_renewal": bool(is_renewal),
        "renew": bool(is_renewal),
        "purchase_type": purchase_type,
        "purchase_label": PURCHASE_TYPE_LABELS.get(
            purchase_type, PURCHASE_TYPE_LABELS["unknown"]),
    }


def purchase_label(record):
    """Display label for a purchase/sale record (old rows included)."""
    if not isinstance(record, dict):
        return PURCHASE_TYPE_LABELS["unknown"]
    if record.get("replacement"):
        return PURCHASE_TYPE_LABELS["replacement"]
    # Canonical label from purchase_type wins over the stored label so
    # a label rename (owner 2026-12-25: "🔑 New Key" -> "🔑 Key";
    # Renew already says Renew, so the other label is just Key)
    # also applies to records written before the rename.
    ptype = record.get("purchase_type")
    if ptype in PURCHASE_TYPE_LABELS:
        return PURCHASE_TYPE_LABELS[ptype]
    label = record.get("purchase_label")
    if label in ("🆕 Key အသစ်", "🔑 New Key"):
        return PURCHASE_TYPE_LABELS["new"]
    if label:
        return label
    if record.get("is_renewal") or record.get("renew"):
        return PURCHASE_TYPE_LABELS["renewal"]
    price = str(record.get("price_str") or "")
    if "Points" in price:
        return PURCHASE_TYPE_LABELS["points"]
    if "Promo" in price:
        return PURCHASE_TYPE_LABELS["promo"]
    return PURCHASE_TYPE_LABELS["unknown"]


def _annotate_purchase_types(records):
    """Fill renew/new fields on records that predate the marker.

    A later record carrying the SAME ss:// key as an earlier record
    for the same customer is a renewal (the key itself never changed);
    the first record for a key is the new-key purchase. Explicit
    markers written at purchase time always win. Records with no key
    link stay "unknown" rather than guessing.
    """
    from bot_app.utils import clean_ss_url
    seen_keys = set()

    def _sort_key(pair):
        raw = str(pair[1].get("timestamp") or pair[1].get("date") or "")
        for fmt in ("%d/%m/%Y (%I:%M %p)", "%Y-%m-%d %H:%M:%S",
                    "%d.%m.%Y", "%d/%m/%Y", "%Y-%m-%d"):
            try:
                return (datetime.strptime(raw.strip(), fmt), pair[0])
            except ValueError:
                continue
        return (datetime.min, pair[0])

    ordered = sorted(enumerate(records), key=_sort_key)
    for _idx, record in ordered:
        if not isinstance(record, dict):
            continue
        if "_explicit_type" in record:
            if not record.pop("_explicit_type") and not (
                    record.get("is_renewal") or record.get("renew")):
                record.pop("purchase_type", None)
                record.pop("purchase_label", None)
        cleaned = clean_ss_url(record.get("vpn_key") or "")
        if cleaned in ("", "N/A"):
            cleaned = ""
        already_seen = bool(cleaned and cleaned in seen_keys)
        if cleaned:
            seen_keys.add(cleaned)
        if record.get("purchase_type"):
            record["purchase_label"] = purchase_label(record)
            record["is_renewal"] = bool(
                record.get("is_renewal") or record.get("renew")
                or record.get("purchase_type") in ("renewal", "auto_renew"))
            record["renew"] = record["is_renewal"]
            continue
        if record.get("is_renewal") or record.get("renew"):
            record.update(purchase_type_fields(is_renewal=True))
        elif "Points" in str(record.get("price_str") or ""):
            record.update(purchase_type_fields(purchase_type="points"))
        elif "Promo" in str(record.get("price_str") or ""):
            record.update(purchase_type_fields(purchase_type="promo"))
        elif cleaned and already_seen:
            record.update(purchase_type_fields(is_renewal=True))
        elif cleaned:
            record.update(purchase_type_fields(is_renewal=False))
        else:
            record.update(purchase_type_fields(purchase_type="unknown"))
    return records


def save_user_purchase_record(chat_id, order_id, plan_name, disp_gb, months_count, price_str, server_num, expire_date, vpn_key, plan_code=None, is_renewal=False, purchase_type=None):
    with _blob_lock("user_purchases_data"):
        clear_kv_cache("user_purchases_data")  # writer: never mutate a cached copy
        history_data = load_all_user_history(strict=True)
        uid = str(chat_id)
        if uid not in history_data:
            history_data[uid] = []
        
        now = myanmar_now()
        record = {
            "timestamp": now.strftime("%d/%m/%Y (%I:%M %p)"),
            "order_id": order_id if order_id else "N/A",
            "plan_name": plan_name,
            "plan_code": plan_code,
            "disp_gb": disp_gb,
            "months": months_count,
            "price_str": price_str,
            "server": str(server_num),
            "expire_date": expire_date,
            "vpn_key": vpn_key,
            **purchase_type_fields(is_renewal=is_renewal,
                                   purchase_type=purchase_type),
        }
        history_data[uid].append(record)
        redis_set("user_purchases_data", history_data)
        try:
            with open(USER_HISTORY_FILE, 'w') as f:
                json.dump(history_data, f)
        except:
            pass

def update_purchase_key_for_replacement(chat_id, old_vpn_key, new_vpn_key, new_server_num):
    with _blob_lock("user_purchases_data"):
        """Bot Update #48 (owner 2026-12-20): admin replacement swaps the
        purchase record in place — same order_id, new vpn_key + server,
        marked replacement — so the app auto-swaps My Keys and History
        shows "Replacement", never "Free". Returns True when a record matched."""
        from bot_app.utils import clean_ss_url
        clear_kv_cache("user_purchases_data")  # writer: never mutate a cached copy
        history_data = load_all_user_history(strict=True)
        records = history_data.get(str(chat_id), [])
        old_clean = clean_ss_url(old_vpn_key or "")
        matched = False
        # Newest record wins (audit 2026-12-28): renewals append
        # records carrying the SAME vpn_key, so first-match updated
        # the oldest purchase and left the current record pointing
        # at the dead key (My Keys / renew picker broke).
        for r in reversed(records):
            if old_clean and clean_ss_url(r.get("vpn_key", "")) == old_clean:
                r["vpn_key"] = new_vpn_key
                r["server"] = str(new_server_num)
                r["replacement"] = True
                matched = True
                break
        if matched:
            redis_set("user_purchases_data", history_data)
            try:
                with open(USER_HISTORY_FILE, 'w') as f:
                    json.dump(history_data, f)
            except Exception:
                pass
        return matched


def update_purchase_record_for_key_edit(chat_id, vpn_key, *, expire_date=None,
                                        disp_gb=None, new_vpn_key=None,
                                        new_chat_id=None):
    with _blob_lock("user_purchases_data"):
        return _update_purchase_record_for_key_edit_locked(
            chat_id, vpn_key, expire_date=expire_date, disp_gb=disp_gb,
            new_vpn_key=new_vpn_key, new_chat_id=new_chat_id)


def _update_purchase_record_for_key_edit_locked(chat_id, vpn_key, *,
                                            expire_date=None,
                                            disp_gb=None,
                                            new_vpn_key=None,
                                            new_chat_id=None):
    """Reflect an admin key edit (expiry / GB / owner) in purchase History.

    Only the NEWEST record for this key is updated — older records for the
    same ss:// URL are earlier purchases/renewals and stay as history
    under whoever bought them. Matching is by clean ss:// URL
    (fragment/name ignored); when the owner is unknown every customer's
    records are searched, but a chat_id, when given, scopes the search
    so another customer's identical-looking record is never touched.

    When ``new_chat_id`` differs from the record's current owner, that
    newest record MOVES to the new owner's history (the key now belongs
    to them: History/restore/renew follow the new owner). Clearing the
    owner (``new_chat_id=""``) never moves or deletes history — it stays
    with the previous owner. Returns
    ``{"updated": bool, "moved": bool, "from_chat_id": str|None,
    "to_chat_id": str|None}``. Sales accounting is never written here.
    """
    from bot_app.utils import clean_ss_url
    result = {"updated": False, "moved": False,
              "from_chat_id": None, "to_chat_id": None}
    target = clean_ss_url(vpn_key or "")
    if not target:
        return result
    clear_kv_cache("user_purchases_data")  # writer: never mutate a cached copy
    history_data = load_all_user_history(strict=True)
    owners = [str(chat_id)] if chat_id else list(history_data.keys())
    best = None  # (timestamp, owner, index)
    for owner in owners:
        for idx, record in enumerate(history_data.get(owner, []) or []):
            if not isinstance(record, dict):
                continue
            if clean_ss_url(record.get("vpn_key", "")) != target:
                continue
            stamp = _parse_record_date(record.get("timestamp"))
            rank = (stamp.toordinal() if stamp else 0, idx)
            if best is None or rank >= best[0]:
                best = (rank, owner, idx)
    if best is None:
        return result
    _, owner, idx = best
    record = history_data[owner][idx]
    if expire_date is not None:
        record["expire_date"] = expire_date
    if disp_gb is not None:
        record["disp_gb"] = disp_gb
    if new_vpn_key:
        record["vpn_key"] = new_vpn_key
    result["updated"] = True
    result["from_chat_id"] = str(owner)
    destination = str(new_chat_id).strip() if new_chat_id else ""
    if destination and destination != str(owner):
        # Owner change: the newest record follows the key. It is
        # appended (newest last, matching save order); older records
        # for the same key stay with the previous owner as history.
        history_data[owner].pop(idx)
        history_data.setdefault(destination, []).append(record)
        result["moved"] = True
        result["to_chat_id"] = destination
    redis_set("user_purchases_data", history_data)
    try:
        with open(USER_HISTORY_FILE, 'w') as f:
            json.dump(history_data, f)
    except Exception:
        pass
    return result


def _parse_record_date(value):
    """Parse a stored date/datetime string to a date, or None.

    Accepts the formats this codebase writes: DD.MM.YYYY (expire_date),
    DD/MM/YYYY (HH:MM AM) (purchase timestamp), YYYY-MM-DD[ HH:MM:SS]
    (sales timestamp). Unknown markers ("မသိရှိပါ", "N/A", "Recent")
    return None — never guess an expiry we cannot prove.
    """
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%d.%m.%Y", "%d.%m.%y", "%d/%m/%Y (%I:%M %p)",
                "%d/%m/%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def purchase_record_is_gone(record, today=None):
    """Bot Update #53 (owner 2026-12-21): True when the record's key is
    gone from the server, so it must disappear from App History and
    stop accumulating in the database.

    The nightly cron deletes a key the day AFTER its expiry date, and
    the app already auto-removes History entries expired >1 day, so a
    record is "gone" only when its expiry is more than one day past:
    expiry day itself (Today Expired, still usable/renewable) and the
    day after are kept.

    Records whose expiry cannot be proven are KEPT: unknown expiry,
    unlimited plans. One exception — a legacy sales row resurrected
    into History with no key link and no expiry: its sale timestamp +
    30 days x months is the latest the key could have lived, so past
    that (+1 day) it is gone too. Sales accounting itself is never
    deleted; this only governs History display / purchase records.
    """
    if not isinstance(record, dict):
        return False
    if "unlimited" in str(record.get("disp_gb") or "").lower():
        return False
    today = today or myanmar_today()
    cutoff = today - timedelta(days=1)  # gone when expiry < cutoff
    expiry = _parse_record_date(record.get("expire_date"))
    if expiry is not None:
        return expiry < cutoff
    vpn_key = str(record.get("vpn_key") or "").strip()
    if vpn_key and vpn_key != "N/A":
        return False  # real key, unknown expiry — cannot prove gone
    bought = _parse_record_date(record.get("timestamp"))
    if bought is None:
        return False
    try:
        months = int(record.get("months") or 1)
    except (TypeError, ValueError):
        months = 1
    if months <= 0:
        return False
    return bought + timedelta(days=30 * months) < cutoff


def cleanup_expired_purchase_records(today=None):
    """Prune gone purchase records from ``user_purchases_data``.

    Delegates to ``services.cleanup`` (backup first, dry-run
    planning, snapshot-identical deletion). Registry rows are left
    to the nightly full cleanup; sales accounting is untouched.
    Returns the number of purchase records removed.
    """
    from bot_app.services.cleanup import run_cleanup
    report = run_cleanup(dry_run=False, today=today,
                         include_registry=False)
    return report["purchases_deleted"]


def get_user_combined_purchase_records(chat_id, _registry_out=None):
    # _registry_out (optional dict): receives the registry snapshot
    # this call already loaded under "registry", so the App purchases
    # handler can compute live key fields from the SAME snapshot
    # instead of loading/deep-copying the whole registry a second
    # (and sometimes third) time per poll (2026-12-27 CPU audit).
    from bot_app.services.registry import is_phantom_registry_entry, load_persistent_keys
    from bot_app.utils import clean_ss_url, bytes_to_gb
    # Sync speed (owner 2026-12-21): the KV loads below are
    # independent read-only loads, each a Supabase round-trip; fetch
    # them in parallel instead of sequentially. Safe because the HTTP
    # session is thread-local (helpers/http_session.py), the KV read
    # cache is plain dict get/set, and none of these loaders writes.
    # Egress: the purchases blob holds EVERY customer's history, so
    # read only this customer's slice server-side (redis_get_field).
    # On any slice failure fall back to the whole-blob loader, which
    # also owns the dev/file fallback. key_orders is only needed to
    # correlate a legacy sale whose order is not already in the
    # customer's records, so it is loaded lazily below instead of on
    # every history sync.
    def _own_records():
        ok, own = redis_get_field("user_purchases_data", str(chat_id))
        if ok:
            return list(own) if isinstance(own, list) else []
        return list(load_all_user_history().get(str(chat_id), []))

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_records = pool.submit(_own_records)
        f_sales = pool.submit(load_sales_history)
        f_registry = pool.submit(load_persistent_keys)
        records = f_records.result()
        sales = f_sales.result()
        persistent_registry = f_registry.result()
    if _registry_out is not None:
        _registry_out["registry"] = persistent_registry
    known_orders = set(r.get("order_id") for r in records if r.get("order_id") and r.get("order_id") != "N/A")
    known_keys = set(clean_ss_url(r.get("vpn_key", "")) for r in records if r.get("vpn_key") and r.get("vpn_key") != "N/A")

    user_sales = [s for s in sales if str(s.get("chat_id")) == str(chat_id)]
    # key_orders map: key name (lower) -> order id, for correlating a
    # legacy sale row with the registry entry minted for that order.
    # Loaded only when a legacy sale actually needs correlating.
    if any(s.get("order_id", "N/A") != "N/A"
           and s.get("order_id") not in known_orders for s in user_sales):
        key_orders_map = load_key_orders()
    else:
        key_orders_map = {}
    order_to_key_name = {str(v): k for k, v in key_orders_map.items() if v}

    for s in user_sales:
        s_ord = s.get("order_id", "N/A")
        if s_ord != "N/A" and s_ord in known_orders:
            continue

        srv_num = str(s.get("server", "1"))
        matched_key_link = "N/A"
        exp_date_found = "မသိရှိပါ"

        # Audit M4: a legacy sale is linked to a registry key ONLY by
        # order correlation — the registry entry's own order_id, or the
        # key_orders map (key name -> order id). NEVER by chat+server
        # alone: the first registry key for that customer/server is
        # usually an OLDER key, and linking it makes History open the
        # wrong key. No correlation -> show the row with NO key link.
        for k_data in persistent_registry.values():
            if str(k_data.get("chat_id")) != str(chat_id):
                continue
            if str(k_data.get("server")) != srv_num:
                continue
            if is_phantom_registry_entry(k_data):
                continue
            entry_ord = str(k_data.get("order_id", "N/A"))
            name_key = (k_data.get("name", "") or "").strip().lower()
            correlated = (
                (s_ord != "N/A" and entry_ord == str(s_ord))
                or (s_ord != "N/A" and order_to_key_name.get(str(s_ord)) == name_key)
            )
            if correlated:
                matched_key_link = k_data.get("access_url", "N/A")
                exp_date_found = k_data.get("expire_date", "မသိရှိပါ")
                break

        p_info = PLANS.get(s.get("plan_code"), {})
        disp_gb = p_info.get("data", "N/A")

        legacy_rec = {
            "timestamp": s.get("timestamp", s.get("date", "N/A")),
            "order_id": s_ord,
            "plan_name": s.get("plan_name", "VPN Plan"),
            "disp_gb": disp_gb,
            "months": s.get("months", 1),
            "price_str": f"{s.get('price', 0):,} Ks",
            "server": srv_num,
            "expire_date": exp_date_found,
            "vpn_key": matched_key_link,
            **purchase_type_fields(
                is_renewal=bool(s.get("is_renewal") or s.get("renew")),
                purchase_type=s.get("purchase_type")),
            "_explicit_type": bool(s.get("purchase_type")),
        }
        records.append(legacy_rec)
        if s_ord != "N/A":
            known_orders.add(s_ord)
        if matched_key_link and matched_key_link != "N/A":
            cleaned_m = clean_ss_url(matched_key_link)
            if cleaned_m:
                known_keys.add(cleaned_m)

    # Merge any keys from persistent_registry owned by chat_id not already represented
    for k_data in persistent_registry.values():
        if str(k_data.get("chat_id")) != str(chat_id):
            continue
        # Phantom legacy rows (ord_ / "N/A" / server "?") are not keys
        # and must never surface as a purchase record (audit M13).
        if is_phantom_registry_entry(k_data):
            continue
        access_url = (k_data.get("access_url") or "").strip()
        if not access_url or access_url == "N/A":
            continue
        cleaned_url = clean_ss_url(access_url)
        if cleaned_url and cleaned_url in known_keys:
            continue
        k_ord = k_data.get("order_id", "N/A")
        if k_ord != "N/A" and k_ord in known_orders:
            continue

        limit_b = k_data.get("limit_bytes")
        if limit_b:
            gb_val = bytes_to_gb(limit_b)
            disp_gb = f"{int(gb_val) if gb_val.is_integer() else gb_val} GB"
        else:
            disp_gb = "Unlimited"

        plan_name = "Outline VPN"
        if limit_b:
            if gb_val <= 30:
                plan_name = "Starter Plan"
            elif gb_val <= 60:
                plan_name = "Basic Plan"
            elif gb_val <= 80:
                plan_name = "Standard Plan"
            elif gb_val <= 110:
                plan_name = "Premium Plan"
            elif gb_val <= 160:
                plan_name = "VIP Plan"
            elif gb_val <= 210:
                plan_name = "Pro Plan"
            elif gb_val <= 550:
                plan_name = "Ultimate VIP Plan"

        reg_rec = {
            "timestamp": k_data.get("expire_date", "Recent"),
            "order_id": k_ord if k_ord != "N/A" else f"k_{k_data.get('key_id', '')}",
            "plan_name": plan_name,
            "plan_code": next((c for c, pl in PLANS.items() if pl.get("name") == plan_name), None),
            "disp_gb": disp_gb,
            "months": 1,
            "price_str": "0 Ks",
            "server": str(k_data.get("server", "1")),
            "expire_date": k_data.get("expire_date", "မသိရှိပါ"),
            "vpn_key": access_url,
            "key_id": str(k_data.get("key_id", "")),
            **purchase_type_fields(purchase_type="unknown"),
        }
        records.append(reg_rec)
        if cleaned_url:
            known_keys.add(cleaned_url)
        if k_ord != "N/A":
            known_orders.add(k_ord)

    return _annotate_purchase_types(records)

# 🔍 OCR Space Helper Functions

def load_orders(fresh=False, strict=False):
    return _load_blob("orders_data", ORDERS_FILE, {}, fresh=fresh, strict=strict)

def save_order(order_id, order_data):
    with _blob_lock("orders_data"):
        clear_kv_cache("orders_data")  # writer: never mutate a cached copy
        orders = load_orders(strict=True)
        orders[str(order_id)] = order_data
        redis_set("orders_data", orders)
        try:
            with open(ORDERS_FILE, 'w') as f:
                json.dump(orders, f)
        except:
            pass

def load_key_orders(fresh=False, strict=False):
    return _load_blob("key_orders", KEY_ORDERS_FILE, {}, fresh=fresh, strict=strict)

def map_key_to_order(key_name, order_id):
    with _blob_lock("key_orders"):
        if not order_id or not key_name:
            return
        clear_kv_cache("key_orders")  # writer: never mutate a cached copy
        data = load_key_orders(strict=True)
        clean_k = key_name.strip().lower()
        data[clean_k] = str(order_id)
        redis_set("key_orders", data)
        try:
            with open(KEY_ORDERS_FILE, 'w') as f:
                json.dump(data, f)
        except:
            pass

def get_order_id_for_key(key_name):
    data = load_key_orders()
    clean_k = key_name.strip().lower()
    return data.get(clean_k, "N/A")

def save_user_id(chat_id):
    # Called on most bot interactions. A cached list that already
    # contains the id proves membership (ids are only ever appended),
    # so the common case costs no Supabase read at all; only a
    # possibly-new id pays a fresh whole-blob load before appending.
    users = redis_get("all_users") or []
    if str(chat_id) in [str(u) for u in users]:
        return
    try:
        with _blob_lock("all_users"):
            users = load_all_users(strict=True)
            if str(chat_id) not in [str(u) for u in users]:
                users.append(str(chat_id))
                redis_set("all_users", users)
    except RuntimeError:
        pass  # tracking only; never overwrite the list on KV outage

def load_all_users(fresh=False, strict=False):
    return _load_blob("all_users", None, [], fresh=fresh, strict=strict)

def load_user_plans(fresh=False, strict=False):
    return _load_blob("user_plans", STATE_FILE, {}, fresh=fresh, strict=strict)

def save_user_plan(chat_id, plan_data):
    with _blob_lock("user_plans"):
        clear_kv_cache("user_plans")  # writer: never mutate a cached copy
        plans = load_user_plans(strict=True)
        plans[str(chat_id)] = plan_data
        redis_set("user_plans", plans)
        try:
            with open(STATE_FILE, 'w') as f:
                json.dump(plans, f)
        except:
            pass

def load_key_mappings(fresh=False, strict=False):
    return _load_blob("key_mappings", MAPPING_FILE, {}, fresh=fresh, strict=strict)

def save_key_mapping(clean_name, chat_id):
    with _blob_lock("key_mappings"):
        clear_kv_cache("key_mappings")  # writer: never mutate a cached copy
        mappings = load_key_mappings(strict=True)
        mappings[clean_name.strip().lower()] = str(chat_id)
        redis_set("key_mappings", mappings)
        try:
            with open(MAPPING_FILE, 'w') as f:
                json.dump(mappings, f)
        except:
            pass

def load_sales_history(fresh=False, strict=False):
    return _load_blob("sales_history", SALES_FILE, [], fresh=fresh, strict=strict)

def save_sale_transaction(server_num, chat_id, plan_code, plan_name, months_count, price_int, order_id=None, is_renewal=False, purchase_type=None):
    with _blob_lock("sales_history"):
        clear_kv_cache("sales_history")  # writer: never mutate a cached copy
        sales = load_sales_history(strict=True)
        now = myanmar_now()
        sale_data = {
            "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
            "date": now.strftime("%Y-%m-%d"),
            "year": now.year,
            "month": now.month,
            "server": str(server_num),
            "chat_id": str(chat_id),
            "plan_code": plan_code,
            "plan_name": plan_name,
            "plan_code": plan_code,
            "months": months_count,
            "price": int(price_int) if price_int else 0,
            "order_id": order_id or "N/A",
            **purchase_type_fields(is_renewal=is_renewal,
                                   purchase_type=purchase_type),
        }
        sales.append(sale_data)
        redis_set("sales_history", sales)
        try:
            with open(SALES_FILE, 'w') as f:
                json.dump(sales, f)
        except:
            pass

def save_admin_msg_map(target_chat_id, admin_msg_dict):
    try:
        clear_kv_cache("admin_msg_map")
        data = _load_blob("admin_msg_map", None, {}, strict=True)
        data[str(target_chat_id)] = admin_msg_dict
        redis_set("admin_msg_map", data)
    except:
        pass

def get_admin_msg_map(target_chat_id):
    try:
        data = _load_blob("admin_msg_map", None, {}, strict=False)
        if not data and os.path.exists(ADMIN_MSG_MAP_FILE):
            with open(ADMIN_MSG_MAP_FILE, 'r') as f:
                data = json.load(f)
        return data.get(str(target_chat_id), {})
    except:
        return {}

def save_replacement_msg_map(request_key, admin_msg_dict):
    try:
        clear_kv_cache("replacement_msg_map")
        data = _load_blob("replacement_msg_map", None, {}, strict=True)
        data[str(request_key)] = admin_msg_dict
        redis_set("replacement_msg_map", data)
    except:
        pass

def get_replacement_msg_map(request_key):
    try:
        data = _load_blob("replacement_msg_map", None, {}, strict=False)
        if not data and os.path.exists(REPLACEMENT_MSG_MAP_FILE):
            with open(REPLACEMENT_MSG_MAP_FILE, 'r') as f:
                data = json.load(f)
        return data.get(str(request_key), {})
    except:
        return {}

# 🎟️ Wallet Amount Redeem Code Storage System

def load_redeem_codes(strict=False):
    return _load_blob("redeem_codes", REDEEM_FILE, {}, strict=strict)

def save_redeem_codes(codes):
    with _blob_lock("redeem_codes"):
        return _save_redeem_codes_locked(codes)


def _save_redeem_codes_locked(codes):
    redis_set("redeem_codes", codes)
    try:
        with open(REDEEM_FILE, 'w') as f:
            json.dump(codes, f)
    except:
        pass


def is_code_expired(info: dict) -> bool:
    """True when a redeem code carries an ``expires_at`` in the past.

    Codes without ``expires_at`` (Telegram-generated) never expire. An
    unparseable timestamp is treated as not expired so a bad record can
    never lock out redemption silently — the dashboard shows the raw string.
    """
    raw = (info or {}).get("expires_at")
    if not raw:
        return False
    try:
        from datetime import datetime
        return datetime.strptime(str(raw), "%d/%m/%Y %I:%M %p") < myanmar_now()
    except (ValueError, TypeError):
        return False


# --- Admin purchase history (unified cross-store feed) ----------------------

# Each wallet purchase is written to two stores: ``sales_history`` (revenue-grade,
# numeric price) below, and ``user_purchases_data`` (display record with vpn_key /
# expire_date) keyed by chat_id above. The admin view needs both shapes, so merge
# them per order_id — same dedup rule as get_user_combined_purchase_records.

_HISTORY_TS_FMT = "%d/%m/%Y (%I:%M %p)"
_SALE_TS_FMT = "%Y-%m-%d %H:%M:%S"


def _parse_purchase_ts(raw, fmt):
    """Parse a stored timestamp; return a naive datetime or None."""
    from datetime import datetime
    try:
        return datetime.strptime(str(raw or "").strip(), fmt)
    except (ValueError, TypeError):
        return None


def _price_str_to_int(price_str):
    """Best-effort "5,000 Ks" -> 5000 (0 for free/"0 Ks (Points)" records)."""
    match = re.search(r"[\d,]+", str(price_str or ""))
    if not match:
        return 0
    try:
        return int(match.group(0).replace(",", ""))
    except ValueError:
        return 0


def get_purchase_history(days=None, server=None, search=None, limit=500):
    """Newest-first purchase feed merging both purchase stores.

    ``days`` keeps records from the last N Myanmar-time days, ``server``
    filters by server id (exact string, "VIP" included), ``search`` matches
    chat_id / order_id / plan name / customer name. Points-redemption
    records (kind "points", written only to user_purchases_data) are included
    and excluded from revenue sums. Returns summary counters computed over the
    server/search filter but before the days window, plus the (capped) items.
    """
    from bot_app.services.outline import get_server_display_name
    from bot_app.services.profiles import load_all_profiles

    history = load_all_user_history()
    sales = load_sales_history()
    profiles = load_all_profiles()

    merged = {}   # order_id -> item (detail record wins)
    extras = []   # records without a usable order_id, keyed by (chat_id, ts)

    def _server_name(sid):
        sid = str(sid or "")
        return get_server_display_name(sid) if sid.isdigit() else (sid or "—")

    def _finalize(item):
        profile = profiles.get(str(item.get("chat_id", "")), {})
        item["username"] = profile.get("username", "")
        item["full_name"] = profile.get("full_name", "")
        item["server_name"] = _server_name(item.get("server"))
        dt = item.get("_dt")
        item["ts"] = dt.strftime("%Y-%m-%dT%H:%M:%S") if dt else ""
        item["time_str"] = dt.strftime("%d/%m/%Y %H:%M") if dt else (item.get("timestamp") or "")
        del item["_dt"]
        return item

    # Detail store: one record per delivered purchase.
    for uid, records in history.items():
        for rec in records or []:
            order_id = rec.get("order_id") or "N/A"
            item = {
                "order_id": order_id,
                "chat_id": str(uid),
                "timestamp": rec.get("timestamp", ""),
                "_dt": _parse_purchase_ts(rec.get("timestamp"), _HISTORY_TS_FMT),
                "plan_name": rec.get("plan_name", ""),
                "months": rec.get("months", 1),
                "disp_gb": rec.get("disp_gb", ""),
                "price": _price_str_to_int(rec.get("price_str")),
                "price_str": rec.get("price_str", ""),
                "server": str(rec.get("server", "")),
                "expire_date": rec.get("expire_date", ""),
                "vpn_key": rec.get("vpn_key", ""),
                "kind": "points" if "Points" in str(rec.get("price_str", "")) else "paid",
                "source": "history",
                **purchase_type_fields(
                    is_renewal=bool(rec.get("is_renewal") or rec.get("renew")),
                    purchase_type=rec.get("purchase_type")),
                "_explicit_type": bool(rec.get("purchase_type")),
            }
            if order_id != "N/A" and order_id not in merged:
                merged[order_id] = item
            else:
                extras.append(item)

    # Revenue store: fill chat_id/numeric price, add sales-only records.
    for s in sales:
        order_id = s.get("order_id") or "N/A"
        dt = _parse_purchase_ts(s.get("timestamp"), _SALE_TS_FMT)
        price = int(s.get("price", 0) or 0)
        if order_id != "N/A" and order_id in merged:
            item = merged[order_id]
            item["chat_id"] = item["chat_id"] or str(s.get("chat_id", ""))
            if item["kind"] != "points":
                item["price"] = price
                item["price_str"] = item["price_str"] or f"{price:,} Ks"
            item["source"] = "both"
            if s.get("purchase_type"):
                item["_explicit_type"] = True
            if s.get("is_renewal") or s.get("renew") or s.get("purchase_type") in ("renewal", "auto_renew"):
                item.update(purchase_type_fields(
                    is_renewal=True,
                    purchase_type=s.get("purchase_type") or "renewal"))
            if item["_dt"] is None:
                item["_dt"] = dt
            continue
        item = {
            "order_id": order_id,
            "chat_id": str(s.get("chat_id", "")),
            "timestamp": s.get("timestamp", ""),
            "_dt": dt,
            "plan_name": s.get("plan_name", ""),
            "months": s.get("months", 1),
            "disp_gb": "",
            "price": price,
            "price_str": f"{price:,} Ks",
            "server": str(s.get("server", "")),
            "expire_date": "",
            "vpn_key": "",
            "kind": "paid",
            "source": "sale",
            **purchase_type_fields(
                is_renewal=bool(s.get("is_renewal") or s.get("renew")),
                purchase_type=s.get("purchase_type")),
            "_explicit_type": bool(s.get("purchase_type")),
        }
        if order_id != "N/A":
            merged[order_id] = item
        else:
            extras.append(item)

    # Old rows without the marker: same key bought again = renewal.
    _by_customer = {}
    for _item in list(merged.values()) + extras:
        _by_customer.setdefault(str(_item.get("chat_id", "")), []).append(_item)
    for _rows in _by_customer.values():
        # Clear only the synthetic "new" default on rows that had no
        # marker at purchase time, so key repetition can upgrade a
        # later old row to renewal; explicit markers always win.
        _annotate_purchase_types(_rows)
    items = [_finalize(i) for i in merged.values()]
    extras = [_finalize(i) for i in extras]
    # N/A-order duplicates can exist in both stores; drop extras whose
    # (chat_id, ts) already appeared through a merged record.
    seen_keys = {(i["chat_id"], i["ts"]) for i in items}
    for item in extras:
        key = (item["chat_id"], item["ts"])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        items.append(item)

    q = (search or "").strip().lower()
    if server:
        items = [i for i in items if str(i.get("server")) == str(server)]
    if q:
        def _match(i):
            return (q in str(i.get("chat_id", "")).lower()
                    or q in str(i.get("order_id", "")).lower()
                    or q in str(i.get("plan_name", "")).lower()
                    or q in str(i.get("username", "")).lower()
                    or q in str(i.get("full_name", "")).lower())
        items = [i for i in items if _match(i)]

    def _paid(i):
        return i.get("kind") != "points"

    now = myanmar_now()
    today_s = now.strftime("%Y-%m-%d")
    month_s = now.strftime("%Y-%m")
    paid_items = [i for i in items if _paid(i)]
    # Counters key on the normalized ISO ts (both stores' raw formats differ).
    def _on(item, prefix):
        return str(item.get("ts", ""))[: len(prefix)] == prefix
    summary = {
        "today_revenue_ks": sum(i["price"] for i in paid_items if _on(i, today_s)),
        "today_count": sum(1 for i in items if _on(i, today_s)),
        "month_revenue_ks": sum(i["price"] for i in paid_items if _on(i, month_s)),
        "month_count": sum(1 for i in items if _on(i, month_s)),
    }

    items.sort(key=lambda i: i.get("ts") or "", reverse=True)
    if days:
        cutoff = (now - timedelta(days=int(days))).strftime("%Y-%m-%dT%H:%M:%S")
        items = [i for i in items if i.get("ts") and i["ts"] >= cutoff]

    if limit:
        items = items[: int(limit)]
    return {"total": len(items), "summary": summary, "items": items}
