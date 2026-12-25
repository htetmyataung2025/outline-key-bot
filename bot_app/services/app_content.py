"""Owner-editable Android app texts (About / Guide / Announcement).

Stored as the ``app_content`` system setting so the owner can change
these texts from the Control Center without an app update. The public
``GET /api/app/content`` endpoint serves the normalised result; blank
fields always fall back to the app's current built-in texts below, so
the response is never empty and clearing a field in the Control
Center restores the built-in wording.

Plain information text only — no promo, price, link, or image fields
exist here by design (owner decision 2026-12-25).
"""

import copy
import hashlib
import re

DEFAULT_APP_CONTENT = {
    "about": {
        "title_my": "H&E VPN အကြောင်း",
        "title_en": "About H&E VPN",
        "body_my": (
            "H&E VPN သည် မြန်မာနိုင်ငံမှ အသုံးပြုသူများအတွက် မြန်ဆန်ပြီး "
            "လုံခြုံစိတ်ချရသော VPN ဝန်ဆောင်မှု ဖြစ်ပါသည်။"
        ),
        "body_en": (
            "Fast, lightweight Shadowsocks VPN client crafted with a Neon "
            "Glass interface for low-latency SG, JP, US and Thai routing."
        ),
        "features": [
            {"icon": "🛒",
             "text_my": "App ထဲမှာပင် ငွေဖြည့်ပြီး Key ကို တိုက်ရိုက် အလွယ်တကူ ဝယ်ယူနိုင်မှု — ဝယ်ပြီးတာနဲ့ Key ချက်ချင်း ရရှိမှု",
             "text_en": "Top up and buy a key right inside the app — your key arrives instantly after purchase"},
            {"icon": "🌏",
             "text_my": "စင်ကာပူ · ဂျပန် · အမေရိကန် · ထိုင်း Server များမှ အမြန်နှုန်းမြင့် ချိတ်ဆက်မှု",
             "text_en": "High-speed connections via Singapore · Japan · United States · Thailand servers"},
            {"icon": "🔒",
             "text_my": "Shadowsocks Protocol ဖြင့် လုံခြုံစွာ ကာကွယ်ထားမှု",
             "text_en": "Protected securely with the Shadowsocks protocol"},
            {"icon": "📊",
             "text_my": "ကိုယ့် Plan ရဲ့ Data အသုံးပြုမှုကို တိုက်ရိုက် ကြည့်ရှုနိုင်မှု",
             "text_en": "See your plan's data usage live"},
            {"icon": "🎁",
             "text_my": "Points စုဆောင်းပြီး Key အခမဲ့ လဲလှယ်နိုင်မှု",
             "text_en": "Collect points and redeem a free key"},
            {"icon": "💳",
             "text_my": "KBZ Pay · Wave Pay · AYA Pay · UAB Pay · CB Pay တို့ဖြင့် အလွယ်တကူ ငွေဖြည့်နိုင်မှု",
             "text_en": "Easy top-up via KBZ Pay · Wave Pay · AYA Pay · UAB Pay · CB Pay"},
        ],
        "footer_my": (
            "မေးခွန်းများ၊ အကူအညီ လိုအပ်ပါက Profile ထဲရှိ Support Chat မှ "
            "အချိန်မရွေး ဆက်သွယ်နိုင်ပါသည်။"
        ),
        "footer_en": (
            "For questions or help, contact us anytime via Support Chat "
            "in your Profile."
        ),
    },
    "guide": {
        "title_my": "အသုံးပြုနည်း",
        "title_en": "How to Use",
        "steps": [
            {"title_my": "၁။ Key အသစ်ထည့်သွင်းခြင်း",
             "body_my": "Home ရှိ + သို့မဟုတ် My Keys ရှိ + Add Key ကိုနှိပ်ပြီး ss:// key (သို့) QR ပုံမှ ထည့်သွင်းနိုင်ပါသည်။",
             "title_en": "1. Add or Import a Key",
             "body_en": "Tap + on Home or + Add Key in My Keys to paste an ss:// key or import from a QR image."},
            {"title_my": "၂။ Clipboard မှ အလိုအလျောက်ဖတ်ခြင်း",
             "body_my": "ss:// key ကို Copy ကူးထားပါက Home စာမျက်နှာတွင် တစ်ချက်တည်းဖြင့် ထည့်နိုင်သော Banner ပေါ်လာပါမည်။",
             "title_en": "2. Clipboard Auto-Detect",
             "body_en": "Copy any ss:// key before opening the app — a banner on Home lets you add it in one tap."},
            {"title_my": "၃။ ချိတ်ဆက်ခြင်းနှင့် မြန်နှုန်းကြည့်ခြင်း",
             "body_my": "Home အလယ်ရှိ ခလုတ်ကိုနှိပ်ပြီး ချိတ်ဆက်ပါ။ Download/Upload မြန်နှုန်းနှင့် အချိန်ကို တိုက်ရိုက်မြင်ရပါမည်။",
             "title_en": "3. Connect & Live Speed",
             "body_en": "Tap the center Connect ring on Home. Live download/upload speed, timer, and ping appear below."},
            {"title_my": "၄။ Server နှင့် Ping စစ်ဆေးခြင်း",
             "body_my": "Home ရှိ Server Card ကိုနှိပ်ပြီး Ping ပြန်စစ်နိုင်သလို My Keys တွင် Key များပြောင်းလဲနိုင်ပါသည်။ (SG, JP, US, Thai)",
             "title_en": "4. Server Selection & Ping",
             "body_en": "Tap the server card on Home to re-test ping latency, or switch servers in My Keys (SG, JP, US, Thai)."},
            {"title_my": "၅။ ဒေတာနှင့် သတိပေးချက်များ",
             "body_my": "ဒေတာအသုံးပြုမှုနှင့် ကျန်ရက်များကို စစ်ဆေးနိုင်ပြီး သက်တမ်း/ဒေတာ ကုန်ခါနီးပါက သတိပေးပါမည်။",
             "title_en": "5. Data Usage & Alerts",
             "body_en": "Track remaining GB and days on Home or My Keys. Amber and red alerts warn you before expiry or data cap."},
            {"title_my": "၆။ ပလန်ဝယ်ယူခြင်းနှင့် သက်တမ်းတိုးခြင်း",
             "body_my": "Plans တွင် 25 GB မှ 500 GB ထိ ဝယ်နိုင်ပါသည်။ ပလန်အားလုံးကို သက်တမ်းမကုန်ခင် မိမိဝယ်ထားသည့် ပလန်အတိုင်း +30 ရက် သက်တမ်းတိုးနိုင်ပြီး ကျန် GB နှင့် ရက်များ ဆက်လက်ပေါင်းထည့်ပေးပါမည်။",
             "title_en": "6. Plans & Renewals",
             "body_en": "Buy 25 GB to 500 GB plans in Plans. All normal plans support +30 day renewal of the same purchased plan before expiry, with remaining GB and days carried over."},
            {"title_my": "၇။ ပိုက်ဆံအိတ် ငွေဖြည့်ခြင်း",
             "body_my": "Setting → ငွေဖြည့် တွင် KBZ/Wave/AYA/UAB/CB Pay ဖြင့် ငွေလွှဲပြီး ပြေစာပုံတင်၍ အလိုအလျောက် ဖြည့်နိုင်ပါသည်။",
             "title_en": "7. Wallet Top-up",
             "body_en": "Transfer via KBZ Pay, Wave Pay, AYA Pay, UAB Pay, or CB Pay in Setting → Top-up and upload your receipt."},
            {"title_my": "၈။ ပွိုင့်စုခြင်းနှင့် အကူအညီ",
             "body_my": "၆ နာရီတစ်ကြိမ် ပွိုင့်ယူပြီး 5,000 pts ပြည့်လျှင် Starter Key အခမဲ့လဲနိုင်သလို Support Chat တွင် မေးမြန်းနိုင်ပါသည်။",
             "title_en": "8. Free Points & Support",
             "body_en": "Claim points every 6 hours under Setting → Get Points (5,000 pts = free Starter), or message Support Chat."},
        ],
    },
    "announcement": {
        "id": "",
        "enabled": False,
        "title_my": "",
        "body_my": "",
        "title_en": "",
        "body_en": "",
    },
    # English maintenance wording; the Burmese text stays in the
    # long-standing ``maintenance_message`` setting so Bot / Mini App /
    # App buy-block messages all share one source.
    "maintenance": {
        "message_en": "🔧 Maintenance in progress — buying will be back shortly.",
    },
}

