"""Plan browsing, wallet purchase, renew flow."""

import html
import random
import string
from datetime import timedelta

from bot_app.timeutil import myanmar_now
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot_app.config import ADMIN_CHAT_IDS, PLANS
from bot_app.extensions import bot
from bot_app.handlers.common import send_force_join_message
from bot_app.helpers.callback_guard import is_callback_processed
from bot_app.helpers.deeplink import get_key_delivery_markup
from bot_app.keyboards import get_back_inline_keyboard, get_plan_keyboard
from bot_app.services.billing import (get_user_balance, get_user_balance_breakdown,
                                      refund_deduction, update_user_balance,
                                      update_user_balance_detailed)
from bot_app.services.orders import (
    load_orders, load_sales_history, purchase_type_fields,
    save_key_mapping, save_sale_transaction, save_user_purchase_record,
)
from bot_app.services.outline import (
    create_outline_key, get_configured_servers, get_enabled_servers, get_server_label,
    get_user_plan_keys, is_renewable_plan, renew_specific_key,
)
from bot_app.services.profiles import touch_user
from bot_app.services.stock import record_stock_sale, stock_available, stock_out_message
from bot_app.storage.kv import kv_configured, redis_delete, redis_set_nx
from bot_app.utils import is_user_subscribed

# Confirm-button idempotency claim (owner audit 2026-12-28): the per-user
# buy lock only blocks CONCURRENT taps — a queued second tap of the same
# ✅ confirm button ran after the first finished and debited again
# (renew: +60 days, money twice). Each confirm screen is one message, so
# claim (chat, message, callback data) in KV for a day; a legitimate new
# purchase always comes from a NEW confirm message. The claim is released
# when the attempt ends without a completed purchase (insufficient
# balance, refunded key failure, ...) so the same button can be retried.
_CONFIRM_CLAIM_TTL_S = 86400


def _claim_confirm(call):
    """Claim this confirm button. Returns (claim_key, claimed) where
    claimed is True/False/None like redis_set_nx."""
    chat_id = call.message.chat.id
    claim_key = (f"shop_confirm_claim:{chat_id}:"
                 f"{call.message.message_id}:{call.data}")
    return claim_key, redis_set_nx(claim_key, _CONFIRM_CLAIM_TTL_S)


def _expected_amount_ok(call, amount):
    expected = getattr(call, "_expected_amount", None)
    return expected is None or int(expected) == int(amount)


def _bonus_allowance(chat_id, server_num, amount, is_admin, is_renewal):
    """(allow_bonus, blocked) — bonus pays NEW keys on SG (server 1)
    only. A stale JP/US button must never spend bonus there: if main
    wallet alone covers it, proceed main-only; otherwise block."""
    if is_admin:
        return True, False
    if is_renewal:
        return False, False
    if str(server_num) == "1":
        return True, False
    main_bal, bonus_bal, _ = get_user_balance_breakdown(chat_id)
    if bonus_bal <= 0:
        return True, False
    if main_bal >= amount:
        return False, False
    return False, True


def _safe_user_name(call, chat_id):
    """Customer display name AFTER the debit — never raises.

    bot.get_chat failing here used to abort the flow with the money
    already taken and no key/refund (audit 2026-12-28). Fall back to
    the callback's from_user, then a generic name."""
    try:
        chat_info = bot.get_chat(chat_id)
        name = f"{chat_info.first_name or ''} {chat_info.last_name or ''}".strip()
        if name:
            return name
    except Exception:
        pass
    user = getattr(call, "from_user", None)
    if user is not None:
        name = f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}".strip()
        if name:
            return name
    return "HMA Customer"


def _record_purchase_best_effort(*, server_num, chat_id, plan_code, plan,
                                 amount, order_id, is_renewal, disp_gb,
                                 expire_date, vpn_key, user_name, is_admin):
    """Sale/stock/purchase/mapping records after the key exists.

    Each write is best-effort: the customer has paid and the key is
    minted, so a record-keeping failure must never abort before the
    key is delivered (or worse, trigger a refund of a delivered key)."""
    try:
        save_sale_transaction(server_num, chat_id, plan_code, plan['name'], 1,
                              amount, order_id=order_id, is_renewal=is_renewal)
    except Exception:
        pass
    if not is_admin:
        try:
            record_stock_sale(server_num, plan)
        except Exception:
            pass
    try:
        save_user_purchase_record(
            chat_id=chat_id, order_id=order_id, plan_name=plan['name'],
            disp_gb=disp_gb, months_count=1, price_str=f"{amount:,} Ks",
            server_num=server_num, expire_date=expire_date,
            vpn_key=vpn_key, plan_code=plan_code, is_renewal=is_renewal)
    except Exception:
        pass
    try:
        save_key_mapping(user_name.strip().lower(), chat_id)
    except Exception:
        pass


def _maintenance_block(call) -> bool:
    """True (and alert shown) when maintenance blocks this buyer."""
    from bot_app.services.settings import maintenance_block_message
    msg = maintenance_block_message(call.message.chat.id)
    if msg:
        bot.answer_callback_query(call.id, msg, show_alert=True)
        return True
    return False


# Audit H1/H2: per-user buy lock + per-server stock lock (both TTL 120 s),
# held across balance-check → debit → key creation → stock record.
_SHOP_BUY_LOCK_TTL_S = 120
_STOCK_LOCK_TTL_S = 120


def _new_unique_order_id():
    """Unique plan order id ``PD-XXXXXX`` (owner 2026-12-22).

    Checked against live orders AND sales history; a collision would
    merge two purchases in ``get_purchase_history`` / ``save_order``.
    """
    from bot_app.services.ids import plan_order_id
    try:
        existing = set(load_orders().keys())
    except Exception:
        existing = set()
    try:
        existing |= {str(s.get("order_id")) for s in load_sales_history()}
    except Exception:
        pass
    return plan_order_id(existing)


def _is_valid_buy_server(server_num, plan, allow_disabled=False):
    """Audit M6: the server id from callback data must be configured.

    Manual (VIP) plans create no server key, so no server is used for
    them. Every other plan must name a server from ``get_configured_servers()``.
    """
    if plan.get("manual"):
        return True
    _src = get_configured_servers() if allow_disabled else get_enabled_servers()
    configured = {str(s.get("id")) for s in _src}
    return str(server_num) in configured



def _same_plan_keys_all_servers(chat_id, plan_code, plan):
    """Bot Update #49: active same-plan keys on EVERY configured server."""
    keys = []
    for srv in get_configured_servers():
        sid = str(srv.get("id"))
        try:
            keys.extend(get_user_plan_keys(chat_id, sid, plan_code, plan))
        except Exception:
            continue
    return keys


def _fmt_gb(gb):
    return f"{gb:.0f}" if abs(gb - round(gb)) < 0.05 else f"{gb:.1f}"


def _renew_button_label(idx, uk):
    """Bot Update #50: server + expiry + remaining GB, NO customer
    name/chat_id — the old label truncated before the expiry date, so
    two keys on the same server (e.g. JP x2) were indistinguishable."""
    label = f"♻️ #{idx} {get_server_label(uk['server'])} · ကုန် {uk.get('expire_date') or '-'}"
    rem = uk.get("remaining_gb")
    if rem is not None:
        label += f" · ကျန် {_fmt_gb(rem)} GB"
    elif uk.get("unlimited_data"):
        label += " · ကျန် ∞ GB"
    return label


