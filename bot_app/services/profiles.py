"""User profile store: Telegram username / display name / activity timestamps.

The bot only ever stored a bare list of chat_ids (`all_users`); usernames and
display names lived scattered across slips and orders. This module gives the
Control Center a single place to read a customer's identity from.
"""

import json
import os
import time

from bot_app.storage.kv import (blob_lock, clear_kv_cache, kv_configured,
                                redis_get, redis_get_field,
                                redis_get_strict, redis_set)
from bot_app.storage.paths import USER_PROFILES_FILE
from bot_app.timeutil import myanmar_now


def load_all_profiles(fresh=False) -> dict:
    data = redis_get("user_profiles", fresh=fresh)
    local_data = {}
    if os.path.exists(USER_PROFILES_FILE):
        try:
            with open(USER_PROFILES_FILE, "r") as f:
                local_data = json.load(f)
        except Exception:
            pass

    if data is not None and isinstance(data, dict):
        if local_data:
            merged = False
            for k, v in local_data.items():
                if k not in data or (not data[k].get("full_name") and v.get("full_name")):
                    data[k] = {**v, **data.get(k, {})}
                    merged = True
            if merged:
                save_all_profiles(data)
        return data

    if local_data:
        save_all_profiles(local_data)
        return local_data

    return {}


def save_all_profiles(profiles: dict):
    redis_set("user_profiles", profiles)
    try:
        with open(USER_PROFILES_FILE, "w") as f:
            json.dump(profiles, f, indent=2)
    except Exception:
        pass


def _compose_name(first_name: str, last_name: str) -> str:
    return f"{(first_name or '').strip()} {(last_name or '').strip()}".strip()


def save_user_profile(chat_id, username="", first_name="", last_name="", full_name=""):
    """Merge a profile update. Never blanks out a known field with an empty
    value, so a later interaction that lacks (e.g.) a username keeps the old one.

    Egress: the existing profile is read as a per-user slice, and when
    nothing but ``last_seen`` would change and it was refreshed within
    the last hour the whole-blob write is skipped entirely (dashboard
    last-seen is day-granularity). A real write still loads the whole
    blob fresh first, so the 60 s display cache can never overwrite
    another instance's newer profiles.
    """
    uid = str(chat_id)
    ok, existing = redis_get_field("user_profiles", uid)
    if not ok or not isinstance(existing, dict):
        existing = load_all_profiles().get(uid, {}) if not ok else {}
    now_dt = myanmar_now()
    now = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    name = (full_name or _compose_name(first_name, last_name)).strip()

    profile = {
        "chat_id": uid,
        "username": (username or "").strip() or existing.get("username", ""),
        "first_name": (first_name or "").strip() or existing.get("first_name", ""),
        "last_name": (last_name or "").strip() or existing.get("last_name", ""),
        "full_name": name or existing.get("full_name", ""),
        "first_seen": existing.get("first_seen") or now,
        "last_seen": now,
    }
    if existing:
        unchanged = all(profile[k] == existing.get(k, "")
                        for k in ("username", "first_name", "last_name",
                                  "full_name", "first_seen"))
        if unchanged:
            try:
                from datetime import datetime
                last = datetime.strptime(existing.get("last_seen") or "",
                                         "%Y-%m-%d %H:%M:%S")
                if (now_dt - last).total_seconds() < 3600:
                    return {**existing, "chat_id": uid}
            except Exception:
                pass
    # Whole-blob write under the blob lock + strict load (audit
    # 2026-12-28): concurrent profile saves wiped each other, and a
    # KV outage read {} and wrote it back over every profile.
    try:
        with blob_lock("user_profiles"):
            if kv_configured():
                clear_kv_cache("user_profiles")
                data = redis_get_strict("user_profiles")
                profiles = data if isinstance(data, dict) else {}
            else:
                clear_kv_cache("user_profiles")  # writer load
                profiles = load_all_profiles()
            # Re-merge against the fresh copy: another instance may
            # have filled a field since the slice read.
            fresh_existing = profiles.get(uid, {})
            for k in ("username", "first_name", "last_name",
                      "full_name", "first_seen"):
                if not profile[k]:
                    profile[k] = fresh_existing.get(k, "")
            profiles[uid] = profile
            save_all_profiles(profiles)
    except Exception:
        # Profile capture is best-effort; never break the interaction.
        pass
    return profile


