"""Daily Reward (loyalty points) bot UX: claim + redeem-for-Starter.

Text entry (`🎁 Daily Reward`) is routed from ``handlers/menu.py`` into
``build_reward_view``; the callbacks below drive claim / redeem. Key
provisioning on redeem mirrors the wallet-purchase flow in ``handlers/shop.py``
and refunds the points if the server fails to mint a key.
"""

import random
import string

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup
from telebot.apihelper import ApiTelegramException

from bot_app.config import PLANS, is_admin, points_enabled, points_settings
from bot_app.extensions import bot
from bot_app.handlers.common import send_force_join_message
from bot_app.helpers.callback_guard import is_callback_processed
from bot_app.keyboards import get_back_inline_keyboard
from bot_app.services.orders import save_key_mapping, save_user_purchase_record
from bot_app.helpers.deeplink import get_key_delivery_markup
from bot_app.services.outline import (
    create_outline_key, get_configured_servers, get_enabled_servers, get_server_display_name,
    get_server_label,
)
from bot_app.services.points import (
    claim_cooldown_remaining, effective_streak, format_cooldown_remaining,
    get_points, redeem_starter, refund_starter, try_claim,
)
from bot_app.services.profiles import touch_user
from bot_app.services.stock import record_stock_sale, stock_available, stock_out_message
from bot_app.storage.kv import kv_configured, redis_delete, redis_set_nx
from bot_app.utils import is_user_subscribed

_STARTER_VALID_DAYS = 30
_fmt_remaining = format_cooldown_remaining


def _display_name(chat_id, fallback: str = "HMA Customer") -> str:
    try:
        info = bot.get_chat(chat_id)
        name = f"{info.first_name or ''} {getattr(info, 'last_name', '') or ''}".strip()
        return name or fallback
    except Exception:
        return fallback


def build_reward_view(chat_id):
    """Render the Daily Reward panel: balance, streak, cooldown, redeem state.

    Returns ``(text, InlineKeyboardMarkup)``.
    """
    cfg = points_settings()
    cap = int(cfg["balance_cap"])
    starter_cost = int(cfg["starter_cost"])
    streak_target = int(cfg["streak_target_days"])
    cooldown_h = int(cfg["claim_cooldown_h"])
    band_low, band_high = cfg["streak_reward"]

    rec = get_points(chat_id)
    points = int(rec.get("points", 0))
    streak = effective_streak(rec)
    cooldown = claim_cooldown_remaining(rec)
    ready = cooldown <= 0

    if ready:
        next_line = "✅ <b>ယခု Claim လုပ်နိုင်ပါပြီ!</b>"
    else:
        next_line = f"⏳ နောက် Claim အထိ: <b>{_fmt_remaining(cooldown)}</b>"

    if not rec.get("has_topped_up"):
        redeem_hint = "🔒 <i>လဲယူရန် အနည်းဆုံး တစ်ကြိမ် ငွေဖြည့်ရန် လိုအပ်ပါသည်။</i>"
    elif points < starter_cost:
        redeem_hint = f"💡 <i>လဲယူရန် နောက်ထပ် {starter_cost - points:,} Points လိုအပ်ပါသည်။</i>"
    else:
        redeem_hint = "✅ <i>Starter Plan လဲယူရန် အသင့်ဖြစ်ပါပြီ!</i>"

    text = (
        f"🎁 <b>Daily Reward — Points</b>\n\n"
        f"💎 <b>လက်ရှိ Points:</b> {points:,} / {cap:,}\n"
        f"🔥 <b>ဆက်တိုက် Claim:</b> {streak} ရက်\n"
        f"{next_line}\n\n"
        f"🎫 <b>Starter Plan</b> (25GB / {_STARTER_VALID_DAYS} ရက်) = <b>{starter_cost:,} Points</b>\n"
        f"{redeem_hint}\n\n"
        f"💡 <i>{cooldown_h} နာရီ တစ်ကြိမ် Claim လုပ်၍ Points ရယူပါ။ {streak_target} ရက် ဆက်တိုက် Claim လုပ်ပါက "
        f"Points ({band_low} မှ {band_high}) ကြား ရရှိရန် အာမခံပါသည်။</i>"
    )

    markup = InlineKeyboardMarkup()
    if ready:
        markup.row(InlineKeyboardButton("🎁 Claim Now", callback_data="points_claim"))
    else:
        markup.row(InlineKeyboardButton("🔄 Refresh", callback_data="points_view"))
    if rec.get("has_topped_up") and points >= starter_cost:
        markup.row(InlineKeyboardButton(
            f"🎫 Starter Plan လဲမည် ({starter_cost:,})", callback_data="points_redeem"))
    markup.row(InlineKeyboardButton("🔙 မူလ Menu သို့ ပြန်သွားရန်", callback_data="back_to_main"))
    return text, markup


