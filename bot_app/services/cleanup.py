"""Safe cleanup of useless old key records (owner 2026-12-23).

Deletes ONLY, after writing a backup first:

1. Phantom registry mirror rows — ``key_id`` ``sale_*`` / ``ord_*``
   with no real access URL. These mirror ``sales_history`` /
   ``orders_data`` (which are NEVER touched: sales accounting, revenue
   reports, stock and order-id uniqueness all read those stores
   directly). Nothing needs the mirror: key lookups, search, History
   and Bulk Move already exclude phantom rows.
2. Stale registry rows — non-phantom rows whose key is not live on
   its (successfully probed) server and whose password is not live
   on any probed server. A row on an unprobed/unreachable server is
   always kept (fail closed). Live keys are never deleted — this
   module only removes database records, never Outline keys.
3. Expired/gone purchase records — ``purchase_record_is_gone``
   (expiry >1 day past) or proven absent from its probed server
   (record at least a day old, password not live anywhere probed).
   Unknown-expiry records with a real key are kept unless the server
   probe proves the key gone.

Safety contract:
- Dry-run by default in spirit: callers must pass ``dry_run=False``
  to delete; the report carries counts either way.
- Backup first: the exact rows/records about to be removed are
  written to KV ``key_cleanup_backup_latest`` (single rolling copy,
  overwritten each run so backups do not pile up; local file mirror
  in dev). If the backup write fails in production, NOTHING is
  deleted.
- Deletion re-loads each blob and removes only entries still
  byte-identical to the planned snapshot, so a key bought/renewed/
  moved between planning and deletion is never removed.
- ``sales_history`` and ``orders_data`` are read only for the
  report count and are never written here.
"""

import json

from bot_app.services.orders import (_parse_record_date,
                                     load_all_user_history,
                                     load_sales_history,
                                     purchase_record_is_gone)
from bot_app.services.registry import (_registry_lock,
                                       is_phantom_registry_entry,
                                       load_persistent_keys)
from bot_app.storage.kv import clear_kv_cache, kv_configured, redis_set
from bot_app.storage.paths import (CLEANUP_BACKUP_FILE,
                                   PERSISTENT_KEYS_FILE, USER_HISTORY_FILE)
from bot_app.timeutil import myanmar_now, myanmar_today
from bot_app.utils import parse_ss_key

BACKUP_KV_KEY = "key_cleanup_backup_latest"


def _is_phantom_mirror(entry):
    """sale_*/ord_* mirror row with no real key URL (safe to delete).

    A sale_/ord_ row that somehow carries a real ss:// URL is kept —
    it might be the only record of a real key.
    """
    if not isinstance(entry, dict):
        return False
    key_id = str(entry.get("key_id") or "")
    if not (key_id.startswith("sale_") or key_id.startswith("ord_")):
        return False
    return str(entry.get("access_url") or "").strip() in ("", "N/A")


def _live_maps(live_by_server):
    """(live key ids per server, live passwords per server, all passwords)."""
    live_ids, live_pw, all_pw = {}, {}, set()
    for sid, keys in (live_by_server or {}).items():
        ids, pws = set(), set()
        for k in keys or []:
            if not isinstance(k, dict):
                continue
            if k.get("id") is not None:
                ids.add(str(k["id"]))
            parsed = parse_ss_key(str(k.get("accessUrl") or ""))
            if parsed:
                pws.add(parsed["password"])
        live_ids[str(sid)] = ids
        live_pw[str(sid)] = pws
        all_pw |= pws
    return live_ids, live_pw, all_pw


def plan_cleanup(today=None, live_by_server=None, configured_ids=None,
                 registry=None, history=None):
    """Compute what WOULD be deleted. Pure read; no writes.

    ``live_by_server`` maps server id -> live accessKeys for servers
    whose probe SUCCEEDED; a configured server missing from it was
    unreachable and its rows are all kept. When omitted, every
    configured server is probed fresh (force=True).
    """
    today = today or myanmar_today()
    if live_by_server is None:
        from bot_app.services.outline import (get_configured_servers,
                                              get_live_keys_by_server)
        live_by_server = get_live_keys_by_server(force=True) or {}
        if configured_ids is None:
            configured_ids = [str(s.get("id"))
                              for s in get_configured_servers()]
    live_ids, live_pw, all_pw = _live_maps(live_by_server)
    probed = set(live_ids.keys())
    unprobed = [sid for sid in (configured_ids or []) if str(sid) not in probed]

    if registry is None:
        clear_kv_cache("persistent_keys_registry")
        registry = load_persistent_keys() or {}
    if history is None:
        clear_kv_cache("user_purchases_data")
        history = load_all_user_history() or {}

    phantom, stale = {}, {}
    for uid, entry in registry.items():
        if _is_phantom_mirror(entry):
            phantom[uid] = entry
            continue
        if is_phantom_registry_entry(entry):
            continue  # other phantom shapes: keep, never guess
        sid = str(entry.get("server") or "")
        if sid not in probed:
            continue  # server unreachable/unknown: fail closed
        if str(entry.get("key_id") or "") in live_ids[sid]:
            continue  # live key
        parsed = parse_ss_key(str(entry.get("access_url") or ""))
        if parsed and parsed["password"] in all_pw:
            continue  # live on another probed server (e.g. moved)
        stale[uid] = entry

    purchases_gone = {}
    purchases_total = 0
    for uid, records in history.items():
        for record in records or []:
            purchases_total += 1
            if not isinstance(record, dict):
                continue
            if purchase_record_is_gone(record, today=today):
                purchases_gone.setdefault(str(uid), []).append(record)
                continue
            # Server-deleted (expiry may still be future): only when
            # its server was probed, the record is at least a day old
            # (never a just-bought key), and the password is not live
            # on any probed server.
            sid = str(record.get("server") or "").strip()
            if sid not in probed:
                continue
            bought = _parse_record_date(record.get("timestamp"))
            if bought is None or bought >= today:
                continue
            parsed = parse_ss_key(str(record.get("vpn_key") or ""))
            if parsed and parsed["password"] not in all_pw:
                purchases_gone.setdefault(str(uid), []).append(record)

    return {
        "today": today,
        "registry": registry,
        "history": history,
        "phantom": phantom,
        "stale": stale,
        "purchases_gone": purchases_gone,
        "purchases_total": purchases_total,
        "servers_probed": sorted(probed),
        "servers_unprobed": sorted(str(s) for s in unprobed),
    }