def _renew_choice_markup(plan_code, user_keys):
    markup = InlineKeyboardMarkup()
    for idx, uk in enumerate(user_keys, 1):
        markup.row(InlineKeyboardButton(
            _renew_button_label(idx, uk),
            callback_data=f"renew_choice_{plan_code}_{uk['server']}_{uk['id']}"))
    markup.row(InlineKeyboardButton("➕ Key အသစ် ထပ်ဝယ်မည်",
                                    callback_data=f"buynew_{plan_code}"))
    markup.row(InlineKeyboardButton("🔙 Plan များသို့ ပြန်သွားရန်", callback_data="back_to_plans"))
    markup.row(InlineKeyboardButton("🔙 မူလ Menu သို့ ပြန်သွားရန်", callback_data="back_to_main"))
    return markup


def _renew_choice_text(plan, user_keys):
    return (
        f"♻️ <b>{plan['name']} ဝယ်ယူခြင်း</b>\n\n"
        f"💡 လူကြီးမင်းတွင် လက်ရှိ Active ဖြစ်နေသော {plan['name']} Key <b>({len(user_keys)} ခု)</b> ရှိနေသည်ကို တွေ့ရှိရပါသည်။\n\n"
        f"👇 <b>သက်တမ်းတိုး</b>လိုပါက Key အဟောင်းကို ရွေးပါ (ကျန်ရက် + 30 ရက်၊ ကျန် GB ဆက်ရပါမည်)။ "
        f"<b>Key အသစ်</b> ဝယ်လိုပါက အောက်ဆုံးခလုတ်ကို ရွေးပေးပါခင်ဗျာ:"
    )


def _server_picker(chat_id, plan_code, plan, balance, is_admin, has_redeem_credit):
    """Server-choice screen for a NEW key (all configured servers)."""
    amount = plan["price"]
    markup = InlineKeyboardMarkup()
    if balance >= amount or is_admin:
        if plan.get("manual"):
            markup.row(InlineKeyboardButton(f"💳 Wallet ဖြင့် တန်းဝယ်မည် ({amount:,} Ks)", callback_data=f"buywallet_{plan_code}_VIP"))
        elif has_redeem_credit:
            # Redeem/bonus credit new keys stay Server-1-only (owner
            # rule unchanged #50). Ultimate normal buys use every
            # configured server like other plans; JP/US stock caps
            # still apply in the buy path.
            markup.row(InlineKeyboardButton(f"📡 {get_server_label('1')} (Redeem Credit) ဖြင့် ဝယ်မည်", callback_data=f"buywallet_{plan_code}_1"))
        else:
            for srv in get_enabled_servers():
                sid = str(srv.get("id"))
                markup.row(InlineKeyboardButton(f"📡 {get_server_label(sid)} ဖြင့် ဝယ်မည်", callback_data=f"buywallet_{plan_code}_{sid}"))
    else:
        shortfall = amount - balance
        markup.row(InlineKeyboardButton(f"💰 ငွေ {shortfall:,} Ks ထပ်ဖြည့်ရန်", callback_data="btn_open_topup"))
    markup.row(InlineKeyboardButton("🔙 Plan များသို့ ပြန်သွားရန်", callback_data="back_to_plans"))
    markup.row(InlineKeyboardButton("🔙 မူလ Menu သို့ ပြန်သွားရန်", callback_data="back_to_main"))
    balance_disp = "♾️" if is_admin else f"{balance:,} MMK"
    balance_status = "✅ ဝယ်ယူရန် လုံလောက်ပါသည်" if (balance >= amount or is_admin) else f"⚠️ ငွေမလုံလောက်ပါ (ထပ်ဖြည့်ရန်: {amount - balance:,} Ks)"
    server_notice = f"\n💡 <i>(Redeem ငွေ လက်ကျန်ပါရှိသဖြင့် {get_server_label('1')} မှသာ ထုတ်ပေးမည် ဖြစ်ပါသည်)</i>" if has_redeem_credit else ""
    text = (
        f"🛍️ <b>ဝယ်ယူမည့် Plan အချက်အလက်</b>\n\n"
        f"📮 <b>Plan:</b> {plan['name']}\n\n"
        f"🗃️ <b>Data:</b> {plan['data']} ( ၁လစာ )\n\n"
        f"💵 <b>ကျသင့်ငွေ:</b> {amount:,} MMK\n\n"
        f"━━━━━━━━━━━━━━━\n"
        f"💳 <b>လူကြီးမင်း၏ လက်ကျန်ငွေ:</b> <b>{balance_disp}</b>\n"
        f"အခြေအနေ: <b>{balance_status}</b>\n"
        f"━━━━━━━━━━━━━━━\n{server_notice}\n"
        f"👇 ဝယ်ယူလိုပါက အောက်ပါ ဆာဗာခလုတ်များမှ မိမိနှစ်သက်ရာကို ရွေးချယ်နှိပ်ပါခင်ဗျာ:"
    )
    return text, markup


@bot.callback_query_handler(func=lambda call: call.data.startswith("buynew_"))
def handle_buy_new(call):
    """'New key' from the renew-choice screen -> server picker."""
    touch_user(getattr(call, "from_user", None))
    bot.answer_callback_query(call.id)
    chat_id = call.message.chat.id
    plan_code = call.data.replace("buynew_", "")
    plan = PLANS.get(plan_code)
    if not plan:
        return
    balance = get_user_balance(chat_id)
    is_admin = str(chat_id) in [str(aid) for aid in ADMIN_CHAT_IDS]
    _, bonus_bal, _ = get_user_balance_breakdown(chat_id)
    has_redeem_credit = (bonus_bal > 0) and not is_admin
    text, markup = _server_picker(chat_id, plan_code, plan, balance,
                                  is_admin, has_redeem_credit)
    try:
        bot.edit_message_text(text, chat_id=chat_id,
                              message_id=call.message.message_id,
                              parse_mode="HTML", reply_markup=markup)
    except Exception:
        bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)


@bot.callback_query_handler(func=lambda call: call.data.startswith("selectplan_"))
def handle_select_plan(call):
    touch_user(getattr(call, "from_user", None))
    bot.answer_callback_query(call.id)
    chat_id = call.message.chat.id
    if not is_user_subscribed(chat_id):
        send_force_join_message(chat_id)
        return
    plan_code = call.data.replace("selectplan_", "")
    plan = PLANS.get(plan_code)
    if not plan:
        return
    balance = get_user_balance(chat_id)
    is_admin = str(chat_id) in [str(aid) for aid in ADMIN_CHAT_IDS]
    _, bonus_bal, _ = get_user_balance_breakdown(chat_id)
    has_redeem_credit = (bonus_bal > 0) and not is_admin
    # Bot Update #49: any normal plan with an active same-plan key
    # (any server) offers renew-that-key or buy-new. Bonus never pays
    # a renewal, but the choice still shows — renew checks main wallet.
    if is_renewable_plan(plan_code, plan):
        user_keys = _same_plan_keys_all_servers(chat_id, plan_code, plan)
        if user_keys:
            markup = _renew_choice_markup(plan_code, user_keys)
            choice_text = _renew_choice_text(plan, user_keys)
            try:
                bot.edit_message_text(choice_text, chat_id=chat_id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=markup)
            except Exception:
                bot.send_message(chat_id, choice_text, parse_mode="HTML", reply_markup=markup)
            return
    text, markup = _server_picker(chat_id, plan_code, plan, balance,
                                  is_admin, has_redeem_credit)
    try:
        bot.edit_message_text(text, chat_id=chat_id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=markup)
    except Exception:
        bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)


