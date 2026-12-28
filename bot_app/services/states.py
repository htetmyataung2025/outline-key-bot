"""Transient per-user/per-admin state flags.

Redis (Upstash) is the source of truth in production. When Redis is not
configured — local polling dev, CI/tests, or a deployment missing the KV
env vars — every helper falls back to a ``/tmp`` JSON file so state still
survives between the separate Telegram updates that make up one flow
(e.g. picking a top-up amount, then uploading the slip photo). Without
this fallback the amount selection was lost and the slip defaulted to the
minimum 1,000 Ks.

TTL (audit 2026-12-28): every state now carries a timestamp and
expires. Previously none did — a forgotten "waiting for broadcast
text" flag meant the admin's next message days later was broadcast
to every customer; a stale top-up amount / deduct dialog / renew
choice likewise acted on a long-dead flow. Legacy stored values
without a timestamp are treated as expired. Setters serialise on a
per-state lock so concurrent updates cannot wipe each other's flag.
"""

import json
import os
import time

from bot_app.storage.kv import clear_kv_cache, redis_delete, redis_get, redis_set, redis_set_nx
from bot_app.storage.paths import (
    BROADCAST_STATE_FILE,
    CUSTOM_TOPUP_STATE_FILE,
    DEDUCT_STATE_FILE,
    MANUAL_DISPATCH_STATE_FILE,
    SLIP_GATE_STATE_FILE,
    REDEEM_STATE_FILE,
    RENEW_CHOICE_STATE_FILE,
    REPLACEMENT_STATE_FILE,
    SEARCH_STATE_FILE,
    TOPUP_STATE_FILE,
)

# Per-flow lifetimes: long enough for a human to finish the dialog,
# short enough that a forgotten flag can never fire later.
_TTL = {
    "admin_broadcast_state": 900,
    "admin_search_state": 900,
    "admin_deduct_state": 900,
    "admin_manual_dispatch_state": 1800,
    "user_custom_topup": 900,
    "user_redeem_state": 900,
    "user_replacement_state": 900,
    "user_renew_choice": 1800,
    "slip_gate_state": 3600,
    "user_topup_state": 6 * 3600,
}


def _load_states(redis_key, file_path):
    data = redis_get(redis_key)
    if data is not None:
        return data
    try:
        if os.path.exists(file_path):
            with open(file_path, "r") as f:
                return json.load(f)
    except Exception:
        pass
    return {}


def _save_states(redis_key, file_path, states):
    redis_set(redis_key, states)
    try:
        with open(file_path, "w") as f:
            json.dump(states, f)
    except Exception:
        pass


def _acquire_state_lock(redis_key):
    lock = None
    for _ in range(60):  # ~3 s wait, was ~1 s
        lock = redis_set_nx(f"state_lock:{redis_key}", 15)
        if lock is not False:
            break
        time.sleep(0.05)
    clear_kv_cache(redis_key)
    return lock


def _release_state_lock(redis_key, lock):
    if lock is True:
        redis_delete(f"state_lock:{redis_key}")


def _set_state(redis_key, file_path, chat_id, value):
    """Store ``value`` (None/False clears) with a timestamp, locked."""
    lock = _acquire_state_lock(redis_key)
    try:
        states = _load_states(redis_key, file_path)
        if not isinstance(states, dict):
            states = {}
        cid = str(chat_id)
        if value is None or value is False:
            if cid not in states:
                return
            states.pop(cid, None)
        else:
            states[cid] = {"_ts": int(time.time()), "_v": value}
        _save_states(redis_key, file_path, states)
    finally:
        _release_state_lock(redis_key, lock)


def _get_state(redis_key, file_path, chat_id, default=None):
    states = _load_states(redis_key, file_path)
    if not isinstance(states, dict):
        return default
    entry = states.get(str(chat_id))
    if not isinstance(entry, dict) or "_ts" not in entry:
        # Missing or legacy (pre-TTL) value: expired by definition.
        return default
    ts = entry.get("_ts")
    if not isinstance(ts, (int, float)) or \
            time.time() - ts > _TTL.get(redis_key, 900):
        _set_state(redis_key, file_path, chat_id, None)
        return default
    return entry.get("_v", default)


def set_admin_deduct_state(admin_id, state_dict=None):
    _set_state("admin_deduct_state", DEDUCT_STATE_FILE, admin_id, state_dict)


def get_admin_deduct_state(admin_id):
    return _get_state("admin_deduct_state", DEDUCT_STATE_FILE, admin_id)


# Slip-reject reason dialog state. Defined here as a module-level *_FILE
# constant (not in storage/paths.py) so the test suite's isolated_state
# sweep patches it like every other state file.
ADMIN_REJECT_STATE_FILE = os.path.join(os.path.dirname(DEDUCT_STATE_FILE), "admin_reject_state.json")

