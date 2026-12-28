"""Key replacement approval (admin callback)."""

import html
import requests
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot_app.config import ADMIN_CHAT_IDS
from bot_app.extensions import bot
from bot_app.helpers.callback_guard import is_callback_processed
from bot_app.helpers.deeplink import get_key_delivery_markup
from bot_app.services.outline import (_parse_expiry_from_name, create_outline_key,
                                      get_enabled_servers, get_server_label,
                                      resolve_server_api_url)
from bot_app.services.registry import load_persistent_keys
from bot_app.storage.kv import kv_configured, redis_delete, redis_set_nx
from bot_app.timeutil import myanmar_now
from bot_app.utils import extract_chat_id_from_key_name


def _reject_replace(call, message):
    """Alert the approving admin and stop: nothing deleted, nothing created."""
    bot.answer_callback_query(call.id, message, show_alert=True)


# Atomic replacement claim: one old key can be replaced by exactly one
# admin. The claim is held for an hour after a successful mint (the old
# key is deleted by then, so a second approval must never mint again)
# and released on every non-mint outcome so a failed attempt can be
# retried. The in-memory callback guard alone could not do this: each
# admin gets their own alert message (different message_id) and
# serverless instances share no memory.
_REPLACE_CLAIM_TTL_S = 3600


@bot.callback_query_handler(func=lambda call: str(call.data or "").startswith(("replace_", "replaceovr_")))
def handle_admin_replace_callback(call):
    if str(call.data or "").startswith("replaceovr_"):
        call._replace_override = True
        call.data = "replace_" + str(call.data)[len("replaceovr_"):]
    parts = str(call.data or "").split("_")
    is_approve = len(parts) >= 5 and parts[1] != "reject"
    is_admin = str(call.message.chat.id) in [str(aid) for aid in ADMIN_CHAT_IDS]
    if not (is_approve and is_admin):
        _handle_admin_replace_callback_inner(call)
        return
    old_server_num, old_key_id = parts[2], parts[3]
    claim_key = f"replace_claim:{old_server_num}:{old_key_id}"
    claim = redis_set_nx(claim_key, _REPLACE_CLAIM_TTL_S)
    if claim is False:
        bot.answer_callback_query(
            call.id,
            "⏳ ဒီ Key ကို Admin တစ်ယောက် လဲလှယ်နေဆဲ / လဲပြီးသား ဖြစ်ပါတယ် — ထပ်မထုတ်ပါ။",
            show_alert=True,
        )
        return
    if claim is None and kv_configured():
        bot.answer_callback_query(
            call.id,
            "❌ Service ယာယီ မရပါ — Key အသစ် မထုတ်ထားပါ။ ခဏနေမှ ထပ်ကြိုးစားပါ။",
            show_alert=True,
        )
        return
    minted = False
    try:
        minted = bool(_handle_admin_replace_callback_inner(call))
    finally:
        if claim is True and not minted:
            redis_delete(claim_key)