def send_plan_purchase(chat_id, plan_code):
    """Send one plan's purchase screen as a NEW message (/start deep link)."""
    plan = PLANS.get(plan_code)
    if not plan:
        return
    balance = get_user_balance(chat_id)
    is_admin = str(chat_id) in [str(aid) for aid in ADMIN_CHAT_IDS]
    _, bonus_bal, _ = get_user_balance_breakdown(chat_id)
    has_redeem_credit = (bonus_bal > 0) and not is_admin
    if is_renewable_plan(plan_code, plan):
        user_keys = _same_plan_keys_all_servers(chat_id, plan_code, plan)
        if user_keys:
            bot.send_message(chat_id, _renew_choice_text(plan, user_keys),
                             parse_mode="HTML",
                             reply_markup=_renew_choice_markup(plan_code, user_keys))
            return
    text, markup = _server_picker(chat_id, plan_code, plan, balance,
                                  is_admin, has_redeem_credit)
    bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)



# ── Buy/Renew confirm step (owner 2026-12-24) ───────────────────────
# Tapping a buy/renew button no longer debits immediately. It shows a
# confirm screen (plan/GB/price/server, new vs renew); only the
# ✅ confirm button runs the original debit flow, which re-validates
# balance, server On/Off, maintenance, stock and renew ownership.

def _confirm_screen(call, *, plan_code, server_num, choice_val=None):
    """Show confirm screen. choice_val None = new key via buywallet_;
    otherwise renew_choice_ value ('new' or key id). Returns True if shown."""
    touch_user(getattr(call, "from_user", None))
    chat_id = call.message.chat.id
    plan = PLANS.get(plan_code)
    if not plan:
        bot.answer_callback_query(call.id, "❌ Plan မတွေ့ပါ။", show_alert=True)
        return False
    if _maintenance_block(call):
        return False
    if not _is_valid_buy_server(server_num, plan):
        bot.answer_callback_query(call.id, "❌ Server မမှန်ကန်ပါ။ Plan များမှ ပြန်ရွေးပေးပါ။", show_alert=True)
        return False
    is_renewal = choice_val is not None and choice_val != "new"
    if is_renewal:
        if not is_renewable_plan(plan_code, plan):
            bot.answer_callback_query(call.id, "❌ ဒီ Plan ကို သက်တမ်းတိုး၍ မရပါ။", show_alert=True)
            return False
        owned = get_user_plan_keys(chat_id, server_num, plan_code, plan)
        if str(choice_val) not in [str(k.get("id")) for k in owned]:
            bot.answer_callback_query(call.id, "❌ သက်တမ်းတိုးမည့် Key မတွေ့ပါ (သက်တမ်းကုန်သွားပြီ ဖြစ်နိုင်ပါသည်)။ Key အသစ် ဝယ်ပေးပါ။", show_alert=True)
            return False
    amount = plan["price"]
    is_admin = str(chat_id) in [str(aid) for aid in ADMIN_CHAT_IDS]
    if is_admin:
        balance_disp = "♾️"
    elif is_renewal:
        main_bal, _, _ = get_user_balance_breakdown(chat_id)
        balance_disp = f"{main_bal:,} MMK (Main Wallet)"
        if main_bal < amount:
            bot.answer_callback_query(call.id, "❌ Renew အတွက် လက်ကျန်ငွေ မလုံလောက်ပါ။ Bonus ငွေဖြင့် Renew လုပ်၍ မရပါ။", show_alert=True)
            return False
    else:
        balance = get_user_balance(chat_id)
        balance_disp = f"{balance:,} MMK"
        if balance < amount:
            bot.answer_callback_query(call.id, "❌ လက်ကျန်ငွေ မလုံလောက်ပါ။ ကျေးဇူးပြု၍ ငွေအရင်ဖြည့်ပေးပါ။", show_alert=True)
            return False
    bot.answer_callback_query(call.id)
    if choice_val is None:
        confirm_data = f"buyok_{plan_code}_{server_num}_{amount}"
    else:
        confirm_data = f"renewok_{plan_code}_{server_num}_{choice_val}_{amount}"
    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton("✅ အတည်ပြုမည်", callback_data=confirm_data))
    markup.row(InlineKeyboardButton("❌ မလုပ်ပါ", callback_data="buycancel"))
    server_disp = "Admin မှ ပြင်ဆင်ပေးမည်" if plan.get("manual") else get_server_label(server_num)
    text = (
        f"{'♻️ <b>Renew အတည်ပြုရန်</b>' if is_renewal else '🔑 <b>Key အသစ် ဝယ်ယူမှု အတည်ပြုရန်</b>'}\n\n"
        f"🏷️ <b>အမျိုးအစား:</b> {'♻️ Renew' if is_renewal else '🔑 Key'}\n\n"
        f"🛍️ <b>Plan:</b> {plan['name']}\n\n"
        f"🗃️ <b>Data:</b> {plan['data']} ( ၁လစာ )\n\n"
        f"📡 <b>Server:</b> {server_disp}\n\n"
        f"💵 <b>ကျသင့်ငွေ:</b> {amount:,} MMK\n\n"
        f"💳 <b>လက်ကျန်ငွေ:</b> {balance_disp}\n\n"
        + ("💡 ကျန် GB + ရက် ဆက်ရပြီး 30 ရက် ထပ်တိုးပါမည်။ Bonus ငွေဖြင့် Renew လုပ်၍ မရပါ။\n\n" if is_renewal else "")
        + "👇 သေချာပါက <b>✅ အတည်ပြုမည်</b> ကို နှိပ်ပါ။ အတည်ပြုမှ Wallet မှ ငွေဖြတ်ပါမည်။"
    )
    try:
        bot.edit_message_text(text, chat_id=chat_id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=markup)
    except Exception:
        bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)
    return True


@bot.callback_query_handler(func=lambda call: call.data == "buycancel")
def handle_buy_cancel(call):
    bot.answer_callback_query(call.id, "❌ မလုပ်တော့ပါ။ ငွေမဖြတ်ထားပါ။")
    chat_id = call.message.chat.id
    text = "❌ <b>ဝယ်ယူမှု မလုပ်တော့ပါ။</b>\n\nWallet မှ ငွေ လုံးဝ မဖြတ်ထားပါခင်ဗျာ။"
    try:
        bot.edit_message_text(text, chat_id=chat_id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=get_back_inline_keyboard())
    except Exception:
        bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=get_back_inline_keyboard())


