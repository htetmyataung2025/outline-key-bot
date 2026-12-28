"""Key lifecycle automation (owner 2026-12-22).

Three Bot/backend features, no App change:

1. Expiring reminder — 3 days and 1 day before expiry, Telegram DM
   (+ app inbox mirror) with a one-tap Renew button for that exact
   key. Deduped per key+expiry+threshold so cron/pinger retries
   never spam.
2. Server-down auto alert — probe enabled servers, Telegram-alert
   admins when one goes down (1 h dedupe per server, shared with
   the Control Center manual check) and again when it recovers.
   Driven by the daily cron AND the ~15 min reminder pinger, so a
   down server is caught within minutes, not next morning.
3. Auto Renew — per-key opt-in toggle in the Bot. Same-plan
   multiple keys are separate toggles (server+key id). On the
   expiry day itself the key renews automatically: same plan,
   main wallet only (bonus never pays a renewal), remaining GB
   and days carry over (``renew_specific_key``), JP/US stock cap
   respected, Off server / maintenance blocked. Success and
   failure (incl. insufficient main balance) are DM'd; a failed
   attempt retries on later runs the same day (e.g. after a
   top-up) but the failure notice is sent only once per expiry.

Storage: KV blobs with /tmp file fallback (tests/dev), same
pattern as orders/billing.
"""

import html
import json
import os
import random
import string
import time

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot_app.config import ADMIN_CHAT_IDS, PLANS
from bot_app.extensions import bot
from bot_app.storage.kv import (
    blob_lock, clear_kv_cache, kv_configured, redis_delete, redis_get,
    redis_set, redis_set_nx,
)
from bot_app.storage.paths import AUTO_RENEW_FILE, LIFECYCLE_STATE_FILE
from bot_app.timeutil import myanmar_now, myanmar_today

_AUTO_RENEW_KV = "auto_renew_keys"
_STATE_KV = "lifecycle_state"
REMINDER_DAYS = (3, 1)
_SERVER_ALERT_DEDUPE_S = 3600
# Auto-renew / reminders scan every server; on the 15-min pinger that
# is throttled to roughly hourly (daily cron forces). Server-down
# probing is NOT throttled — that is the point of the pinger.
_PERIODIC_THROTTLE_S = 50 * 60


# ── storage ──────────────────────────────────────────────────────────

def _load_blob(kv_key, file_path):
    data = redis_get(kv_key)
    if isinstance(data, dict):
        return data
    if os.path.exists(file_path):
        try:
            with open(file_path) as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _save_blob(kv_key, file_path, data):
    ok = bool(redis_set(kv_key, data))
    try:
        with open(file_path, "w") as f:
            json.dump(data, f)
        ok = True
    except Exception:
        pass
    return ok


def load_auto_renew():
    """{chat_id: {"server:key_id": entry}} — entry has enabled/plan_code."""
    return _load_blob(_AUTO_RENEW_KV, AUTO_RENEW_FILE)


def save_auto_renew(data):
    return _save_blob(_AUTO_RENEW_KV, AUTO_RENEW_FILE, data)


def _load_state():
    return _load_blob(_STATE_KV, LIFECYCLE_STATE_FILE)


def _save_state(data):
    return _save_blob(_STATE_KV, LIFECYCLE_STATE_FILE, data)


def _key_ref(server, key_id):
    return f"{server}:{key_id}"


def auto_renew_entry(chat_id, server, key_id):
    return (load_auto_renew().get(str(chat_id)) or {}).get(
        _key_ref(server, key_id)) or {}


def is_auto_renew_enabled(chat_id, server, key_id):
    return bool(auto_renew_entry(chat_id, server, key_id).get("enabled"))


def set_auto_renew(chat_id, server, key_id, plan_code, enabled,
                   expire_date=None):
    """Persist one key's toggle; returns the stored entry.

    Whole-blob read-modify-write under the blob lock (audit
    2026-12-28): concurrent toggles / the cron fail-marker update
    used to last-writer-win each other's entries away.
    """
    with blob_lock(_AUTO_RENEW_KV):
        return _set_auto_renew_locked(chat_id, server, key_id, plan_code,
                                      enabled, expire_date)


