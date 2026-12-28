"""Wallet + expiring bonus credits + admin deductions.

Audit fix (Bot Update #31, C4/C5): ``update_user_balance`` is the single
money-moving choke point — its read-modify-write is wrapped in a
per-user Redis lock (``wallet_lock:{uid}``, TTL 30 s) with fail-closed
semantics, and wallet state is never served from the 20 s KV cache
(``clear_kv_cache`` before every load and after every save). It raises
``RuntimeError("wallet_unavailable")`` when the lock cannot be acquired
in a KV-configured environment, or when neither Redis nor file
persistence succeeded — callers (bot shop, app buy, Mini App) must catch
that error and fail the purchase WITHOUT creating a key.

Critical-money hardening (interim, until per-user rows replace blobs):
  * The wallet/credits values are WHOLE-CUSTOMER-BASE blobs, so a
    per-user lock cannot stop two different customers' concurrent
    read-modify-writes from clobbering each other. Every mutation now
    also takes the global ``wallet_blob_lock`` (always acquired BEFORE
    the per-user lock, released after it) with retries, failing closed
    in production.
  * Locks carry a uuid ownership token (``redis_set_nx(value=token)``)
    and are released with ``redis_delete_if_value`` — a holder whose
    TTL expired mid-work can no longer delete a later acquirer's lock.
  * Wallet/credits loads are fail-closed: when KV is configured they
    use ``redis_get_strict`` and raise ``wallet_unavailable`` on a
    transport/HTTP error instead of returning ``{}`` that a later save
    would write back over everyone's balance. A genuine miss still
    reads as empty.
  * ``update_user_balance_detailed`` returns exactly what a deduction
    took (main vs bonus, per-grant), and ``refund_deduction`` restores
    that exact split — refunding a bonus-funded purchase as main-wallet
    credit would convert expiring bonus into permanent money.
  * A deduction the balance cannot cover raises instead of clamping:
    ``insufficient_balance`` (bonus allowed) /
    ``insufficient_main_balance`` (renewals, bonus not allowed).
    Admins stay exempt.
"""

import copy
import json
import os
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta

from bot_app.timeutil import myanmar_now

from bot_app.config import ADMIN_CHAT_IDS
from bot_app.storage.kv import (
    KvUnavailableError,
    clear_kv_cache,
    kv_configured,
    redis_delete,  # noqa: F401  (kept importable for lock-release callers/tests)
    redis_delete_if_value,
    redis_get,
    redis_get_field,
    redis_get_strict,
    redis_set,
    redis_set_nx,
)
from bot_app.storage.paths import EXPIRING_CREDITS_FILE, USED_REDEEMERS_FILE, WALLET_FILE

# Per-user wallet lock (audit C4): TTL 30 s, 5 retries at 100 ms, then fail.
_WALLET_LOCK_TTL_S = 30
_WALLET_LOCK_RETRIES = 33
_WALLET_LOCK_RETRY_DELAY_S = 0.15
# Global blob lock: every wallet/credits mutation rewrites a
# whole-customer-base blob, so mutations for DIFFERENT users must also
# serialise. More retries than the per-user lock — under contention the
# holder is a fast read-modify-write, and failing a purchase closed is
# worse than waiting ~2 s for it.
_WALLET_BLOB_LOCK_KEY = "wallet_blob_lock"
_WALLET_BLOB_LOCK_RETRIES = 53
_WALLET_BLOB_LOCK_RETRY_DELAY_S = 0.15

_ADMIN_BALANCE = 999999999


def _is_admin_uid(uid):
    return str(uid) in [str(aid) for aid in ADMIN_CHAT_IDS]


def _acquire_lock(lock_key, retries, retry_delay_s):
    """Acquire ``lock_key`` with a uuid ownership token.

    Returns ``(lock_key, token)`` when held, else ``(None, None)``
    (dev/test: no KV configured, single process — the caller proceeds
    unlocked). Raises ``RuntimeError("wallet_unavailable")`` when the
    lock stays held after retries, or when KV is configured but the
    lock service is unreachable (``redis_set_nx`` returned None) —
    money must never move unlocked in production (audit C4/H9).
    """
    token = uuid.uuid4().hex
    lock = None
    for attempt in range(retries + 1):
        lock = redis_set_nx(lock_key, _WALLET_LOCK_TTL_S, value=token)
        if lock is not False:
            break
        if attempt < retries:
            time.sleep(retry_delay_s)
    if lock is False:
        raise RuntimeError("wallet_unavailable")
    if lock is None and kv_configured():
        raise RuntimeError("wallet_unavailable")
    return (lock_key, token) if lock is True else (None, None)