def get_user_profile(chat_id) -> dict:
    # Per-user slice instead of downloading every profile; fall back
    # to the whole-blob loader (dev/file merge) when unavailable.
    ok, profile = redis_get_field("user_profiles", str(chat_id))
    if ok:
        return profile if isinstance(profile, dict) else {}
    return load_all_profiles().get(str(chat_id), {})


def resolve_user_profile(chat_id, fetch_telegram: bool = True) -> dict:
    """Fetch user profile. If missing or lacking display name/username, and
    fetch_telegram is True, queries the Telegram Bot API (bot.get_chat) to resolve
    and persist the user's real name and username on the fly."""
    uid = str(chat_id or "").strip()
    if not uid or uid == "None":
        return {}

    profile = get_user_profile(uid)
    if profile and (profile.get("full_name") or profile.get("username")):
        return profile

    if fetch_telegram:
        try:
            from bot_app.extensions import bot
            chat = bot.get_chat(uid)
            if chat:
                first_name = (getattr(chat, "first_name", "") or "").strip()
                last_name = (getattr(chat, "last_name", "") or "").strip()
                username = (getattr(chat, "username", "") or "").strip()
                if first_name or username:
                    return save_user_profile(
                        chat_id=uid,
                        username=username,
                        first_name=first_name,
                        last_name=last_name,
                    )
        except Exception:
            pass

    return profile or {}


_TOUCH_THROTTLE = {}


def touch_user(from_user):
    """Capture/refresh a profile from a Telegram message.from_user / call.from_user.
    Silent on any error — profile capture must never break a bot interaction."""
    if not from_user:
        return
    uid = str(getattr(from_user, "id", "") or "")
    if not uid:
        return
    now = time.time()
    last_touch = _TOUCH_THROTTLE.get(uid, 0.0)
    if now - last_touch < 300.0:
        return
    _TOUCH_THROTTLE[uid] = now
    try:
        save_user_profile(
            chat_id=uid,
            username=getattr(from_user, "username", "") or "",
            first_name=getattr(from_user, "first_name", "") or "",
            last_name=getattr(from_user, "last_name", "") or "",
        )
    except Exception:
        pass


def backfill_profiles_from_history() -> dict:
    """Fill display names from existing slips/orders for users whose profile has
    none yet, so pre-existing customers show a name immediately. Idempotent."""
    from bot_app.services.orders import load_orders
    from bot_app.services.slips import load_all_slips

    clear_kv_cache("user_profiles")  # writer load
    profiles = load_all_profiles()
    changed = False

    def _ensure(uid, name="", username=""):
        nonlocal changed
        uid = str(uid or "").strip()
        if not uid or uid == "None":
            return
        p = profiles.get(uid)
        if p is None:
            p = {
                "chat_id": uid,
                "username": "",
                "first_name": "",
                "last_name": "",
                "full_name": "",
                "first_seen": "",
                "last_seen": "",
            }
            profiles[uid] = p
            changed = True
        name = (name or "").strip()
        if name and name.lower() != "unknown" and not p.get("full_name"):
            p["full_name"] = name
            changed = True
        username = (username or "").strip()
        if username and not p.get("username"):
            p["username"] = username
            changed = True

    for slip in load_all_slips().values():
        _ensure(slip.get("chat_id"), name=slip.get("username", ""))

    for order in load_orders().values():
        _ensure(order.get("chat_id"), name=order.get("user_name", ""))

    if changed:
        save_all_profiles(profiles)
    return profiles
