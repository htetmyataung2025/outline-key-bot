"""Sync speed: /api/app/purchases KV blobs are read in parallel.

get_user_combined_purchase_records loads four independent KV blobs
(user_purchases_data, sales_history, persistent_keys_registry,
key_orders). They must be fetched concurrently (one Supabase
round-trip each) and merged exactly as before.
"""
import threading

from bot_app.services import orders, registry

REC = {
    "order_id": "o1",
    "plan_name": "Starter Plan",
    "disp_gb": "25 GB",
    "months": 1,
    "price_str": "1,000 Ks",
    "server": "1",
    "expire_date": "20.01.2027",
    "vpn_key": "ss://aes-256-gcm:pw@host.example.com:443#n",
    "timestamp": "21/12/2026 (10:00 AM)",
}


def test_four_kv_loads_run_concurrently(monkeypatch):
    # Every loader blocks on a 4-party barrier: if the loads ran
    # sequentially the barrier would never trip and would time out.
    barrier = threading.Barrier(4, timeout=10)

    def gated(value):
        def loader():
            barrier.wait()
            return value
        return loader

    monkeypatch.setattr(orders, "load_all_user_history",
                        gated({"42": [dict(REC)]}))
    monkeypatch.setattr(orders, "load_sales_history", gated([]))
    monkeypatch.setattr(orders, "load_key_orders", gated({}))
    monkeypatch.setattr(registry, "load_persistent_keys", gated({}))

    records = orders.get_user_combined_purchase_records(42)
    assert [r["order_id"] for r in records] == ["o1"]


def test_parallel_merge_result_unchanged(monkeypatch):
    # Legacy sale + registry key still merge/dedupe as before.
    sale = {
        "chat_id": "42", "order_id": "s1", "server": "1",
        "plan_code": "starter", "plan_name": "Starter Plan",
        "months": 1, "price": 1000, "timestamp": "2026-12-01 10:00:00",
    }
    reg = {
        "k1": {
            "chat_id": "42", "server": "1", "order_id": "s1",
            "name": "User (42) 20.01.2027",
            "access_url": "ss://aes-256-gcm:pw@host.example.com:443#n",
            "expire_date": "20.01.2027", "limit_bytes": 25_000_000_000,
            "key_id": "1",
        }
    }
    monkeypatch.setattr(orders, "load_all_user_history", lambda: {})
    monkeypatch.setattr(orders, "load_sales_history", lambda: [sale])
    monkeypatch.setattr(orders, "load_key_orders", lambda: {})
    monkeypatch.setattr(registry, "load_persistent_keys", lambda: reg)

    records = orders.get_user_combined_purchase_records(42)
    assert len(records) == 1
    assert records[0]["order_id"] == "s1"
    assert records[0]["vpn_key"].startswith("ss://")