def _set_auto_renew_locked(chat_id, server, key_id, plan_code, enabled,
                           expire_date=None):
    clear_kv_cache(_AUTO_RENEW_KV)
    data = load_auto_renew()
    user = data.setdefault(str(chat_id), {})
    ref = _key_ref(server, key_id)
    entry = dict(user.get(ref) or {})
    entry.update({
        "enabled": bool(enabled),
        "server": str(server),
        "key_id": str(key_id),
        "plan_code": plan_code,
        "expire_date": expire_date or entry.get("expire_date"),
        "updated_at": myanmar_now().strftime("%Y-%m-%d %H:%M:%S"),
    })
    if enabled:
        # A fresh opt-in clears any old failure marker for this key.
        entry.pop("fail_notified_expiry", None)
    user[ref] = entry
    save_auto_renew(data)
    return entry


def carry_auto_renew(chat_id, old_server, old_key_id, new_server,
                     new_key_id, expire_date=None):
    """Move an Auto Renew opt-in to a replacement/moved key.

    Replacement mints a NEW key id, so the toggle keyed by the old
    server:key_id silently stopped applying (audit 2026-12-28).
    Returns True when an enabled opt-in was carried over. The old
    entry is disabled so it can never fire against a dead key.
    """
    if not chat_id or not new_key_id:
        return False
    if (str(old_server), str(old_key_id)) == (str(new_server),
                                               str(new_key_id)):
        return False
    entry = auto_renew_entry(chat_id, old_server, old_key_id)
    if not entry.get("enabled"):
        return False
    set_auto_renew(chat_id, new_server, new_key_id,
                   entry.get("plan_code"), True,
                   expire_date=expire_date or entry.get("expire_date"))
    set_auto_renew(chat_id, old_server, old_key_id,
                   entry.get("plan_code"), False,
                   expire_date=entry.get("expire_date"))
    return True


def _mark_fail_notified(chat_id, server, key_id, expire_date):
    """Record the failure notice under the blob lock; True if this
    caller is the first to notify for this expiry."""
    with blob_lock(_AUTO_RENEW_KV):
        clear_kv_cache(_AUTO_RENEW_KV)
        data = load_auto_renew()
        stored = (data.get(str(chat_id)) or {}).get(
            _key_ref(server, key_id)) or {}
        if stored.get("fail_notified_expiry") == expire_date:
            return False
        stored["fail_notified_expiry"] = expire_date
        data.setdefault(str(chat_id), {})[_key_ref(server, key_id)] = stored
        save_auto_renew(data)
        return True


# ── key scanning / plan identification ───────────────────────────────

def _plan_code_for_key(chat_id, access_url, limit_bytes):
    """Same-plan identification, mirroring get_user_plan_keys:
    latest purchase record wins; no record -> exact quota match."""
    from bot_app.services.outline import _plan_name_for_key, normalize_plan_name
    rec_plan = _plan_name_for_key(chat_id, access_url)
    if rec_plan is not None:
        # Points keys never renew (owner rule) — a latest record of
        # "Starter Plan (Points Reward)" must not identify as a
        # renewable Starter for Auto Renew / renew reminders.
        _raw = str(rec_plan).lower()
        if "points reward" in _raw or "free promo" in _raw:
            return None
        target = normalize_plan_name(rec_plan)
        for code, plan in PLANS.items():
            if normalize_plan_name(plan.get("name")) == target:
                return code
        return None
    matches = [code for code, plan in PLANS.items()
               if not plan.get("manual")
               and limit_bytes is not None
               and limit_bytes == plan.get("bytes")]
    if len(matches) == 1:
        return matches[0]
    # No-limit (manual/unlimited) key with no purchase record: never
    # guess Ultimate — Auto Renew must not charge 10,000 Ks for a
    # manual key (2026-12-28 audit).
    return None


