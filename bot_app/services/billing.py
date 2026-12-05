"""Wallet + expiring bonus credits + admin deductions.

Audit fix (Bot Update #31, C4/C5): ``update_user_balance`` is the single
money-moving choke point — its read-modify-write is now wrapped in a
per-user Redis lock (``wallet_lock:{uid}``, TTL 30 s) with fail-closed
semantics, and wallet state is never served from the 20 s KV cache
(``clear_kv_cache`` before every load and after every save). It raises
``RuntimeError("wallet_unavailable")`` when the lock cannot be acquired
in a KV-configured environment, or when neither Redis nor file
persistence succeeded — callers (bot shop, app buy, Mini App) must catch
that error and fail the purchase WITHOUT creating a key.
"""

import json
import os
import time
from datetime import datetime, timedelta

from bot_app.timeutil import myanmar_now

from bot_app.config import ADMIN_CHAT_IDS
from bot_app.storage.kv import (
    clear_kv_cache,
    kv_configured,
    redis_delete,
    redis_get,
    redis_set,
    redis_set_nx,
)
from bot_app.storage.paths import EXPIRING_CREDITS_FILE, USED_REDEEMERS_FILE, WALLET_FILE

# Per-user wallet lock (audit C4): TTL 30 s, 5 retries at 100 ms, then fail.
_WALLET_LOCK_TTL_S = 30
_WALLET_LOCK_RETRIES = 5
_WALLET_LOCK_RETRY_DELAY_S = 0.1


def _acquire_wallet_lock(uid):
    """Acquire ``wallet_lock:{uid}`` per the shared lock contract.

    Returns the lock key when held, else None (dev/test: no KV configured,
    single process — the caller proceeds unlocked). Raises
    ``RuntimeError("wallet_unavailable")`` when the lock stays held after
    retries, or when KV is configured but the lock service is unreachable
    (``redis_set_nx`` returned None) — money must never move unlocked in
    production (audit C4/H9).
    """
    lock_key = f"wallet_lock:{uid}"
    lock = None
    for attempt in range(_WALLET_LOCK_RETRIES + 1):
        lock = redis_set_nx(lock_key, _WALLET_LOCK_TTL_S)
        if lock is not False:
            break
        if attempt < _WALLET_LOCK_RETRIES:
            time.sleep(_WALLET_LOCK_RETRY_DELAY_S)
    if lock is False:
        raise RuntimeError("wallet_unavailable")
    if lock is None and kv_configured():
        raise RuntimeError("wallet_unavailable")
    return lock_key if lock is True else None


def _save_wallets(wallets):
    """Persist the wallet dict to Redis and the file fallback.

    Returns True when at least one store succeeded. The KV cache is
    cleared afterwards so the next read is fresh (audit C4: never cache
    wallet state).
    """
    redis_ok = bool(redis_set("user_wallets_data", wallets))
    file_ok = False
    try:
        with open(WALLET_FILE, 'w') as f:
            json.dump(wallets, f)
        file_ok = True
    except Exception:
        pass
    clear_kv_cache("user_wallets_data")
    return redis_ok or file_ok


def _save_expiring_credits(data):
    """Persist expiring-credit grants; True when a store succeeded."""
    redis_ok = bool(redis_set("user_expiring_credits", data))
    file_ok = False
    try:
        with open(EXPIRING_CREDITS_FILE, 'w') as f:
            json.dump(data, f)
        file_ok = True
    except Exception:
        pass
    clear_kv_cache("user_expiring_credits")
    return redis_ok or file_ok


# 💳 Advanced Wallet System
def load_all_wallets():
    data = redis_get("user_wallets_data")
    if data is not None:
        return data
    if os.path.exists(WALLET_FILE):
        try:
            with open(WALLET_FILE, 'r') as f:
                return json.load(f)
        except:
            pass
    return {}

def load_expiring_credits():
    data = redis_get("user_expiring_credits")
    if data is not None:
        return data
    if os.path.exists(EXPIRING_CREDITS_FILE):
        try:
            with open(EXPIRING_CREDITS_FILE, 'r') as f:
                return json.load(f)
        except:
            pass
    return {}

def save_expiring_credits(data):
    redis_set("user_expiring_credits", data)
    try:
        with open(EXPIRING_CREDITS_FILE, 'w') as f:
            json.dump(data, f)
    except:
        pass