_TAG_RE = re.compile(r"<[^>]*>")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _text(value, limit: int) -> str:
    """Plain text only: strip HTML tags/control chars, trim, cap length."""
    if not isinstance(value, str):
        return ""
    cleaned = _CTRL_RE.sub("", _TAG_RE.sub("", value)).strip()
    return cleaned[:limit]


def _field(raw: dict, key: str, default: str, limit: int) -> str:
    return _text(raw.get(key), limit) or default


def normalize_app_content(raw) -> dict:
    """Merge stored content over the built-in defaults, sanitised.

    Any missing/blank field falls back to the built-in text, so the
    result is always complete. Unknown keys (e.g. a promo field) are
    dropped — only the documented shape survives.
    """
    raw = raw if isinstance(raw, dict) else {}
    defaults = copy.deepcopy(DEFAULT_APP_CONTENT)

    about_raw = raw.get("about") if isinstance(raw.get("about"), dict) else {}
    about = defaults["about"]
    for key, limit in (("title_my", 120), ("title_en", 120),
                       ("body_my", 2000), ("body_en", 2000),
                       ("footer_my", 1000), ("footer_en", 1000)):
        about[key] = _field(about_raw, key, about[key], limit)
    features = []
    if isinstance(about_raw.get("features"), list):
        for item in about_raw["features"][:12]:
            if not isinstance(item, dict):
                continue
            text_my = _text(item.get("text_my"), 500)
            text_en = _text(item.get("text_en"), 500)
            if not text_my and not text_en:
                continue
            features.append({
                "icon": _text(item.get("icon"), 16),
                "text_my": text_my or text_en,
                "text_en": text_en or text_my,
            })
    if features:
        about["features"] = features

    guide_raw = raw.get("guide") if isinstance(raw.get("guide"), dict) else {}
    guide = defaults["guide"]
    guide["title_my"] = _field(guide_raw, "title_my", guide["title_my"], 120)
    guide["title_en"] = _field(guide_raw, "title_en", guide["title_en"], 120)
    steps = []
    if isinstance(guide_raw.get("steps"), list):
        for item in guide_raw["steps"][:20]:
            if not isinstance(item, dict):
                continue
            step = {
                "title_my": _text(item.get("title_my"), 160),
                "body_my": _text(item.get("body_my"), 1000),
                "title_en": _text(item.get("title_en"), 160),
                "body_en": _text(item.get("body_en"), 1000),
            }
            if not any(step.values()):
                continue
            # One language blank -> mirror the other so a step never
            # renders empty in either language.
            step["title_my"] = step["title_my"] or step["title_en"]
            step["title_en"] = step["title_en"] or step["title_my"]
            step["body_my"] = step["body_my"] or step["body_en"]
            step["body_en"] = step["body_en"] or step["body_my"]
            steps.append(step)
    if steps:
        guide["steps"] = steps

    ann_raw = raw.get("announcement") if isinstance(raw.get("announcement"), dict) else {}
    announcement = {
        "id": _text(ann_raw.get("id"), 64),
        "enabled": bool(ann_raw.get("enabled")),
        "title_my": _text(ann_raw.get("title_my"), 160),
        "body_my": _text(ann_raw.get("body_my"), 1000),
        "title_en": _text(ann_raw.get("title_en"), 160),
        "body_en": _text(ann_raw.get("body_en"), 1000),
    }
    if announcement["enabled"] and not announcement["id"]:
        # Deterministic id from the wording: same text keeps the same
        # dismissal, edited text shows again as a new announcement.
        digest = hashlib.sha1(
            "|".join(announcement[k] for k in
                     ("title_my", "body_my", "title_en", "body_en")).encode("utf-8")
        ).hexdigest()[:12]
        announcement["id"] = f"ann-{digest}"

    maint_raw = raw.get("maintenance") if isinstance(raw.get("maintenance"), dict) else {}
    maintenance = {
        "message_en": _field(maint_raw, "message_en",
                             defaults["maintenance"]["message_en"], 500),
    }

    return {"about": about, "guide": guide,
            "announcement": announcement, "maintenance": maintenance}