_DISABLED_NOTICE = "🎁 Daily Reward စနစ်ကို ယာယီ ပိတ်ထားပါသည်။"


def _reward_disabled() -> bool:
    try:
        return not points_enabled()
    except Exception:
        return False


def _refresh_panel(chat_id, message_id):
    text, markup = build_reward_view(chat_id)
    try:
        bot.edit_message_text(text, chat_id=chat_id, message_id=message_id,
                              parse_mode="HTML", reply_markup=markup)
    except ApiTelegramException as e:
        # "message is not modified" means the panel is already showing this
        # exact content — e.g. tapping Refresh twice inside the same minute,
        # where the countdown label has not changed yet. That is a no-op, NOT
        # a failure: posting a new message here is what produced duplicate
        # reward panels. Only a genuinely un-editable message (deleted / too
        # old) falls back to a fresh send.
        if "message is not modified" in str(getattr(e, "description", "") or e).lower():
            return
        bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)


@bot.callback_query_handler(func=lambda call: call.data == "points_view")
def handle_points_view(call):
    touch_user(getattr(call, "from_user", None))
    bot.answer_callback_query(call.id)
    _refresh_panel(call.message.chat.id, call.message.message_id)


@bot.callback_query_handler(func=lambda call: call.data == "points_claim")
def handle_points_claim(call):
    touch_user(getattr(call, "from_user", None))
    chat_id = call.message.chat.id
    if _reward_disabled():
        bot.answer_callback_query(call.id, _DISABLED_NOTICE, show_alert=True)
        return
    if not is_user_subscribed(chat_id):
        bot.answer_callback_query(call.id)
        send_force_join_message(chat_id)
        return

    res = try_claim(chat_id)
    if not res.get("ok"):
        if res.get("error") == "cooldown":
            bot.answer_callback_query(
                call.id, f"⏳ နောက် Claim အထိ {_fmt_remaining(res.get('next_in_s', 0))} ကျန်ပါသည်။",
                show_alert=True)
        else:
            bot.answer_callback_query(call.id, "⏳ ခဏစောင့်ပြီး ထပ်ကြိုးစားပါ။", show_alert=True)
        _refresh_panel(chat_id, call.message.message_id)
        return

    awarded = res.get("awarded", 0)
    if res.get("is_streak_bonus"):
        popup = f"🎉 +{awarded:,} Points ({res.get('streak_days')} ရက် ဆက်တိုက်! 🔥)"
    else:
        popup = f"🎉 +{awarded:,} Points ရရှိပါပြီ!"
    if res.get("discarded", 0) > 0:
        popup += " (Points အပြည့် ဖြစ်နေပါပြီ)"
    bot.answer_callback_query(call.id, popup, show_alert=True)
    _refresh_panel(chat_id, call.message.message_id)