def scan_customer_keys(chat_id=None, include_usage=True):
    """Live renewable keys on configured servers.

    ``chat_id`` given -> only that customer's keys (Auto Renew list);
    None -> every customer's (reminder/auto-renew cron). Giveaway /
    points ([GW]), no-expiry and already-expired keys are excluded;
    expiry-day keys are included. Each item: chat_id, server,
    key_id, name, expire_date (dd.mm.yyyy), days_left, plan_code
    (may be None when unidentifiable), remaining_gb (may be None),
    server_enabled.

    Servers are fetched in parallel (owner 2026-12-24: the serial
    scan made the App Auto Renew list/toggle wait seconds).
    ``include_usage=False`` skips the per-server transfer-metrics
    fetch entirely — remaining_gb stays None; the App list/toggle
    paths do not use it, only reminder/key-label text does.
    """
    from bot_app.services.outline import (
        _parse_expiry_from_name, fetch_access_keys, fetch_transfer_metrics,
        get_configured_servers, resolve_server_api_url, server_enabled,
    )
    from bot_app.utils import extract_chat_id_from_key_name

    today = myanmar_today()
    servers = get_configured_servers()
    enabled_ids = {str(s.get("id")) for s in servers if server_enabled(s)}
    # Direct fetch, not the TTL caches: this scan runs at most hourly,
    # and writing cron-probe results into the shared live-keys/usage
    # caches would serve stale data to the dashboard/app afterwards.
    live = {}
    usage = {}

    def _fetch_server(srv):
        sid = str(srv.get("id"))
        api_url = resolve_server_api_url(sid) or (srv.get("api_url") or "")
        keys = fetch_access_keys(api_url)
        metrics = fetch_transfer_metrics(api_url) \
            if keys is not None and include_usage else {}
        return sid, keys, metrics

    if servers:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(
                max_workers=min(8, len(servers))) as executor:
            for sid, keys, metrics in executor.map(_fetch_server, servers):
                if keys is not None:
                    live[sid] = keys
                    usage[sid] = metrics

    out = []
    for sid, keys in live.items():
        for k in keys or []:
            name = k.get("name", "") or ""
            if "[gw]" in name.lower():
                continue
            owner = extract_chat_id_from_key_name(name)
            if not owner:
                continue
            if chat_id is not None and str(owner) != str(chat_id):
                continue
            expiry = _parse_expiry_from_name(name)
            if expiry is None:
                continue
            days_left = (expiry.date() - today).days
            if days_left < 0:
                continue
            limit = (k.get("dataLimit") or {}).get("bytes")
            remaining_gb = None
            if limit is not None and include_usage:
                used = (usage.get(str(sid)) or {}).get(str(k.get("id")), 0) or 0
                remaining_gb = max(limit - used, 0) / 1000 ** 3
            out.append({
                "chat_id": str(owner),
                "server": str(sid),
                "key_id": str(k.get("id")),
                "name": name,
                "expire_date": expiry.strftime("%d.%m.%Y"),
                "days_left": days_left,
                "plan_code": _plan_code_for_key(owner, k.get("accessUrl", ""), limit),
                "remaining_gb": remaining_gb,
                "unlimited_data": limit is None,
                "server_enabled": str(sid) in enabled_ids,
            })
    out.sort(key=lambda x: (x["days_left"], x["server"], x["key_id"]))
    return out


def _fmt_gb(gb):
    return f"{gb:.0f}" if abs(gb - round(gb)) < 0.05 else f"{gb:.1f}"


def key_label(item):
    """'JP 🇯🇵 · Premium · ကုန် 05.01.2027 · ကျန် 22 GB' — distinguishes
    same-plan keys on the same server by expiry + remaining GB."""
    from bot_app.services.outline import get_server_label
    plan = PLANS.get(item.get("plan_code") or "") or {}
    parts = [get_server_label(item["server"])]
    if plan.get("name"):
        parts.append(str(plan["name"]).replace(" Plan", ""))
    parts.append(f"ကုန် {item['expire_date']}")
    if item.get("remaining_gb") is not None:
        parts.append(f"ကျန် {_fmt_gb(item['remaining_gb'])} GB")
    elif item.get("unlimited_data"):
        parts.append("ကျန် ∞ GB")
    return " · ".join(parts)


