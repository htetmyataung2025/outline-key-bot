"""Owner 2026-12-23: clean useless old key records, safely.

Phantom sale_/ord_ registry mirrors + stale registry rows + gone
purchase records are deleted only after a backup; live keys, rows on
unreachable servers, unknown-expiry records and sales accounting
are never touched. Dry-run deletes nothing.
"""
import json
from datetime import date

from bot_app.services import cleanup, orders, registry as reg
from bot_app.storage.kv import clear_kv_cache

TODAY = date(2026, 12, 23)


def _url(pw, host="sg.example.com"):
    return f"ss://aes-256-gcm:{pw}@{host}:443#k"


def _entry(server, key_id, url, **kw):
    e = {"server": server, "key_id": key_id, "name": kw.pop("name", "Cust"),
         "access_url": url, "limit_bytes": None,
         "expire_date": kw.pop("expire_date", "20.01.2027"),
         "order_id": "N/A", "chat_id": "111"}
    e.update(kw)
    return e


def _seed(isolated_state, registry, history, sales=None):
    clear_kv_cache()
    with open(reg.PERSISTENT_KEYS_FILE, "w") as f:
        json.dump(registry, f)
    with open(orders.USER_HISTORY_FILE, "w") as f:
        json.dump(history, f)
    with open(orders.SALES_FILE, "w") as f:
        json.dump(sales or [], f)
    clear_kv_cache()


def _registry():
    return {
        # phantom mirrors -> delete
        "1_sale_60": _entry("1", "sale_60", "N/A"),
        "2_ord_AB12": _entry("2", "ord_AB12", "N/A"),
        "?_ord_X": _entry("?", "ord_X", "N/A"),
        # phantom id but real, still-live URL -> keep
        "1_sale_61": _entry("1", "sale_61", _url("movedpw")),
        # live on server 1 -> keep
        "1_5": _entry("1", "5", _url("livepw")),
        # stale: server 1 probed, id absent, password nowhere -> delete
        "1_6": _entry("1", "6", _url("gonepw")),
        # password live on server 2 (moved) -> keep
        "1_7": _entry("1", "7", _url("movedpw")),
        # server 9 not probed (unreachable) -> keep, fail closed
        "9_8": _entry("9", "8", _url("unknownpw")),
    }


def _history():
    base = {"plan_name": "Starter Plan", "disp_gb": "25 GB", "months": 1,
            "price_str": "1,000 Ks", "server": "1"}
    return {"111": [
        # expired >1 day -> delete
        {**base, "order_id": "PD-EXP", "expire_date": "01.11.2026",
         "vpn_key": _url("expw"), "timestamp": "02/10/2026 (10:00 AM)"},
        # future expiry but manually deleted on probed server -> delete
        {**base, "order_id": "PD-DEL", "expire_date": "20.01.2027",
         "vpn_key": _url("delpw"), "timestamp": "21/12/2026 (10:00 AM)"},
        # active + live -> keep
        {**base, "order_id": "PD-LIVE", "expire_date": "20.01.2027",
         "vpn_key": _url("livepw"), "timestamp": "21/12/2026 (10:00 AM)"},
        # unknown expiry, key absent on probed server, old -> delete
        {**base, "order_id": "PD-UNK", "expire_date": "မသိရှိပါ",
         "vpn_key": _url("unkpw"), "timestamp": "01/11/2026 (10:00 AM)"},
        # just bought today, not in probe yet -> keep
        {**base, "order_id": "PD-NEW", "expire_date": "22.01.2027",
         "vpn_key": _url("newpw"), "timestamp": "23/12/2026 (10:00 AM)"},
        # server not probed -> keep
        {**base, "order_id": "PD-S9", "expire_date": "20.01.2027",
         "server": "9", "vpn_key": _url("s9pw"),
         "timestamp": "21/12/2026 (10:00 AM)"},
    ]}


LIVE = {
    "1": [{"id": "5", "accessUrl": _url("livepw")}],
    "2": [{"id": "3", "accessUrl": _url("movedpw", "sg2.example.com")}],
}
SALES = [{"chat_id": "111", "price": 1000, "order_id": "PD-EXP",
          "date": "2026-10-02", "server": "1", "plan_name": "Starter Plan"}]


def test_dry_run_counts_and_deletes_nothing(isolated_state):
    _seed(isolated_state, _registry(), _history(), SALES)
    report = cleanup.run_cleanup(dry_run=True, today=TODAY,
                                 live_by_server=LIVE,
                                 configured_ids=["1", "2", "9"])
    assert report["phantom_mirrors"] == 3
    assert report["stale_registry"] == 1
    assert report["registry_kept"] == 4
    assert report["purchases_gone"] == 3
    assert report["purchases_kept"] == 3
    assert report["servers_unprobed"] == ["9"]
    assert report["sales_records_untouched"] == 1
    assert report["backup_written"] is False
    # nothing deleted, no backup file
    assert len(reg.load_persistent_keys()) == 8
    assert len(orders.load_all_user_history()["111"]) == 6
    import os
    assert not os.path.exists(cleanup.CLEANUP_BACKUP_FILE)