@bot.callback_query_handler(func=lambda call: call.data == "points_redeem")
def handle_points_redeem_confirm(call):
    """Show a confirmation step before spending points on a Starter Plan."""
    touch_user(getattr(call, "from_user", None))
    bot.answer_callback_query(call.id)
    chat_id = call.message.chat.id
    if _reward_disabled():
        bot.answer_callback_query(call.id, _DISABLED_NOTICE, show_alert=True)
        return
    starter_cost = int(points_settings()["starter_cost"])
    rec = get_points(chat_id)
    if not rec.get("has_topped_up"):
        bot.answer_callback_query(call.id, "🔒 လဲယူရန် အနည်းဆုံး တစ်ကြိမ် ငွေဖြည့်ရန် လိုအပ်ပါသည်။", show_alert=True)
        return
    if int(rec.get("points", 0)) < starter_cost:
        bot.answer_callback_query(call.id, "❌ Points မလုံလောက်ပါ။", show_alert=True)
        return

    text = (
        f"🎫 <b>Starter Plan လဲယူခြင်း</b>\n\n"
        f"💎 သုံးစွဲမည့် Points: <b>{starter_cost:,}</b>\n"
        f"🛍️ ရရှိမည့် Plan: <b>Starter Plan (25GB / {_STARTER_VALID_DAYS} ရက်)</b>\n\n"
        f"👇 Key ထုတ်မည့် Server ကို ရွေးပါ:"
    )
    markup = InlineKeyboardMarkup()
    if not get_enabled_servers():
        markup.row(InlineKeyboardButton(
            "❌ Server မရနိုင်သေးပါ", callback_data="points_view"))
    for srv in get_enabled_servers():
        sid = str(srv.get("id"))
        markup.row(InlineKeyboardButton(
            get_server_label(sid), callback_data=f"points_redeem_do:{sid}"))
    markup.row(InlineKeyboardButton("🔙 ပြန်သွားရန်", callback_data="points_view"))
    try:
        bot.edit_message_text(text, chat_id=chat_id, message_id=call.message.message_id,
                              parse_mode="HTML", reply_markup=markup)
    except Exception:
        bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)


@bot.callback_query_handler(func=lambda call: call.data == "points_redeem_do" or call.data.startswith("points_redeem_do:"))
def handle_points_redeem_do(call):
    touch_user(getattr(call, "from_user", None))
    bot.answer_callback_query(call.id)
    chat_id = call.message.chat.id
    from bot_app.services.settings import maintenance_block_message
    _maint_msg = maintenance_block_message(chat_id)
    if _maint_msg:
        bot.answer_callback_query(call.id, _maint_msg, show_alert=True)
        return

    if _reward_disabled():
        bot.answer_callback_query(call.id, _DISABLED_NOTICE, show_alert=True)
        return
    if not is_user_subscribed(chat_id):
        send_force_join_message(chat_id)
        return

    # Enabled-server validation (mirrors app /points/redeem): a
    # disabled/unknown server must NEVER silently fall back to SG-1 —
    # the customer picked a server, and SG-1 may be Off/full. The
    # no-suffix legacy callback defaults to "1" but is validated the
    # same way. Only in dev/tests (no KV backend, enabled servers
    # unknowable) does an empty enabled list not block the flow.
    server_id = call.data.split(":", 1)[1] if ":" in call.data else "1"
    enabled_ids = {str(s.get("id")) for s in get_enabled_servers()}
    if server_id not in enabled_ids and (enabled_ids or kv_configured()):
        bot.answer_callback_query(
            call.id,
            "❌ ရွေးထားသော Server မရနိုင်တော့ပါ — တခြား Server ရွေးပါ။",
            show_alert=True)
        _refresh_panel(chat_id, call.message.message_id)
        return

    plan = PLANS.get("starter") or {"name": "Starter Plan", "data": "25 GB", "bytes": 25 * 1000**3}

    # Monthly stock cap (mirrors app /points/redeem): JP/US points keys
    # count toward the 2,500 GB/month cap. The per-server stock lock is
    # acquired BEFORE the cap check and held until after
    # record_stock_sale(), so two redeemers cannot both pass the cap.
    # Admins are exempt and uncounted, as in every buy channel.
    admin = False
    try:
        admin = bool(is_admin(chat_id))
    except Exception:
        admin = False
    stock_lock = None
    stock_key = f"stock_lock:{server_id}"
    if not admin:
        stock_lock = redis_set_nx(stock_key, 120)
        if stock_lock is False:
            bot.answer_callback_query(
                call.id, "⏳ Stock စစ်နေပါတယ် — ခဏစောင့်ပြီး ထပ်ကြိုးစားပါ။",
                show_alert=True)
            return
        if stock_lock is None and kv_configured():
            bot.answer_callback_query(
                call.id, "❌ ဆာဗာ ခဏမရပါ — ထပ်ကြိုးစားပေးပါ။",
                show_alert=True)
            return
        if not stock_available(server_id, plan):
            if stock_lock is True:
                redis_delete(stock_key)
            bot.answer_callback_query(
                call.id, stock_out_message(server_id), show_alert=True)
            _refresh_panel(chat_id, call.message.message_id)
            return
    # One redemption per tap: guard the deduction against a double-fire.
    # Checked only once validation/stock pass, so a refused tap does not
    # burn the guard and trap the refreshed panel.
    lock_key = f"points_redeem_{call.message.message_id}_{chat_id}"
    if is_callback_processed(lock_key):
        if stock_lock is True:
            redis_delete(stock_key)
        return
    try:
        _redeem_do_after_checks(call, chat_id, server_id, plan, admin)
    finally:
        if stock_lock is True:
            redis_delete(stock_key)


