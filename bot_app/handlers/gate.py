import hashlib
import os
import re
import time

import telebot
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonDefault, WebAppInfo

from bot_app.config import (
    DASHBOARD_URL,
    PLANS,
    is_admin,
)
from bot_app.extensions import bot
from bot_app.handlers.common import send_force_join_message
from bot_app.keyboards import get_main_menu_keyboard
from bot_app.services.orders import save_user_id
from bot_app.services.profiles import touch_user
from bot_app.services.states import clear_all_states
from bot_app.texts import welcome_back_text, welcome_text
from bot_app.utils import is_user_subscribed


@bot.message_handler(commands=['start'])
def send_welcome(message):
    chat_id = message.chat.id
    save_user_id(chat_id)
    touch_user(message.from_user)
    clear_all_states(chat_id)

    # App account linking: https://t.me/<bot>?start=link_<code> from the
    # H&E VPN app. Stores code -> this chat in Redis for 10 minutes; the
    # app polls /api/app/auth/poll and exchanges it for an account token.
    _text = getattr(message, "text", "") or ""
    _parts = _text.split(maxsplit=1) if isinstance(_text, str) else []
    if len(_parts) == 2 and _parts[1].strip().startswith("link_"):
        _code = _parts[1].strip()[len("link_"):].strip()
        if re.fullmatch(r"[A-Za-z0-9\-_]{8,64}", _code or ""):
            try:
                from bot_app.storage.kv import redis_set
                _u = message.from_user
                _full = " ".join(
                    x for x in [getattr(_u, "first_name", ""), getattr(_u, "last_name", "")]
                    if x
                ).strip()
                # Confirmation step (2026-12-24 audit): opening a link
                # someone sent must NOT silently hand that person's app
                # a token for THIS account. Park the code as pending
                # and only activate it when the account owner taps
                # Confirm here. Callback carries a hash, not the code
                # (Telegram callback_data is capped at 64 bytes).
                _pending_id = hashlib.sha256(_code.encode()).hexdigest()[:32]
                redis_set(f"app_link_pending:{_pending_id}", {
                    "code": _code,
                    "chat_id": chat_id,
                    "name": _full,
                    "username": getattr(_u, "username", "") or "",
                    "exp": int(time.time()) + 600,
                })
                _markup = InlineKeyboardMarkup()
                _markup.row(
                    InlineKeyboardButton("✅ ခွင့်ပြုမည်", callback_data=f"app_link_ok:{_pending_id}"),
                    InlineKeyboardButton("❌ မလုပ်ပါ", callback_data=f"app_link_no:{_pending_id}"),
                )
                bot.send_message(
                    chat_id,
                    "📱 <b>H&E VPN App ချိတ်ဆက်ရန် တောင်းဆိုမှုရှိပါသည်</b>\n\n"
                    "လူကြီးမင်း ကိုယ်တိုင် App ထဲက ချိတ်ဆက်တာဆိုရင် "
                    "<b>ခွင့်ပြုမည်</b> ကို နှိပ်ပါ။\n"
                    "မိမိမလုပ်ထားဘဲ ဒီစာ ရောက်လာတာဆိုရင် <b>မလုပ်ပါ</b> ကို နှိပ်ပါ — "
                    "ခွင့်မပြုသရွေ့ ဘယ်သူမှ လူကြီးမင်းအကောင့်ကို မရနိုင်ပါ။",
                    parse_mode="HTML",
                    reply_markup=_markup,
                )
            except Exception:
                pass
            return

    # Facebook promo (Bot Update #22): the post carries this bot link
    # instead of the code itself — https://t.me/<bot>?start=promo hands
    # out the code with the full claim steps (link the app, then send
    # the code in Support Chat). Answered before the force-join gate so
    # the Facebook funnel never stalls on the channel-join wall.
    if len(_parts) == 2 and _parts[1].strip() == "promo":
        try:
            from bot_app.services.promo import promo_bot_message
            bot.send_message(chat_id, promo_bot_message(), parse_mode="HTML")
        except Exception:
            pass
        return

    if not is_user_subscribed(chat_id):
        send_force_join_message(chat_id)
        return

    user_first = message.from_user.first_name if message.from_user.first_name else ""
    user_last = message.from_user.last_name if message.from_user.last_name else ""
    full_name = f"{user_first} {user_last}".strip() or "HMA User"

    # Admins open the Control Center straight from the menu button (short
    # label keeps the pill compact on mobile); the dashboard then asks for
    # Admin ID + password. Customers get Telegram's default menu button —
    # the old "Main Website" landing page is gone, so the reset also unpins
    # the dead pill for anyone who still has it from earlier /start calls.
    try:
        admin_mode = os.environ.get("ADMIN_MENU_BUTTON", "control").lower().strip()
        miniapp_url = os.environ.get("MINI_APP_URL", "").strip()
        btn_text = os.environ.get("MENU_BUTTON_TEXT", "Open App").strip() or "Open App"

        if is_admin(chat_id) and admin_mode != "miniapp":
            bot.set_chat_menu_button(chat_id, telebot.types.MenuButtonWebApp(
                type="web_app",
                text="Control",
                web_app=WebAppInfo(url=DASHBOARD_URL))
            )
        elif miniapp_url:
            bot.set_chat_menu_button(chat_id, telebot.types.MenuButtonWebApp(
                type="web_app",
                text=btn_text,
                web_app=WebAppInfo(url=miniapp_url))
            )
        else:
            bot.set_chat_menu_button(chat_id, MenuButtonDefault())
    except Exception:
        pass
        
    bot.reply_to(message, welcome_text(full_name), reply_markup=get_main_menu_keyboard(chat_id))

    # Deep link from the H&E VPN app's Plans screen:
    # https://t.me/<bot>?start=buy_<plan_code> opens that plan's purchase
    # screen directly, under the welcome message.
    _btext = getattr(message, "text", "") or ""
    parts = _btext.split(maxsplit=1) if isinstance(_btext, str) else []
    if len(parts) == 2 and parts[1].strip().startswith("buy_"):
        plan_code = parts[1].strip()[4:].strip().lower()
        if plan_code in PLANS:
            try:
                from bot_app.handlers.shop import send_plan_purchase
                send_plan_purchase(chat_id, plan_code)
            except Exception:
                pass