@bot.callback_query_handler(func=lambda call: call.data.startswith("renewok_"))
def handle_renew_confirm(call):
    """Confirmed renew/new from renew-choice: run original debit flow."""
    parts = call.data.split("_")
    if len(parts) not in (4, 5):
        bot.answer_callback_query(call.id, "❌ မမှန်ကန်ပါ။", show_alert=True)
        return
    if len(parts) == 5:
        try:
            call._expected_amount = int(parts[4])
        except ValueError:
            bot.answer_callback_query(call.id, "❌ မမှန်ကန်ပါ။", show_alert=True)
            return
    call.data = f"renew_choice_{parts[1]}_{parts[2]}_{parts[3]}"
    _run_renew_choice(call)


@bot.callback_query_handler(func=lambda call: call.data.startswith("buyok_"))
def handle_buy_confirm(call):
    """Confirmed new-key buy: run original debit flow."""
    parts = call.data.split("_")
    if len(parts) not in (3, 4):
        bot.answer_callback_query(call.id, "❌ မမှန်ကန်ပါ။", show_alert=True)
        return
    if len(parts) == 4:
        try:
            call._expected_amount = int(parts[3])
        except ValueError:
            bot.answer_callback_query(call.id, "❌ မမှန်ကန်ပါ။", show_alert=True)
            return
    call.data = f"buywallet_{parts[1]}_{parts[2]}"
    _run_buy_with_wallet(call)

@bot.callback_query_handler(func=lambda call: call.data.startswith("renew_choice_"))
def handle_renew_choice(call):
    parts = call.data.split("_")
    if len(parts) != 5:
        bot.answer_callback_query(call.id, "❌ မမှန်ကန်ပါ။", show_alert=True)
        return
    _confirm_screen(call, plan_code=parts[2], server_num=parts[3], choice_val=parts[4])


def _run_renew_choice(call):
    """Renew entry point: per-user Redis buy lock (audit H1) held across
    balance-check → debit → key creation, so a double-tap / retry cannot
    debit twice. Fail closed when the lock service is unreachable in a
    KV-configured environment (audit H9); in dev/test (no KV) the lock
    degrades to best-effort and the flow proceeds."""
    chat_id = call.message.chat.id
    if _maintenance_block(call):
        return
    lock_key = f"shop_buy_lock:{chat_id}"
    lock = redis_set_nx(lock_key, _SHOP_BUY_LOCK_TTL_S)
    if lock is False:
        bot.answer_callback_query(call.id, "⏳ ဝယ်ယူမှု တစ်ခုလုပ်နေပါတယ် — ခဏစောင့်ပြီး ထပ်ကြိုးစားပါ။", show_alert=True)
        return
    if lock is None and kv_configured():
        bot.answer_callback_query(call.id, "❌ ဆာဗာ ခဏမရပါ — ထပ်ကြိုးစားပေးပါ။", show_alert=True)
        return
    claim_key, claim = _claim_confirm(call)
    if claim is False:
        bot.answer_callback_query(call.id, "✅ ဒီ အတည်ပြုချက်ကို ဆောင်ရွက်ပြီးပါပြီ — ငွေ ထပ်မဖြတ်ပါ။", show_alert=True)
        if lock is True:
            redis_delete(lock_key)
        return
    if claim is None and kv_configured():
        bot.answer_callback_query(call.id, "❌ ဆာဗာ ခဏမရပါ — ထပ်ကြိုးစားပေးပါ။", show_alert=True)
        if lock is True:
            redis_delete(lock_key)
        return
    # Unified renew claim (auto + manual): same key+expiry can be
    # renewed once, even if a lock TTL expires mid-flow.
    _parts = str(call.data or "").split("_")
    renew_claim_key = None
    renew_claim = None
    if len(_parts) == 5 and _parts[4] != "new":
        renew_claim_key = f"auto_renew_lock:{_parts[3]}:{_parts[4]}"
        renew_claim = redis_set_nx(renew_claim_key, 600)
        if renew_claim is False:
            bot.answer_callback_query(call.id, "⏳ ဒီ Key ကို Renew လုပ်နေဆဲ ဖြစ်ပါတယ် — ငွေ ထပ်မဖြတ်ပါ။", show_alert=True)
            if claim is True:
                redis_delete(claim_key)
            if lock is True:
                redis_delete(lock_key)
            return
        if renew_claim is None and kv_configured():
            bot.answer_callback_query(call.id, "❌ ဆာဗာ ခဏမရပါ — ထပ်ကြိုးစားပေးပါ။", show_alert=True)
            if claim is True:
                redis_delete(claim_key)
            if lock is True:
                redis_delete(lock_key)
            return
    try:
        completed = _renew_choice_impl(call)
        if not completed and claim is True:
            redis_delete(claim_key)
    finally:
        if renew_claim is True:
            redis_delete(renew_claim_key)
        if lock is True:
            redis_delete(lock_key)