def load_claimed_redeem_users():
    data = redis_get("global_claimed_redeemers")
    if data is not None:
        return data
    if os.path.exists(USED_REDEEMERS_FILE):
        try:
            with open(USED_REDEEMERS_FILE, 'r') as f:
                return json.load(f)
        except:
            pass
    return []

def save_claimed_redeem_user(chat_id):
    if str(chat_id) in [str(aid) for aid in ADMIN_CHAT_IDS]:
        return
    users = load_claimed_redeem_users()
    uid = str(chat_id)
    if uid not in users:
        users.append(uid)
        redis_set("global_claimed_redeemers", users)
        try:
            with open(USED_REDEEMERS_FILE, 'w') as f:
                json.dump(users, f)
        except:
            pass

def get_user_balance_breakdown(chat_id):
    uid = str(chat_id)
    wallets = load_all_wallets()
    main_bal = int(wallets.get(uid, 0))
    
    expiring_data = load_expiring_credits()
    user_grants = expiring_data.get(uid, [])
    
    now = myanmar_now()
    valid_bonus = 0
    clean_grants = []
    
    for g in user_grants:
        try:
            exp_dt = datetime.strptime(g["expire_at"], "%Y-%m-%d %H:%M:%S")
            if exp_dt > now and g.get("remaining", 0) > 0:
                valid_bonus += int(g["remaining"])
                clean_grants.append(g)
        except:
            pass
            
    if len(clean_grants) != len(user_grants):
        expiring_data[uid] = clean_grants
        save_expiring_credits(expiring_data)
        
    return main_bal, valid_bonus, (main_bal + valid_bonus)

def get_user_balance(chat_id):
    if str(chat_id) in [str(aid) for aid in ADMIN_CHAT_IDS]:
        return 999999999
    _, _, total_bal = get_user_balance_breakdown(chat_id)
    return total_bal

def update_user_balance(chat_id, amount_delta, allow_bonus=True):
    """Credit (``amount_delta > 0``) or deduct from ``chat_id``'s wallet.

    Audit C4: the whole read-modify-write runs under the per-user wallet
    lock (see ``_acquire_wallet_lock``). Raises
    ``RuntimeError("wallet_unavailable")`` when the lock cannot be
    acquired in a KV-configured environment, or when a persistence write
    that changed state failed in BOTH stores — the caller must then fail
    the purchase without creating a key (a failed credit/ debit must
    never be silently swallowed).

    Returns ``(new_total_balance, min_bonus_days)``. Audit C5: bonus
    days are returned ONLY when bonus credits covered the whole price;
    a partly bonus-funded purchase gets the normal 1-month term.

    Owner rule (2026-12-05): bonus money pays for NEW keys only — never
    renewals. Callers pass ``allow_bonus=False`` for renewals: no bonus
    grant is touched, the whole price comes from the main wallet, and a
    main balance short of the price raises
    ``RuntimeError("insufficient_main_balance")`` instead of silently
    undercharging (admins are exempt from that backstop, as always).
    """
    uid = str(chat_id)
    lock_key = _acquire_wallet_lock(uid)
    try:
        return _update_user_balance_locked(uid, amount_delta, allow_bonus)
    finally:
        if lock_key is not None:
            redis_delete(lock_key)