@bot.callback_query_handler(func=lambda call: call.data == "verify_subscription")
def handle_verify_subscription(call):
    chat_id = call.message.chat.id
    if is_user_subscribed(chat_id):
        bot.answer_callback_query(call.id, "✅ Verification အောင်မြင်ပါသည်။")
        save_user_id(chat_id)
        touch_user(call.from_user)
        try:
            bot.delete_message(chat_id, call.message.message_id)
        except:
            pass
        bot.send_message(chat_id, welcome_back_text(), reply_markup=get_main_menu_keyboard(chat_id))
    else:
        bot.answer_callback_query(call.id, "❌ Channel ထဲသို့ မဝင်ရောက်ရသေးပါခင်ဗျာ။ အရင်ဆုံး Join ပေးပါ။", show_alert=True)


@bot.callback_query_handler(func=lambda call: (call.data or "").startswith(("app_link_ok:", "app_link_no:")))
def handle_app_link_confirm(call):
    """Activate (or drop) a pending app-link only on the owner's tap."""
    from bot_app.storage.kv import redis_delete, redis_get, redis_set

    action, _, pending_id = (call.data or "").partition(":")
    chat_id = call.message.chat.id
    pending = redis_get(f"app_link_pending:{pending_id}")
    if not isinstance(pending, dict) or str(pending.get("chat_id")) != str(chat_id):
        bot.answer_callback_query(call.id, "ဒီတောင်းဆိုမှု သက်တမ်းကုန်သွားပါပြီ။ App ထဲက ပြန်ချိတ်ပါ။", show_alert=True)
        return
    redis_delete(f"app_link_pending:{pending_id}")
    if action == "app_link_no":
        bot.answer_callback_query(call.id, "ပယ်ချပြီးပါပြီ။")
        try:
            bot.edit_message_text(
                "❌ App ချိတ်ဆက်မှုကို ပယ်ချပြီးပါပြီ။",
                chat_id=chat_id, message_id=call.message.message_id,
            )
        except Exception:
            pass
        return
    if int(pending.get("exp") or 0) < int(time.time()):
        bot.answer_callback_query(call.id, "သက်တမ်းကုန်သွားပါပြီ။ App ထဲက ပြန်ချိတ်ပါ။", show_alert=True)
        return
    redis_set(f"app_link:{pending['code']}", {
        "chat_id": pending["chat_id"],
        "name": pending.get("name", ""),
        "username": pending.get("username", ""),
        "exp": int(time.time()) + 600,
    })
    bot.answer_callback_query(call.id, "✅ ချိတ်ဆက်ပြီးပါပြီ။")
    try:
        bot.edit_message_text(
            "✅ <b>H&E VPN App နှင့် ချိတ်ဆက်ပြီးပါပြီ!</b>\n\nApp သို့ ပြန်သွားပါ။",
            chat_id=chat_id, message_id=call.message.message_id, parse_mode="HTML",
        )
    except Exception:
        pass