def _renew_choice_impl(call):
    touch_user(getattr(call, "from_user", None))
    bot.answer_callback_query(call.id)
    chat_id = call.message.chat.id
    parts = call.data.split("_")
    plan_code = parts[2]
    server_num = parts[3]
    choice_val = parts[4]

    plan = PLANS.get(plan_code)
    if not plan:
        return

    # Audit M6: the server id from callback data must be configured —
    # an unknown server aborts before any debit or key creation.
    if not _is_valid_buy_server(server_num, plan):
        bot.answer_callback_query(call.id, "❌ Server မမှန်ကန်ပါ။ Plan များမှ ပြန်ရွေးပေးပါ။", show_alert=True)
        return

    amount = plan["price"]
    if not _expected_amount_ok(call, amount):
        bot.answer_callback_query(call.id, "⚠️ ဈေးနှုန်း ပြောင်းသွားပါပြီ — Plan များမှ ပြန်ရွေးပြီး အတည်ပြုပေးပါ။ ငွေမဖြတ်ထားပါ။", show_alert=True)
        return
    balance = get_user_balance(chat_id)
    is_admin = str(chat_id) in [str(aid) for aid in ADMIN_CHAT_IDS]
    is_renewal = choice_val != "new"
    _allow_bonus, _bonus_blocked = _bonus_allowance(
        chat_id, server_num, amount, is_admin, is_renewal)
    if _bonus_blocked:
        bot.answer_callback_query(call.id, f"❌ Bonus လက်ကျန်ငွေ ပါရှိသဖြင့် {get_server_label('1')} မှသာ ဝယ်ယူနိုင်ပါသည်။", show_alert=True)
        return
    # Bot Update #49: a renewal must name the caller's own active
    # same-plan key on that server — checked before any money moves.
    if is_renewal:
        if not is_renewable_plan(plan_code, plan):
            bot.answer_callback_query(call.id, "❌ ဒီ Plan ကို သက်တမ်းတိုး၍ မရပါ။", show_alert=True)
            return
        owned = get_user_plan_keys(chat_id, server_num, plan_code, plan)
        if str(choice_val) not in [str(k.get("id")) for k in owned]:
            bot.answer_callback_query(call.id, "❌ သက်တမ်းတိုးမည့် Key မတွေ့ပါ (သက်တမ်းကုန်သွားပြီ ဖြစ်နိုင်ပါသည်)။ Key အသစ် ဝယ်ပေးပါ။", show_alert=True)
            return

    # Owner rule (2026-12-05): bonus pays for NEW keys only — never
    # renewals. A renewal is paid from the main wallet alone, so the
    # balance check uses the main balance, not the bonus-topped total.
    if not is_admin and is_renewal:
        main_bal, _, _ = get_user_balance_breakdown(chat_id)
        if main_bal < amount:
            bot.answer_callback_query(call.id, "❌ Renew အတွက် လက်ကျန်ငွေ မလုံလောက်ပါ။ Bonus ငွေဖြင့် Renew လုပ်၍ မရပါ။", show_alert=True)
            return
    elif not is_admin and balance < amount:
        bot.answer_callback_query(call.id, "❌ လက်ကျန်ငွေ မလုံလောက်ပါ။", show_alert=True)
        return

    # Audit H2: per-server stock lock — acquired BEFORE the
    # stock_available() check and held until AFTER record_stock_sale(),
    # so two buyers cannot both pass the cap check on the same server.
    # Skipped for admin/manual paths, which neither check nor record.
    stock_lock = None
    stock_key = None
    if not is_admin and not plan.get("manual"):
        stock_key = f"stock_lock:{server_num}"
        stock_lock = redis_set_nx(stock_key, _STOCK_LOCK_TTL_S)
        if stock_lock is False:
            bot.answer_callback_query(call.id, "⏳ Stock စစ်နေပါတယ် — ခဏစောင့်ပြီး ထပ်ကြိုးစားပါ။", show_alert=True)
            return
        if stock_lock is None and kv_configured():
            bot.answer_callback_query(call.id, "❌ ဆာဗာ ခဏမရပါ — ထပ်ကြိုးစားပေးပါ။", show_alert=True)
            return
    try:
        # Monthly stock cap (Bot Update #25): refuse before charging.
        if not is_admin and not plan.get("manual") and not stock_available(server_num, plan):
            bot.answer_callback_query(call.id, stock_out_message(server_num), show_alert=True)
            return

        order_id = _new_unique_order_id()
        try:
            _deduction = update_user_balance_detailed(
                chat_id, -amount, allow_bonus=_allow_bonus)
            new_bal, used_bonus_days = _deduction["new_balance"], _deduction["bonus_days"]
        except RuntimeError as exc:
            if str(exc) in ("insufficient_main_balance", "insufficient_balance"):
                bot.send_message(chat_id, "❌ Renew အတွက် လက်ကျန်ငွေ မလုံလောက်ပါ။ Bonus ငွေဖြင့် Renew လုပ်၍ မရပါ — ငွေအရင်ဖြည့်ပေးပါ။", reply_markup=get_back_inline_keyboard())
                return
            # Wallet lock/persistence failed (audit C4): fail closed — no
            # debit happened, so no key is created and the user retries.
            bot.send_message(chat_id, "❌ ငွေဖြတ်ခြင်း ခဏမရပါ — ငွေမဖြတ်ထားပါ။ ခဏစောင့်ပြီး ထပ်ကြိုးစားပေးပါ။", reply_markup=get_back_inline_keyboard())
            return
    
        user_name = _safe_user_name(call, chat_id)

        vpn_key = None
        key_name = None
        expire_date = None
        disp_gb = plan["data"]
        apply_days = None if is_admin else used_bonus_days

        try:
            if choice_val == "new":
                vpn_key, key_name, expire_date = create_outline_key(server_num, user_name, plan_info=plan, target_chat_id=chat_id, months_count=1, custom_days=apply_days, is_giveaway=False, order_id=order_id)
            else:
                today = myanmar_now()
                if apply_days:
                    expire_date = (today + timedelta(days=apply_days)).strftime("%d.%m.%Y")
                else:
                    expire_date = (today + timedelta(days=30)).strftime("%d.%m.%Y")
                vpn_key, key_name, expire_date = renew_specific_key(server_num, choice_val, plan.get("bytes") or 0, months_count=1, custom_days=apply_days, order_id=order_id)
        except Exception:
            # Post-debit failure must reach the refund path below, never
            # propagate with the money taken (audit 2026-12-28).
            vpn_key = None

        if not vpn_key:
            try:
                refund_deduction(chat_id, _deduction)
            except RuntimeError:
                # Refund could not be persisted (audit C4) — say so plainly
                # instead of claiming the money is back; an admin must fix it.
                bot.send_message(chat_id, "❌ ဆာဗာလိုင်းမရသဖြင့် Key မွေးမရပါ။ ငွေပြန်ထည့်ခြင်း မအောင်မြင်ပါ — Support သို့ ဆက်သွယ်ပေးပါ။", reply_markup=get_back_inline_keyboard())
                return
            bot.send_message(chat_id, "❌ ဆာဗာလိုင်းမရသဖြင့် မဆောင်ရွက်နိုင်ပါ။ ငွေအား ပြန်လည်ထည့်သွင်းပေးထားပါသည်။", reply_markup=get_back_inline_keyboard())
            return

        _record_purchase_best_effort(
            server_num=server_num, chat_id=chat_id, plan_code=plan_code,
            plan=plan, amount=amount, order_id=order_id,
            is_renewal=is_renewal, disp_gb=disp_gb, expire_date=expire_date,
            vpn_key=vpn_key, user_name=user_name, is_admin=is_admin)

        exp_info_text = f"⏰ <b>သက်တမ်းကုန်ဆုံးရက်:</b> {expire_date}"
        if apply_days:
            exp_info_text += f" <i>(Redeem Wallet ငွေအလိုက် {apply_days} ရက် သက်တမ်း)</i>"

        _type_label = purchase_type_fields(is_renewal=is_renewal)["purchase_label"]
        user_disp_bal = "♾️" if is_admin else f"{new_bal:,} MMK"
        success_text = (
            f"🎉 <b>{'Renew လုပ်မှု' if is_renewal else 'ဝယ်ယူမှု'} အောင်မြင်ပါသည်ခင်ဗျာ!</b>\n\n"
            f"🏷️ <b>အမျိုးအစား:</b> {_type_label}\n\n"
            f"🧾 <b>Order ID:</b> <code>{order_id}</code>\n\n"
            f"🛍️ <b>Plan:</b> {plan['name']} ({disp_gb})\n\n"
            f"📡 <b>Server:</b> {get_server_label(server_num)}\n\n"
            f"{exp_info_text}\n\n"
            f"💳 <b>ကျန်ရှိသော လက်ကျန်ငွေ:</b> <code>{user_disp_bal}</code>\n\n"
            f"🔑 <b>လူကြီးမင်း၏ VPN Key:</b>\n\n"
            f"<code>{vpn_key}</code>\n\n"
            f"☝️ Key ကို တစ်ချက်နှိပ်ရုံဖြင့် Auto Copy ကူးနိုင်သလို၊ အောက်က Button များကို နှိပ်ပြီးလည်း တိုက်ရိုက်ထည့်သွင်း အသုံးပြုနိုင်ပါပြီခင်ဗျာ။"
        )
        try:
            bot.edit_message_text(success_text, chat_id=chat_id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=get_key_delivery_markup(vpn_key))
        except Exception:
            try:
                bot.send_message(chat_id, success_text, parse_mode="HTML", reply_markup=get_key_delivery_markup(vpn_key))
            except Exception:
                pass

        # Admin sale alert (owner 2026-12-24): this renew-choice path
        # never alerted admins, so a renewal looked like a new sale
        # (or was invisible). Title + type line say Renew vs new key.
        for aid in ADMIN_CHAT_IDS:
            try:
                bot.send_message(
                    aid,
                    f"<b>{'♻️ Customer Renew လုပ်သွားပါပြီ' if is_renewal else '🛍️ Customer ကီးဝယ်ယူသွားပါပြီခင်ဗျာ'}</b>\n\n"
                    f"🏷️ အမျိုးအစား: <b>{_type_label}</b>\n"
                    f"🧾 Order ID: <code>{order_id}</code>\n"
                    f"👤 Customer: {html.escape(user_name)} (ID: <code>{chat_id}</code>)\n"
                    f"🛍️ Plan: {plan['name']}\n"
                    f"📡 Server: {get_server_label(server_num)}\n"
                    f"💵 ရရှိငွေ: {amount:,} MMK\n"
                    f"⏰ သက်တမ်း: {expire_date} ({f'Redeem ငွေဖြင့် {apply_days} ရက်' if apply_days else '၁လစာ'})",
                    parse_mode="HTML"
                )
            except Exception:
                pass
        return True
    finally:
        if stock_lock is True:
            redis_delete(stock_key)