# ── 1. Expiring reminders (3d / 1d) ──────────────────────────────────

def run_expiry_reminders(keys=None):
    """DM owners whose key expires in exactly 3 or 1 days.

    Returns {"reminders_sent": int}. Deduped per
    chat+server+key+expiry+threshold in lifecycle state; entries
    for past expiries are pruned.
    """
    if keys is None:
        keys = scan_customer_keys()
    state = _load_state()
    sent_map = state.setdefault("reminders_sent", {})
    today = myanmar_today()
    sent = 0
    changed = False

    for item in keys:
        if item["days_left"] not in REMINDER_DAYS:
            continue
        dedupe = (f"{item['chat_id']}:{item['server']}:{item['key_id']}:"
                  f"{item['expire_date']}:{item['days_left']}")
        if dedupe in sent_map:
            continue
        plan = PLANS.get(item.get("plan_code") or "") or {}
        price = int(plan.get("price") or 0)
        days_word = "၃ ရက်" if item["days_left"] == 3 else "၁ ရက်"
        text = (
            f"⏰ <b>သက်တမ်းကုန်ရန် {days_word} သာ ကျန်ပါတော့သည်</b>\n\n"
            f"🔑 {html.escape(key_label(item))}\n"
            f"📅 ကုန်ဆုံးရက်: <b>{item['expire_date']}</b>\n"
        )
        if price:
            text += f"💵 Renew ကျသင့်ငွေ: <b>{price:,} Ks</b> (ကျန် GB + ရက် ဆက်ရပါမည်)\n"
        text += "\nဆက်သုံးလိုပါက အောက်က Renew ခလုတ်ကို နှိပ်ပေးပါခင်ဗျာ 🙏"

        markup = InlineKeyboardMarkup()
        if item.get("plan_code") and item.get("server_enabled"):
            markup.row(InlineKeyboardButton(
                "♻️ ဒီ Key ကို Renew လုပ်မည်",
                callback_data=(f"renew_choice_{item['plan_code']}_"
                               f"{item['server']}_{item['key_id']}")))
        markup.row(InlineKeyboardButton(
            "🔁 Auto Renew ဖွင့်/ပိတ်", callback_data="autorenew_list"))
        markup.row(InlineKeyboardButton(
            "🔙 မူလ Menu သို့ ပြန်သွားရန်", callback_data="back_to_main"))

        delivered = False
        try:
            bot.send_message(item["chat_id"], text, parse_mode="HTML",
                             reply_markup=markup)
            delivered = True
        except Exception:
            pass
        try:
            from bot_app.services.app_notify import push_app_notification
            push_app_notification(
                item["chat_id"], "expiry_reminder",
                f"⏰ သက်တမ်းကုန်ရန် {days_word} ကျန်ပါပြီ",
                f"{key_label(item)} — ကုန်ဆုံးရက် {item['expire_date']}။ "
                f"Plans မှ Renew လုပ်နိုင်ပါသည်။")
        except Exception:
            pass
        # Mark even when the DM failed (bot blocked): retrying every
        # run would spam the app inbox; the inbox mirror already went.
        sent_map[dedupe] = today.strftime("%Y-%m-%d")
        changed = True
        if delivered:
            sent += 1

    # Prune dedupe entries whose expiry has passed.
    for dedupe in list(sent_map):
        try:
            exp = dedupe.rsplit(":", 2)[-2]
            d, m, y = (int(x) for x in exp.split("."))
            from datetime import date as _date
            if _date(y, m, d) < today:
                del sent_map[dedupe]
                changed = True
        except Exception:
            pass
    if changed:
        _save_state(state)
    return {"reminders_sent": sent}


# ── 2. Server-down auto alert (+ recovery) ───────────────────────────