@bot.message_handler(commands=['unlinkapp'])
def handle_unlink_app(message):
    """Lost-phone escape hatch: revoke all app tokens for this account.

    Asks for confirmation first — revoking logs the app out on every
    device (re-linking from the app restores access; wallet/keys are
    untouched).
    """
    chat_id = message.chat.id
    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("✅ ဖြတ်မည်", callback_data="app_unlink_ok"),
        InlineKeyboardButton("❌ မလုပ်ပါ", callback_data="app_unlink_no"),
    )
    bot.send_message(
        chat_id,
        "📱 <b>H&E VPN App ချိတ်ဆက်မှု ဖြတ်မလား?</b>\n\n"
        "ဖြတ်လိုက်ရင် ဖုန်းတိုင်းမှာ App က အကောင့်ထဲက ထွက်သွားပြီး "
        "အရင်ချိတ်ထားတဲ့ token တွေ သုံးလို့ မရတော့ပါဘူး။ "
        "Wallet နဲ့ Key တွေ မပျက်ပါဘူး — App ထဲက ပြန်ချိတ်ရင် "
        "အရင်အတိုင်း ပြန်သုံးနိုင်ပါတယ်။\n\n"
        "ဖုန်းပျောက်သွားလို့ တခြားသူ သုံးမရအောင် ဖြတ်ချင်တာဆိုရင် "
        "<b>ဖြတ်မည်</b> ကို နှိပ်ပါ။",
        parse_mode="HTML",
        reply_markup=markup,
    )


@bot.callback_query_handler(
    func=lambda call: (call.data or "") in ("app_unlink_ok", "app_unlink_no"))
def handle_unlink_app_confirm(call):
    chat_id = call.message.chat.id
    if call.data == "app_unlink_no":
        bot.answer_callback_query(call.id, "မဖြတ်တော့ပါ။")
        try:
            bot.edit_message_text(
                "❌ App ချိတ်ဆက်မှု မဖြတ်တော့ပါ။",
                chat_id=chat_id, message_id=call.message.message_id,
            )
        except Exception:
            pass
        return
    from bot_app.services.app_token_revoke import revoke_app_tokens
    try:
        revoke_app_tokens(chat_id)
    except RuntimeError:
        bot.answer_callback_query(
            call.id,
            "❌ Service ယာယီ မရပါ — မဖြတ်ရသေးပါ။ ခဏနေမှ ထပ်ကြိုးစားပါ။",
            show_alert=True,
        )
        return
    bot.answer_callback_query(call.id, "✅ ဖြတ်ပြီးပါပြီ။")
    try:
        bot.edit_message_text(
            "✅ <b>App ချိတ်ဆက်မှု ဖြတ်ပြီးပါပြီ!</b>\n\n"
            "အရင် token တွေ အကုန် သုံးလို့ မရတော့ပါဘူး။ "
            "ပြန်သုံးချင်ရင် App ထဲက Telegram အကောင့် ပြန်ချိတ်ပါ။",
            chat_id=chat_id, message_id=call.message.message_id,
            parse_mode="HTML",
        )
    except Exception:
        pass
