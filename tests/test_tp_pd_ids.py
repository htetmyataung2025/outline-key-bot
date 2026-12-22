"""Owner 2026-12-22 ID formats.

Top-Up ID = ``TP-`` + transaction last 7 digits (random ``TP-``
fallback when OCR read no reference, ``-2`` suffix on collision).
Plan purchase order ID = ``PD-`` + 6 random alphanumerics.
"""

import re

from bot_app.services.ids import plan_order_id, topup_id_candidate, unique_topup_id
from bot_app.services.slips import generate_unique_slip_id, load_all_slips, record_slip


def test_topup_candidate_last7():
    assert topup_id_candidate("01004334001975753480") == "TP-5753480"
    assert topup_id_candidate("", "1234567") == "TP-1234567"
    # A last-6 tail alone cannot make a last-7 ID.
    assert topup_id_candidate("", "753480") is None
    assert topup_id_candidate("", "") is None


def test_unique_topup_collision_suffix():
    taken = {"TP-1234567"}
    assert unique_topup_id(taken, tx_ref_full="01001234567") == "TP-1234567-2"
    taken.add("TP-1234567-2")
    assert unique_topup_id(taken, tx_ref_full="01001234567") == "TP-1234567-3"


def test_unique_topup_random_fallback():
    for _ in range(20):
        assert re.fullmatch(r"TP-[A-Z0-9]{7}", unique_topup_id(set()))


def test_plan_order_id_format_and_unique():
    assert re.fullmatch(r"PD-[A-Z0-9]{6}", plan_order_id(set()))
    taken = {plan_order_id(set()) for _ in range(50)}
    for _ in range(50):
        assert plan_order_id(taken) not in taken


def test_generate_unique_slip_id_tx_and_collision():
    assert generate_unique_slip_id(set(), tx_ref_full="01001234567") == "TP-1234567"
    assert generate_unique_slip_id(
        {"TP-1234567"}, tx_ref_full="01001234567") == "TP-1234567-2"
    assert re.fullmatch(r"TP-[A-Z0-9]{7}", generate_unique_slip_id(set()))


def test_record_slip_collision_suffix_other_customer(isolated_state):
    first = record_slip(slip_id="TP-1234567", chat_id=111, amount=3000,
                        extracted_tx_id="234567",
                        extracted_tx_ref="01001234567")
    assert first["id"] == "TP-1234567"
    # Different payment, same last 7 digits, another customer.
    second = record_slip(slip_id="TP-1234567", chat_id=222, amount=5000,
                         extracted_tx_id="234567",
                         extracted_tx_ref="99991234567")
    assert second["id"] == "TP-1234567-2"
    assert second.get("slip_id_changed") is True
    slips = load_all_slips()
    assert slips["TP-1234567"]["chat_id"] == "111"
    assert slips["TP-1234567-2"]["chat_id"] == "222"


def test_record_slip_mints_tp_from_tx(isolated_state):
    minted = record_slip(slip_id="", chat_id=111, amount=3000,
                         extracted_tx_id="234567",
                         extracted_tx_ref="01001234567")
    assert minted["id"] == "TP-1234567"


def test_approve_callback_parses_tp_id():
    # approve_topup_{chat}_{amount}_{id}: TP- IDs contain no underscore,
    # so the existing split("_")[4] parse keeps working, -2 included.
    for slip_id in ("TP-1234567", "TP-1234567-2", "TP-A3K9X2Q"):
        parts = f"approve_topup_111_3000_{slip_id}".split("_")
        assert parts[4] == slip_id


def test_all_plan_buy_paths_mint_pd(monkeypatch):
    import bot_app.routes_app as ra
    import bot_app.routes_user as ru
    from bot_app.handlers import shop
    from bot_app.services import lifecycle

    for module, fn in ((shop, shop._new_unique_order_id),
                       (ra, ra._unique_order_id),
                       (ru, ru._unique_order_id)):
        monkeypatch.setattr(module, "load_orders", lambda: {"PD-AAAAAA": {}})
        monkeypatch.setattr(module, "load_sales_history",
                            lambda: [{"order_id": "PD-BBBBBB"}])
        oid = fn()
        assert re.fullmatch(r"PD-[A-Z0-9]{6}", oid)
        assert oid not in ("PD-AAAAAA", "PD-BBBBBB")

    # Auto-renew order id (lifecycle) — same PD- format.
    import bot_app.services.orders as orders
    monkeypatch.setattr(orders, "load_orders", lambda: {})
    monkeypatch.setattr(orders, "load_sales_history", lambda: [])
    assert re.fullmatch(r"PD-[A-Z0-9]{6}", lifecycle._new_order_id())