def _release_lock(lock_key, token):
    """Release a lock only if we still own it (token match)."""
    if lock_key is None:
        return
    try:
        redis_delete_if_value(lock_key, token)
    except Exception:
        pass


@contextmanager
def _wallet_locks(uid):
    """Global blob lock + per-user lock, always in that order.

    Every wallet/credits mutation in this module runs inside this
    context so no two read-modify-writes of the shared blobs can
    interleave, whatever user they touch. Raises
    ``RuntimeError("wallet_unavailable")`` fail-closed in production.
    """
    blob_key, blob_token = _acquire_lock(
        _WALLET_BLOB_LOCK_KEY,
        _WALLET_BLOB_LOCK_RETRIES, _WALLET_BLOB_LOCK_RETRY_DELAY_S)
    try:
        user_key, user_token = _acquire_lock(
            f"wallet_lock:{uid}",
            _WALLET_LOCK_RETRIES, _WALLET_LOCK_RETRY_DELAY_S)
    except BaseException:
        _release_lock(blob_key, blob_token)
        raise
    try:
        yield
    finally:
        _release_lock(user_key, user_token)
        _release_lock(blob_key, blob_token)


def _acquire_wallet_lock(uid):
    """Back-compat shim: acquire only the per-user lock.

    Returns the lock key when held, else None. New code must use
    ``_wallet_locks`` (global + per-user) instead.
    """
    lock_key, _token = _acquire_lock(
        f"wallet_lock:{uid}",
        _WALLET_LOCK_RETRIES, _WALLET_LOCK_RETRY_DELAY_S)
    return lock_key