def test_execute_deletes_only_useless_and_backs_up_first(isolated_state):
    _seed(isolated_state, _registry(), _history(), SALES)
    report = cleanup.run_cleanup(dry_run=False, today=TODAY,
                                 live_by_server=LIVE,
                                 configured_ids=["1", "2", "9"])
    assert report["error"] is None
    assert report["backup_written"] is True
    assert report["registry_deleted"] == 4
    assert report["purchases_deleted"] == 3

    after = reg.load_persistent_keys()
    assert set(after) == {"1_sale_61", "1_5", "1_7", "9_8"}
    kept = [r["order_id"] for r in orders.load_all_user_history()["111"]]
    assert kept == ["PD-LIVE", "PD-NEW", "PD-S9"]
    # sales accounting untouched
    assert orders.load_sales_history() == SALES

    with open(cleanup.CLEANUP_BACKUP_FILE) as f:
        backup = json.load(f)
    assert set(backup["registry_removed"]) == {
        "1_sale_60", "2_ord_AB12", "?_ord_X", "1_6"}
    removed_orders = [r["order_id"]
                      for r in backup["purchases_removed"]["111"]]
    assert removed_orders == ["PD-EXP", "PD-DEL", "PD-UNK"]


def test_backup_failure_deletes_nothing(isolated_state, monkeypatch):
    _seed(isolated_state, _registry(), _history(), SALES)
    # Production-like: KV configured but the backup write fails.
    monkeypatch.setattr(cleanup, "kv_configured", lambda: True)
    monkeypatch.setattr(cleanup, "redis_set", lambda k, v: False)
    report = cleanup.run_cleanup(dry_run=False, today=TODAY,
                                 live_by_server=LIVE,
                                 configured_ids=["1", "2", "9"])
    assert report["error"] == "backup_failed_nothing_deleted"
    assert report["registry_deleted"] == 0
    assert report["purchases_deleted"] == 0
    assert len(reg.load_persistent_keys()) == 8
    assert len(orders.load_all_user_history()["111"]) == 6


def test_changed_entry_survives_deletion(isolated_state):
    _seed(isolated_state, _registry(), _history(), SALES)
    plan = cleanup.plan_cleanup(today=TODAY, live_by_server=LIVE,
                                configured_ids=["1", "2", "9"])
    # The stale row is renewed/recreated after planning.
    registry = reg.load_persistent_keys()
    registry["1_6"] = _entry("1", "6", _url("gonepw"),
                             expire_date="20.02.2027")
    with open(reg.PERSISTENT_KEYS_FILE, "w") as f:
        json.dump(registry, f)
    clear_kv_cache()
    deleted, error = cleanup._delete_registry(plan)
    assert error is None
    assert "1_6" in reg.load_persistent_keys()  # changed -> kept
    assert deleted == 3  # only the phantoms


def test_parse_ss_key_shared_and_orders_cleanup_server_gone(isolated_state,
                                                            monkeypatch):
    # Regression: orders cleanup imported parse_ss_key from utils,
    # where it did not exist, so server-deleted purge silently
    # fail-opened. It lives in utils now; routes_app re-exports it.
    from bot_app.utils import parse_ss_key
    import bot_app.routes_app as ra
    assert ra.parse_ss_key is parse_ss_key
    assert parse_ss_key(_url("pw"))["password"] == "pw"
    assert parse_ss_key("N/A") is None

    history = {"111": [
        {"order_id": "PD-DEL", "expire_date": "20.01.2027",
         "vpn_key": _url("delpw"), "disp_gb": "25 GB", "months": 1,
         "server": "1", "timestamp": "21/12/2026 (10:00 AM)"},
        {"order_id": "PD-LIVE", "expire_date": "20.01.2027",
         "vpn_key": _url("livepw"), "disp_gb": "25 GB", "months": 1,
         "server": "1", "timestamp": "21/12/2026 (10:00 AM)"},
    ]}
    _seed(isolated_state, {}, history, SALES)
    monkeypatch.setattr(
        "bot_app.services.outline.get_live_keys_by_server",
        lambda force=False: {"1": [{"id": "5",
                                    "accessUrl": _url("livepw")}]})
    monkeypatch.setattr(
        "bot_app.services.outline.get_configured_servers",
        lambda: [{"id": "1", "api_url": "https://x"}])
    removed = orders.cleanup_expired_purchase_records(today=TODAY)
    assert removed == 1
    kept = [r["order_id"] for r in orders.load_all_user_history()["111"]]
    assert kept == ["PD-LIVE"]


def test_legacy_mirrors_are_not_regenerated(isolated_state):
    _seed(isolated_state, {}, {}, SALES)
    orders.save_order("ORD1", {"chat_id": "555", "user_name": "NoSrv",
                               "date": "2026-01-01"})
    assert reg.sync_legacy_redis_data_to_registry() == 0
    assert reg.load_persistent_keys() == {}
    # Source stores still intact for accounting / order-id uniqueness.
    assert orders.load_sales_history() == SALES
    assert "ORD1" in orders.load_orders()


def test_nightly_cron_runs_full_cleanup(isolated_state, monkeypatch):
    from bot_app.services import notifier
    monkeypatch.setattr(notifier, "iter_configured_server_urls",
                        lambda: iter([]))
    seen = {}

    def fake_run_cleanup(dry_run, today):
        seen.update(dry_run=dry_run, today=today)
        return {"purchases_deleted": 2, "registry_deleted": 5}

    monkeypatch.setattr(cleanup, "run_cleanup", fake_run_cleanup)
    result = notifier.run_expiry_cron()
    assert seen["dry_run"] is False
    assert result["history_removed"] == 2
    assert result["cleanup"]["registry_deleted"] == 5