@bot.callback_query_handler(func=lambda call: call.data.startswith("buywallet_"))
def handle_buy_with_wallet(call):
    parts = call.data.split("_")
    if len(parts) != 3:
        bot.answer_callback_query(call.id, "❌ မမှန်ကန်ပါ။", show_alert=True)
        return
    _confirm_screen(call, plan_code=parts[1], server_num=parts[2])


def _run_buy_with_wallet(call):
    """Wallet-buy entry point: per-user Redis buy lock (audit H1), same
    contract as ``handle_renew_choice`` — held across balance-check →
    debit → key creation; the in-memory ``is_callback_processed`` guard
    inside the impl stays as a fast path only."""
    chat_id = call.message.chat.id
    if _maintenance_block(call):
        return
    lock_key = f"shop_buy_lock:{chat_id}"
    lock = redis_set_nx(lock_key, _SHOP_BUY_LOCK_TTL_S)
    if lock is False:
        bot.answer_callback_query(call.id, "⏳ ဝယ်ယူမှု တစ်ခုလုပ်နေပါတယ် — ခဏစောင့်ပြီး ထပ်ကြိုးစားပါ။", show_alert=True)
        return
    if lock is None and kv_configured():
        bot.answer_callback_query(call.id, "❌ ဆာဗာ ခဏမရပါ — ထပ်ကြိုးစားပေးပါ။", show_alert=True)
        return
    claim_key, claim = _claim_confirm(call)
    if claim is False:
        bot.answer_callback_query(call.id, "✅ ဒီ အတည်ပြုချက်ကို ဆောင်ရွက်ပြီးပါပြီ — ငွေ ထပ်မဖြတ်ပါ။", show_alert=True)
        if lock is True:
            redis_delete(lock_key)
        return
    if claim is None and kv_configured():
        bot.answer_callback_query(call.id, "❌ ဆာဗာ ခဏမရပါ — ထပ်ကြိုးစားပေးပါ။", show_alert=True)
        if lock is True:
            redis_delete(lock_key)
        return
    try:
        completed = _buy_with_wallet_impl(call)
        if not completed and claim is True:
            redis_delete(claim_key)
    finally:
        if lock is True:
            redis_delete(lock_key)


