import html
import base64
import json
import queue
import random
import re
import string
import time
from urllib.parse import unquote

from flask import Blueprint, jsonify, request, g, Response, stream_with_context
from werkzeug.utils import secure_filename
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot_app.config import ADMIN_CHAT_IDS, MY_PAYMENT_PHONES, PLANS, is_admin, points_enabled, points_settings
from bot_app.extensions import bot
from bot_app.helpers.auth import authenticate_user, current_user_id
from bot_app.helpers.sse import consume_ticket, issue_ticket
from bot_app.storage import versioning
from bot_app.storage.kv import (
    kv_configured,
    redis_delete,
    redis_get,
    redis_set,
    redis_set_nx,
)
from bot_app.storage.versioning import get_data_version
from bot_app.services.billing import (
    add_expiring_bonus_to_wallet,
    get_user_balance_breakdown,
    refund_deduction,
    update_user_balance,
    update_user_balance_detailed,
)
from bot_app.services.orders import (
    get_user_combined_purchase_records,
    is_code_expired,
    load_orders,
    load_redeem_codes,
    load_sales_history,
    purchase_label,
    purchase_type_fields,
    save_key_mapping,
    save_redeem_codes,
    save_sale_transaction,
    save_user_purchase_record,
)
from bot_app.services.outline import (
    _parse_expiry_from_name,
    create_outline_key,
    get_configured_servers,
    get_enabled_servers,
    get_live_keys_by_server,
    get_server_display_name,
    get_usage_by_server,
    get_user_plan_keys,
    is_renewable_plan,
    probe_live_servers,
    renew_or_create_plan_key,
)
from bot_app.services.points import (
    claim_cooldown_remaining,
    effective_streak,
    format_cooldown_remaining,
    get_points,
    redeem_starter,
    refund_starter,
    try_claim,
)
from bot_app.services.registry import load_persistent_keys
from bot_app.services.stock import record_stock_sale, stock_available, stock_out_message
from bot_app.utils import bytes_to_gb, clean_ss_url
from bot_app.services.leaderboard import build_leaderboard
from bot_app.services.points import load_all_points
from bot_app.services.profiles import load_all_profiles
from bot_app.services.ocr import NOT_A_SLIP_MESSAGE, extract_slip_facts_full_from_bytes, resolve_slip_amount
from bot_app.services.slips import (
    DUPLICATE_PENDING_MESSAGE, find_pending_duplicate, load_all_slips, record_slip,
    retire_admin_alerts, rewrite_admin_alerts, slip_image_hash,
    update_slip_admin_alert,
)
from bot_app.timeutil import myanmar_now

user_bp = Blueprint("user_bp", __name__, url_prefix="/api/user")

SSE_USER_STREAM_ENDPOINT = "user_bp.sse_user_events"

# Protect all routes under /api/user/* with Telegram WebApp initData auth
@user_bp.before_request
def auth_user():
    if request.endpoint == SSE_USER_STREAM_ENDPOINT:
        user_ticket = consume_ticket(request.args.get("ticket", ""))
        if not user_ticket:
            return jsonify({"error": "Invalid or expired stream ticket"}), 401
        g.current_user = user_ticket
        g.user_id = str(user_ticket.get("id", ""))
        return None
    return authenticate_user()



_SERVER_REGION_RULES: tuple[tuple[tuple[str, ...], str, str, str], ...] = (
    (("bangkok", "thailand", "thai", "th"), "Bangkok", "TH", "🇹🇭"),
    (("tokyo", "jp", "japan"), "Tokyo", "JP", "🇯🇵"),
    (("frankfurt", "germany", "de"), "Frankfurt", "DE", "🇩🇪"),
    (("hong kong", "hk"), "Hong Kong", "HK", "🇭🇰"),
    (("united states", "usa", "us"), "United States", "US", "🇺🇸"),
    (("london", "uk", "gb"), "London", "GB", "🇬🇧"),
    (("singapore", "sg"), "Singapore", "SG", "🇸🇬"),
)


def _resolve_server_meta(server_id: str) -> tuple[str, str, str, str]:
    """Derive (display_name, location, country, flag) from configured server name."""
    sid = str(server_id or "1").strip()
    raw_name = get_server_display_name(sid)
    display_name = sid if (sid.lower().startswith("server ") and raw_name == f"Server {sid}") else raw_name
    lowered = display_name.lower()
    tokens = set(re.findall(r"[a-z]+", lowered))
    for keywords, location, country, flag in _SERVER_REGION_RULES:
        if any((" " in kw and kw in lowered) or kw in tokens for kw in keywords):
            return display_name, location, country, flag
    return display_name, "Singapore", "SG", "🇸🇬"


def _resolve_key_ref(rec: dict, url_to_key: dict = None) -> tuple:
    """Resolve a purchase record to its Outline ``(server_id, key_id)``.

    Same lookup order ``_format_user_key`` uses for usage: the record's own
    key_id wins, then the persistent-registry URL map, then the deeplink
    helper. Returns ``(server, "")`` when the key cannot be identified —
    callers must treat an empty key_id as "unknown", never as "deleted".
    """
    target_sid = str(rec.get("server", "1"))
    target_kid = str(rec.get("key_id") or "")
    vpn_key = rec.get("vpn_key", "")
    if vpn_key:
        k_clean = clean_ss_url(vpn_key)
        if (not target_kid or target_kid == "N/A") and url_to_key and k_clean in url_to_key:
            target_sid, target_kid = url_to_key[k_clean]
        if not target_kid or target_kid == "N/A":
            from bot_app.helpers.deeplink import find_key_ref_by_url
            ref = find_key_ref_by_url(vpn_key)
            if ref:
                target_sid, target_kid = ref
    return str(target_sid), str(target_kid)


def _ss_host_port(url: str):
    """Extract ``(host, port)`` from an ss:// URL, or ``None`` when unparsable.

    Handles both SIP002 (``ss://base64@host:port``) and legacy
    (``ss://base64(everything)``) forms. Outline keys are unique per
    (host, port), so this identity survives base64/fragment drift between a
    stored purchase record and the server's canonical accessUrl.
    """
    if not url:
        return None
    u = str(url).strip()
    if not u.startswith("ss://"):
        return None
    body = u[len("ss://"):].split("#")[0].split("?")[0].strip()
    if not body:
        return None
    if "@" in body:
        hostport = body.rsplit("@", 1)[1]
    else:
        try:
            padded = body + "=" * (-len(body) % 4)
            decoded = base64.b64decode(padded).decode("utf-8", "ignore")
        except Exception:
            return None
        if "@" not in decoded:
            return None
        hostport = decoded.rsplit("@", 1)[1]
    hostport = hostport.strip().strip("/")
    if ":" not in hostport:
        return None
    host, _, port = hostport.rpartition(":")
    host = host.strip().strip("[]").lower()
    port = port.strip()
    if not host or not port.isdigit():
        return None
    return (host, port)


def _liveness_context(live_keys: dict):
    """Index live keys by every identity a purchase record can match.

    Returns a dict of maps to the live key objects themselves:
    ``by_id`` (per server), ``by_url`` (cleaned access-URL base) and
    ``by_port`` ((host, port) — globally unique per live key).
    """
    by_id = {}
    by_url = {}
    by_port = {}
    for sid_live, srv_keys in (live_keys or {}).items():
        ids = {}
        for item in srv_keys or []:
            if not isinstance(item, dict):
                continue
            if item.get("id") is not None:
                ids[str(item.get("id"))] = item
            url = item.get("accessUrl", "")
            if url:
                by_url[clean_ss_url(url)] = item
                hp = _ss_host_port(url)
                if hp:
                    by_port[hp] = item
        by_id[sid_live] = ids
    return {"by_id": by_id, "by_url": by_url, "by_port": by_port}


def _record_key_name(rec: dict) -> str:
    """The Outline key name embedded in a record's delivered ss:// link."""
    vpn_key = rec.get("vpn_key", "") or ""
    if "#" in vpn_key:
        return unquote(vpn_key.split("#", 1)[1]).strip()
    return ""


def _key_name_base(name: str) -> str:
    """Key name without its trailing expiry date.

    Key names look like ``"User (12345) (2) 19.12.2026"``; a renewal only
    rewrites the date, so the base identifies the key across renewals —
    while a different key that recycled the same port has a different base.
    """
    return re.sub(r"\s*\d{1,2}\.\d{1,2}\.(\d{4}|\d{2})\s*$", "", (name or "").strip()).strip()


def _record_liveness(rec: dict, url_to_key: dict, ctx) -> tuple:
    """Grade one purchase record against the live keys.

    Returns ``(server_id, key_id, via, live_key, conflict_key)``. ``via``
    is how the record's key was found — ``"id"``, ``"url"``, ``"port"``,
    ``"name"`` — or ``"none"``. A bare (host, port) match is NOT enough:
    Outline reuses freed ports, so a deleted key's port can belong to a
    different live key; the port match must be backed by the key name
    (when both names are known). ``conflict_key`` is that other live key
    when the port is held by a differently-named key. ``"none"`` only
    proves deletion when the record's own server was actually probed.
    """
    by_id = ctx["by_id"]
    sid, kid = _resolve_key_ref(rec, url_to_key)
    server_keys = by_id.get(sid, {})

    if kid and kid != "N/A" and kid in server_keys:
        return sid, kid, "id", server_keys[kid], None
    rec_url = clean_ss_url(rec.get("vpn_key", ""))
    if rec_url and rec_url in ctx["by_url"]:
        return sid, kid, "url", ctx["by_url"][rec_url], None

    rec_name = _record_key_name(rec)
    rec_base = _key_name_base(rec_name)
    conflict = None
    rec_hp = _ss_host_port(rec.get("vpn_key", ""))
    if rec_hp is not None and rec_hp in ctx["by_port"]:
        holder = ctx["by_port"][rec_hp]
        holder_base = _key_name_base(holder.get("name", ""))
        if not rec_base or not holder_base or holder_base == rec_base:
            return sid, kid, "port", holder, None
        conflict = holder  # port recycled by a different key

    if rec_base:
        for item in server_keys.values():
            if _key_name_base(item.get("name", "")) == rec_base:
                return sid, kid, "name", item, conflict
    return sid, kid, "none", None, conflict