def _save_wallets(wallets):
    """Persist the wallet dict to Redis and the file fallback.

    Returns True when the authoritative store succeeded: Redis when KV
    is configured (the /tmp file is ephemeral on Vercel and must never
    be the only copy of a money movement), else Redis-or-file in
    dev/tests. The KV cache is cleared afterwards so the next read is
    fresh (audit C4: never cache wallet state).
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
    if kv_configured():
        return redis_ok
    return redis_ok or file_ok


def _save_expiring_credits(data):
    """Persist expiring-credit grants; True when the store succeeded."""
    redis_ok = bool(redis_set("user_expiring_credits", data))
    file_ok = False
    try:
        with open(EXPIRING_CREDITS_FILE, 'w') as f:
            json.dump(data, f)
        file_ok = True
    except Exception:
        pass
    clear_kv_cache("user_expiring_credits")
    if kv_configured():
        return redis_ok
    return redis_ok or file_ok


def _rollback_blob(save_fn, snapshot):
    """Best-effort restore of a blob after the paired save failed
    (bonus+wallet atomicity, 2026-12-28 audit): two blobs cannot be
    written atomically, so when the second write fails the first is
    put back exactly; retry once for a transient failure."""
    for _ in range(2):
        try:
            if save_fn(copy.deepcopy(snapshot)):
                return True
        except Exception:
            pass
    return False


def _strict_load(key):
    """KV read for money blobs: value, None on genuine miss.

    Raises ``RuntimeError("wallet_unavailable")`` on any KV error when
    KV is configured — the caller must abort rather than treat an
    outage as an empty blob. Only call when ``kv_configured()``.
    """
    try:
        return redis_get_strict(key)
    except KvUnavailableError as exc:
        raise RuntimeError("wallet_unavailable") from exc


# 💳 Advanced Wallet System
def load_all_wallets():
    """All wallets ``{uid: main_balance}``.

    Fail-closed in production: a KV read error raises
    ``RuntimeError("wallet_unavailable")`` instead of returning ``{}``
    (which a later save would write back over every balance). The
    /tmp file fallback is dev/test only — never consulted when KV is
    configured, so a stale ephemeral copy cannot resurrect balances.
    """
    if kv_configured():
        data = _strict_load("user_wallets_data")
        return data if isinstance(data, dict) else {}
    data = redis_get("user_wallets_data")
    if data is not None:
        return data
    if os.path.exists(WALLET_FILE):
        try:
            with open(WALLET_FILE, 'r') as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def load_expiring_credits():
    """All expiring bonus grants ``{uid: [grant, ...]}``.

    Same fail-closed contract as ``load_all_wallets``.
    """
    if kv_configured():
        data = _strict_load("user_expiring_credits")
        return data if isinstance(data, dict) else {}
    data = redis_get("user_expiring_credits")
    if data is not None:
        return data
    if os.path.exists(EXPIRING_CREDITS_FILE):
        try:
            with open(EXPIRING_CREDITS_FILE, 'r') as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_expiring_credits(data):
    """Persist grants (setup/admin tooling); True when a store succeeded.

    Mutation paths inside this module use ``_save_expiring_credits``
    under ``_wallet_locks`` and check the result.
    """
    return _save_expiring_credits(data)


def load_claimed_redeem_users():
    if kv_configured():
        data = _strict_load("global_claimed_redeemers")
        return data if isinstance(data, list) else []
    data = redis_get("global_claimed_redeemers")
    if data is not None:
        return data
    if os.path.exists(USED_REDEEMERS_FILE):
        try:
            with open(USED_REDEEMERS_FILE, 'r') as f:
                return json.load(f)
        except Exception:
            pass
    return []


def save_claimed_redeem_user(chat_id):
    if _is_admin_uid(chat_id):
        return
    users = load_claimed_redeem_users()
    uid = str(chat_id)
    if uid not in users:
        users.append(uid)
        redis_set("global_claimed_redeemers", users)
        try:
            with open(USED_REDEEMERS_FILE, 'w') as f:
                json.dump(users, f)
        except Exception:
            pass


def _valid_grants(user_grants, now=None):
    """Unexpired grants with remaining > 0, soonest expiry first."""
    moment = now or myanmar_now()
    valid = []
    for g in user_grants or []:
        try:
            exp_dt = datetime.strptime(g["expire_at"], "%Y-%m-%d %H:%M:%S")
            if exp_dt > moment and int(g.get("remaining", 0)) > 0:
                valid.append(g)
        except Exception:
            pass
    valid.sort(key=lambda x: x["expire_at"])
    return valid


def get_user_balance_breakdown(chat_id):
    uid = str(chat_id)
    # Display/pre-check read: fetch only this user's wallet + grants
    # slices instead of both whole-customer-base blobs. This never
    # decides a deduction — update_user_balance_detailed re-reads
    # both blobs fresh under the wallet locks and enforces the
    # insufficient-balance checks there. On slice failure fall back
    # to the whole-blob loaders, preserving their fail-closed
    # wallet_unavailable behaviour in production.
    ok_main, main_slice = redis_get_field("user_wallets_data", uid)
    if ok_main:
        main_bal = int(main_slice or 0)
    else:
        main_bal = int(load_all_wallets().get(uid, 0))

    ok_grants, grants_slice = redis_get_field("user_expiring_credits", uid)
    if ok_grants:
        user_grants = grants_slice if isinstance(grants_slice, list) else []
    else:
        user_grants = load_expiring_credits().get(uid, [])
    clean_grants = _valid_grants(user_grants)
    valid_bonus = sum(int(g["remaining"]) for g in clean_grants)

    if len(clean_grants) != len(user_grants):
        # Persist the prune ONLY under the wallet locks, re-reading
        # inside them: an unlocked whole-blob rewrite here could
        # resurrect bonus a concurrent purchase just spent. If the
        # locks are unavailable the display values above are already
        # correct — skip the prune, never fail a balance read for it.
        try:
            with _wallet_locks(uid):
                clear_kv_cache("user_expiring_credits")
                fresh = load_expiring_credits()
                fresh_grants = fresh.get(uid, [])
                fresh_clean = _valid_grants(fresh_grants)
                if len(fresh_clean) != len(fresh_grants):
                    fresh[uid] = fresh_clean
                    _save_expiring_credits(fresh)
        except RuntimeError:
            pass

    return main_bal, valid_bonus, (main_bal + valid_bonus)


def get_user_balance(chat_id):
    if _is_admin_uid(chat_id):
        return _ADMIN_BALANCE
    _, _, total_bal = get_user_balance_breakdown(chat_id)
    return total_bal


def _balance_snapshot(uid, wallets, expiring_data):
    """(main, bonus, total) from already-loaded blobs (no re-read).

    Total is the admin sentinel for admins, mirroring get_user_balance.
    """
    main_bal = int(wallets.get(uid, 0))
    bonus_bal = sum(
        int(g["remaining"])
        for g in _valid_grants(expiring_data.get(uid, [])))
    total = _ADMIN_BALANCE if _is_admin_uid(uid) else main_bal + bonus_bal
    return main_bal, bonus_bal, total


def update_user_balance(chat_id, amount_delta, allow_bonus=True):
    """Credit (``amount_delta > 0``) or deduct from ``chat_id``'s wallet.

    Returns ``(new_total_balance, min_bonus_days)``. Audit C5: bonus
    days are returned ONLY when bonus credits covered the whole price;
    a partly bonus-funded purchase gets the normal 1-month term.

    Raises ``RuntimeError`` with one of:
      * ``"wallet_unavailable"`` — lock/KV/persistence failure; no key
        may be created, the caller fails the purchase.
      * ``"insufficient_balance"`` — bonus allowed but main+bonus
        cannot cover the deduction (never silently undercharge).
      * ``"insufficient_main_balance"`` — ``allow_bonus=False``
        (renewals: bonus money pays for NEW keys only, owner rule
        2026-12-05) and the main wallet alone is short.
    Admins are exempt from the insufficient-balance backstops.

    Callers that may need to refund a failed key creation should use
    ``update_user_balance_detailed`` + ``refund_deduction`` so bonus
    is restored as bonus, not converted to main-wallet money.
    """
    result = update_user_balance_detailed(chat_id, amount_delta, allow_bonus)
    return result["new_balance"], result["bonus_days"]


def update_user_balance_detailed(chat_id, amount_delta, allow_bonus=True):
    """``update_user_balance`` with an exact deduction record.

    Returns a dict:
      ``chat_id`` (str), ``amount_delta`` (int, signed),
      ``main_used`` / ``bonus_used`` (ints actually deducted; both 0
      for a credit), ``bonus_days`` (int|None, C5 rule),
      ``grants_consumed``: list of ``{"expire_at", "days", "amount",
      "expire_disp", "grant_amount"}`` — ``amount`` is what was taken
      from that grant, ``grant_amount`` its original size,
      ``new_balance`` (total after; admin sentinel for admins),
      ``main_balance`` / ``bonus_balance`` (actual, after),
      ``allow_bonus`` (bool), ``deduction_id`` (uuid hex, for logs).

    Pass the whole dict to ``refund_deduction(chat_id, deduction)``
    to undo a deduction exactly. Same raises as
    ``update_user_balance``; on a raise nothing was deducted.
    """
    uid = str(chat_id)
    amount_delta = int(amount_delta)
    with _wallet_locks(uid):
        return _update_user_balance_locked(uid, amount_delta, allow_bonus)


def _update_user_balance_locked(uid, amount_delta, allow_bonus=True):
    # Never serve a stale cached copy while holding the locks: the 20 s
    # per-process KV cache could otherwise hide a concurrent write.
    clear_kv_cache("user_wallets_data")
    clear_kv_cache("user_expiring_credits")
    wallets = load_all_wallets()
    expiring_data = load_expiring_credits()

    result = {
        "chat_id": uid,
        "amount_delta": amount_delta,
        "main_used": 0,
        "bonus_used": 0,
        "bonus_days": None,
        "grants_consumed": [],
        "allow_bonus": bool(allow_bonus),
        "deduction_id": uuid.uuid4().hex,
    }

    if amount_delta >= 0:
        if amount_delta > 0:
            wallets[uid] = int(wallets.get(uid, 0)) + amount_delta
            if not _save_wallets(wallets):
                raise RuntimeError("wallet_unavailable")
        main_bal, bonus_bal, total = _balance_snapshot(
            uid, wallets, expiring_data)
        result.update(new_balance=total, main_balance=main_bal,
                      bonus_balance=bonus_bal)
        return result

    price = abs(amount_delta)
    _credits_snapshot = copy.deepcopy(expiring_data)
    sorted_grants = _valid_grants(expiring_data.get(uid, []))
    curr_main = int(wallets.get(uid, 0))
    bonus_available = (
        sum(int(g["remaining"]) for g in sorted_grants) if allow_bonus else 0)

    # Fail BEFORE mutating anything when the balance cannot cover the
    # price — never clamp to zero and undercharge (admins exempt).
    if not _is_admin_uid(uid) and curr_main + bonus_available < price:
        if allow_bonus:
            raise RuntimeError("insufficient_balance")
        raise RuntimeError("insufficient_main_balance")

    needed = price
    grants_consumed = []
    used_bonus_days = []
    if allow_bonus:
        for g in sorted_grants:
            if needed <= 0:
                break
            rem = int(g.get("remaining", 0))
            take = min(rem, needed)
            if take <= 0:
                continue
            g["remaining"] = rem - take
            needed -= take
            used_bonus_days.append(g.get("days", 1))
            grants_consumed.append({
                "expire_at": g.get("expire_at"),
                "days": g.get("days", 1),
                "amount": take,
                "expire_disp": g.get("expire_disp", ""),
                "grant_amount": int(g.get("amount", rem) or rem),
            })
    bonus_used = price - needed
    # Admins may be short: main_used is what actually came out of the
    # main wallet (clamped at zero), so a refund restores exactly that.
    main_used = min(curr_main, needed) if needed > 0 else 0

    expiring_data[uid] = [g for g in sorted_grants
                          if int(g.get("remaining", 0)) > 0]
    # Only fail closed when bonus was actually consumed: with no bonus
    # spent, a failed rewrite must not block the purchase (it only
    # prunes expired grants, which the next read prunes again).
    if bonus_used > 0:
        if not _save_expiring_credits(expiring_data):
            raise RuntimeError("wallet_unavailable")
    else:
        _save_expiring_credits(expiring_data)

    if needed > 0:
        wallets[uid] = curr_main - main_used
        if not _save_wallets(wallets):
            # Bonus already saved as spent: put it back so a failed
            # deduction never eats bonus alone.
            if bonus_used > 0:
                _rollback_blob(_save_expiring_credits, _credits_snapshot)
            raise RuntimeError("wallet_unavailable")

    # Audit C5: bonus days apply ONLY when the bonus covered the whole
    # price; a partly bonus-funded purchase returns None and the
    # caller uses the normal 1-month term.
    bonus_days = (
        min(used_bonus_days)
        if used_bonus_days and bonus_used == price else None)
    main_bal, bonus_bal, total = _balance_snapshot(uid, wallets, expiring_data)
    result.update(
        main_used=main_used,
        bonus_used=bonus_used,
        bonus_days=bonus_days,
        grants_consumed=grants_consumed,
        new_balance=total,
        main_balance=main_bal,
        bonus_balance=bonus_bal,
    )
    return result


def refund_deduction(chat_id, deduction):
    """Undo a deduction from ``update_user_balance_detailed`` exactly.

    Restores ``main_used`` to the main wallet and each consumed grant
    to its original expiry/days (topping up the surviving grant when
    it was only partly spent, recreating it when fully spent) under
    the same global + per-user locks. Bonus therefore comes back as
    expiring bonus, never as permanent main-wallet money.

    Returns ``{"ok": True, "main_refunded", "bonus_refunded",
    "grants_restored", "new_balance", "main_balance",
    "bonus_balance"}``. Raises ``RuntimeError("wallet_unavailable")``
    on lock/KV/persistence failure and ``ValueError`` for a malformed
    deduction record. NOT idempotent — call once per deduction.
    """
    uid = str(chat_id)
    if not isinstance(deduction, dict):
        raise ValueError("deduction must be the dict from "
                         "update_user_balance_detailed")
    try:
        main_used = int(deduction.get("main_used") or 0)
        bonus_used = int(deduction.get("bonus_used") or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("deduction main_used/bonus_used must be ints") from exc
    grants_consumed = deduction.get("grants_consumed") or []
    if main_used < 0 or bonus_used < 0:
        raise ValueError("deduction amounts must be >= 0")
    if bonus_used > 0 and not grants_consumed:
        # Without the per-grant record the bonus cannot be restored
        # exactly; refuse rather than convert it to main money.
        raise ValueError("deduction is missing grants_consumed")
    grants_total = 0
    for entry in grants_consumed:
        if not isinstance(entry, dict) or not entry.get("expire_at"):
            raise ValueError("grants_consumed entries need expire_at")
        try:
            amount = int(entry.get("amount") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("grants_consumed amount must be an int") from exc
        if amount <= 0:
            raise ValueError("grants_consumed amount must be > 0")
        grants_total += amount
    if grants_consumed and grants_total != bonus_used:
        raise ValueError("grants_consumed does not sum to bonus_used")

    with _wallet_locks(uid):
        clear_kv_cache("user_wallets_data")
        clear_kv_cache("user_expiring_credits")
        wallets = load_all_wallets()
        expiring_data = load_expiring_credits()
        _credits_snapshot = copy.deepcopy(expiring_data)
        user_grants = expiring_data.get(uid, [])

        for entry in grants_consumed:
            amount = int(entry["amount"])
            grant_amount = int(entry.get("grant_amount") or amount)
            # Top up a surviving grant from the same original grant
            # (same expiry/days/size, room left) when one exists.
            target = None
            for g in user_grants:
                if (g.get("expire_at") == entry.get("expire_at")
                        and int(g.get("days", 1) or 1) == int(entry.get("days", 1) or 1)
                        and int(g.get("amount", 0) or 0) == grant_amount
                        and int(g.get("remaining", 0)) + amount <= grant_amount):
                    target = g
                    break
            if target is not None:
                target["remaining"] = int(target.get("remaining", 0)) + amount
            else:
                user_grants.append({
                    "amount": grant_amount,
                    "remaining": amount,
                    "days": int(entry.get("days", 1) or 1),
                    "expire_at": entry.get("expire_at"),
                    "expire_disp": entry.get("expire_disp", ""),
                })
        if grants_consumed:
            expiring_data[uid] = user_grants
            if not _save_expiring_credits(expiring_data):
                raise RuntimeError("wallet_unavailable")
        if main_used > 0:
            wallets[uid] = int(wallets.get(uid, 0)) + main_used
            if not _save_wallets(wallets):
                if grants_consumed:
                    _rollback_blob(_save_expiring_credits,
                                   _credits_snapshot)
                raise RuntimeError("wallet_unavailable")

        main_bal, bonus_bal, total = _balance_snapshot(
            uid, wallets, expiring_data)
        return {
            "ok": True,
            "main_refunded": main_used,
            "bonus_refunded": bonus_used,
            "grants_restored": len(grants_consumed),
            "new_balance": total,
            "main_balance": main_bal,
            "bonus_balance": bonus_bal,
        }


def add_expiring_bonus_to_wallet(chat_id, amount, validity_days):
    uid = str(chat_id)
    now = myanmar_now()
    exp_dt = now + timedelta(days=validity_days)
    grant = {
        "amount": int(amount),
        "remaining": int(amount),
        "days": int(validity_days),
        "expire_at": exp_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "expire_disp": exp_dt.strftime("%d.%m.%Y")
    }
    with _wallet_locks(uid):
        clear_kv_cache("user_expiring_credits")
        expiring_data = load_expiring_credits()
        expiring_data.setdefault(uid, []).append(grant)
        if not _save_expiring_credits(expiring_data):
            raise RuntimeError("wallet_unavailable")
        try:
            save_claimed_redeem_user(chat_id)
        except Exception as e:
            # The grant is saved; a claimed-list failure must not make
            # the caller retry and double-grant. The strict load inside
            # already prevented overwriting the list with an empty one.
            print("save_claimed_redeem_user Error:", e)
    return get_user_balance(chat_id), grant["expire_disp"]


def admin_deduct_specific_funds(target_chat_id, amount_to_deduct, deduct_type="all"):
    uid = str(target_chat_id)
    needed = int(amount_to_deduct)
    deducted = 0

    with _wallet_locks(uid):
        clear_kv_cache("user_wallets_data")
        clear_kv_cache("user_expiring_credits")

        if deduct_type in ["bonus", "all"]:
            expiring_data = load_expiring_credits()
            user_grants = expiring_data.get(uid, [])
            bonus_deducted = 0
            for g in user_grants:
                if needed <= 0:
                    break
                rem = int(g.get("remaining", 0))
                take = min(rem, needed)
                if take <= 0:
                    continue
                g["remaining"] = rem - take
                needed -= take
                bonus_deducted += take
            deducted += bonus_deducted
            kept = [g for g in user_grants if int(g.get("remaining", 0)) > 0]
            if bonus_deducted > 0 or len(kept) != len(user_grants):
                expiring_data[uid] = kept
                if not _save_expiring_credits(expiring_data):
                    raise RuntimeError("wallet_unavailable")

        if deduct_type in ["main", "all"]:
            if deduct_type == "main":
                needed = int(amount_to_deduct)
            if needed > 0:
                wallets = load_all_wallets()
                curr_main = int(wallets.get(uid, 0))
                to_sub = min(curr_main, needed)
                if to_sub > 0:
                    wallets[uid] = curr_main - to_sub
                    if not _save_wallets(wallets):
                        raise RuntimeError("wallet_unavailable")
                    deducted += to_sub

    m_bal, b_bal, f_total = get_user_balance_breakdown(uid)
    return deducted, m_bal, b_bal, f_total