def _report(plan, dry_run):
    phantom_n = len(plan["phantom"])
    stale_n = len(plan["stale"])
    purchases_n = sum(len(v) for v in plan["purchases_gone"].values())
    return {
        "dry_run": bool(dry_run),
        "registry_total": len(plan["registry"]),
        "phantom_mirrors": phantom_n,
        "stale_registry": stale_n,
        "registry_kept": len(plan["registry"]) - phantom_n - stale_n,
        "purchases_total": plan["purchases_total"],
        "purchases_gone": purchases_n,
        "purchases_kept": plan["purchases_total"] - purchases_n,
        "servers_probed": plan["servers_probed"],
        "servers_unprobed": plan["servers_unprobed"],
        # Sample identifiers only — never access URLs/passwords.
        "sample_registry_uids": sorted(
            list(plan["phantom"]) + list(plan["stale"]))[:10],
        "sample_purchase_order_ids": [
            str(r.get("order_id")) for records in
            plan["purchases_gone"].values() for r in records][:10],
        "backup_written": False,
        "registry_deleted": 0,
        "purchases_deleted": 0,
        "error": None,
    }


def _write_backup(plan):
    """Write the rolling backup of exactly what will be removed.

    Returns True only when the backup is safely stored. In
    production that means the KV write succeeded; in dev/tests the
    local file mirror is the store.
    """
    payload = {
        "created_at": myanmar_now().strftime("%Y-%m-%d %H:%M:%S"),
        "registry_removed": {**plan["phantom"], **plan["stale"]},
        "purchases_removed": plan["purchases_gone"],
    }
    if kv_configured():
        return redis_set(BACKUP_KV_KEY, payload) is True
    try:
        with open(CLEANUP_BACKUP_FILE, "w") as f:
            json.dump(payload, f)
        return True
    except Exception:
        return False


def _write_blob(kv_key, value, file_path):
    """Write a cleaned blob; True when stored (KV in prod, file in dev)."""
    if kv_configured():
        if redis_set(kv_key, value) is not True:
            return False
    try:
        with open(file_path, "w") as f:
            json.dump(value, f)
    except Exception:
        if not kv_configured():
            return False
    return True


def _delete_registry(plan):
    """Remove planned registry rows still identical to the snapshot."""
    planned = {**plan["phantom"], **plan["stale"]}
    if not planned:
        return 0, None
    with _registry_lock():
        clear_kv_cache("persistent_keys_registry")
        registry = load_persistent_keys() or {}
        removed = 0
        for uid, snapshot in planned.items():
            if registry.get(uid) == snapshot:
                del registry[uid]
                removed += 1
        if removed and not _write_blob("persistent_keys_registry",
                                       registry, PERSISTENT_KEYS_FILE):
            return 0, "registry_write_failed"
        return removed, None


def _delete_purchases(plan):
    """Remove planned purchase records still identical to the snapshot."""
    planned = plan["purchases_gone"]
    if not planned:
        return 0, None
    clear_kv_cache("user_purchases_data")
    history = load_all_user_history() or {}
    removed = 0
    for uid, snapshots in planned.items():
        records = history.get(uid) or []
        for snapshot in snapshots:
            for i, record in enumerate(records):
                if record == snapshot:
                    del records[i]
                    removed += 1
                    break
        if records:
            history[uid] = records
        else:
            history.pop(uid, None)
    if removed and not _write_blob("user_purchases_data", history,
                                   USER_HISTORY_FILE):
        return 0, "purchases_write_failed"
    return removed, None


def run_cleanup(dry_run=True, today=None, live_by_server=None,
                configured_ids=None, include_registry=True,
                include_purchases=True):
    """Plan, back up, then (unless dry_run) delete. Returns a report.

    ``sales_history`` / ``orders_data`` are never written; the sales
    count is included in the report as proof they were left alone.
    """
    plan = plan_cleanup(today=today, live_by_server=live_by_server,
                        configured_ids=configured_ids)
    if not include_registry:
        plan["phantom"], plan["stale"] = {}, {}
    if not include_purchases:
        plan["purchases_gone"] = {}
    report = _report(plan, dry_run)
    try:
        report["sales_records_untouched"] = len(load_sales_history() or [])
    except Exception:
        report["sales_records_untouched"] = None
    if dry_run:
        return report
    if not (plan["phantom"] or plan["stale"] or plan["purchases_gone"]):
        return report
    if not _write_backup(plan):
        report["error"] = "backup_failed_nothing_deleted"
        return report
    report["backup_written"] = True
    deleted, error = _delete_registry(plan)
    report["registry_deleted"] = deleted
    if error:
        report["error"] = error
        return report
    deleted, error = _delete_purchases(plan)
    report["purchases_deleted"] = deleted
    if error:
        report["error"] = error
    return report