def _redeem_do_after_checks(call, chat_id, server_id, plan, admin):
    """Deduct points, mint the Starter key, refund points on failure.

    Runs under the caller's per-server stock lock (non-admin), which
    is released only after record_stock_sale() below.
    """
    res = redeem_starter(chat_id)
    if not res.get("ok"):
        reason = {
            "needs_topup": "🔒 လဲယူရန် အနည်းဆုံး တစ်ကြိမ် ငွေဖြည့်ရန် လိုအပ်ပါသည်။",
            "insufficient_points": "❌ Points မလုံလောက်ပါ။",
        }.get(res.get("error"), "❌ လဲယူ၍ မရနိုင်သေးပါ။")
        bot.answer_callback_query(call.id, reason, show_alert=True)
        _refresh_panel(chat_id, call.message.message_id)
        return

    # Points already deducted — now mint the Starter key; refund on any failure.
    order_id = "PTS-" + "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
    user_name = _display_name(chat_id)
    vpn_key = key_name = expire_date = None
    try:
        vpn_key, key_name, expire_date = create_outline_key(
            server_id, user_name, plan_info=plan, target_chat_id=chat_id,
            custom_days=_STARTER_VALID_DAYS, is_giveaway=True, order_id=order_id,
        )
    except Exception:
        vpn_key = None

    if not vpn_key:
        refund = refund_starter(chat_id)
        spent = int(points_settings()["starter_cost"])
        bot.send_message(
            chat_id,
            f"❌ <b>ဆာဗာလိုင်းမရသဖြင့် Key ထုတ်မရပါ။</b>\n\n"
            f"💎 သုံးထားသော <b>{spent:,} Points</b> အား ပြန်လည် ထည့်သွင်းပေးထားပါသည် "
            f"(လက်ကျန်: {refund.get('new_balance', 0):,} Points)။ ကျေးဇူးပြု၍ ခဏနေ ပြန်ကြိုးစားပါ။",
            parse_mode="HTML", reply_markup=get_back_inline_keyboard())
        return

    save_user_purchase_record(
        chat_id=chat_id, order_id=order_id, plan_name=f"{plan['name']} (Points Reward)",
        disp_gb=plan.get("data", "25 GB"), months_count=1, price_str="0 Ks (Points)",
        server_num=server_id, expire_date=expire_date, vpn_key=vpn_key,
        purchase_type="points",
    )
    if not admin:
        record_stock_sale(server_id, plan)
    save_key_mapping(user_name.strip().lower(), chat_id)

    success_text = (
        f"🎉 <b>Points ဖြင့် Starter Plan လဲယူမှု အောင်မြင်ပါသည်!</b>\n\n"
        f"🧾 <b>Order ID:</b> <code>{order_id}</code>\n\n"
        f"🛍️ <b>Plan:</b> {plan['name']} ({plan.get('data', '25 GB')})\n\n"
        f"📡 <b>Server:</b> {get_server_label(server_id)}\n\n"
        f"⏰ <b>သက်တမ်းကုန်ဆုံးရက်:</b> {expire_date}\n\n"
        f"💎 <b>ကျန်ရှိ Points:</b> {res.get('new_balance', 0):,}\n\n"
        f"🔑 <b>လူကြီးမင်း၏ VPN Key:</b>\n\n"
        f"<code>{vpn_key}</code>\n\n"
        f"☝️ Key ကို တစ်ချက်နှိပ်ရုံဖြင့် Auto Copy ကူးနိုင်သလို၊ အောက်က Button များကို နှိပ်ပြီးလည်း တိုက်ရိုက်ထည့်သွင်း အသုံးပြုနိုင်ပါပြီခင်ဗျာ။"
    )
    try:
        bot.edit_message_text(success_text, chat_id=chat_id, message_id=call.message.message_id,
                              parse_mode="HTML", reply_markup=get_key_delivery_markup(vpn_key))
    except Exception:
        bot.send_message(chat_id, success_text, parse_mode="HTML", reply_markup=get_key_delivery_markup(vpn_key))