def check_server_down_alerts():
    """Probe enabled servers; alert admins on down / recovery.

    Shared by the Control Center manual check, the daily cron and
    the reminder pinger. Dedupe: one down-alert per server per hour
    (state in KV ``server_down_alerted``, legacy int values from the
    old manual check are understood). Returns
    {"down": [...], "alerted": [...], "recovered": [...],
     "disabled": bool}.
    """
    from bot_app.services.outline import fetch_access_keys, get_enabled_servers, get_server_label
    from bot_app.services.settings import get_system_settings

    if not get_system_settings().get("server_alert_enabled", True):
        return {"down": [], "alerted": [], "recovered": [], "disabled": True}

    down = []
    up = []
    for srv in get_enabled_servers():
        sid = str(srv.get("id"))
        label = get_server_label(sid)
        if fetch_access_keys(srv.get("api_url", "")) is None:
            down.append((sid, label))
        else:
            up.append((sid, label))

    clear_kv_cache("server_down_alerted")
    last = redis_get("server_down_alerted")
    if not isinstance(last, dict):
        last = {}
    now = int(time.time())
    alerted, recovered = [], []

    for sid, label in down:
        prev = last.get(sid, last.get(label, 0))
        prev_ts = int(prev.get("last_alert", 0)) if isinstance(prev, dict) else int(prev or 0)
        if now - prev_ts > _SERVER_ALERT_DEDUPE_S:
            alerted.append(label)
            last[sid] = {"last_alert": now, "label": label}
    for sid, label in up:
        if sid in last or label in last:
            recovered.append(label)
            last.pop(sid, None)
            last.pop(label, None)

    if alerted:
        for aid in ADMIN_CHAT_IDS:
            try:
                bot.send_message(
                    aid,
                    "🚨 <b>Server Down Alert</b>\n\n"
                    + "\n".join(f"⚠️ {html.escape(x)} မရတော့ပါ" for x in alerted)
                    + "\n\nCustomer key တွေ အသုံးပြုလို့ မရနိုင်ပါ — စစ်ပေးပါခင်ဗျာ။",
                    parse_mode="HTML")
            except Exception:
                pass
    if recovered:
        for aid in ADMIN_CHAT_IDS:
            try:
                bot.send_message(
                    aid,
                    "✅ <b>Server ပြန်ရပါပြီ</b>\n\n"
                    + "\n".join(f"🟢 {html.escape(x)}" for x in recovered),
                    parse_mode="HTML")
            except Exception:
                pass
    if alerted or recovered:
        redis_set("server_down_alerted", last)
    return {"down": [label for _sid, label in down],
            "alerted": alerted, "recovered": recovered, "disabled": False}


# ── 3. Auto Renew ────────────────────────────────────────────────────

def _new_order_id():
    # Plan purchase (auto-renew): PD- + 6 random alphanumerics.
    from bot_app.services.ids import plan_order_id
    from bot_app.services.orders import load_orders, load_sales_history
    try:
        existing = set(load_orders().keys())
    except Exception:
        existing = set()
    try:
        existing |= {str(s.get("order_id")) for s in load_sales_history()}
    except Exception:
        pass
    return plan_order_id(existing)


def _notify_auto_renew(chat_id, text, app_title=None):
    try:
        bot.send_message(chat_id, text, parse_mode="HTML")
    except Exception:
        pass
    try:
        from bot_app.services.app_notify import push_app_notification
        push_app_notification(chat_id, "auto_renew",
                              app_title or "🔁 Auto Renew",
                              text.replace("<b>", "").replace("</b>", "")
                                  .replace("<code>", "").replace("</code>", ""))
    except Exception:
        pass


