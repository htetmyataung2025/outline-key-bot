"""Nightly expiry cron: notify expiring/GB-full keys, delete overdue ones."""

import html
import re
from datetime import datetime

from bot_app.timeutil import myanmar_today

import requests

from bot_app.config import ADMIN_CHAT_IDS
from bot_app.extensions import bot
from bot_app.services.outline import iter_configured_server_urls
from bot_app.services.orders import load_key_mappings
from bot_app.utils import extract_chat_id_from_key_name


# Grace window before an expired key is purged, in whole days past the expiry
# date. 0 keeps the original behaviour: a key is deleted on the first nightly
# run after it lapses (i.e. the day after expiry). Raise it to hold expired keys
# longer before auto-deleting.
EXPIRY_GRACE_DAYS = 0


def run_expiry_cron():
    """Scan all Outline servers; notify users/admins, delete overdue keys.

    Returns {"notified": int, "deleted": int, "history_removed": int}.
    """
    today = myanmar_today()

    key_mappings = load_key_mappings()
    notified_count = 0
    deleted_count = 0

    for api_url in iter_configured_server_urls():
        try:
            keys_resp = requests.get(f"{api_url}/access-keys", verify=False, timeout=8)
            metrics_resp = requests.get(f"{api_url}/metrics/transfer", verify=False, timeout=8)
        
            if keys_resp.status_code != 200:
                continue
            
            keys_data = keys_resp.json().get("accessKeys", [])
            bytes_transferred = metrics_resp.json().get("bytesTransferredByUserId", {}) if metrics_resp.status_code == 200 else {}

            for key in keys_data:
                full_name = key.get("name", "")
                key_id = str(key.get("id"))
                limit_bytes = key.get("dataLimit", {}).get("bytes")
                usage_bytes = bytes_transferred.get(key_id, 0)
            
                is_gb_full = False
                if limit_bytes and usage_bytes >= limit_bytes:
                    is_gb_full = True

                is_expired_today = False
                should_delete = False
            
                date_matches = list(re.finditer(r'(\d{1,2})\.(\d{1,2})\.(\d{2,4})', full_name))
            
                if date_matches:
                    date_match = date_matches[-1]
                    try:
                        k_day = int(date_match.group(1))
                        k_month = int(date_match.group(2))
                        k_year_raw = date_match.group(3)
                        k_year = int("20" + k_year_raw) if len(k_year_raw) == 2 else int(k_year_raw)
                    
                        key_expire_date = datetime(k_year, k_month, k_day).date()
                    
                        if key_expire_date == today:
                            is_expired_today = True
                        elif today > key_expire_date:
                            # Past expiry. Purge once it is more than
                            # EXPIRY_GRACE_DAYS days overdue (0 => the day after).
                            if (today - key_expire_date).days > EXPIRY_GRACE_DAYS:
                                should_delete = True
                    except:
                        pass

                if should_delete:
                    try:
                        del_res = requests.delete(f"{api_url}/access-keys/{key_id}", verify=False, timeout=8)
                        if del_res.status_code in [200, 204]:
                            deleted_count += 1
                            for aid in ADMIN_CHAT_IDS:
                                try:
                                    bot.send_message(
                                        aid, 
                                        f"🗑️ <b>Customer Key Expired:</b>\n\nKey: <code>{html.escape(str(full_name))}</code> သည် သက်တမ်းကုန်ဆုံးပြီး ကျော်လွန်သွားပါသဖြင့် Server ပေါ်မှ အလိုအလျောက် ဖျက်ဆီးလိုက်ပါပြီခင်ဗျာ။", 
                                        parse_mode="HTML"
                                    )
                                except:
                                    pass
                    except:
                        pass
                    continue 

                if is_gb_full or is_expired_today:
                    target_chat_id = extract_chat_id_from_key_name(full_name)
                    if not target_chat_id:
                        id_match = re.search(r'\((\d{8,12})\)', full_name)
                        if id_match:
                            target_chat_id = id_match.group(1)
                
                    if not target_chat_id:
                        clean_name = full_name
                        if date_matches:
                            clean_name = clean_name.replace(date_matches[-1].group(0), "")
                        clean_name = re.sub(r'\b(tg|viber|mess|fb)\b', '', clean_name, flags=re.IGNORECASE)
                        clean_name = clean_name.replace("[GW]", "").replace("[gw]", "")
                        clean_name = clean_name.strip().lower()

                        target_chat_id = key_mappings.get(clean_name)
                        if not target_chat_id:
                            for mapped_name, cid in key_mappings.items():
                                if mapped_name in clean_name or clean_name in mapped_name:
                                    target_chat_id = cid
                                    break

                    if is_gb_full:
                        reason_text = "ဝယ်ယူထားသော Data GB ပြည့်သွားပါပြီ"
                        user_warning = "ဝယ်ယူထားသော Data GB ပြည့်သွားပါပြီ ခင်ဗျာ။"
                    else:
                        reason_text = "ယနေ့ သက်တမ်းကုန်ဆုံးပါပြီ"
                        user_warning = "ယနေ့ သက်တမ်းကုန်ဆုံးပါပြီ ခင်ဗျာ။ (မနက်ဖြန်တွင် အသုံးပြုခွင့် ပိတ်သိမ်းပါမည်)"

                    if target_chat_id:
                        try:
                            user_noti = (
                                f"⚠️ <b>သတိပေးချက်:</b>\n\n"
                                f"လူကြီးမင်း အသုံးပြုနေသော VPN Key ({html.escape(str(full_name))}) သည် <b>{user_warning}</b>\n\n"
                                f"ဆက်လက် အသုံးပြုလိုပါက Bot ၏ '🛍️ Plan များဝယ်ရန်' မှတစ်ဆင့် ပြန်လည် ဝယ်ယူနိုင်ပါတယ်ဗျာ။ 🙏"
                            )
                            bot.send_message(target_chat_id, user_noti, parse_mode="HTML")
                            notified_count += 1
                        except:
                            pass

                        # Mirror the same warning into the native app's
                        # notification inbox (same moment, same content) so
                        # app users get it as a phone notification too. The
                        # bot's own Telegram behaviour is unchanged.
                        try:
                            from bot_app.services.app_notify import push_app_notification
                            push_app_notification(
                                target_chat_id,
                                "expiry_warning",
                                "⚠️ သတိပေးချက်",
                                (
                                    f"လူကြီးမင်း အသုံးပြုနေသော VPN Key ({html.escape(str(full_name))}) သည် {user_warning}\n\n"
                                    f"ဆက်လက် အသုံးပြုလိုပါက H&E VPN App ၏ Plans မှဖြစ်စေ၊ Bot မှဖြစ်စေ ပြန်လည် ဝယ်ယူနိုင်ပါတယ်ဗျာ။ 🙏"
                                ),
                            )
                        except:
                            pass

                    admin_noti = (
                        f"📢 <b>Customer သတိပေးချက်</b>\n"
                        f"👤 အသုံးပြုသူ: {html.escape(str(full_name))}\n"
                        f"⚠️ အခြေအနေ: {reason_text}\n"
                        f"🆔 User ID: {target_chat_id if target_chat_id else 'မသိရှိပါ'}"
                    )
                
                    for aid in ADMIN_CHAT_IDS:
                        try:
                            bot.send_message(aid, admin_noti, parse_mode="HTML")
                        except:
                            pass
        except:
            pass

    # Nightly old-record cleanup (owner 2026-12-21/23): phantom
    # sale_/ord_ registry mirrors, stale registry rows not live on
    # any probed server, and expired/gone purchase records are
    # deleted after a backup write (services.cleanup). Live keys,
    # rows on unreachable servers, unknown-expiry records and sales
    # accounting are never touched. A cleanup failure must never
    # fail the expiry cron itself.
    history_removed = 0
    cleanup_report = {}
    try:
        from bot_app.services.cleanup import run_cleanup
        cleanup_report = run_cleanup(dry_run=False, today=today)
        history_removed = cleanup_report.get("purchases_deleted", 0)
    except Exception:
        cleanup_report = {"error": "cleanup_failed"}

    return {"notified": notified_count, "deleted": deleted_count,
            "history_removed": history_removed,
            "cleanup": cleanup_report}