def _buy_with_wallet_impl(call):
    touch_user(getattr(call, "from_user", None))
    bot.answer_callback_query(call.id)
    lock_key = f"buy_wallet_{call.message.message_id}_{call.data}"
    if is_callback_processed(lock_key):
        return

    parts = call.data.split("_")
    plan_code = parts[1]
    server_num = parts[2]
    plan = PLANS.get(plan_code)
    chat_id = call.message.chat.id

    if not plan:
        return

    # Audit M6: the server id from callback data must be configured —
    # an unknown server aborts before any debit or key creation.
    if not _is_valid_buy_server(server_num, plan):
        bot.answer_callback_query(call.id, "❌ Server မမှန်ကန်ပါ။ Plan များမှ ပြန်ရွေးပေးပါ။", show_alert=True)
        return

    amount = plan["price"]
    if not _expected_amount_ok(call, amount):
        bot.answer_callback_query(call.id, "⚠️ ဈေးနှုန်း ပြောင်းသွားပါပြီ — Plan များမှ ပြန်ရွေးပြီး အတည်ပြုပေးပါ။ ငွေမဖြတ်ထားပါ။", show_alert=True)
        return
    balance = get_user_balance(chat_id)
    is_admin = str(chat_id) in [str(aid) for aid in ADMIN_CHAT_IDS]
    _allow_bonus, _bonus_blocked = _bonus_allowance(
        chat_id, server_num, amount, is_admin, False)
    if _bonus_blocked:
        bot.answer_callback_query(call.id, f"❌ Bonus လက်ကျန်ငွေ ပါရှိသဖြင့် {get_server_label('1')} မှသာ ဝယ်ယူနိုင်ပါသည်။", show_alert=True)
        return

    # Bot Update #49: this picker path always mints a NEW key — renewing
    # is the explicit renew_choice_ path, so bonus may pay here.
    is_renewal = False
    if not is_admin and is_renewal:
        main_bal, _, _ = get_user_balance_breakdown(chat_id)
        if main_bal < amount:
            bot.answer_callback_query(call.id, "❌ Renew အတွက် လက်ကျန်ငွေ မလုံလောက်ပါ။ Bonus ငွေဖြင့် Renew လုပ်၍ မရပါ။", show_alert=True)
            return
    elif not is_admin and balance < amount:
        bot.answer_callback_query(call.id, "❌ လက်ကျန်ငွေ မလုံလောက်ပါ။ ကျေးဇူးပြု၍ ငွေအရင်ဖြည့်ပေးပါ။", show_alert=True)
        return

    # Audit H2: per-server stock lock — acquired BEFORE the
    # stock_available() check and held until AFTER record_stock_sale(),
    # so two buyers cannot both pass the cap check on the same server.
    # Skipped for admin/manual paths, which neither check nor record.
    stock_lock = None
    stock_key = None
    if not is_admin and not plan.get("manual"):
        stock_key = f"stock_lock:{server_num}"
        stock_lock = redis_set_nx(stock_key, _STOCK_LOCK_TTL_S)
        if stock_lock is False:
            bot.answer_callback_query(call.id, "⏳ Stock စစ်နေပါတယ် — ခဏစောင့်ပြီး ထပ်ကြိုးစားပါ။", show_alert=True)
            return
        if stock_lock is None and kv_configured():
            bot.answer_callback_query(call.id, "❌ ဆာဗာ ခဏမရပါ — ထပ်ကြိုးစားပေးပါ။", show_alert=True)
            return
    try:
        # Monthly stock cap (Bot Update #25): refuse before charging.
        if not is_admin and not plan.get("manual") and not stock_available(server_num, plan):
            bot.answer_callback_query(call.id, stock_out_message(server_num), show_alert=True)
            return

        order_id = _new_unique_order_id()
        try:
            _deduction = update_user_balance_detailed(
                chat_id, -amount, allow_bonus=_allow_bonus)
            new_bal, used_bonus_days = _deduction["new_balance"], _deduction["bonus_days"]
        except RuntimeError as exc:
            if str(exc) in ("insufficient_main_balance", "insufficient_balance"):
                bot.send_message(chat_id, "❌ Renew အတွက် လက်ကျန်ငွေ မလုံလောက်ပါ။ Bonus ငွေဖြင့် Renew လုပ်၍ မရပါ — ငွေအရင်ဖြည့်ပေးပါ။", reply_markup=get_back_inline_keyboard())
                return
            # Wallet lock/persistence failed (audit C4): fail closed — no
            # debit happened, so no key is created and the user retries.
            bot.send_message(chat_id, "❌ ငွေဖြတ်ခြင်း ခဏမရပါ — ငွေမဖြတ်ထားပါ။ ခဏစောင့်ပြီး ထပ်ကြိုးစားပေးပါ။", reply_markup=get_back_inline_keyboard())
            return
    
        user_name = _safe_user_name(call, chat_id)

        if plan.get("manual"):
            try:
                save_sale_transaction("VIP", chat_id, plan_code, plan["name"], plan.get("months", 1), amount, order_id=order_id, purchase_type="manual")
            except Exception:
                pass  # admin alert below is the fulfilment record
        
            admin_alert = (
                f"⚡ <b>စိတ်ကြိုက်သုံး 5 Device Plan အော်ဒါအသစ် (ငွေပေးချေပြီး)</b>\n\n"
                f"🧾 Order ID: <code>{order_id}</code>\n"
                f"👤 ဝယ်ယူသူ: {html.escape(user_name)}\n"
                f"🆔 Chat ID: <code>{chat_id}</code>\n"
                f"🛍️ Plan: <b>{plan['name']}</b>\n"
                f"💵 ဖြတ်တောက်ပြီးငွေ: <b>{amount:,} MMK</b>\n\n"
                f"👇 အောက်ပါခလုတ်ကိုနှိပ်၍ Key အား ပေးပို့ပေးပါခင်ဗျာ:"
            )
            markup = InlineKeyboardMarkup()
            markup.add(InlineKeyboardButton("🔑 Send Key to Customer", callback_data=f"ask_send_key_{chat_id}_{order_id}"))
        
            for aid in ADMIN_CHAT_IDS:
                try:
                    bot.send_message(aid, admin_alert, parse_mode="HTML", reply_markup=markup)
                except:
                    pass

            user_disp_bal = "♾️" if is_admin else f"{new_bal:,} MMK"
            user_msg = (
                f"🎉 <b>အော်ဒါမှာယူမှု အောင်မြင်ပါသည်!</b>\n\n"
                f"🧾 <b>Order ID:</b> <code>{order_id}</code>\n\n"
                f"🛍️ <b>Plan:</b> {plan['name']}\n"
                f"💵 <b>ကျသင့်ငွေ:</b> -{amount:,} MMK\n"
                f"💳 <b>လက်ကျန်ငွေ:</b> {user_disp_bal}\n\n"
                f"💡 <i>ဤ Plan သည် စိတ်ကြိုက်သုံး Plan ဖြစ်သဖြင့် Admin မှ ခေတ္တအတွင်း Key အား ပြင်ဆင်၍ ပို့ပေးပါမည်ခင်ဗျာ။ စောင့်ဆိုင်းပေးပါရန် မေတ္တာရပ်ခံအပ်ပါသည်။</i>"
            )
            try:
                bot.edit_message_text(user_msg, chat_id=chat_id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=get_back_inline_keyboard())
            except Exception:
                try:
                    bot.send_message(chat_id, user_msg, parse_mode="HTML", reply_markup=get_back_inline_keyboard())
                except Exception:
                    pass
            return True
    
        vpn_key = None
        key_name = None
        expire_date = None
        disp_gb = plan["data"]

        apply_days = None if is_admin else used_bonus_days

        try:
            vpn_key, key_name, expire_date = create_outline_key(server_num, user_name, plan_info=plan, target_chat_id=chat_id, months_count=1, custom_days=apply_days, is_giveaway=False, order_id=order_id)
        except Exception:
            vpn_key = None

        if not vpn_key:
            try:
                refund_deduction(chat_id, _deduction)
            except RuntimeError:
                # Refund could not be persisted (audit C4) — say so plainly
                # instead of claiming the money is back; an admin must fix it.
                bot.send_message(chat_id, "❌ ဆာဗာလိုင်းမရသဖြင့် Key မွေးမရပါ။ ငွေပြန်ထည့်ခြင်း မအောင်မြင်ပါ — Support သို့ ဆက်သွယ်ပေးပါ။", reply_markup=get_back_inline_keyboard())
                return
            bot.send_message(chat_id, "❌ ဆာဗာလိုင်းမရသဖြင့် Key မွေးမရပါ။ ကျသင့်ငွေအား Wallet ထဲသို့ ပြန်လည် ထည့်သွင်းပေးထားပါသည်။", reply_markup=get_back_inline_keyboard())
            return

        _record_purchase_best_effort(
            server_num=server_num, chat_id=chat_id, plan_code=plan_code,
            plan=plan, amount=amount, order_id=order_id,
            is_renewal=False, disp_gb=disp_gb, expire_date=expire_date,
            vpn_key=vpn_key, user_name=user_name, is_admin=is_admin)

        exp_info_text = f"⏰ <b>သက်တမ်းကုန်ဆုံးရက်:</b> {expire_date}"
        if apply_days:
            exp_info_text += f" <i>(Redeem Wallet ငွေအလိုက် {apply_days} ရက် သက်တမ်း)</i>"

        user_disp_bal = "♾️" if is_admin else f"{new_bal:,} MMK"
        success_text = (
            f"🎉 <b>ဝယ်ယူမှု အောင်မြင်ပါသည်ခင်ဗျာ!</b>\n\n"
            f"🧾 <b>Order ID:</b> <code>{order_id}</code>\n\n"
            f"🛍️ <b>Plan:</b> {plan['name']} ({disp_gb})\n\n"
            f"📡 <b>Server:</b> {get_server_label(server_num)}\n\n"
            f"{exp_info_text}\n\n"
            f"💳 <b>ကျန်ရှိသော လက်ကျန်ငွေ:</b> <code>{user_disp_bal}</code>\n\n"
            f"🔑 <b>လူကြီးမင်း၏ VPN Key:</b>\n\n"
            f"<code>{vpn_key}</code>\n\n"
            f"☝️ Key ကို တစ်ချက်နှိပ်ရုံဖြင့် Auto Copy ကူးနိုင်သလို၊ အောက်က Button များကို နှိပ်ပြီးလည်း တိုက်ရိုက်ထည့်သွင်း အသုံးပြုနိုင်ပါပြီခင်ဗျာ။"
        )
        try:
            bot.edit_message_text(success_text, chat_id=chat_id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=get_key_delivery_markup(vpn_key))
        except Exception:
            try:
                bot.send_message(chat_id, success_text, parse_mode="HTML", reply_markup=get_key_delivery_markup(vpn_key))
            except Exception:
                pass

        for aid in ADMIN_CHAT_IDS:
            try:
                bot.send_message(
                    aid,
                    f"🛍️ <b>Customer ကီးဝယ်ယူသွားပါပြီခင်ဗျာ</b>\n\n"
                    f"🏷️ အမျိုးအစား: <b>🔑 Key</b>\n"
                    f"🧾 Order ID: <code>{order_id}</code>\n"
                    f"👤 Customer: {html.escape(user_name)} (ID: <code>{chat_id}</code>)\n"
                    f"🛍️ Plan: {plan['name']}\n"
                    f"📡 Server: {get_server_label(server_num)}\n"
                    f"💵 ရရှိငွေ: {amount:,} MMK\n"
                    f"⏰ သက်တမ်း: {expire_date} ({f'Redeem ငွေဖြင့် {apply_days} ရက်' if apply_days else '၁လစာ'})",
                    parse_mode="HTML"
                )
            except:
                pass
        return True
    finally:
        if stock_lock is True:
            redis_delete(stock_key)