def _auto_renew_one(item, entry):
    """Attempt one expiry-day auto renewal.

    Returns (status, detail): status in
    renewed / insufficient / blocked / failed / skipped.
    Money: main wallet only; refunded exactly if the key renew
    fails after debit. Stock cap + maintenance + Off-server rules
    match the manual Bot renew path.
    """
    from bot_app.services.billing import (
        get_user_balance_breakdown, refund_deduction,
        update_user_balance_detailed,
    )
    from bot_app.services.orders import (
        save_sale_transaction, save_user_purchase_record,
    )
    from bot_app.services.outline import (
        get_user_plan_keys, is_renewable_plan, renew_specific_key,
    )
    from bot_app.services.settings import maintenance_block_message
    from bot_app.services.stock import record_stock_sale, stock_available

    chat_id = item["chat_id"]
    server = item["server"]
    key_id = item["key_id"]
    plan_code = entry.get("plan_code") or item.get("plan_code")
    plan = PLANS.get(plan_code or "")
    if not plan or not is_renewable_plan(plan_code, plan):
        return "skipped", "plan_not_renewable"
    if not item.get("server_enabled"):
        return "blocked", "server_off"
    if maintenance_block_message(chat_id):
        return "blocked", "maintenance"

    # Re-validate ownership + same plan at execution time (the toggle
    # may be months old; the key may have been replaced/moved).
    owned = get_user_plan_keys(chat_id, server, plan_code, plan)
    if str(key_id) not in [str(k.get("id")) for k in owned]:
        return "skipped", "key_not_found"

    amount = int(plan.get("price") or 0)
    is_admin = str(chat_id) in [str(a) for a in ADMIN_CHAT_IDS]
    if not is_admin:
        main_bal, _bonus, _total = get_user_balance_breakdown(chat_id)
        if main_bal < amount:
            return "insufficient", f"main {main_bal} < {amount}"

    stock_lock = None
    stock_key = None
    try:
        if not is_admin:
            stock_key = f"stock_lock:{server}"
            stock_lock = redis_set_nx(stock_key, 120)
            if stock_lock is False:
                return "skipped", "stock_check_in_progress"
            if stock_lock is None and kv_configured():
                return "failed", "lock_unavailable"
            if not stock_available(server, plan):
                return "blocked", "stock_out"

        order_id = _new_order_id()
        try:
            deduction = update_user_balance_detailed(
                chat_id, -amount, allow_bonus=False)
        except RuntimeError as exc:
            if str(exc) in ("insufficient_main_balance", "insufficient_balance"):
                return "insufficient", str(exc)
            return "failed", str(exc)

        try:
            vpn_key, _key_name, expire_date = renew_specific_key(
                server, key_id, plan.get("bytes") or 0,
                months_count=1, custom_days=None, order_id=order_id,
                expected_expiry=item.get("expire_date"))
        except Exception:
            vpn_key = None  # refund path below
        if not vpn_key:
            try:
                refund_deduction(chat_id, deduction)
            except RuntimeError:
                return "failed", "refund_failed"
            return "failed", "renew_failed_refunded"

        # Money taken + key renewed: record writes are best-effort
        # individually (audit 2026-12-28 High). The strict-blob
        # regression made save_* raise on a KV blip, aborting the
        # WHOLE auto-renew run after this debit — remaining customers
        # never processed, this customer never notified. A failed
        # record now alerts admins (order id + customer) instead.
        _record_errors = []
        for _label, _write in (
            ("sale", lambda: save_sale_transaction(
                server, chat_id, plan_code, plan["name"], 1, amount,
                order_id=order_id, is_renewal=True,
                purchase_type="auto_renew")),
            ("stock", lambda: None if is_admin
                else record_stock_sale(server, plan)),
            ("purchase", lambda: save_user_purchase_record(
                chat_id=chat_id, order_id=order_id, plan_name=plan["name"],
                disp_gb=plan["data"], months_count=1,
                price_str=f"{amount:,} Ks", server_num=server,
                expire_date=expire_date, vpn_key=vpn_key,
                plan_code=plan_code, is_renewal=True,
                purchase_type="auto_renew")),
            # Keep the toggle ON for the next cycle; record new expiry.
            ("toggle", lambda: set_auto_renew(
                chat_id, server, key_id, plan_code, True,
                expire_date=expire_date)),
        ):
            try:
                _write()
            except Exception:
                _record_errors.append(_label)
        if _record_errors:
            for aid in ADMIN_CHAT_IDS:
                try:
                    bot.send_message(
                        aid,
                        "⚠️ <b>Auto Renew record save မအောင်မြင်ပါ</b>\n\n"
                        f"🧾 Order ID: <code>{order_id}</code>\n"
                        f"👤 Customer ID: <code>{chat_id}</code>\n"
                        f"💵 ဖြတ်ငွေ: {amount:,} Ks (Key renew ပြီးပါပြီ)\n"
                        f"❌ မသိမ်းနိုင်သော record: {', '.join(_record_errors)}\n"
                        "ကိုယ်တိုင် စစ်ပေးပါခင်ဗျာ။",
                        parse_mode="HTML")
                except Exception:
                    pass
        return "renewed", {
            "order_id": order_id, "expire_date": expire_date,
            "amount": amount, "vpn_key": vpn_key,
            "new_balance": deduction.get("new_balance"),
            "plan_name": plan["name"], "server": server,
        }
    finally:
        if stock_lock is True:
            redis_delete(stock_key)