_REJECT_STATE_TTL_S = 600


def set_admin_reject_state(admin_id, state_dict=None):
    lock = _acquire_state_lock("admin_reject_state")
    try:
        states = _load_states("admin_reject_state", ADMIN_REJECT_STATE_FILE)
        cid = str(admin_id)
        if not state_dict and cid not in states:
            return
        if state_dict:
            state_dict = dict(state_dict)
            state_dict.setdefault("ts", int(time.time()))
            states[cid] = state_dict
        else:
            states.pop(cid, None)
        _save_states("admin_reject_state", ADMIN_REJECT_STATE_FILE, states)
    finally:
        _release_state_lock("admin_reject_state", lock)


def get_admin_reject_state(admin_id):
    states = _load_states("admin_reject_state", ADMIN_REJECT_STATE_FILE)
    state = states.get(str(admin_id))
    if isinstance(state, dict):
        ts = state.get("ts")
        # Legacy states without ts and stale states expire: a forgotten
        # reject dialog must never reject a later unrelated message.
        if not isinstance(ts, (int, float)) or time.time() - ts > _REJECT_STATE_TTL_S:
            set_admin_reject_state(admin_id, None)
            return None
    return state


def set_topup_state(chat_id, amount):
    _set_state("user_topup_state", TOPUP_STATE_FILE, chat_id, amount)


def get_topup_state(chat_id):
    return _get_state("user_topup_state", TOPUP_STATE_FILE, chat_id)


def set_custom_topup_state(chat_id, is_waiting=True):
    _set_state("user_custom_topup", CUSTOM_TOPUP_STATE_FILE, chat_id,
               True if is_waiting else None)


def get_custom_topup_state(chat_id):
    return bool(_get_state("user_custom_topup", CUSTOM_TOPUP_STATE_FILE,
                           chat_id, False))


def set_renew_choice_state(chat_id, data_dict=None):
    _set_state("user_renew_choice", RENEW_CHOICE_STATE_FILE, chat_id,
               data_dict)


def get_renew_choice_state(chat_id):
    return _get_state("user_renew_choice", RENEW_CHOICE_STATE_FILE, chat_id)


def set_broadcast_state(chat_id, is_waiting=True):
    _set_state("admin_broadcast_state", BROADCAST_STATE_FILE, chat_id,
               True if is_waiting else None)


def get_broadcast_state(chat_id):
    return bool(_get_state("admin_broadcast_state", BROADCAST_STATE_FILE,
                           chat_id, False))


def set_manual_dispatch_state(admin_id, order_info_dict=None):
    _set_state("admin_manual_dispatch_state", MANUAL_DISPATCH_STATE_FILE,
               admin_id, order_info_dict)


def get_manual_dispatch_state(admin_id):
    return _get_state("admin_manual_dispatch_state",
                      MANUAL_DISPATCH_STATE_FILE, admin_id)


def set_slip_gate_state(chat_id, gate_dict=None):
    """Bot Update #21: park a bounced slip photo (file_id + intake facts)
    so the customer's "this IS a real slip" button can forward it to the
    admin queue without re-uploading."""
    _set_state("slip_gate_state", SLIP_GATE_STATE_FILE, chat_id, gate_dict)


def get_slip_gate_state(chat_id):
    return _get_state("slip_gate_state", SLIP_GATE_STATE_FILE, chat_id)


def set_search_state(chat_id, is_searching=True):
    _set_state("admin_search_state", SEARCH_STATE_FILE, chat_id,
               True if is_searching else None)


def get_search_state(chat_id):
    return bool(_get_state("admin_search_state", SEARCH_STATE_FILE,
                           chat_id, False))


def set_redeem_state(chat_id, is_waiting=True):
    _set_state("user_redeem_state", REDEEM_STATE_FILE, chat_id,
               True if is_waiting else None)


def get_redeem_state(chat_id):
    return bool(_get_state("user_redeem_state", REDEEM_STATE_FILE,
                           chat_id, False))


def set_replacement_state(chat_id, is_waiting=True):
    _set_state("user_replacement_state", REPLACEMENT_STATE_FILE, chat_id,
               True if is_waiting else None)


def get_replacement_state(chat_id):
    return bool(_get_state("user_replacement_state", REPLACEMENT_STATE_FILE,
                           chat_id, False))


def clear_all_states(chat_id):
    set_search_state(chat_id, False)
    set_redeem_state(chat_id, False)
    set_replacement_state(chat_id, False)
    set_broadcast_state(chat_id, False)
    set_manual_dispatch_state(chat_id, None)
    set_topup_state(chat_id, None)
    set_custom_topup_state(chat_id, False)
    set_admin_deduct_state(chat_id, None)
    set_renew_choice_state(chat_id, None)
    set_admin_reject_state(chat_id, None)