@bot.callback_query_handler(func=lambda call: call.data == "back_to_plans")
def handle_back_to_plans(call):
    bot.answer_callback_query(call.id)
    chat_id = call.message.chat.id
    bot.edit_message_text(
        "🧸 ကျေးဇူးပြု၍ ဝယ်ယူလိုသော VPN Plan ကို ရွေးချယ်ပေးပါခင်ဗျာ:",
        chat_id=chat_id,
        message_id=call.message.message_id,
        reply_markup=get_plan_keyboard()
    )

# 🔑 Admin Manual Key Send Callback



# ── 🔁 Auto Renew per-key toggle (owner 2026-12-22) ──────────────────
# Same-plan multiple keys are separate toggles (server+key id). The
# toggle only records opt-in; execution lives in services.lifecycle
# (expiry-day, main wallet only, carry-over, notify success/fail).

def _auto_renew_view(chat_id):
    from bot_app.services.lifecycle import (
        is_auto_renew_enabled, key_label, scan_customer_keys,
    )
    keys = [k for k in scan_customer_keys(chat_id) if k.get("plan_code")]
    markup = InlineKeyboardMarkup()
    if not keys:
        text = (
            "🔁 <b>Auto Renew</b>\n\n"
            "လူကြီးမင်းတွင် Auto Renew ဖွင့်နိုင်သော Active Key မရှိသေးပါခင်ဗျာ။\n"
            "Plan ဝယ်ပြီးမှ ဒီနေရာမှာ Key တစ်ခုချင်းစီ ဖွင့်/ပိတ် လုပ်နိုင်ပါမည်။"
        )
    else:
        lines = [
            "🔁 <b>Auto Renew</b>\n",
            "ဖွင့်ထားသော Key သည် သက်တမ်းကုန်သည့်နေ့တွင် Main Wallet မှ "
            "အလိုအလျောက် ဖြတ်ပြီး သက်တမ်းတိုးပေးပါမည် "
            "(ကျန် GB + ရက် ဆက်ရမည်၊ Bonus ငွေဖြင့် မဖြတ်ပါ)။\n",
            "Key တစ်ခုချင်းစီ သီးသန့် ဖွင့်/ပိတ် လုပ်နိုင်ပါသည်:\n",
        ]
        for idx, item in enumerate(keys, 1):
            on = is_auto_renew_enabled(chat_id, item["server"], item["key_id"])
            plan = PLANS.get(item["plan_code"]) or {}
            price = int(plan.get("price") or 0)
            lines.append(
                f"{idx}. {key_label(item)} — "
                f"{'🟢 ဖွင့်ထား' if on else '⚪ ပိတ်ထား'}"
                + (f" ({price:,} Ks)" if price else ""))
            markup.row(InlineKeyboardButton(
                f"{'🟢' if on else '⚪'} #{idx} {key_label(item)}",
                callback_data=(f"autorenew_toggle_{item['server']}_"
                               f"{item['key_id']}_{item['plan_code']}")))
        text = "\n".join(lines)
    markup.row(InlineKeyboardButton(
        "🔙 မူလ Menu သို့ ပြန်သွားရန်", callback_data="back_to_main"))
    return text, markup


@bot.message_handler(func=lambda m: (m.text or "").strip() in (
    "🔁 Auto Renew", "Auto Renew"))
def handle_auto_renew_menu(message):
    touch_user(getattr(message, "from_user", None))
    chat_id = message.chat.id
    if not is_user_subscribed(chat_id):
        send_force_join_message(chat_id)
        return
    text, markup = _auto_renew_view(chat_id)
    bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)


@bot.callback_query_handler(func=lambda call: call.data == "autorenew_list")
def handle_auto_renew_list(call):
    touch_user(getattr(call, "from_user", None))
    bot.answer_callback_query(call.id)
    chat_id = call.message.chat.id
    text, markup = _auto_renew_view(chat_id)
    try:
        bot.edit_message_text(text, chat_id=chat_id,
                              message_id=call.message.message_id,
                              parse_mode="HTML", reply_markup=markup)
    except Exception:
        bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)


@bot.callback_query_handler(
    func=lambda call: call.data.startswith("autorenew_toggle_"))
def handle_auto_renew_toggle(call):
    touch_user(getattr(call, "from_user", None))
    chat_id = call.message.chat.id
    parts = call.data.split("_")
    # autorenew_toggle_{server}_{key_id}_{plan_code}
    if len(parts) != 5:
        bot.answer_callback_query(call.id, "❌ မမှန်ကန်ပါ။", show_alert=True)
        return
    _a, _b, server, key_id, plan_code = parts
    plan = PLANS.get(plan_code)
    if not plan or not is_renewable_plan(plan_code, plan):
        bot.answer_callback_query(
            call.id, "❌ ဒီ Plan ကို Auto Renew လုပ်၍ မရပါ။", show_alert=True)
        return
    # Ownership + same-plan re-validated before recording opt-in, so a
    # forged callback cannot toggle someone else's key.
    owned = get_user_plan_keys(chat_id, server, plan_code, plan)
    match = next((k for k in owned if str(k.get("id")) == str(key_id)), None)
    if not match:
        bot.answer_callback_query(
            call.id, "❌ Key မတွေ့ပါ (သက်တမ်းကုန်သွားပြီ ဖြစ်နိုင်ပါသည်)။",
            show_alert=True)
        return
    from bot_app.services.lifecycle import (
        is_auto_renew_enabled, set_auto_renew,
    )
    new_state = not is_auto_renew_enabled(chat_id, server, key_id)
    set_auto_renew(chat_id, server, key_id, plan_code, new_state,
                   expire_date=match.get("expire_date"))
    bot.answer_callback_query(
        call.id,
        "🟢 Auto Renew ဖွင့်ပြီးပါပြီ" if new_state else "⚪ Auto Renew ပိတ်ပြီးပါပြီ")
    text, markup = _auto_renew_view(chat_id)
    try:
        bot.edit_message_text(text, chat_id=chat_id,
                              message_id=call.message.message_id,
                              parse_mode="HTML", reply_markup=markup)
    except Exception:
        bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)