def _handle_admin_replace_callback_inner(call):
    """Approve/reject one replacement. Returns True iff a new key was
    minted (the claim wrapper then keeps the claim held)."""
    bot.answer_callback_query(call.id)
    lock_key = f"repl_{call.message.message_id}_{call.data}"
    if is_callback_processed(lock_key):
        return

    if str(call.message.chat.id) not in [str(aid) for aid in ADMIN_CHAT_IDS]:
        return

    parts = call.data.split("_")
    action = parts[1]

    if action == "reject":
        target_chat_id = parts[2]
        try:
            bot.send_message(target_chat_id, "❌ <b>လူကြီးမင်း တောင်းဆိုထားသော Key အစားထိုးခြင်းအား Admin မှ ငြင်းပယ်လိုက်ပါသည်ခင်ဗျာ။</b>", parse_mode="HTML")
        except:
            pass
        try:
            from bot_app.services.app_notify import push_app_notification
            push_app_notification(
                target_chat_id, "key_replace",
                "Key လဲလှယ်မှု ငြင်းပယ်ခံရပါတယ် ❌",
                "Admin မှ လဲလှယ်ရန် ငြင်းပယ်လိုက်ပါသည်။ အသေးစိတ်အတွက် Customer Service သို့ ဆက်သွယ်ပါ။")
        except Exception:
            pass
        bot.edit_message_text(call.message.text + "\n\n❌ <b>REJECTED</b>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML")
        return

    new_server_num = parts[1].replace("srv", "")
    old_server_num = parts[2]
    old_key_id = parts[3]
    target_chat_id = parts[4]
    # Request-time remaining GB from the callback button. NEVER trusted as
    # the replacement quota (audit C6) — it is only a fallback for a key
    # with no data limit at all (unlimited), where there is nothing to
    # recompute. The approval-time value comes from live metrics below.
    callback_rem_gb = float(parts[5])
    exp_date = parts[6]

    # Maintenance (2026-12-24 audit): a replacement mints a NEW key, so
    # it is blocked while maintenance is on — same as buy/renew/points.
    # Checked against the CUSTOMER (admins approving are exempt only
    # for their own keys). Nothing is created or deleted; the admin
    # can approve the same request once maintenance ends.
    from bot_app.services.settings import maintenance_block_message
    _maint_msg = maintenance_block_message(target_chat_id)
    if _maint_msg:
        _reject_replace(
            call,
            "🔧 Maintenance ဖွင့်ထားဆဲ ဖြစ်လို့ Key အသစ် မထုတ်သေးပါ — "
            "Maintenance ပိတ်ပြီးမှ ဒီ request ကို ပြန် Approve လုပ်ပေးပါ။ "
            "Key အဟောင်း မထိထားပါ။",
        )
        return False

    # Target server must be On (Bot Update #57): a replacement mints a
    # NEW key, so it must never land on an Off/unknown server. An empty
    # enabled list means no servers are configured in Settings at all
    # (env-only / test setups) — create_outline_key then decides by
    # whether the server resolves; a configured fleet is enforced.
    enabled_ids = {str(s.get("id")) for s in get_enabled_servers()}
    if enabled_ids and str(new_server_num) not in enabled_ids:
        _reject_replace(
            call,
            "❌ ရွေးထားတဲ့ Server က ပိတ်ထားပါတယ် (Off) — အဲ့ Server ပေါ် Key အသစ် မထုတ်ပါ။ "
            "Key အဟောင်း မထိထားပါ။",
        )
        return False

    # Audit H10: the expiry must parse as a real date BEFORE anything is
    # created. An unparseable value ("မသိရှိပါ", garbage, a hard-coded stale
    # date) would otherwise mint an immortal key (no expiry the sweep can
    # read) or a dead-on-arrival one. Reject and create NOTHING.
    exp_dt = _parse_expiry_from_name(exp_date)
    if exp_dt is None:
        _reject_replace(
            call,
            "❌ Key သက်တမ်းကုန်ဆုံးရက် ဖတ်မရပါ — လဲလှယ်၍ မရပါ။ Key အသစ် မထုတ်ထားပါ။",
        )
        return

    # Guard against approving a replacement for an already-expired key: the new
    # key is reissued with this same expiry, so it would arrive dead on arrival.
    if exp_dt.date() < myanmar_now().date():
        bot.answer_callback_query(
            call.id,
            "⌛ ဤ Key သည် သက်တမ်းကုန်ဆုံးပြီး ဖြစ်၍ လဲလှယ်၍ မရပါ။ Customer အား Plan အသစ် ဝယ်ယူရန် အကြောင်းကြားပေးပါ။",
            show_alert=True,
        )
        return

    # Audit C6: verify the OLD key at APPROVAL time, from the live server
    # AND the registry — owner must be the target customer, and the
    # remaining GB is recomputed from LIVE metrics now, so data the
    # customer used between request and approval is NOT re-granted.
    # Anything unverifiable fails closed: reject, delete nothing, create
    # nothing. The admin can retry once the server answers again.
    api_url_old = resolve_server_api_url(old_server_num)
    api_url_old = api_url_old.rstrip('/') if api_url_old else ""
    registry_entry = load_persistent_keys().get(f"{old_server_num}_{old_key_id}") or {}
    if registry_entry:
        reg_chat = str(registry_entry.get("chat_id") or "")
        if reg_chat and reg_chat != str(target_chat_id):
            _reject_replace(
                call,
                "❌ Key ပိုင်ရှင် မကိုက်ပါ — registry အရ ဤ Key သည် တောင်းဆိုသူ၏ Key မဟုတ်ပါ။",
            )
            return

    old_key_live = None
    if api_url_old:
        try:
            keys_resp = requests.get(f"{api_url_old}/access-keys", verify=False, timeout=8)
            if keys_resp.status_code == 200:
                for k in keys_resp.json().get("accessKeys", []):
                    if str(k.get("id")) == str(old_key_id):
                        old_key_live = k
                        break
        except Exception:
            old_key_live = None
    if old_key_live is None:
        _reject_replace(
            call,
            "❌ Key အဟောင်းကို server မှာ စစ်ဆေးလို့မရပါ (server မရောက် / Key မရှိ) — လဲလှယ်ခြင်းကို ရပ်ထားသည်။ Key အဟောင်း မထိထားပါ။",
        )
        return

    live_owner = extract_chat_id_from_key_name(old_key_live.get("name", ""))
    if live_owner and str(live_owner) != str(target_chat_id):
        _reject_replace(
            call,
            "❌ Key ပိုင်ရှင် မကိုက်ပါ — server အရ ဤ Key သည် တောင်းဆိုသူ၏ Key မဟုတ်ပါ။",
        )
        return

    # Fail closed: ownership must be PROVEN (registry chat_id or
    # (chat_id) in live key name). Manual/legacy/unassigned keys with
    # neither proof need the explicit admin override button.
    _reg_chat = str(registry_entry.get("chat_id") or "")
    _proven = (_reg_chat and _reg_chat == str(target_chat_id)) or \
        (live_owner and str(live_owner) == str(target_chat_id))
    if not _proven and not getattr(call, "_replace_override", False):
        markup = InlineKeyboardMarkup()
        markup.row(InlineKeyboardButton(
            "⚠️ ပိုင်ရှင် အတည်မပြုနိုင် — Override ဖြင့် လဲမည်",
            callback_data="replaceovr_" + str(call.data)[len("replace_"):]))
        try:
            bot.send_message(
                call.message.chat.id,
                "⚠️ <b>Key ပိုင်ရှင် အတည်မပြုနိုင်ပါ</b> — registry မှာလည်း "
                "chat_id မရှိ၊ Key နာမည်မှာလည်း (chat_id) မပါပါ။\n"
                "တောင်းဆိုသူ ပိုင်ရှင်အစစ် ဖြစ်ကြောင်း ကိုယ်တိုင် စစ်ပြီးမှ "
                "Override ခလုတ်ကို နှိပ်ပါ။ Key အဟောင်း မထိထားပါ။",
                parse_mode="HTML", reply_markup=markup)
        except Exception:
            pass
        _reject_replace(call, "⚠️ ပိုင်ရှင် အတည်မပြုနိုင်လို့ ရပ်ထားသည် — Override ခလုတ် ပို့ထားပါသည်။")
        return False

    live_limit = (old_key_live.get("dataLimit") or {}).get("bytes")
    if live_limit is None:
        live_limit = registry_entry.get("limit_bytes")
    unlimited_data = not live_limit
    if live_limit:
        try:
            metrics_resp = requests.get(f"{api_url_old}/metrics/transfer", verify=False, timeout=8)
            if metrics_resp.status_code != 200:
                raise RuntimeError(f"HTTP {metrics_resp.status_code}")
            used_bytes = int(metrics_resp.json().get("bytesTransferredByUserId", {}).get(str(old_key_id), 0))
        except Exception:
            _reject_replace(
                call,
                "❌ သုံးပြီးသား data ပမာဏကို စစ်ဆေးလို့မရပါ (metrics မရောက်) — လဲလှယ်ခြင်းကို ရပ်ထားသည်။ Key အဟောင်း မထိထားပါ။",
            )
            return
        rem_gb = max(0.0, (int(live_limit) - used_bytes) / (1000 ** 3))
    else:
        # No data limit anywhere (unlimited key): replacement stays
        # unlimited — never capped at the callback/500 GB value.
        rem_gb = float("inf")
    # Bot Update #52: data-full key (remaining 0) must never mint an
    # unlimited replacement. Refuse clearly, delete/create nothing.
    if not unlimited_data and rem_gb <= 0:
        _reject_replace(
            call,
            "❌ Data ပြည့်ပြီးသား Key ဖြစ်၍ လဲလှယ်၍ မရပါ — ကျန် Data 0 GB ပါ။ Customer အား Renew / Plan အသစ် ဝယ်ယူရန် အကြောင်းကြားပေးပါ။",
        )
        return

    minted = False
    try:
        chat_info = bot.get_chat(target_chat_id)
        user_first = chat_info.first_name if chat_info.first_name else ""
        user_last = chat_info.last_name if chat_info.last_name else ""
        user_name = f"{user_first} {user_last}".strip() or "HMA Customer"

        # Create the NEW key FIRST; only after it succeeds is the old key
        # deleted (audit C6). If creation fails, the old key is untouched.
        new_key, _, expire_date = create_outline_key(
            new_server_num, user_name,
            custom_gb=None if unlimited_data else rem_gb,
            unlimited_data=unlimited_data,
            target_chat_id=target_chat_id, custom_expire_date=exp_date,
            # Preserve the giveaway marker: a points/promo key carries
            # [GW] in its name, and dropping it on replacement made
            # the re-minted key look like a paid, renewable Starter
            # (owner rule: points keys never renew).
            is_giveaway="[gw]" in str(old_key_live.get("name", "")).lower(),
        )

        if not new_key:
            _reject_replace(
                call,
                "❌ Key အသစ် ထုတ်မရပါ (server error) — လဲလှယ်မှု မအောင်မြင်ပါ။ Key အဟောင်း မထိထားပါ။",
            )
            return False
        minted = True

        # Delete the old key and VERIFY the delete status — never silent.
        delete_failed = False
        try:
            del_resp = requests.delete(f"{api_url_old}/access-keys/{old_key_id}", verify=False, timeout=8)
            if del_resp.status_code not in (200, 204, 404):
                delete_failed = True
        except Exception:
            delete_failed = True

        if delete_failed:
            # New key issued, old key still live: say so explicitly to the
            # admin (and the customer still gets the new key) — the admin
            # must delete the old key by hand, or the customer keeps
            # double quota.
            bot.edit_message_text(
                call.message.text
                + f"\n\n⚠️ <b>REPLACED WITH WARNING ({get_server_label(new_server_num)})</b> — Key အသစ် ပို့ပြီးပါပြီ၊ သို့သော် Key အဟောင်း ဖျက်မရပါ။ အဟောင်း Key ကို server မှ ကိုယ်တိုင် ဖျက်ပေးပါ။",
                chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML")
            bot.answer_callback_query(
                call.id,
                "⚠️ Key အသစ် ပို့ပြီးပါပြီ၊ သို့သော် Key အဟောင်း ဖျက်မရပါ — အဟောင်းကို ကိုယ်တိုင် ဖျက်ပေးပါ။",
                show_alert=True,
            )
        else:
            bot.edit_message_text(call.message.text + f"\n\n✅ <b>REPLACED ({get_server_label(new_server_num)})</b>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML")
            bot.answer_callback_query(call.id, "✅ Key အသစ် အစားထိုး ပို့ပေးလိုက်ပါပြီခင်ဗျာ။")

        try:
            from bot_app.services.orders import update_purchase_key_for_replacement
            update_purchase_key_for_replacement(
                target_chat_id, old_key_live.get("accessUrl", ""), new_key, new_server_num)
        except Exception:
            pass

        # Registry + Auto Renew follow the new key (audit 2026-12-28):
        # the old registry row lingered (stale My Keys / /go target)
        # and the opt-in keyed by the old server:key_id silently
        # stopped applying. Registry row is removed only when the
        # old key really was deleted; a failed delete keeps it so
        # the admin can still see/remove the live old key.
        try:
            from bot_app.services.lifecycle import carry_auto_renew
            from bot_app.services.registry import delete_persistent_key
            from bot_app.utils import clean_ss_url
            _new_clean = clean_ss_url(new_key)
            _new_key_id = None
            for _entry in load_persistent_keys().values():
                if (str(_entry.get("server")) == str(new_server_num)
                        and clean_ss_url(_entry.get("access_url", ""))
                        == _new_clean):
                    _new_key_id = _entry.get("key_id")
                    break
            if _new_key_id:
                carry_auto_renew(target_chat_id, old_server_num,
                                 old_key_id, new_server_num, _new_key_id,
                                 expire_date=expire_date)
            if not delete_failed:
                delete_persistent_key(old_server_num, old_key_id)
        except Exception:
            pass

        success_msg = (
            f"🎉 <b>လူကြီးမင်း၏ VPN Key ကို အဆင်ပြေစွာ အသစ် လဲလှယ်ပေးလိုက်ပါပြီခင်ဗျာ!</b>\n\n"
            f"👤 <b>အသုံးပြုသူ:</b> {html.escape(user_name)}\n\n"
            f"📡 <b>Server အသစ်:</b> {get_server_label(new_server_num)}\n\n"
            f"🧰 <b>ကျန်ရှိသော Data:</b> {'∞' if unlimited_data else rem_gb} GB\n\n"
            f"⏰ <b>သက်တမ်းကုန်ဆုံးရက်:</b> {expire_date}\n\n"
            f"🔑 <b>VPN Key အသစ်:</b>\n\n"
            f"<code>{html.escape(new_key)}</code>\n\n"
            f"☝️ Key ကို တစ်ချက်နှိပ်ရုံဖြင့် Auto Copy ကူးနိုင်သလို၊ အောက်က Button များကို နှိပ်ပြီးလည်း တိုက်ရိုက်ထည့်သွင်း အသုံးပြုနိုင်ပါပြီခင်ဗျာ။"
        )
        bot.send_message(target_chat_id, success_msg, parse_mode="HTML", reply_markup=get_key_delivery_markup(new_key))
        try:
            from bot_app.services.app_notify import push_app_notification
            push_app_notification(
                target_chat_id, "key_replace",
                "Key အသစ် လဲလှယ်ပေးပြီးပါပြီ 🎉",
                f"{get_server_label(new_server_num)} · Expire {expire_date}\n{new_key}")
        except Exception:
            pass
    except Exception as e:
        bot.answer_callback_query(call.id, f"❌ Error: {str(e)}", show_alert=True)
    return minted

# ----------------- MAIN MESSAGE DISPATCHER -----------------