def run_auto_renewals(keys=None):
    """Renew every opted-in key expiring TODAY.

    Returns {"auto_renewed": int, "auto_renew_failed": int}.
    Failure notice once per key+expiry; the attempt itself retries
    on later runs the same day (top-up then succeeds).
    """
    if keys is None:
        keys = scan_customer_keys()
    toggles = load_auto_renew()
    renewed = failed = 0

    for item in keys:
        if item["days_left"] != 0:
            continue
        entry = (toggles.get(item["chat_id"]) or {}).get(
            _key_ref(item["server"], item["key_id"])) or {}
        if not entry.get("enabled"):
            continue
        try:
            status, detail = _auto_renew_one(item, entry)
        except Exception:
            # One customer's failure must never abort the run for
            # everyone else (audit 2026-12-28).
            failed += 1
            continue
        label = html.escape(key_label(item))
        if status == "renewed":
            renewed += 1
            _notify_auto_renew(
                item["chat_id"],
                f"🔁 <b>Auto Renew အောင်မြင်ပါပြီ</b>\n\n"
                f"🔑 {label}\n"
                f"🧾 Order ID: <code>{detail['order_id']}</code>\n"
                f"💵 ဖြတ်ငွေ: <b>{detail['amount']:,} Ks</b> (Main Wallet)\n"
                f"📅 သက်တမ်းအသစ်: <b>{detail['expire_date']}</b>\n"
                f"💳 လက်ကျန်ငွေ: <b>{int(detail['new_balance'] or 0):,} MMK</b>\n\n"
                f"ကျန် GB နှင့် ရက်များ ဆက်ရထားပါသည်။ Key အဟောင်းကိုပဲ ဆက်သုံးနိုင်ပါသည် 🙏",
                app_title="🔁 Auto Renew အောင်မြင်ပါပြီ")
            # Admin alert (owner 2026-12-24): auto renewals were
            # invisible to admins / indistinguishable from new sales.
            for aid in ADMIN_CHAT_IDS:
                try:
                    bot.send_message(
                        aid,
                        f"🔁 <b>Customer Auto Renew လုပ်သွားပါပြီခင်ဗျာ။</b>\n\n"
                        f"🏷️ အမျိုးအစား: <b>🔁 Auto Renew</b>\n"
                        f"🧾 Order ID: <code>{detail['order_id']}</code>\n"
                        f"👤 Customer ID: <code>{item['chat_id']}</code>\n"
                        f"🔑 {label}\n"
                        f"🛍️ Plan: {detail.get('plan_name', '')}\n"
                        f"💵 ရရှိငွေ: {detail['amount']:,} MMK\n"
                        f"⏰ သက်တမ်းအသစ်: {detail['expire_date']}",
                        parse_mode="HTML")
                except Exception:
                    pass
        elif status in ("insufficient", "blocked", "failed"):
            failed += 1
            # One failure notice per key+expiry, however often we retry.
            try:
                if not _mark_fail_notified(item["chat_id"], item["server"],
                                           item["key_id"],
                                           item["expire_date"]):
                    continue
            except Exception:
                pass  # marker save failed: still notify once this run

            plan = PLANS.get(entry.get("plan_code") or item.get("plan_code") or "") or {}
            amount = int(plan.get("price") or 0)
            if status == "insufficient":
                reason = (f"Main Wallet လက်ကျန်ငွေ မလုံလောက်ပါ "
                          f"(လိုအပ်ငွေ {amount:,} Ks — Bonus ငွေဖြင့် Renew လုပ်၍ မရပါ)။\n"
                          f"ယနေ့အတွင်း ငွေဖြည့်လိုက်ပါက Auto Renew ပြန်ကြိုးစားပေးပါမည်။")
            elif detail == "server_off":
                reason = "ဒီ Server ကို ယာယီ ပိတ်ထားသဖြင့် Renew လုပ်၍ မရပါ။"
            elif detail == "maintenance":
                reason = "ယာယီ ပြင်ဆင်နေသဖြင့် Renew လုပ်၍ မရပါ။"
            elif detail == "stock_out":
                reason = "ဒီလ Stock ပြည့်သွားသဖြင့် Renew လုပ်၍ မရပါ။"
            else:
                reason = "ဆာဗာလိုင်းကြောင့် Renew မအောင်မြင်ပါ — ငွေမဖြတ်ထားပါ / ပြန်ထည့်ပေးထားပါသည်။"
            _notify_auto_renew(
                item["chat_id"],
                f"⚠️ <b>Auto Renew မအောင်မြင်ပါ</b>\n\n"
                f"🔑 {label}\n"
                f"📅 ယနေ့ ({item['expire_date']}) သက်တမ်းကုန်ပါမည်။\n\n"
                f"{reason}\n\n"
                f"ကိုယ်တိုင် Renew လုပ်လိုပါက '🛍️ Plan များဝယ်ရန်' မှ လုပ်နိုင်ပါသည် 🙏",
                app_title="⚠️ Auto Renew မအောင်မြင်ပါ")
    return {"auto_renewed": renewed, "auto_renew_failed": failed}


