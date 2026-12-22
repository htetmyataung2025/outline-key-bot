"""Orders, plans, mappings, sales, redeem codes, purchase history."""

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from bot_app.timeutil import myanmar_now, myanmar_today

from bot_app.config import PLANS
from bot_app.storage.kv import clear_kv_cache, redis_get, redis_get_field, redis_set
from bot_app.storage.paths import (ADMIN_MSG_MAP_FILE, KEY_ORDERS_FILE, MAPPING_FILE,
                             ORDERS_FILE, REDEEM_FILE, REPLACEMENT_MSG_MAP_FILE,
                             SALES_FILE, STATE_FILE, USER_HISTORY_FILE)


def load_all_user_history(fresh=False):
    # Read-modify-write callers clear_kv_cache() first (or pass
    # fresh=True): the 60 s display cache must never feed a
    # whole-blob overwrite (see kv._CACHE_TTL_BY_KEY).
    data = redis_get("user_purchases_data", fresh=fresh)
    if data is not None:
        return data
    if os.path.exists(USER_HISTORY_FILE):
        try:
            with open(USER_HISTORY_FILE, 'r') as f:
                return json.load(f)
        except:
            pass
    return {}

def save_user_purchase_record(chat_id, order_id, plan_name, disp_gb, months_count, price_str, server_num, expire_date, vpn_key, plan_code=None):
    clear_kv_cache("user_purchases_data")  # writer: never mutate a cached copy
    history_data = load_all_user_history()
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
        "vpn_key": vpn_key
    }
    history_data[uid].append(record)
    redis_set("user_purchases_data", history_data)
    try:
        with open(USER_HISTORY_FILE, 'w') as f:
            json.dump(history_data, f)
    except:
        pass

def update_purchase_key_for_replacement(chat_id, old_vpn_key, new_vpn_key, new_server_num):
    """Bot Update #48 (owner 2026-12-20): admin replacement swaps the
    purchase record in place — same order_id, new vpn_key + server,
    marked replacement — so the app auto-swaps My Keys and History
    shows "Replacement", never "Free". Returns True when a record matched."""
    from bot_app.utils import clean_ss_url
    clear_kv_cache("user_purchases_data")  # writer: never mutate a cached copy
    history_data = load_all_user_history()
    records = history_data.get(str(chat_id), [])
    old_clean = clean_ss_url(old_vpn_key or "")
    matched = False
    for r in records:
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
    """Bot Update #53: prune gone purchase records from the KV store
    (``user_purchases_data``) so old keys stop accumulating.

    Safety: only records proven gone by ``purchase_record_is_gone``
    are removed. Active/recent records, unknown-expiry and unlimited
    records, and replacement records are always kept. Sales history
    (accounting/stock) is untouched. Writes back only when something
    was removed. Returns the number of records removed.
    """
    clear_kv_cache("user_purchases_data")  # writer: never mutate a cached copy
    history_data = load_all_user_history()
    if not isinstance(history_data, dict):
        return 0
    # Owner 2026-12-22: keys deleted manually on the server (expiry
    # still future) are also purged from the database. Only when the
    # server probe succeeded and the key is absent, and the record is
    # at least a day old (never a just-bought key). Fail open.
    live_pw = {}
    try:
        from bot_app.services.outline import get_live_keys_by_server
        from bot_app.utils import parse_ss_key
        for sid, keys in (get_live_keys_by_server() or {}).items():
            pws = set()
            for k in keys or []:
                parsed = parse_ss_key(str(k.get("accessUrl") or ""))
                if parsed:
                    pws.add(parsed["password"])
            live_pw[str(sid)] = pws
    except Exception:
        live_pw = {}
    def _server_gone(r):
        if not live_pw or not isinstance(r, dict):
            return False
        sid = str(r.get("server") or "").strip()
        if sid not in live_pw:
            return False
        bought = _parse_record_date(r.get("timestamp"))
        if bought is None or bought >= (today or myanmar_today()):
            return False
        try:
            from bot_app.utils import parse_ss_key
            parsed = parse_ss_key(str(r.get("vpn_key") or ""))
        except Exception:
            return False
        return bool(parsed) and parsed["password"] not in live_pw[sid]
    removed = 0
    for uid in list(history_data.keys()):
        records = history_data.get(uid) or []
        kept = [r for r in records
                if not purchase_record_is_gone(r, today=today)
                and not _server_gone(r)]
        removed += len(records) - len(kept)
        if kept:
            history_data[uid] = kept
        else:
            del history_data[uid]
    if removed:
        redis_set("user_purchases_data", history_data)
        try:
            with open(USER_HISTORY_FILE, 'w') as f:
                json.dump(history_data, f)
        except Exception:
            pass
    return removed


def get_user_combined_purchase_records(chat_id):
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
            "vpn_key": matched_key_link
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
        }
        records.append(reg_rec)
        if cleaned_url:
            known_keys.add(cleaned_url)
        if k_ord != "N/A":
            known_orders.add(k_ord)

    return records