def diagnose_user_keys(uid) -> dict:
    """Admin diagnostic: probe the Outline servers and grade a user's records.

    Returns ``{"servers": [...], "records": [...]}`` — rendered by the
    ``/keyprobe`` bot command (handlers/admin.py). The probe is fresh
    (``probe_live_servers`` bypasses the TTL cache and refreshes it), so the
    verdicts reflect the servers right now.
    """
    records = get_user_combined_purchase_records(uid)
    url_to_key = {}
    for k_data in load_persistent_keys().values():
        access_url = k_data.get("access_url", "")
        if access_url:
            clean = clean_ss_url(access_url)
            if clean:
                url_to_key[clean] = (
                    str(k_data.get("server", "1")), str(k_data.get("key_id", "")))
    probe = probe_live_servers()
    live_keys = get_live_keys_by_server()
    ctx = _liveness_context(live_keys)
    graded = []
    for rec in records:
        if not rec.get("vpn_key") or rec.get("vpn_key") == "N/A":
            continue
        sid, kid, via, live_key, conflict = _record_liveness(rec, url_to_key, ctx)
        fetched = sid in live_keys
        graded.append({
            "order_id": rec.get("order_id", ""),
            "plan": rec.get("plan_name") or rec.get("plan", ""),
            "server": sid,
            "key_id": kid,
            "key_name": _record_key_name(rec),
            "via": via,
            "live_id": str(live_key.get("id")) if live_key else "",
            "live_name": (live_key or conflict or {}).get("name", ""),
            "port_conflict": bool(conflict),
            "server_fetched": fetched,
            "dropped": bool(fetched and via == "none"),
        })
    servers = [
        {"id": sid, "ok": bool(info.get("ok")),
         "live_keys": info.get("count"), "error": info.get("error")}
        for sid, info in sorted(probe.items())
    ]
    return {"servers": servers, "records": graded}


def _format_user_key(rec: dict, idx: int = 1, usage_by_server: dict = None, url_to_key: dict = None) -> dict:
    vpn_key = rec.get("vpn_key", "")
    server_num = str(rec.get("server", "1"))
    plan_name = rec.get("plan_name", "VPN")
    order_id = rec.get("order_id", f"k_{idx}")
    disp_gb = rec.get("disp_gb", "50 GB")
    expire_date_str = rec.get("expire_date", "")

    disp_gb_str = str(disp_gb or "")
    if "unlimited" in disp_gb_str.lower():
        quota = 0.0
    else:
        quota = 50.0
        m = re.search(r"(\d+)\s*GB", disp_gb_str, re.IGNORECASE)
        if m:
            try:
                quota = float(m.group(1))
            except ValueError:
                quota = 50.0

    exp_dt = _parse_expiry_from_name(expire_date_str)
    now = myanmar_now()
    if exp_dt:
        days_left = (exp_dt.date() - now.date()).days
        if days_left < 0:
            status = "expired"
            left_text = "Expired"
        elif days_left <= 5:
            status = "expiring"
            left_text = f"{days_left} days left"
        else:
            status = "active"
            left_text = f"{days_left} days left"
        expires_display = exp_dt.strftime("%Y-%m-%d")
    else:
        status = "active"
        left_text = "Active"
        expires_display = expire_date_str or "N/A"

    canonical_plan = "Basic"
    for p in ("Starter", "Basic", "Ultimate", "VIP", "Standard", "Premium", "Pro"):
        if p.lower() in plan_name.lower():
            canonical_plan = p
            break

    _srv_name, location, country, _flag = _resolve_server_meta(server_num)
    server_label = server_num if server_num.lower().startswith("server ") else f"Server {server_num}"

    used_gb = 0.0
    target_sid, target_kid = _resolve_key_ref(rec, url_to_key)
    if vpn_key:
        if usage_by_server and target_kid and target_kid != "N/A" and target_sid in usage_by_server:
            b_val = usage_by_server[target_sid].get(target_kid, 0)
            if b_val:
                used_gb = bytes_to_gb(b_val)

    go_url = ""
    if target_sid and target_kid and target_kid != "N/A":
        from bot_app.helpers.deeplink import make_go_token
        go_url = f"/go/{make_go_token(target_sid, target_kid)}"

    return {
        "id": order_id if order_id and order_id != "N/A" else f"k_{idx}",
        "server": server_label,
        "location": location,
        "country": country,
        "plan": canonical_plan,
        "quota": quota,
        "used": used_gb,
        "expires": expires_display,
        "left": left_text,
        "status": status,
        "connected": (status != "expired"),
        "key": vpn_key,
        "go_url": go_url,
    }


@user_bp.route("/bootstrap", methods=["GET"])
def get_bootstrap():
    """Consolidated bootstrap payload for the Customer Mini App."""
    if request.args.get("refresh") == "1":
        from bot_app.services.settings import get_system_settings
        get_system_settings(force_refresh=True)

    uid = current_user_id()
    user_info = getattr(g, "current_user", {}) or {}

    first_name = (user_info.get("first_name") or "").strip()
    last_name = (user_info.get("last_name") or "").strip()
    full_name = f"{first_name} {last_name}".strip() or user_info.get("username") or "Member"
    initials = "".join(part[0] for part in full_name.split()[:2] if part).upper() or "M"

    # Fetch user data concurrently in parallel threads
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        fut_balance = executor.submit(get_user_balance_breakdown, uid)
        fut_points = executor.submit(get_points, uid)
        fut_records = executor.submit(get_user_combined_purchase_records, uid)
        fut_servers = executor.submit(get_configured_servers)

        main_bal, bonus_bal, total_bal = fut_balance.result()
        points_rec = fut_points.result()
        records = fut_records.result()
        configured_servers = fut_servers.result()

    # Points & Check-in
    cooldown = claim_cooldown_remaining(points_rec)
    cooldown_h = int(points_settings()["claim_cooldown_h"])
    points_val = int(points_rec.get("points", 0))
    streak_val = effective_streak(points_rec)
    can_claim = (cooldown == 0)
    claimed_today = (cooldown > 0)
    starter_cost = int(points_settings()["starter_cost"])
    has_topped_up = bool(points_rec.get("has_topped_up"))
    can_redeem_points = bool(has_topped_up and points_val >= starter_cost)

    # Active & Expired Keys with real Outline usage
    persistent_reg = load_persistent_keys()
    url_to_key = {}
    servers_needed = set()
    for k_val in persistent_reg.values():
        k_url = clean_ss_url(k_val.get("access_url", ""))
        if k_url:
            s_num = str(k_val.get("server", "1"))
            kid = str(k_val.get("key_id", ""))
            url_to_key[k_url] = (s_num, kid)

    for rec in records:
        k_url = clean_ss_url(rec.get("vpn_key", ""))
        if k_url in url_to_key:
            servers_needed.add(url_to_key[k_url][0])
        elif rec.get("server"):
            servers_needed.add(str(rec.get("server")))

    usage_data = {}
    if servers_needed:
        try:
            if request.args.get("refresh") == "1":
                usage_data = get_usage_by_server(servers_needed, force=True)
            else:
                usage_data = get_usage_by_server(servers_needed)
        except TypeError:
            usage_data = get_usage_by_server(servers_needed)
        except Exception:
            usage_data = {}

    # Live key existence per server: a key deleted directly on an Outline
    # server (e.g. via Outline Manager) must disappear from My Keys even
    # though its purchase record remains. A record is dropped ONLY when its
    # own server answered the /access-keys probe AND no identity matches a
    # live key: not its key id, not its access-URL base, not its key name,
    # not its (host, port) — and a bare port match does not count, because
    # Outline recycles freed ports; the port must be backed by the key
    # name (see _record_liveness). URL/name identities matter because
    # stored record URLs can drift from the server's canonical accessUrl
    # (re-encoding, fragments).
    # Fail-open everywhere else: unreachable server, unidentifiable record.
    live_keys = {}
    if servers_needed:
        try:
            if request.args.get("refresh") == "1":
                live_keys = get_live_keys_by_server(servers_needed, force=True)
            else:
                live_keys = get_live_keys_by_server(servers_needed)
        except TypeError:
            live_keys = get_live_keys_by_server(servers_needed)
        except Exception:
            live_keys = {}

    liveness_ctx = _liveness_context(live_keys)

    formatted_keys = []
    for i, rec in enumerate(reversed(records), 1):
        if not rec.get("vpn_key") or rec.get("vpn_key") == "N/A":
            continue
        if live_keys:
            _sid, _kid, _via, _live, _conflict = _record_liveness(
                rec, url_to_key, liveness_ctx)
            if _sid in live_keys and _via == "none":
                continue  # deleted on the server — hide from My Keys
        formatted_keys.append(
            _format_user_key(rec, idx=i, usage_by_server=usage_data, url_to_key=url_to_key)
        )

    # Available Plans
    formatted_plans = []
    for code, p in PLANS.items():
        months = int(p.get("months", 1) or 1)
        code_l = str(code).lower()
        symbol = (
            "crown"
            if any(k in code_l for k in ("vip", "pro", "ultimate"))
            else ("zap" if any(k in code_l for k in ("basic", "standard", "premium")) else "leaf")
        )
        formatted_plans.append({
            "code": code,
            "name": p.get("name", code.capitalize()),
            "quota": p.get("data", "50 GB"),
            "price": p.get("price", 0),
            "description": f"{p.get('data')} / {months} လစာ",
            "symbol": symbol,
            "manual": bool(p.get("manual", False)),
            "months": months,
        })

    # Available Servers — enabled only: an Off server (SG-2) must not
    # be offered in the Mini App buy picker (parity with Bot/App).
    servers_list = []
    for srv in get_enabled_servers():
        sid = str(srv.get("id"))
        srv_name, srv_location, srv_country, srv_flag = _resolve_server_meta(sid)
        servers_list.append({
            "id": sid,
            "name": srv_name,
            "location": srv_location,
            "country": srv_country,
            "flag": srv_flag,
        })

    # Payment Methods (dynamic from Admin Control Center Settings -> fallback to baseline)
    configured_phones = [str(p).strip() for p in MY_PAYMENT_PHONES if str(p).strip()]
    kbz_phone = configured_phones[0] if configured_phones else "09699970092"
    second_phone = configured_phones[1] if len(configured_phones) >= 2 else ""
    # Skip leading-zero-stripped OCR suffix duplicates (e.g. "9699970092" for "09699970092")
    is_ocr_suffix = bool(second_phone and kbz_phone.endswith(second_phone) and len(second_phone) < len(kbz_phone))
    wave_phone = second_phone if (second_phone and not is_ocr_suffix) else kbz_phone

    payment_methods = {
        "kbz": {
            "name": "KBZPay",
            "account_name": "Htet Myat Aung",
            "phone": kbz_phone,
            "type": "QR / Direct Transfer",
        },
        "wave": {
            "name": "WavePay",
            "account_name": "Htet Myat Aung",
            "phone": wave_phone,
            "type": "QR / Direct Transfer",
        },
        "aya": {
            "name": "AYA Pay",
            "account_name": "Htet Myat Aung",
            "phone": kbz_phone,
            "type": "QR / Direct Transfer",
        },
        "uab": {
            "name": "uab pay",
            "account_name": "Htet Myat Aung",
            "phone": kbz_phone,
            "type": "QR / Direct Transfer",
        },
        "cb": {
            "name": "CB Pay",
            "account_name": "Htet Myat Aung",
            "phone": kbz_phone,
            "type": "QR / Direct Transfer",
        },
    }

    return jsonify({
        "user": {
            "id": uid,
            "name": full_name,
            "username": user_info.get("username", ""),
            "initials": initials,
        },
        "wallet": {
            "balance": total_bal,
            "unlimited": bool(is_admin(uid)),
            "main_balance": main_bal,
            "bonus_balance": bonus_bal,
            "points": points_val,
            "claimed_today": claimed_today,
            "can_claim": can_claim,
            "streak_days": streak_val,
            "cooldown_remaining": max(0, cooldown),
            "cooldown_hours": cooldown_h,
            "starter_cost": starter_cost,
            "has_topped_up": has_topped_up,
            "can_redeem_points": can_redeem_points,
        },
        "keys": formatted_keys,
        "plans": formatted_plans,
        "servers": servers_list,
        "payment_methods": payment_methods,
    })