# ── periodic entry point ─────────────────────────────────────────────

def run_lifecycle_checks(force=False):
    """Server-down probe always; reminders + auto-renew throttled.

    ``force=True`` from the daily cron (before the expiry sweep, so a
    renewed key is not warned/deleted). The reminder pinger calls
    with force=False: server-down is checked every ping, the key
    scan at most ~hourly. Never raises.
    """
    result = {}
    try:
        result["server_alert"] = check_server_down_alerts()
    except Exception as exc:
        result["server_alert"] = {"error": type(exc).__name__}

    state = _load_state()
    last_scan = int(state.get("last_key_scan_ts") or 0)
    now = int(time.time())
    if not force and now - last_scan < _PERIODIC_THROTTLE_S:
        result["key_scan"] = "throttled"
        return result
    # Run claim (audit 2026-12-28): the throttle marker is
    # read-then-write, so two concurrent pingers (or cron + pinger)
    # both scanned — duplicate reminder DMs. One holder scans; the
    # loser skips (the holder covers everyone). TTL bounds a crash.
    _claim = redis_set_nx("lifecycle_key_scan_lock", 900)
    if _claim is False:
        result["key_scan"] = "in_progress"
        return result
    if _claim is None and kv_configured():
        result["key_scan"] = "lock_unavailable"
        return result
    try:
        return _run_key_scan(result, state, now)
    finally:
        if _claim is True:
            redis_delete("lifecycle_key_scan_lock")


def _run_key_scan(result, state, now):
    state["last_key_scan_ts"] = now
    _save_state(state)

    try:
        keys = scan_customer_keys()
    except Exception:
        keys = []
    try:
        result.update(run_auto_renewals(keys))
    except Exception as exc:
        result["auto_renew_error"] = type(exc).__name__
    try:
        # Re-scan is unnecessary: renewed keys now expire in 30 days,
        # and the reminder dedupe keys on the old expiry+threshold,
        # which a renewed key no longer matches (days_left was 0).
        result.update(run_expiry_reminders(keys))
    except Exception as exc:
        result["reminder_error"] = type(exc).__name__
    return result