# 🔍 OCR Space Helper Functions

def load_orders(fresh=False):
    data = redis_get("orders_data", fresh=fresh)
    if data is not None:
        return data
    if os.path.exists(ORDERS_FILE):
        try:
            with open(ORDERS_FILE, 'r') as f:
                return json.load(f)
        except:
            pass
    return {}

def save_order(order_id, order_data):
    clear_kv_cache("orders_data")  # writer: never mutate a cached copy
    orders = load_orders()
    orders[str(order_id)] = order_data
    redis_set("orders_data", orders)
    try:
        with open(ORDERS_FILE, 'w') as f:
            json.dump(orders, f)
    except:
        pass

def load_key_orders(fresh=False):
    data = redis_get("key_orders", fresh=fresh)
    if data is not None:
        return data
    if os.path.exists(KEY_ORDERS_FILE):
        try:
            with open(KEY_ORDERS_FILE, 'r') as f:
                return json.load(f)
        except:
            pass
    return {}

def map_key_to_order(key_name, order_id):
    if not order_id or not key_name:
        return
    clear_kv_cache("key_orders")  # writer: never mutate a cached copy
    data = load_key_orders()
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
    clear_kv_cache("all_users")
    users = redis_get("all_users") or []
    if str(chat_id) not in [str(u) for u in users]:
        users.append(str(chat_id))
        redis_set("all_users", users)

def load_all_users(fresh=False):
    data = redis_get("all_users", fresh=fresh)
    if data is not None:
        return data
    return []

def load_user_plans(fresh=False):
    data = redis_get("user_plans", fresh=fresh)
    if data is not None:
        return data
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, 'r') as f:
                return json.load(f)
        except:
            pass
    return {}

def save_user_plan(chat_id, plan_data):
    clear_kv_cache("user_plans")  # writer: never mutate a cached copy
    plans = load_user_plans()
    plans[str(chat_id)] = plan_data
    redis_set("user_plans", plans)
    try:
        with open(STATE_FILE, 'w') as f:
            json.dump(plans, f)
    except:
        pass

def load_key_mappings(fresh=False):
    data = redis_get("key_mappings", fresh=fresh)
    if data is not None:
        return data
    if os.path.exists(MAPPING_FILE):
        try:
            with open(MAPPING_FILE, 'r') as f:
                return json.load(f)
        except:
            pass
    return {}

def save_key_mapping(clean_name, chat_id):
    clear_kv_cache("key_mappings")  # writer: never mutate a cached copy
    mappings = load_key_mappings()
    mappings[clean_name.strip().lower()] = str(chat_id)
    redis_set("key_mappings", mappings)
    try:
        with open(MAPPING_FILE, 'w') as f:
            json.dump(mappings, f)
    except:
        pass

def load_sales_history(fresh=False):
    data = redis_get("sales_history", fresh=fresh)
    if data is not None:
        return data
    if os.path.exists(SALES_FILE):
        try:
            with open(SALES_FILE, 'r') as f:
                return json.load(f)
        except:
            pass
    return []

def save_sale_transaction(server_num, chat_id, plan_code, plan_name, months_count, price_int, order_id=None):
    clear_kv_cache("sales_history")  # writer: never mutate a cached copy
    sales = load_sales_history()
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
        "order_id": order_id or "N/A"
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
        data = redis_get("admin_msg_map") or {}
        data[str(target_chat_id)] = admin_msg_dict
        redis_set("admin_msg_map", data)
    except:
        pass

def get_admin_msg_map(target_chat_id):
    try:
        data = redis_get("admin_msg_map") or {}
        if not data and os.path.exists(ADMIN_MSG_MAP_FILE):
            with open(ADMIN_MSG_MAP_FILE, 'r') as f:
                data = json.load(f)
        return data.get(str(target_chat_id), {})
    except:
        return {}

def save_replacement_msg_map(request_key, admin_msg_dict):
    try:
        clear_kv_cache("replacement_msg_map")
        data = redis_get("replacement_msg_map") or {}
        data[str(request_key)] = admin_msg_dict
        redis_set("replacement_msg_map", data)
    except:
        pass

def get_replacement_msg_map(request_key):
    try:
        data = redis_get("replacement_msg_map") or {}
        if not data and os.path.exists(REPLACEMENT_MSG_MAP_FILE):
            with open(REPLACEMENT_MSG_MAP_FILE, 'r') as f:
                data = json.load(f)
        return data.get(str(request_key), {})
    except:
        return {}

# 🎟️ Wallet Amount Redeem Code Storage System

def load_redeem_codes():
    data = redis_get("redeem_codes")
    if data is not None:
        return data
    if os.path.exists(REDEEM_FILE):
        try:
            with open(REDEEM_FILE, 'r') as f:
                return json.load(f)
        except:
            pass
    return {}

def save_redeem_codes(codes):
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
        }
        if order_id != "N/A":
            merged[order_id] = item
        else:
            extras.append(item)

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