def _update_user_balance_locked(uid, amount_delta, allow_bonus=True):
    # Never serve a stale cached copy while holding the lock: the 20 s
    # per-process KV cache could otherwise hide a concurrent write.
    clear_kv_cache("user_wallets_data")
    wallets = load_all_wallets()

    if amount_delta > 0:
        curr = int(wallets.get(uid, 0))
        new_bal = curr + amount_delta
        wallets[uid] = new_bal
        if not _save_wallets(wallets):
            raise RuntimeError("wallet_unavailable")
        return get_user_balance(uid), None

    needed_deduct = abs(amount_delta)
    clear_kv_cache("user_expiring_credits")
    expiring_data = load_expiring_credits()
    user_grants = expiring_data.get(uid, [])

    now = myanmar_now()
    sorted_grants = []
    for g in user_grants:
        try:
            exp_dt = datetime.strptime(g["expire_at"], "%Y-%m-%d %H:%M:%S")
            if exp_dt > now and g.get("remaining", 0) > 0:
                sorted_grants.append(g)
        except:
            pass

    sorted_grants.sort(key=lambda x: x["expire_at"])
    used_bonus_days = []
    bonus_before = needed_deduct

    # Owner rule (2026-12-05): renewals never touch bonus money — with
    # allow_bonus=False the grants are left entirely alone and the whole
    # price comes from the main wallet.
    for g in (sorted_grants if allow_bonus else []):
        if needed_deduct <= 0:
            break
        rem = g.get("remaining", 0)
        if rem <= needed_deduct:
            needed_deduct -= rem
            g["remaining"] = 0
            used_bonus_days.append(g.get("days", 1))
        else:
            g["remaining"] -= needed_deduct
            needed_deduct = 0
            used_bonus_days.append(g.get("days", 1))

    expiring_data[uid] = [g for g in sorted_grants if g.get("remaining", 0) > 0]
    # Only fail closed when bonus was actually consumed: with no bonus
    # spent, a failed rewrite must not block the purchase (it only
    # prunes expired grants, which the next read prunes again).
    bonus_consumed = bonus_before > needed_deduct
    if bonus_consumed and not _save_expiring_credits(expiring_data):
        raise RuntimeError("wallet_unavailable")
    elif not bonus_consumed:
        _save_expiring_credits(expiring_data)

    if needed_deduct > 0:
        curr_main = int(wallets.get(uid, 0))
        # Owner rule (2026-12-05): a renewal paid without bonus must be
        # covered by the main wallet — never silently undercharge by
        # clamping to zero. Admins are exempt (unlimited, as always).
        if (not allow_bonus and curr_main < needed_deduct
                and str(uid) not in [str(aid) for aid in ADMIN_CHAT_IDS]):
            raise RuntimeError("insufficient_main_balance")
        new_main = max(0, curr_main - needed_deduct)
        wallets[uid] = new_main
        if not _save_wallets(wallets):
            raise RuntimeError("wallet_unavailable")

    # Audit C5: bonus days apply ONLY when the bonus covered the whole
    # price. At this point needed_deduct is still > 0 exactly when the
    # main wallet was used, so a partly bonus-funded purchase returns
    # None and the caller uses the normal 1-month term.
    min_bonus_days = min(used_bonus_days) if (used_bonus_days and needed_deduct == 0) else None
    return get_user_balance(uid), min_bonus_days

def add_expiring_bonus_to_wallet(chat_id, amount, validity_days):
    uid = str(chat_id)
    now = myanmar_now()
    exp_dt = now + timedelta(days=validity_days)
    
    expiring_data = load_expiring_credits()
    if uid not in expiring_data:
        expiring_data[uid] = []
        
    grant = {
        "amount": int(amount),
        "remaining": int(amount),
        "days": int(validity_days),
        "expire_at": exp_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "expire_disp": exp_dt.strftime("%d.%m.%Y")
    }
    expiring_data[uid].append(grant)
    save_expiring_credits(expiring_data)
    save_claimed_redeem_user(chat_id)
    return get_user_balance(chat_id), grant["expire_disp"]

def admin_deduct_specific_funds(target_chat_id, amount_to_deduct, deduct_type="all"):
    uid = str(target_chat_id)
    needed = int(amount_to_deduct)
    deducted = 0
    
    if deduct_type in ["bonus", "all"]:
        expiring_data = load_expiring_credits()
        user_grants = expiring_data.get(uid, [])
        for g in user_grants:
            if needed <= 0:
                break
            rem = g.get("remaining", 0)
            if rem <= needed:
                needed -= rem
                deducted += rem
                g["remaining"] = 0
            else:
                g["remaining"] -= needed
                deducted += needed
                needed = 0
        expiring_data[uid] = [g for g in user_grants if g.get("remaining", 0) > 0]
        save_expiring_credits(expiring_data)
        
    if deduct_type in ["main", "all"]:
        if deduct_type == "main":
            needed = int(amount_to_deduct)
        if needed > 0:
            wallets = load_all_wallets()
            curr_main = int(wallets.get(uid, 0))
            to_sub = min(curr_main, needed)
            wallets[uid] = curr_main - to_sub
            deducted += to_sub
            redis_set("user_wallets_data", wallets)
            try:
                with open(WALLET_FILE, 'w') as f:
                    json.dump(wallets, f)
            except:
                pass
                
    m_bal, b_bal, f_total = get_user_balance_breakdown(uid)
    return deducted, m_bal, b_bal, f_total