@user_bp.route("/events/ticket", methods=["POST"])
def user_sse_ticket():
    """Exchange authenticated Telegram initData session for an EventSource ticket."""
    return jsonify({"ticket": issue_ticket(getattr(g, "current_user", {}))}), 200


@user_bp.route("/events", methods=["GET"])
def sse_user_events():
    """Server-Sent Events stream for real-time customer data synchronization."""
    def stream():
        q = versioning.subscribe()
        try:
            yield f"data: {json.dumps({'version': get_data_version()})}\n\n"
            while True:
                try:
                    version = q.get(timeout=20)
                    yield f"data: {json.dumps({'version': version})}\n\n"
                except queue.Empty:
                    yield ": ping\n\n"
        finally:
            versioning.unsubscribe(q)

    resp = Response(stream_with_context(stream()), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


@user_bp.route("/version", methods=["GET"])
def get_user_version():
    """Lightweight data-version endpoint for cheap change detection."""
    return jsonify({"version": get_data_version()}), 200


@user_bp.route("/claim", methods=["POST"])
@user_bp.route("/claim-daily", methods=["POST"])
def claim_daily():
    """Reward point claim with dynamic cooldown hours configured by Admin."""
    if not points_enabled():
        return jsonify({"success": False, "error": "Daily Reward system is disabled"}), 400

    uid = current_user_id()
    res = try_claim(uid)
    cooldown_h = int(points_settings()["claim_cooldown_h"])

    if not res.get("ok"):
        err_type = res.get("error", "cooldown")
        next_in_s = res.get("next_in_s", 0)
        if err_type == "cooldown":
            time_str = format_cooldown_remaining(next_in_s)
            msg = f"⏳ နောက် Claim ရရှိရန် {time_str} ကျန်ပါသေးသည်။"
        else:
            msg = "⏳ ခဏစောင့်ပြီး ထပ်ကြိုးစားပေးပါ။"
        return jsonify({
            "success": False,
            "error": err_type,
            "next_in_s": next_in_s,
            "cooldown_hours": cooldown_h,
            "message": msg,
        }), 400

    awarded = res.get("awarded", 10)
    is_bonus = res.get("is_streak_bonus", False)
    streak_days = res.get("streak_days", 1)
    next_in_s = res.get("next_in_s", 0)

    if is_bonus:
        msg = f"🎉 +{awarded:,} Points ရရှိပါသည်! ({streak_days} ရက် ဆက်တိုက် Streak Bonus! 🔥)"
    else:
        msg = f"🎉 +{awarded:,} Points ရရှိပါသည်! ({cooldown_h} နာရီပြည့်ပါက ထပ်မံ Claim နိုင်ပါသည်)"

    return jsonify({
        "success": True,
        "awarded": awarded,
        "new_balance": res.get("new_balance", 0),
        "streak_days": streak_days,
        "is_streak_bonus": is_bonus,
        "next_in_s": next_in_s,
        "cooldown_hours": cooldown_h,
        "message": msg,
    })


# --- buy-flow guards (audit Bot Update #31) --------------------------------
_IDEMPOTENCY_TTL_S = 24 * 3600  # cached buy results live one day


def _lock_status(lock):
    """Shared ``redis_set_nx`` outcome for money-moving locks (audit H9).

    Returns ``"ok"`` when the lock is held (``True``) or when there is
    no KV backend to lock against (dev/tests: ``kv_configured()`` is
    False, single process, locks degrade to best-effort); ``"busy"``
    when another request holds it (``False``); ``"unavailable"`` when
    the lock service itself is down in a KV-configured environment
    (``None``) — the caller must then fail closed (503) rather than
    proceed unlocked.
    """
    if lock is False:
        return "busy"
    if lock is None and kv_configured():
        return "unavailable"
    return "ok"


def _unique_order_id():
    """Plan order id ``PD-`` + 6 random alphanumerics (owner 2026-12-22), unique vs orders/sales."""
    try:
        taken = set(load_orders().keys())
    except Exception:
        taken = set()
    try:
        taken |= {str(s.get("order_id")) for s in load_sales_history()}
    except Exception:
        pass
    from bot_app.services.ids import plan_order_id
    return plan_order_id(taken)


def _idem_store(record_key, record):
    """Persist idempotency success with retries (2026-12-28 audit)."""
    for _ in range(3):
        if redis_set(record_key, record):
            return True
    return False


def _idem_record(result, plan_code, server_num, amount):
    """Wrap a buy result for the idempotency cache (audit M11/H1).

    The cached record carries the plan/server/amount it was bought
    with plus an expiry, so a replay is honoured ONLY for the exact
    same purchase; the ``_idem_*`` fields are stripped before the
    record is ever sent back to the client.
    """
    record = dict(result)
    record["_idem_plan_code"] = plan_code
    record["_idem_server"] = str(server_num)
    record["_idem_amount"] = amount
    record["_idem_expires_at"] = int(time.time()) + _IDEMPOTENCY_TTL_S
    return record


def _idem_replay(prior, plan_code, server_num, amount):
    """The cached result for a replayed idempotency key, or None.

    Returns the stored response (with the ``_idem_*`` bookkeeping
    stripped) only when the cached purchase is the exact same
    plan/server/amount and has not expired; anything else is a fresh
    purchase, never a replay of the old key.
    """
    if not isinstance(prior, dict) or prior.get("success") is not True:
        return None
    expires_at = prior.get("_idem_expires_at")
    try:
        expired = expires_at is None or int(time.time()) > int(expires_at)
    except (TypeError, ValueError):
        expired = True
    if expired:
        return None
    if (prior.get("_idem_plan_code") != plan_code
            or str(prior.get("_idem_server")) != str(server_num)
            or prior.get("_idem_amount") != amount):
        return None
    return {k: v for k, v in prior.items() if not k.startswith("_idem_")}


@user_bp.route("/purchase", methods=["POST"])
def purchase_plan():
    """1-Click VPN Plan purchase using wallet balance."""
    uid = current_user_id()
    data = request.get_json(silent=True) or {}
    plan_code = (data.get("plan_code") or data.get("plan_name") or "").strip().lower()
    server_num = str(data.get("server_id") or "1").strip()

    plan = PLANS.get(plan_code)
    if not plan:
        for k, p in PLANS.items():
            if p.get("name", "").lower() == plan_code or k == plan_code:
                plan = p
                plan_code = k
                break

    if not plan:
        return jsonify({"success": False, "error": "Invalid plan selected"}), 400
    from bot_app.services.settings import maintenance_block_message
    _maint_msg = maintenance_block_message(uid)
    if _maint_msg:
        return jsonify({"success": False, "error": "maintenance", "message": _maint_msg}), 503

    # The idempotency match uses the server the client ASKED for: the
    # effective server below may be forced to "1" by a bonus balance,
    # and that balance is spent by the purchase itself, so a retry must
    # match on the requested server, not the (now different) effective
    # one — otherwise the replay would miss and charge twice.
    requested_server = server_num
    amount = plan["price"]
    # Confirm-price guard (parity with Bot/App): a stale confirm
    # dialog must re-confirm at the new price, never debit it silently.
    _expected = data.get("expected_amount")
    if _expected is not None:
        try:
            _expected = int(_expected)
        except (TypeError, ValueError):
            _expected = -1
        if _expected != int(amount):
            return jsonify({
                "success": False,
                "error": "price_changed",
                "expected_amount": _expected,
                "current_amount": int(amount),
                "message": "ဈေးနှုန်း ပြောင်းသွားပါပြီ — ပြန်ရွေးပေးပါ။",
            }), 409
    is_admin_user = str(uid) in [str(aid) for aid in ADMIN_CHAT_IDS]

    main_bal, bonus_bal, total_bal = get_user_balance_breakdown(uid)

    # Owner rule (2026-12-05): bonus pays for NEW keys only — never
    # renewals. Bot Update #49: a buy renews when the customer already
    # has an active same-plan key on the requested server.
    # Renew/New choice (parity with Bot/App): the Mini App dialog now
    # asks when a same-plan key exists. "new" forces a fresh key,
    # "renew" requires an eligible key, absent = legacy auto-renew.
    purchase_mode = str(data.get("purchase_mode") or "auto").strip().lower()
    if purchase_mode not in ("auto", "new", "renew"):
        purchase_mode = "auto"
    is_renewal = False
    _expected_expiry = None
    if purchase_mode != "new" and is_renewable_plan(plan_code, plan) and not is_admin_user:
        try:
            _owned = get_user_plan_keys(uid, server_num, plan_code, plan)
            is_renewal = bool(_owned)
            if len(_owned) == 1:
                _expected_expiry = _owned[0].get("expire_date")
        except Exception:
            is_renewal = False
    if purchase_mode == "renew" and not is_renewal and not is_admin_user:
        return jsonify({
            "success": False,
            "error": "renew_not_available",
            "message": "Renew လုပ်ရန် သက်တမ်းရှိသော တူညီသည့် Plan Key မရှိပါ။ Key အသစ် ဝယ်ယူပါ။",
        }), 400

    # If customer has expiring redeem credit, force server 1 (SG-1) like bot
    has_redeem_credit = (bonus_bal > 0) and not is_admin_user
    if has_redeem_credit and not is_renewal:
        server_num = "1"

    # M6: the server that will actually be provisioned must be one of
    # the configured servers — an unknown id must never reach
    # provisioning or the sale records.
    _buy_servers = get_enabled_servers()
    if server_num not in {str(s.get("id")) for s in _buy_servers}:
        return jsonify({
            "success": False,
            "error": "unknown_server",
            "message": "The selected server is not available.",
        }), 400

    # H1: idempotent replay — a retried request returns the original
    # result, but ONLY for the exact same purchase. Checked BEFORE the
    # balance check: a completed purchase has already spent the money,
    # so a retry must not fail on the (now lower) balance.
    idem = str(data.get("idempotency_key") or "").strip()
    if len(idem) > 64:
        idem = ""
    if idem:
        replay = _idem_replay(redis_get(f"miniapp_buy:{uid}:{idem}"),
                              plan_code, requested_server, amount)
        if replay is not None:
            return jsonify(replay)

    # A renewal is paid from the main wallet alone — bonus never pays
    # for renewals (owner rule 2026-12-05) — so the check uses the main
    # balance, not the bonus-topped total.
    check_bal = main_bal if is_renewal else total_bal
    if not is_admin_user and check_bal < amount:
        return jsonify({
            "success": False,
            "error": "insufficient_balance",
            "message": (f"လက်ကျန်ငွေ မလုံလောက်ပါ။ Bonus ငွေဖြင့် Renew လုပ်၍ မရပါ။ ထပ်ဖြည့်ရန်: {amount - check_bal:,} Ks"
                        if is_renewal else
                        f"လက်ကျန်ငွေ မလုံလောက်ပါ။ ထပ်ဖြည့်ရန်: {amount - check_bal:,} Ks"),
            "required": amount,
            "current": check_bal,
        }), 400

    # H1: per-user lock held across balance-check -> debit -> create,
    # so a double-tap / retry can never charge twice or mint two keys.
    buy_lock = redis_set_nx(f"miniapp_buy_lock:{uid}", 120)
    buy_lock_status = _lock_status(buy_lock)
    if buy_lock_status == "busy":
        return jsonify({
            "success": False,
            "error": "purchase_in_progress",
            "message": "ဝယ်ယူမှု လုပ်ဆောင်နေဆဲ ဖြစ်ပါသည် — ခဏစောင့်ပြီး ထပ်ကြိုးစားပေးပါ။",
        }), 409
    if buy_lock_status == "unavailable":
        return jsonify({
            "success": False,
            "error": "service_unavailable",
            "message": "Service is temporarily unavailable — please try again.",
        }), 503
    stock_lock = None
    _idem_reserved = False
    _idem_succeeded = False
    try:
        # H2: per-server stock lock — acquired BEFORE the stock check
        # and held until AFTER the sale is recorded. Manual plans and
        # admins neither check nor record stock, so they skip it.
        if not is_admin_user and not plan.get("manual"):
            stock_lock = redis_set_nx(f"stock_lock:{server_num}", 120)
            stock_status = _lock_status(stock_lock)
            if stock_status == "busy":
                return jsonify({
                    "success": False,
                    "error": "server_busy",
                    "message": "Server is busy — please try again in a moment.",
                }), 409
            if stock_status == "unavailable":
                return jsonify({
                    "success": False,
                    "error": "service_unavailable",
                    "message": "Service is temporarily unavailable — please try again.",
                }), 503

        # Idempotency pre-reserve (parity with App): reserve the record
        # BEFORE debit so a concurrent/queued retry can never re-process;
        # cleared in finally unless the purchase succeeded.
        if idem:
            _reserve = redis_set_nx(
                f"miniapp_buy:{uid}:{idem}", 300,
                {"_idem_status": "pending",
                 "_idem_expires_at": int(time.time()) + 300})
            if _reserve is False:
                return jsonify({
                    "success": False,
                    "error": "purchase_in_progress",
                    "message": "ဝယ်ယူမှု လုပ်ဆောင်နေဆဲ ဖြစ်ပါသည် — ခဏစောင့်ပြီး ထပ်ကြိုးစားပေးပါ။",
                }), 409
            if _reserve is None and kv_configured():
                return jsonify({
                    "success": False,
                    "error": "service_unavailable",
                    "message": "Service is temporarily unavailable — please try again.",
                }), 503
            _idem_reserved = _reserve is True

        # Monthly stock cap (Bot Update #25): checked before charging, on the
        # final server; manual plans are fulfilled by hand and skip the cap.
        if not is_admin_user and not plan.get("manual") and not stock_available(server_num, plan):
            return jsonify({
                "success": False,
                "error": "server_stock_out",
                "message": stock_out_message(server_num),
            }), 400

        order_id = _unique_order_id()
        if is_admin_user:
            # Admins are truly unlimited: the balance check above is skipped and
            # the wallet is never charged, so an admin can buy at 0 Ks forever.
            new_bal, used_bonus_days = total_bal, None
        else:
            try:
                _deduction = update_user_balance_detailed(
                    uid, -amount, allow_bonus=not is_renewal)
                new_bal, used_bonus_days = _deduction["new_balance"], _deduction["bonus_days"]
            except RuntimeError as exc:
                if str(exc) in ("insufficient_main_balance", "insufficient_balance"):
                    return jsonify({
                        "success": False,
                        "error": "insufficient_balance",
                        "message": "လက်ကျန်ငွေ မလုံလောက်ပါ။ Bonus ငွေဖြင့် Renew လုပ်၍ မရပါ။",
                    }), 400
                if str(exc) == "wallet_unavailable":
                    return jsonify({
                        "success": False,
                        "error": "wallet_unavailable",
                        "message": "Wallet service is temporarily unavailable — "
                                   "please try again. No money was charged.",
                    }), 503
                raise

        user_info = getattr(g, "current_user", {}) or {}
        user_name = user_info.get("name") or user_info.get("first_name") or "HMA Customer"

        apply_days = None if is_admin_user else used_bonus_days
        disp_gb = plan.get("data", "50 GB")

        # Handle manual plan (e.g. 5-device custom plan)
        if plan.get("manual"):
            save_sale_transaction("VIP", uid, plan_code, plan["name"], plan.get("months", 1), amount, order_id=order_id, purchase_type="manual")
            admin_alert = (
                f"⚡ <b>စိတ်ကြိုက်သုံး 5 Device Plan အော်ဒါအသစ် (Mini App - ငွေပေးချေပြီး)</b>\n\n"
                f"🧾 Order ID: <code>{order_id}</code>\n"
                f"👤 ဝယ်ယူသူ: {html.escape(str(user_name))}\n"
                f"🆔 Chat ID: <code>{uid}</code>\n"
                f"🛍️ Plan: <b>{plan['name']}</b>\n"
                f"💵 ဖြတ်တောက်ပြီးငွေ: <b>{amount:,} MMK</b>\n\n"
                f"👇 အောက်ပါခလုတ်ကိုနှိပ်၍ Key အား ပေးပို့ပေးပါခင်ဗျာ:"
            )
            markup = InlineKeyboardMarkup()
            markup.add(InlineKeyboardButton("🔑 Send Key to Customer", callback_data=f"ask_send_key_{uid}_{order_id}"))

            for aid in ADMIN_CHAT_IDS:
                try:
                    bot.send_message(aid, admin_alert, parse_mode="HTML", reply_markup=markup)
                except Exception:
                    pass

            user_disp_bal = "♾️" if is_admin_user else f"{new_bal:,} MMK"
            user_msg = (
                f"🎉 <b>အော်ဒါမှာယူမှု အောင်မြင်ပါသည်! (Mini App)</b>\n\n"
                f"🧾 <b>Order ID:</b> <code>{order_id}</code>\n\n"
                f"🛍️ <b>Plan:</b> {plan['name']}\n"
                f"💵 <b>ကျသင့်ငွေ:</b> -{amount:,} MMK\n"
                f"💳 <b>လက်ကျန်ငွေ:</b> {user_disp_bal}\n\n"
                f"💡 <i>ဤ Plan သည် စိတ်ကြိုက်သုံး 5 Device Plan ဖြစ်သဖြင့် Admin မှ ခေတ္တအတွင်း Key အား ပြင်ဆင်၍ ပို့ပေးပါမည်ခင်ဗျာ။</i>"
            )
            try:
                bot.send_message(uid, user_msg, parse_mode="HTML")
            except Exception:
                pass

            manual_result = {
                "success": True,
                "order_id": order_id,
                "plan_name": plan['name'],
                "server": "VIP Server",
                "disp_gb": disp_gb,
                "expire_date": "Admin မှ ထည့်သွင်းပေးပါမည်",
                "vpn_key": "",
                "manual": True,
                "new_balance": new_bal,
                "remaining_balance": new_bal,
                "key_details": None,
                "message": "အော်ဒါမှာယူမှု အောင်မြင်ပါသည်။ ဤ Plan သည် စိတ်ကြိုက်သုံး 5 Device Plan ဖြစ်သဖြင့် Admin မှ ခေတ္တအတွင်း Key အား ပို့ပေးပါမည်ခင်ဗျာ။",
            }
            if idem:
                _idem_succeeded = True
                _idem_store(f"miniapp_buy:{uid}:{idem}",
                            _idem_record(manual_result, plan_code, requested_server, amount))
            return jsonify(manual_result)

        # Auto key minting
        months_count = max(1, int(plan.get("months", 1) or 1))
        vpn_key = None
        key_name = None
        expire_date = None
        try:
            if is_renewal:
                vpn_key, key_name, expire_date, is_renewal = renew_or_create_plan_key(
                    server_num, user_name, uid, plan_code, plan, months_count=months_count, custom_days=apply_days, order_id=order_id,
                    expected_expiry=_expected_expiry
                )
            else:
                vpn_key, key_name, expire_date = create_outline_key(
                    server_num,
                    user_name,
                    plan_info=plan,
                    target_chat_id=uid,
                    months_count=months_count,
                    custom_days=apply_days,
                    is_giveaway=False,
                    order_id=order_id,
                )
        except Exception:
            vpn_key = None

        if not vpn_key:
            # Automatic fail-safe refund (admins were never charged — no refund)
            if not is_admin_user:
                try:
                    refund_deduction(uid, _deduction)
                except RuntimeError as exc:
                    if str(exc) == "wallet_unavailable":
                        # Key was NOT minted, but the refund could not be
                        # completed either — say so plainly so the owner
                        # can refund by hand.
                        return jsonify({
                            "success": False,
                            "error": "server_unavailable",
                            "message": "ဆာဗာလိုင်း မရရှိသဖြင့် ဝယ်ယူမှု မအောင်မြင်ပါ။ ငွေပြန်အမ်းခြင်း မအောင်မြင်ပါ — Support သို့ ဆက်သွယ်ပေးပါ။",
                        }), 502
                    raise
            return jsonify({
                "success": False,
                "error": "server_unavailable",
                "message": "ဆာဗာလိုင်း မရရှိသဖြင့် ဝယ်ယူမှု မအောင်မြင်ပါ။ ငွေကို အလိုအလျောက် ပြန်လည် ထည့်သွင်းပေးထားပါသည်။",
            }), 502

        # Key minted + paid: record writes best-effort (parity App/Bot)
        # so a blob outage never 500s away a delivered key.
        for _record in (
            lambda: save_sale_transaction(server_num, uid, plan_code, plan['name'], months_count, amount, order_id=order_id, is_renewal=is_renewal),
            lambda: None if is_admin_user else record_stock_sale(server_num, plan),
            lambda: save_user_purchase_record(
                chat_id=uid, order_id=order_id, plan_name=plan['name'],
                disp_gb=disp_gb, months_count=months_count,
                price_str=f"{amount:,} Ks", server_num=server_num,
                expire_date=expire_date, vpn_key=vpn_key,
                plan_code=plan_code, is_renewal=is_renewal),
            lambda: save_key_mapping(user_name.strip().lower(), uid),
        ):
            try:
                _record()
            except Exception:
                pass

        _type_label = purchase_type_fields(
            is_renewal=is_renewal)["purchase_label"]
        key_rec = {
            "timestamp": myanmar_now().strftime("%d/%m/%Y (%I:%M %p)"),
            "order_id": order_id,
            "plan_name": plan['name'],
            "disp_gb": disp_gb,
            "months": months_count,
            "price_str": f"{amount:,} Ks",
            "server": str(server_num),
            "expire_date": expire_date,
            "vpn_key": vpn_key,
            **purchase_type_fields(is_renewal=is_renewal),
        }
        key_details = _format_user_key(key_rec, idx=1)

        # Deliver key via Telegram bot chat
        try:
            from bot_app.helpers.deeplink import get_key_delivery_markup
            exp_info_text = f"⏰ <b>သက်တမ်းကုန်ဆုံးရက်:</b> {expire_date}"
            if apply_days:
                exp_info_text += f" <i>(Redeem Wallet ငွေအလိုက် {apply_days} ရက် သက်တမ်း)</i>"
            user_disp_bal = "♾️" if is_admin_user else f"{new_bal:,} MMK"
            success_text = (
                f"🎉 <b>{'Renew လုပ်မှု' if is_renewal else 'ဝယ်ယူမှု'} အောင်မြင်ပါသည်ခင်ဗျာ! (Mini App)</b>\n\n"
                f"🏷️ <b>အမျိုးအစား:</b> {_type_label}\n\n"
                f"🧾 <b>Order ID:</b> <code>{order_id}</code>\n\n"
                f"🛍️ <b>Plan:</b> {plan['name']} ({disp_gb})\n\n"
                f"📡 <b>Server:</b> {get_server_display_name(server_num)}\n\n"
                f"{exp_info_text}\n\n"
                f"💳 <b>ကျန်ရှိသော လက်ကျန်ငွေ:</b> <code>{user_disp_bal}</code>\n\n"
                f"🔑 <b>လူကြီးမင်း၏ VPN Key:</b>\n\n"
                f"<code>{vpn_key}</code>\n\n"
                f"☝️ Key ကို တစ်ချက်နှိပ်ရုံဖြင့် Auto Copy ကူးနိုင်သလို၊ အောက်က Button များကို နှိပ်ပြီးလည်း တိုက်ရိုက်ထည့်သွင်း အသုံးပြုနိုင်ပါပြီခင်ဗျာ။"
            )
            bot.send_message(uid, success_text, parse_mode="HTML", reply_markup=get_key_delivery_markup(vpn_key))
        except Exception:
            pass

        for aid in ADMIN_CHAT_IDS:
            try:
                bot.send_message(
                    aid,
                    f"<b>{'♻️ H&E VPN Mini App မှ Renew ဝယ်ယူမှု' if is_renewal else '🛍️ H&E VPN Mini App မှ ကီးဝယ်ယူသွားပါပြီ'}</b>\n\n"
                    f"🏷️ အမျိုးအစား: <b>{_type_label}</b>\n"
                    f"🧾 Order ID: <code>{order_id}</code>\n"
                    f"👤 Customer: {html.escape(str(user_name))} (ID: <code>{uid}</code>)\n"
                    f"🛍️ Plan: {plan['name']}\n"
                    f"📡 Server: {get_server_display_name(server_num)}\n"
                    f"💵 ရရှိငွေ: {amount:,} MMK\n"
                    f"⏰ သက်တမ်း: {expire_date} ({f'Redeem ငွေဖြင့် {apply_days} ရက်' if apply_days else f'{months_count} လစာ'})",
                    parse_mode="HTML",
                )
            except Exception:
                pass

        result = {
            "success": True,
            "order_id": order_id,
            "plan_name": plan['name'],
            "server": get_server_display_name(server_num),
            "disp_gb": disp_gb,
            "expire_date": expire_date,
            "vpn_key": vpn_key,
            "new_balance": new_bal,
            "remaining_balance": new_bal,
            "key_details": key_details,
            "is_renewal": is_renewal,
            **purchase_type_fields(is_renewal=is_renewal),
            "message": f"{'Renew လုပ်မှု' if is_renewal else 'ဝယ်ယူမှု'} အောင်မြင်ပါသည်ခင်ဗျာ!",
        }
        if idem:
            _idem_succeeded = True
            _idem_store(f"miniapp_buy:{uid}:{idem}",
                        _idem_record(result, plan_code, requested_server, amount))
        return jsonify(result)


    finally:
        if _idem_reserved and not _idem_succeeded:
            redis_delete(f"miniapp_buy:{uid}:{idem}")
        if stock_lock is True:
            redis_delete(f"stock_lock:{server_num}")
        if buy_lock is True:
            redis_delete(f"miniapp_buy_lock:{uid}")


@user_bp.route("/topup-slip", methods=["POST"])
def upload_topup_slip():
    """Submit payment screenshot slip for verification."""
    uid = current_user_id()
    amount_str = request.form.get("amount") or (request.get_json(silent=True) or {}).get("amount", "0")
    try:
        amount = int(re.sub(r"[^\d]", "", str(amount_str)))
    except (ValueError, TypeError):
        amount = 0

    if amount < 1000:
        return jsonify({"success": False, "error": "Minimum top-up amount is 1,000 Ks"}), 400

    user_info = getattr(g, "current_user", {}) or {}
    username = user_info.get("username") or user_info.get("name") or "MiniAppUser"

    # Image upload handling
    image_url = ""
    file = request.files.get("file") or request.files.get("receipt")
    file_bytes = None
    if file and file.filename:
        filename = secure_filename(file.filename)
        image_url = f"upload_{filename}"
        try:
            # Size cap (audit 2026-12-28, Low): read at most 10 MB+1
            # so an oversized upload cannot exhaust memory/OCR.
            file_bytes = file.read(10 * 1024 * 1024 + 1)
        except Exception:
            file_bytes = None
        if file_bytes and len(file_bytes) > 10 * 1024 * 1024:
            return jsonify({
                "success": False, "error": "slip_photo_too_large",
                "message": "ပုံ အရွယ်အစား ကြီးလွန်းပါသည် (10 MB ထက် မကျော်ရ)။",
            }), 413

    # A slip without a photo is unverifiable — refuse it outright
    # (parity with Bot/App intakes; 2026-12-24 audit).
    if not file_bytes:
        return jsonify({
            "success": False,
            "error": "slip_photo_required",
            "message": "ငွေလွှဲပြေစာ Screenshot ပုံ တင်ပေးရန် လိုအပ်ပါသည်။",
        }), 400

    # Bot Update #20: read the amount off the slip photo itself — when OCR
    # finds one it replaces the amount the customer entered in the Mini App.
    tx_ref = ""
    tx_ref_full = ""
    ocr_amount = None
    probable = True
    _facts = {}
    if file_bytes:
        _facts = extract_slip_facts_full_from_bytes(file_bytes)
        tx_ref, tx_ref_full = _facts["tx_ref"], _facts["tx_ref_full"]
        ocr_amount, probable = _facts["ocr_amount"], _facts["probable"]
    # Bot Update #21: bounce a photo with NO sign of a payment slip before
    # it reaches the review queue, unless the caller vouches for it
    # (force_slip) — then it is recorded flagged as unverified.
    _json_body = request.get_json(silent=True) or {}
    force_slip = str(
        request.form.get("force_slip") or _json_body.get("force_slip") or ""
    ).strip().lower() in ("1", "true", "yes")
    if file_bytes and not probable and not force_slip:
        return jsonify({
            "success": False,
            "error": "not_a_slip",
            "message": NOT_A_SLIP_MESSAGE,
        }), 400
    unverified = bool(file_bytes and not probable and force_slip)
    selected_amount = amount
    amount, amount_status = resolve_slip_amount(amount, ocr_amount)
    # Bot Update #33: the same receipt (or the same amount within 15
    # minutes) re-submitted while the first slip is still PENDING gets
    # no new record and no second admin alert.
    image_hash = slip_image_hash(file_bytes)
    pending_dup = find_pending_duplicate(uid, amount, tx_ref_full=tx_ref_full, tx_ref=tx_ref, image_hash=image_hash)
    if pending_dup is not None:
        return jsonify({
            "success": False,
            "error": "duplicate_pending",
            "message": DUPLICATE_PENDING_MESSAGE,
            "slip_id": pending_dup.get("id"),
            "status": "PENDING",
            "amount": pending_dup.get("amount"),
        }), 400
    amount_note = ""
    if unverified:
        amount_note = (
            "\n⚠️ <b>စစ်ဆေးရန် လိုသည်:</b> Customer က 'ပြေစာ အစစ်ပါ' ဟု အတည်ပြု၍ ပို့လာသော slip ဖြစ်သည် — "
            "OCR ဖြင့် ပြေစာ လက္ခဏာ မတွေ့ခဲ့ပါ။ ပုံကို သေချာ စစ်ပြီးမှ Approve လုပ်ပါ။"
        )
    elif amount_status == "ocr" and ocr_amount != selected_amount:
        amount_note = (
            f"\n🤖 <b>OCR ပြင်ထည့်ထားသည်:</b> Customer ရွေးခဲ့သော {selected_amount:,} Ks → "
            f"ပြေစာပါ ပမာဏ <b>{amount:,} Ks</b>"
        )
    elif file_bytes and amount_status == "selected":
        amount_note = (
            "\n⚠️ <i>OCR ဖြင့် ပမာဏ ဖတ်မရပါ — Customer ရွေးသော ပမာဏဖြင့် မှတ်ထားသည်။ "
            "ပုံကို သေချာ စစ်ပေးပါ။</i>"
        )

    # Top-Up ID: TP-<tx last 7> (random TP- fallback), -2 on collision.
    from bot_app.services.slips import generate_unique_slip_id
    slip_id = generate_unique_slip_id(tx_ref_full=tx_ref_full, tx_ref=tx_ref)

    admin_alert_text = (
        f"📥 <b>Mini App Top-Up Slip အသစ် ရောက်ရှိပါသည်!</b>\n\n"
        f"🧾 <b>Top-Up ID:</b> <code>{slip_id}</code>\n"
        f"👤 <b>Customer:</b> @{html.escape(str(username))} (<code>{uid}</code>)\n"
        f"💵 <b>ပမာဏ:</b> <code>{amount:,} Ks</code>{amount_note}\n\n"
        f"<i>စစ်ဆေးပြီးပါက အောက်ပါ Approve / Reject ခလုတ်များဖြင့် သတ်မှတ်ပေးပါခင်ဗျာ။</i>"
    )

    markup = InlineKeyboardMarkup()
    markup.add(InlineKeyboardButton(f"✅ Approve (+{amount:,} MMK)", callback_data=f"approve_topup_{uid}_{amount}_{slip_id}"))
    markup.add(InlineKeyboardButton("❌ Reject", callback_data=f"reject_topup_{slip_id}"))

    admin_messages = []
    captured_file_id = ""

    # Notify admins on Telegram with photo and inline approve/reject buttons
    for aid in ADMIN_CHAT_IDS:
        sent = None
        try:
            if file_bytes:
                sent = bot.send_photo(
                    aid,
                    file_bytes,
                    caption=admin_alert_text,
                    parse_mode="HTML",
                    reply_markup=markup,
                )
            else:
                sent = bot.send_message(
                    aid,
                    admin_alert_text,
                    parse_mode="HTML",
                    reply_markup=markup,
                )
        except Exception:
            try:
                sent = bot.send_message(
                    aid,
                    admin_alert_text,
                    parse_mode="HTML",
                    reply_markup=markup,
                )
            except Exception:
                pass

        if sent is not None:
            admin_messages.append({"chat_id": sent.chat.id, "message_id": sent.message_id})
            if not captured_file_id and getattr(sent, "photo", None):
                captured_file_id = sent.photo[-1].file_id

    method = (request.form.get("method") or (request.get_json(silent=True) or {}).get("method") or "kbz").strip().upper()

    slip_record = record_slip(
        slip_id=slip_id,
        chat_id=uid,
        amount=amount,
        username=username,
        image_url=image_url,
        file_id=captured_file_id,
        extracted_tx_id=tx_ref,
        extracted_tx_ref=tx_ref_full,
        admin_messages=admin_messages,
        admin_caption=admin_alert_text,
        method=method,
        ocr_amount=ocr_amount,
        selected_amount=selected_amount,
        unverified_photo=unverified,
        image_hash=image_hash,
        ocr_receiver_ok=bool(_facts.get("ocr_receiver_ok")),
        ocr_datetime=_facts.get("ocr_datetime"),
        ocr_brand=_facts.get("ocr_brand") or "",
    )

    if slip_record.get("slip_id_changed"):
        corrected_id = str(slip_record.get("id"))
        corrected_caption = admin_alert_text.replace(
            slip_id, corrected_id)
        corrected_markup = InlineKeyboardMarkup()
        corrected_markup.add(InlineKeyboardButton(
            f"✅ Approve (+{amount:,} MMK)",
            callback_data=f"approve_topup_{uid}_{amount}_{corrected_id}"))
        corrected_markup.add(InlineKeyboardButton(
            "❌ Reject", callback_data=f"reject_topup_{corrected_id}"))
        rewrite_admin_alerts(admin_messages, corrected_caption,
                             corrected_markup, slip_id=corrected_id)
        update_slip_admin_alert(corrected_id, admin_messages, corrected_caption)
        admin_alert_text = corrected_caption
        slip_id = corrected_id
    if slip_record.get("duplicate_of_existing"):
        retire_admin_alerts(admin_messages, admin_alert_text,
            "⚠️ <b>ALREADY PROCESSED — ဤ Alert ကို မသုံးပါနှင့်။</b>", slip_id=slip_id)
        return jsonify({"success": False, "error": "duplicate_of_existing",
            "message": DUPLICATE_PENDING_MESSAGE, "slip_id": slip_record.get("id"),
            "status": slip_record.get("status"), "amount": slip_record.get("amount")}), 400
    if slip_record.get("duplicate_pending"):
        retire_admin_alerts(admin_messages, admin_alert_text,
            "⚠️ <b>DUPLICATE — မူရင်း Slip ကို စစ်ဆေးနေပါသည်။ ဤ Alert ကို မသုံးပါနှင့်။</b>", slip_id=slip_id)
        # Bot Update #33 race backstop: another intake recorded the
        # same customer's slip between the guard check and this record.
        return jsonify({
            "success": False,
            "error": "duplicate_pending",
            "message": DUPLICATE_PENDING_MESSAGE,
            "slip_id": slip_record.get("id"),
            "status": "PENDING",
            "amount": slip_record.get("amount"),
        }), 400

    from bot_app.services.slips import try_fast_path_approve
    _fast = try_fast_path_approve(slip_id)
    if _fast and _fast.get("success"):
        return jsonify({"success": True, "slip_id": slip_id, "status": "APPROVED",
                        "amount": amount, "method": method,
                        "message": "ငွေဖြည့်သွင်းမှု အောင်မြင်ပါပြီ 🎉"})
    # Notify customer in Telegram chat so they have a receipt ID record even after closing Mini App
    correct_note = ""
    if amount_status == "ocr" and ocr_amount != selected_amount:
        correct_note = (
            f"\n\n🤖 <i>ပြေစာပါ ပမာဏ ({amount:,} MMK) နှင့် ရွေးထားသော ပမာဏ ({selected_amount:,} MMK) "
            f"မတူသဖြင့် ပြေစာ ပမာဏ အတိုင်း ပြင်မှတ်ပေးထားပါသည်ခင်ဗျာ။</i>"
        )
    user_reply = (
        f"💌 <b>ငွေလွှဲပြေစာအား လက်ခံရရှိပါသည်ခင်ဗျာ။ (Mini App)</b>\n\n"
        f"🧾 <b>Top-Up ID:</b> <code>{slip_id}</code>\n"
        f"💳 <b>နည်းလမ်း:</b> {method}\n"
        f"💵 <b>ငွေပမာဏ:</b> {amount:,} MMK\n\n"
        f"<i>Admin မှ ပြေစာစစ်ဆေးအတည်ပြုပြီးသည်နှင့် Wallet ထဲသို့ ချက်ချင်း ငွေထည့်ပေးပါမည်။ ကျေးဇူးတင်ပါသည်ခင်ဗျာ။ 🙏</i>"
        f"{correct_note}"
    )
    try:
        bot.send_message(uid, user_reply, parse_mode="HTML")
    except Exception:
        pass

    return jsonify({
        "success": True,
        "slip_id": slip_id,
        "status": "PENDING",
        "amount": amount,
        "method": method,
        "submitted_at": slip_record.get("created_at", "Recent"),
        "message": "ပြေစာ လက်ခံရရှိပြီးဖြစ်ပါသည်ခင်ဗျာ။ Admin မှ မကြာမီ စစ်ဆေးအတည်ပြုပေးပါမည်။",
    })


@user_bp.route("/keys/<path:key_id>/replace", methods=["POST"])
def replace_key(key_id):
    """Submit key replacement request to admin review queue."""
    uid = current_user_id()
    # Maintenance blocks replacement requests too (a replacement mints
    # a new key) — same rule as buy/renew/points/promo.
    from bot_app.services.settings import maintenance_block_message
    _maint_msg = maintenance_block_message(uid)
    if _maint_msg:
        return jsonify({"success": False, "error": "maintenance",
                        "message": _maint_msg}), 503
    key_id = unquote(key_id).strip()
    records = get_user_combined_purchase_records(uid)
    matched_rec = None
    # Cleaned ss:// comparison only applies to ss:// inputs: an order
    # id such as "#ABC123" cleans to "" and must never match a record
    # whose key is empty.
    key_id_clean = clean_ss_url(key_id) if key_id.startswith("ss://") else ""
    for rec in records:
        # M3: exact match ONLY — order id, the raw ss:// URL, or the
        # cleaned ss:// URL. The old substring clause
        # (key_id in str(order_id)) matched any record whose order id
        # merely CONTAINED the requested id, and queued the WRONG
        # customer's key for replacement.
        if rec.get("order_id") == key_id or rec.get("vpn_key") == key_id:
            matched_rec = rec
            break
        if key_id_clean:
            rec_clean = clean_ss_url(str(rec.get("vpn_key") or ""))
            if rec_clean and rec_clean == key_id_clean:
                matched_rec = rec
                break

    if not matched_rec:
        return jsonify({"success": False, "error": "VPN key record not found"}), 404

    # Check expiry
    exp_date_str = matched_rec.get("expire_date", "")
    exp_dt = _parse_expiry_from_name(exp_date_str)
    if exp_dt and exp_dt.date() < myanmar_now().date():
        return jsonify({
            "success": False,
            "error": "expired",
            "message": "သက်တမ်းကုန်ဆုံးသွားသော Key အား လဲလှယ်၍ မရနိုင်ပါ။ Plan အသစ် ဝယ်ယူပေးပါရန်။"
        }), 400

    server_num = str(matched_rec.get("server") or "1")
    vpn_key = matched_rec.get("vpn_key", "")
    full_name = matched_rec.get("plan_name", "HMA User")

    # Match key in persistent_keys_registry to find outline key id and remaining GB
    persistent_reg = load_persistent_keys()
    outline_key_id = "0"
    limit_b = None
    for k_val in persistent_reg.values():
        if clean_ss_url(k_val.get("access_url", "")) == clean_ss_url(vpn_key) or k_val.get("order_id") == matched_rec.get("order_id"):
            outline_key_id = str(k_val.get("key_id", "0"))
            server_num = str(k_val.get("server", server_num))
            limit_b = k_val.get("limit_bytes")
            if k_val.get("name"):
                full_name = k_val["name"]
            break

    total_gb = bytes_to_gb(limit_b) if limit_b else 50.0
    rem_gb = total_gb

    date_match = re.search(r'\d{1,2}\.\d{1,2}\.(\d{4}|\d{2})', exp_date_str)
    exp_date = date_match.group(0) if date_match else exp_date_str

    alert_text = (
        f"♻️ <b>KEY REPLACEMENT REQUEST (Mini App)</b>\n\n"
        f"👤 Customer: <code>{uid}</code>\n"
        f"🧾 Order ID: <code>{matched_rec.get('order_id')}</code>\n"
        f"📡 Server: Server {server_num}\n"
        f"🔑 Key အဟောင်း: {html.escape(str(full_name))}\n"
        f"🧰 ကျန်ရှိ Data: <b>{rem_gb} GB</b> / {total_gb} GB\n"
        f"⏰ သက်တမ်းကုန်ရက်: <b>{exp_date}</b>"
    )

    markup = InlineKeyboardMarkup()
    target_servers = get_configured_servers()
    if target_servers:
        for srv in target_servers:
            sid = str(srv.get("id"))
            btn_label = f"📡 {get_server_display_name(sid)} သို့"
            markup.add(InlineKeyboardButton(btn_label, callback_data=f"replace_srv{sid}_{server_num}_{outline_key_id}_{uid}_{rem_gb}_{exp_date}"))
    markup.row(InlineKeyboardButton("❌ Reject", callback_data=f"replace_reject_{uid}_{outline_key_id}"))

    # Notify admins
    for aid in ADMIN_CHAT_IDS:
        try:
            bot.send_message(
                aid,
                alert_text,
                parse_mode="HTML",
                reply_markup=markup
            )
        except Exception:
            pass

    # Notify customer in Telegram chat
    try:
        bot.send_message(
            uid,
            f"♻️ <b>Key အသစ်လဲလှယ်ရန် တောင်းဆိုမှု ပို့ဆောင်ပြီးပါပြီခင်ဗျာ။ (Mini App)</b>\n\n"
            f"🧾 <b>Order ID:</b> <code>{matched_rec.get('order_id')}</code>\n"
            f"📡 <b>လက်ရှိ Server:</b> Server {server_num}\n"
            f"⏰ <b>သက်တမ်းကုန်ရက်:</b> {exp_date}\n\n"
            f"<i>Admin မှ စစ်ဆေးပြီး Key အသစ်အား မကြာမီ ပေးပို့ပေးပါမည်ခင်ဗျာ။ 🙏</i>",
            parse_mode="HTML",
        )
    except Exception:
        pass

    return jsonify({
        "success": True,
        "message": "Key အစားထိုး လဲလှယ်ရန် Admin ထံ တောင်းဆိုမှု ပို့ဆောင်ပြီးပါပြီခင်ဗျာ။",
    })


@user_bp.route("/redeem-points", methods=["POST"])
def redeem_points():
    """Redeem loyalty points for a Starter Plan key (25GB / 30 days).

    Server choice + stock cap + double-tap lock, parity with Bot/App
    (was: always SG-1, no stock check, double-tap could redeem twice).
    """
    uid = current_user_id()
    lock = redis_set_nx(f"miniapp_redeem_lock:{uid}", 120)
    if lock is False:
        return jsonify({"success": False, "error": "redeem_in_progress",
                        "message": "လဲယူမှု လုပ်ဆောင်နေဆဲ ဖြစ်ပါသည် — ခဏစောင့်ပါ။"}), 409
    if lock is None and kv_configured():
        return jsonify({"success": False, "error": "service_unavailable",
                        "message": "Service is temporarily unavailable — please try again."}), 503
    try:
        return _redeem_points_locked()
    finally:
        if lock is True:
            redis_delete(f"miniapp_redeem_lock:{uid}")


def _redeem_points_locked():
    if not points_enabled():
        return jsonify({"success": False, "error": "Points system is disabled", "message": "Points စနစ်ကို ယာယီ ပိတ်ထားပါသည်။"}), 400

    uid = current_user_id()
    from bot_app.services.settings import maintenance_block_message
    _maint_msg = maintenance_block_message(uid)
    if _maint_msg:
        return jsonify({"success": False, "error": "maintenance", "message": _maint_msg}), 503
    _data = request.get_json(silent=True) or {}
    _enabled = get_enabled_servers()
    server_num = str(_data.get("server_id") or "").strip()
    if not server_num:
        server_num = str(_enabled[0].get("id")) if _enabled else "1"
    if _enabled and server_num not in {str(srv.get("id")) for srv in _enabled}:
        return jsonify({"success": False, "error": "unknown_server",
                        "message": "The selected server is not available."}), 400
    _starter = PLANS.get("starter") or {}
    if not stock_available(server_num, _starter):
        return jsonify({"success": False, "error": "server_stock_out",
                        "message": stock_out_message(server_num)}), 400
    res = redeem_starter(uid)
    if not res.get("ok"):
        error = res.get("error")
        if error == "needs_topup":
            msg = "🔒 လဲယူရန် အနည်းဆုံး တစ်ကြိမ် ငွေဖြည့်ရန် လိုအပ်ပါသည်။"
        elif error == "insufficient_points":
            msg = "❌ Points မလုံလောက်ပါ။"
        else:
            msg = "❌ လဲယူ၍ မရနိုင်သေးပါ။"
        return jsonify({"success": False, "error": error, "message": msg}), 400

    order_id = "PTS-" + "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
    user_info = getattr(g, "current_user", {}) or {}
    user_name = user_info.get("name") or user_info.get("first_name") or "HMA Customer"
    plan = PLANS.get("starter") or {"name": "Starter Plan", "data": "25 GB", "bytes": 25 * 1000**3}

    vpn_key = key_name = expire_date = None
    try:
        vpn_key, key_name, expire_date = create_outline_key(
            server_num, user_name, plan_info=plan, target_chat_id=uid,
            custom_days=30, is_giveaway=True, order_id=order_id,
        )
    except Exception:
        vpn_key = None

    if not vpn_key:
        refund = refund_starter(uid)
        return jsonify({
            "success": False,
            "error": "server_unavailable",
            "new_points": refund.get("new_balance", 0),
            "message": "ဆာဗာလိုင်း မရရှိသဖြင့် မအောင်မြင်ပါ။ သုံးထားသော Points များကို ပြန်လည် ထည့်သွင်းပေးထားပါသည်။",
        }), 502

    record_stock_sale(server_num, plan)
    save_user_purchase_record(
        chat_id=uid, order_id=order_id, plan_name=f"{plan['name']} (Points Reward)",
        disp_gb=plan.get("data", "25 GB"), months_count=1, price_str="0 Ks (Points)",
        server_num=server_num, expire_date=expire_date, vpn_key=vpn_key,
        purchase_type="points",
    )
    save_key_mapping(user_name.strip().lower(), uid)

    key_rec = {
        "timestamp": myanmar_now().strftime("%d/%m/%Y (%I:%M %p)"),
        "order_id": order_id,
        "plan_name": plan['name'],
        "disp_gb": plan.get("data", "25 GB"),
        "months": 1,
        "price_str": "0 Ks (Points)",
        "server": server_num,
        "expire_date": expire_date,
        "vpn_key": vpn_key,
    }
    key_details = _format_user_key(key_rec, idx=1)

    try:
        from bot_app.helpers.deeplink import get_key_delivery_markup
        bot.send_message(
            uid,
            f"🎉 <b>Points ဖြင့် Starter Plan လဲယူမှု အောင်မြင်ပါသည်! (Mini App)</b>\n\n"
            f"🧾 Order ID: <code>{order_id}</code>\n"
            f"🛍️ Plan: {plan['name']} (25 GB)\n"
            f"📡 Server: {get_server_display_name(server_num)}\n"
            f"⏰ သက်တမ်း: {expire_date}\n"
            f"💎 ကျန်ရှိ Points: {res.get('new_balance', 0):,}\n\n"
            f"🔑 <b>လူကြီးမင်း၏ VPN Key:</b>\n<code>{vpn_key}</code>\n\n"
            f"☝️ Key ကို တစ်ချက်နှိပ်ရုံဖြင့် Auto Copy ကူးနိုင်သလို၊ အောက်က Button များကို နှိပ်ပြီးလည်း တိုက်ရိုက်ထည့်သွင်း အသုံးပြုနိုင်ပါပြီခင်ဗျာ။",
            parse_mode="HTML",
            reply_markup=get_key_delivery_markup(vpn_key),
        )
    except Exception:
        pass

    return jsonify({
        "success": True,
        "order_id": order_id,
        "vpn_key": vpn_key,
        "expire_date": expire_date,
        "new_points": res.get("new_balance", 0),
        "key_details": key_details,
        "message": "Points ဖြင့် Starter Plan လဲယူမှု အောင်မြင်ပါသည်ခင်ဗျာ!",
    })


@user_bp.route("/redeem-code", methods=["POST"])
def redeem_promo_code():
    """Redeem promo / gift wallet balance code."""
    uid = current_user_id()
    data = request.get_json(silent=True) or {}
    code_input = (data.get("code") or "").strip().lower()

    if not code_input:
        return jsonify({"success": False, "error": "missing_code", "message": "Redeem Code ထည့်သွင်းပေးပါခင်ဗျာ။"}), 400

    is_admin = str(uid) in [str(aid) for aid in ADMIN_CHAT_IDS]
    if not is_admin:
        _, bonus_bal, _ = get_user_balance_breakdown(uid)
        if bonus_bal > 0:
            return jsonify({
                "success": False,
                "error": "existing_bonus",
                "message": f"လူကြီးမင်းတွင် လက်ရှိ အသုံးပြုနိုင်သော Redeem Bonus လက်ကျန်ငွေ ({bonus_bal:,} MMK) ရှိနေဆဲ ဖြစ်ပါသဖြင့် နောက်ထပ် Code အသစ်ကို ထပ်မံ ရယူခွင့် မရှိသေးပါခင်ဗျာ။",
            }), 400

    codes = load_redeem_codes()
    matched_code_key = None
    for c_k in codes.keys():
        if c_k.strip().lower() == code_input:
            matched_code_key = c_k
            break

    if not matched_code_key:
        return jsonify({
            "success": False,
            "error": "invalid_code",
            "message": "ထည့်သွင်းထားသော Redeem Code မှားယွင်းနေပါသည် (သို့မဟုတ်) အသုံးပြုပြီးသား ဖြစ်နေပါသည်ခင်ဗျာ။",
        }), 400

    code_info = codes[matched_code_key]
    if is_code_expired(code_info):
        return jsonify({
            "success": False,
            "error": "code_expired",
            "message": f"ဤ Code ၏ သက်တမ်း ကုန်ဆုံးသွားပါပြီ (ကုန်ဆုံးရက်: {code_info.get('expires_at')})",
        }), 400

    validity_days = int(code_info.get("validity_days", 1))
    mode = code_info.get("mode", "single")
    user_str_id = str(uid)
    claimed_users = code_info.get("claimed_users", [])

    if mode == "shared":
        # M17: per-code lock around the shared pool's read-modify-save
        # — two simultaneous claims must never both read the same
        # remaining balance and over-pay the code.
        redeem_lock = redis_set_nx(f"redeem_code_lock:{matched_code_key}", 60)
        redeem_lock_status = _lock_status(redeem_lock)
        if redeem_lock_status == "busy":
            return jsonify({
                "success": False,
                "error": "try_again",
                "message": "Code အား အခြားသူ ရယူနေဆဲ ဖြစ်ပါသည် — ခဏစောင့်ပြီး ထပ်ကြိုးစားပေးပါ။",
            }), 409
        if redeem_lock_status == "unavailable":
            return jsonify({
                "success": False,
                "error": "service_unavailable",
                "message": "Service is temporarily unavailable — please try again.",
            }), 503
        try:
            if not is_admin and user_str_id in claimed_users:
                return jsonify({
                    "success": False,
                    "error": "already_claimed",
                    "message": "သင်သည် ဤ Code အား ရယူပြီးဖြစ်ပါသည်ခင်ဗျာ။ (Code တစ်ခုလျှင် လူတစ်ဦး ၁ ကြိမ်သာ ရယူနိုင်ပါသည်)",
                }), 400

            remaining = int(code_info.get("remaining", 0))
            if remaining < 500:
                del codes[matched_code_key]
                save_redeem_codes(codes)
                return jsonify({
                    "success": False,
                    "error": "code_exhausted",
                    "message": "ဤ Code ၏ သတ်မှတ်ထားသော ပမာဏ ပြည့်သွားပါပြီဖြစ်၍ အသုံးပြု၍ မရတော့ပါခင်ဗျာ။",
                }), 400

            possible_amounts = [1000, 2000, 3000]
            valid_options = [opt for opt in possible_amounts if opt <= remaining]
            if not valid_options:
                awarded_amt = remaining
            else:
                weights = [70, 20, 10][:len(valid_options)]
                awarded_amt = random.choices(valid_options, weights=weights, k=1)[0]

            new_balance, exp_disp = add_expiring_bonus_to_wallet(uid, awarded_amt, validity_days)
            remaining -= awarded_amt
            claimed_users.append(user_str_id)
            code_info["remaining"] = remaining
            code_info["claimed_users"] = claimed_users

            if remaining < 500:
                del codes[matched_code_key]
            else:
                codes[matched_code_key] = code_info
            save_redeem_codes(codes)
        finally:
            if redeem_lock is True:
                redis_delete(f"redeem_code_lock:{matched_code_key}")
    else:
        awarded_amt = int(code_info.get("amount", 1000))
        del codes[matched_code_key]
        save_redeem_codes(codes)
        new_balance, exp_disp = add_expiring_bonus_to_wallet(uid, awarded_amt, validity_days)

    user_info = getattr(g, "current_user", {}) or {}
    user_name = user_info.get("name") or user_info.get("first_name") or "HMA Customer"

    # Telegram bot alert to admins
    for aid in ADMIN_CHAT_IDS:
        try:
            bot.send_message(
                aid,
                f"🎟️ <b>Mini App Redeem Code Claimed:</b>\n\n"
                f"Customer: {html.escape(str(user_name))} (ID: <code>{uid}</code>) သည် Code <code>{matched_code_key}</code> ဖြင့် "
                f"<b>+{awarded_amt:,} MMK</b> ({validity_days} ရက် သက်တမ်း) ရယူသွားပါပြီခင်ဗျာ။",
                parse_mode="HTML"
            )
        except Exception:
            pass

    return jsonify({
        "success": True,
        "code": matched_code_key,
        "awarded_amount": awarded_amt,
        "validity_days": validity_days,
        "expire_date": exp_disp,
        "new_balance": new_balance,
        "message": f"🎉 ဂုဏ်ယူပါတယ်ခင်ဗျာ! Redeem Code အောင်မြင်စွာ အသုံးပြုပြီးပါပြီ (+{awarded_amt:,} Ks)",
    })


@user_bp.route("/history", methods=["GET"])
def get_history():
    """Retrieve customer purchase and top-up slip history."""
    uid = current_user_id()
    records = get_user_combined_purchase_records(uid)
    all_slips = load_all_slips()
    user_slips = [s for s in all_slips.values() if str(s.get("chat_id")) == str(uid)]

    formatted_purchases = []
    for rec in reversed(records):
        formatted_purchases.append({
            "order_id": rec.get("order_id") or "N/A",
            "plan_name": rec.get("plan_name") or "VPN Plan",
            "disp_gb": rec.get("disp_gb") or "",
            "price": rec.get("price_str") or f"{rec.get('price', 0):,} Ks",
            "date": rec.get("timestamp") or rec.get("date") or "Recent",
            "status": "Active" if rec.get("status") != "expired" else "Expired",
            "is_renewal": bool(rec.get("is_renewal") or rec.get("renew")),
            "purchase_type": rec.get("purchase_type") or "unknown",
            "purchase_label": purchase_label(rec),
        })

    formatted_slips = []
    for s in reversed(user_slips):
        formatted_slips.append({
            "slip_id": s.get("id") or s.get("slip_id") or "",
            "amount": int(s.get("amount") or 0),
            "method": str(s.get("method") or "KBZ").upper(),
            "status": str(s.get("status") or "PENDING").upper(),
            "submitted_at": s.get("created_at") or s.get("submitted_at") or "Recent",
        })

    return jsonify({
        "purchases": formatted_purchases,
        "slips": formatted_slips,
    })


@user_bp.route("/leaderboard", methods=["GET"])
def get_leaderboard():
    """Retrieve customer points leaderboard (up to Top 50)."""
    uid = current_user_id()
    board = build_leaderboard(load_all_points(), load_all_profiles(), "7d", uid, myanmar_now(), top_n=50)

    formatted_rows = []
    for r in board.get("rows", []):
        formatted_rows.append({
            "rank": r.get("rank"),
            "name": r.get("name"),
            "points": r.get("score", 0),
            "is_you": bool(r.get("is_me")),
        })

    me_info = board.get("me")
    formatted_me = None
    if me_info:
        formatted_me = {
            "rank": me_info.get("rank"),
            "name": me_info.get("name"),
            "points": me_info.get("score", 0),
        }

    return jsonify({
        "rows": formatted_rows,
        "me": formatted_me,
        "total_players": board.get("total_players", len(formatted_rows)),
        "mode": board.get("mode", "7d"),
    })
