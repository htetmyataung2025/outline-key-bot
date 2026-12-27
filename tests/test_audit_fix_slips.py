"""Regression tests for the Bot Update #31 audit fixes (slips + menu).

Findings covered: C2 (record_slip must not overwrite a decided slip;
Telegram intake resolves a taken tx-derived id to a unique one), C3
(review under a per-slip lock, wallet credited BEFORE the APPROVED
save, no 404 direct-credit fallback), M1 (OCR amounts are only trusted
inside a plausible band / known prices; balance lines excluded), M5
(duplicate detection by FULL transaction reference), H7 (admin deduct
shows the customer name and needs an explicit confirm), H10 (no
hard-coded expiry fallback in the replacement flow), M17 (shared
redeem-code claim under a per-code lock), H9 (lock-service-down fails
closed where the shared semantics apply).
"""

from types import SimpleNamespace

from bot_app.services.billing import get_user_balance, update_user_balance
from bot_app.services.ocr import (
    extract_slip_amount,
    extract_transaction_last6,
    extract_transaction_ref,
    resolve_slip_amount,
)
from bot_app.services.orders import load_redeem_codes, save_redeem_codes
from bot_app.services.slips import (
    get_slip_by_id,
    load_all_slips,
    pending_slips_for_agent,
    record_slip,
    review_slip,
)

ADMIN_ID = 111000111
ADMIN_ID_2 = 222000222
CUSTOMER_ID = 555444333


def _admin_callback(data, message_id=7, caption=None):
    return SimpleNamespace(
        id=f"cb-{message_id}",
        data=data,
        from_user=SimpleNamespace(id=ADMIN_ID, first_name="Admin", username="admin"),
        message=SimpleNamespace(chat=SimpleNamespace(id=ADMIN_ID), message_id=message_id, caption=caption),
    )


def _admin_message(text):
    return SimpleNamespace(
        text=text,
        chat=SimpleNamespace(id=ADMIN_ID),
        from_user=SimpleNamespace(id=ADMIN_ID, first_name="Admin", username="admin"),
    )


def _customer_message(text, chat_id=CUSTOMER_ID):
    return SimpleNamespace(
        text=text,
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=chat_id, first_name="Test", last_name="", username="tester"),
    )


def _photo_message(chat_id=CUSTOMER_ID):
    return SimpleNamespace(
        content_type="photo",
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=chat_id, first_name="Test", last_name="", username="tester"),
        photo=[SimpleNamespace(file_id="fid_small"), SimpleNamespace(file_id="fid_big")],
        caption=None,
    )


# ── C2: record_slip never overwrites a decided slip ───────────────────────

def test_c2_record_slip_refuses_to_overwrite_approved(isolated_state):
    record_slip(slip_id="#123456", chat_id=CUSTOMER_ID, amount=5000, username="@buyer_a")
    review_slip("#123456", "APPROVE", reviewed_by=ADMIN_ID)
    assert get_slip_by_id("#123456")["status"] == "APPROVED"

    returned = record_slip(slip_id="#123456", chat_id=999888777, amount=5000, username="@buyer_b")

    # ID collision with another customer: recorded under a fresh ID
    # (TP- random here, no tx ref), never overwriting the approved slip.
    assert returned.get("duplicate_of_existing") is None
    assert returned["id"] != "#123456"
    assert returned.get("slip_id_changed") is True
    stored = get_slip_by_id("#123456")
    assert stored["status"] == "APPROVED"  # unchanged
    assert stored["chat_id"] == str(CUSTOMER_ID)  # still buyer A's record
    assert "duplicate_of_existing" not in stored  # flag lives on the return only
    assert len(load_all_slips()) == 2


def test_c2_record_slip_still_overwrites_pending(isolated_state):
    record_slip(slip_id="#123456", chat_id=CUSTOMER_ID, amount=5000)
    returned = record_slip(slip_id="#123456", chat_id=CUSTOMER_ID, amount=7000)
    assert returned.get("duplicate_of_existing") is None
    assert get_slip_by_id("#123456")["amount"] == 7000
    assert get_slip_by_id("#123456")["status"] == "PENDING"


def test_c2_telegram_intake_uniquifies_taken_tx_id(mock_bot, isolated_state, monkeypatch):
    from bot_app.handlers import topup
    from bot_app.services.states import set_topup_state

    # Buyer A's slip #777001 is already APPROVED.
    record_slip(slip_id="#777001", chat_id=111222333, amount=2000, username="@buyer_a")
    review_slip("#777001", "APPROVE", reviewed_by=ADMIN_ID)

    # Buyer B re-uses the same slip photo (same tx last-6).
    monkeypatch.setattr(
        topup, "extract_slip_facts_full",
        lambda file_path=None: {"topup_id": '#777001', "tx_ref": '777001', "tx_ref_full": '777001234567', "ocr_amount": 2000, "probable": True, "ocr_receiver_ok": False, "ocr_datetime": None, "ocr_brand": ""},
    )
    set_topup_state(CUSTOMER_ID, 2000)
    topup.handle_photo_messages(_photo_message())

    slips = load_all_slips()
    assert len(slips) == 2
    original = get_slip_by_id("#777001")
    assert original["status"] == "APPROVED"
    assert original["chat_id"] == "111222333"
    mine = [s for s in slips.values() if s.get("chat_id") == str(CUSTOMER_ID)]
    assert len(mine) == 1
    assert mine[0]["id"] == "TP-1234567"  # TP- + tx last 7


def test_c2_finalize_reports_already_processed_when_record_refuses(mock_bot, isolated_state, monkeypatch):
    from bot_app.handlers import topup

    # Simulate the race backstop: the store refuses the record even
    # though the unique-id check passed a moment earlier.
    def _refuse(**kwargs):
        return {"id": kwargs["slip_id"], "duplicate_of_existing": True}

    monkeypatch.setattr(topup, "record_slip", _refuse)
    topup._finalize_topup_slip(
        CUSTOMER_ID, "Test", "@tester", 2000,
        "#777001", "777001", "777001234567", 2000, "fid_big",
    )
    assert load_all_slips() == {}
    replies = [t for _, t in mock_bot.calls["send_message"]]
    assert any("အရင် စစ်ဆေးပြီးသား" in t for t in replies)


# ── C3: review under lock, credit before APPROVED, no 404 fallback ───────

def test_c3_approve_credits_wallet_and_marks_approved(mock_bot, isolated_state):
    record_slip(slip_id="C3-OK", chat_id=CUSTOMER_ID, amount=7000)
    result = review_slip("C3-OK", "APPROVE", reviewed_by=ADMIN_ID)
    assert result["success"] is True
    assert result["new_balance"] == 7000
    assert get_slip_by_id("C3-OK")["status"] == "APPROVED"
    assert get_user_balance(CUSTOMER_ID) == 7000


def test_c3_wallet_failure_leaves_slip_pending(mock_bot, isolated_state, monkeypatch):
    import bot_app.services.slips as slips_mod

    record_slip(slip_id="C3-FAIL", chat_id=CUSTOMER_ID, amount=7000)

    def _boom(chat_id, amount):
        raise RuntimeError("wallet_unavailable")

    monkeypatch.setattr(slips_mod, "update_user_balance", _boom)
    result = review_slip("C3-FAIL", "APPROVE", reviewed_by=ADMIN_ID)

    assert result["success"] is False
    assert result["error"] == "wallet_unavailable"
    assert result["code"] == 503
    assert get_slip_by_id("C3-FAIL")["status"] == "PENDING"
    assert get_user_balance(CUSTOMER_ID) == 0


def test_c3_reject_still_works_and_never_credits(mock_bot, isolated_state):
    record_slip(slip_id="C3-REJ", chat_id=CUSTOMER_ID, amount=7000)
    result = review_slip("C3-REJ", "REJECT", reviewed_by=ADMIN_ID, reason="fake")
    assert result["success"] is True
    assert result["action"] == "REJECTED"
    assert get_slip_by_id("C3-REJ")["status"] == "REJECTED"
    assert get_user_balance(CUSTOMER_ID) == 0


def test_c3_telegram_approve_of_missing_slip_credits_nothing(mock_bot, isolated_state):
    from bot_app.handlers.topup import handle_approve_topup

    handle_approve_topup(_admin_callback("approve_topup_555444333_5000_NOPE123", caption="slip"))

    assert get_user_balance(CUSTOMER_ID) == 0
    admin_msgs = [m[1] for m in mock_bot.calls["send_message"] if str(m[0]) == str(ADMIN_ID)]
    assert any("approve မရပါ" in m for m in admin_msgs)


# ── H9: lock semantics on the review lock ──────────────────────────────────

def test_h9_review_lock_held_returns_409(mock_bot, isolated_state, monkeypatch):
    import bot_app.services.slips as slips_mod

    record_slip(slip_id="H9-BUSY", chat_id=CUSTOMER_ID, amount=1000)
    monkeypatch.setattr(slips_mod, "redis_set_nx", lambda key, ttl: False)
    result = review_slip("H9-BUSY", "APPROVE", reviewed_by=ADMIN_ID)
    assert result == {"success": False, "error": "review_in_progress", "code": 409}
    assert get_slip_by_id("H9-BUSY")["status"] == "PENDING"
    assert get_user_balance(CUSTOMER_ID) == 0


def test_h9_review_lock_service_down_fails_closed(mock_bot, isolated_state, monkeypatch):
    import bot_app.services.slips as slips_mod

    record_slip(slip_id="H9-DOWN", chat_id=CUSTOMER_ID, amount=1000)
    monkeypatch.setattr(slips_mod, "redis_set_nx", lambda key, ttl: None)
    monkeypatch.setattr(slips_mod, "kv_configured", lambda: True)
    result = review_slip("H9-DOWN", "APPROVE", reviewed_by=ADMIN_ID)
    assert result == {"success": False, "error": "service_unavailable", "code": 503}
    assert get_slip_by_id("H9-DOWN")["status"] == "PENDING"
    assert get_user_balance(CUSTOMER_ID) == 0


def test_h9_review_lock_released_after_success(mock_bot, isolated_state, monkeypatch):
    import bot_app.services.slips as slips_mod

    record_slip(slip_id="H9-REL", chat_id=CUSTOMER_ID, amount=1000)
    deleted = []
    monkeypatch.setattr(slips_mod, "redis_set_nx", lambda key, ttl: True)
    monkeypatch.setattr(slips_mod, "redis_delete", lambda key: deleted.append(key))
    result = review_slip("H9-REL", "APPROVE", reviewed_by=ADMIN_ID)
    assert result["success"] is True
    assert deleted == ["slip_review_lock:H9-REL"]


# ── M1: OCR amounts are only trusted when plausible ────────────────────────

def test_m1_balance_line_is_not_the_transfer_amount():
    assert extract_slip_amount("KBZ Pay\nAvailable Balance: 50,000 Ks\n") is None
    assert extract_slip_amount("Balance 50,000 Ks\nPayment Successful\n") is None


def test_m1_implausible_ocr_amount_keeps_selection():
    # A balance/fee line misread as the transfer: selection stands.
    assert resolve_slip_amount(1000, 50000) == (1000, "selected")
    assert resolve_slip_amount(1000, 500) == (1000, "selected")
    assert resolve_slip_amount(2000, 90000) == (2000, "selected")


def test_m1_plausible_ocr_amounts_still_win():
    assert resolve_slip_amount(1000, 5000) == (5000, "ocr")  # known plan price
    assert resolve_slip_amount(2000, 10000) == (10000, "ocr")  # known plan price
    assert resolve_slip_amount(15000, 15000) == (15000, "ocr")  # exact match
    assert resolve_slip_amount(15000, 16000) == (16000, "ocr")  # within ±10%


def test_m1_telegram_intake_flags_implausible_amount(mock_bot, isolated_state, monkeypatch):
    from bot_app.handlers import topup
    from bot_app.services.states import set_topup_state

    # Selected 1,000 Ks; OCR "reads" 50,000 Ks (a balance line).
    monkeypatch.setattr(
        topup, "extract_slip_facts_full",
        lambda file_path=None: {"topup_id": '#445566', "tx_ref": '445566', "tx_ref_full": '445566123456', "ocr_amount": 50000, "probable": True, "ocr_receiver_ok": False, "ocr_datetime": None, "ocr_brand": ""},
    )
    set_topup_state(CUSTOMER_ID, 1000)
    topup.handle_photo_messages(_photo_message())

    slip = next(iter(load_all_slips().values()))  # random unique id
    assert slip is not None
    assert slip["amount"] == 1000  # selection kept, NOT 50,000
    assert slip["ocr_amount"] == 50000
    assert "မကိုက်ညီပါ" in slip["admin_caption"]


# ── M5: duplicates counted by FULL reference ───────────────────────────────

def test_m5_extract_transaction_ref_returns_full_reference():
    text = "KBZ Pay\nTransaction ID: 01004342000400157230\nAmount: 4,000 Ks\n"
    assert extract_transaction_ref(text) == "01004342000400157230"
    assert extract_transaction_last6(text) == "157230"
    text2 = "Wave Money\nTransaction ID: 3261197032\nAmount: 5,000 Ks\n"
    assert extract_transaction_ref(text2) == "3261197032"
    assert extract_transaction_last6(text2) == "197032"


def test_m5_same_last6_different_refs_are_not_duplicates(isolated_state):
    record_slip(slip_id="M5-A", chat_id=CUSTOMER_ID, amount=5000,
                extracted_tx_id="123456", extracted_tx_ref="99123456")
    # Bot Update #33: a second same-amount pending slip from the same
    # customer is refused at intake, so the reachable same-customer
    # case carries a different amount.
    record_slip(slip_id="M5-B", chat_id=CUSTOMER_ID, amount=7000,
                extracted_tx_id="123456", extracted_tx_ref="88123456")
    pending = {s["id"]: s for s in pending_slips_for_agent()}
    assert pending["M5-A"]["tx_duplicate"] is False
    assert pending["M5-B"]["tx_duplicate"] is False


def test_m5_same_full_ref_is_a_duplicate(isolated_state):
    record_slip(slip_id="M5-C", chat_id=CUSTOMER_ID, amount=5000,
                extracted_tx_id="123456", extracted_tx_ref="99123456")
    record_slip(slip_id="M5-D", chat_id=999888777, amount=5000,
                extracted_tx_id="123456", extracted_tx_ref="99123456")
    pending = {s["id"]: s for s in pending_slips_for_agent()}
    assert pending["M5-C"]["tx_duplicate"] is True
    assert pending["M5-D"]["tx_duplicate"] is True
    assert pending["M5-D"]["extracted_tx_ref"] == "99123456"


def test_m5_old_records_without_full_ref_fall_back_to_last6(isolated_state):
    record_slip(slip_id="M5-E", chat_id=CUSTOMER_ID, amount=5000, extracted_tx_id="123456")
    record_slip(slip_id="M5-F", chat_id=999888777, amount=5000, extracted_tx_id="123456")
    pending = {s["id"]: s for s in pending_slips_for_agent()}
    assert pending["M5-E"]["tx_duplicate"] is True
    assert pending["M5-F"]["tx_duplicate"] is True


# ── H7: deduct shows the name and needs an explicit confirm ───────────────

def test_h7_deduct_step1_shows_customer_name(mock_bot, isolated_state):
    from bot_app.handlers.menu import handle_all_messages
    from bot_app.services.profiles import save_user_profile
    from bot_app.services.states import set_admin_deduct_state

    save_user_profile(chat_id=CUSTOMER_ID, username="buyer",
                      first_name="Aung", last_name="Kyaw")
    update_user_balance(CUSTOMER_ID, 5000)
    set_admin_deduct_state(ADMIN_ID, {"type": "all", "step": "ask_user"})
    handle_all_messages(_admin_message(str(CUSTOMER_ID)))

    replies = [t for _, t in mock_bot.calls["reply_to"]]
    assert replies and "Aung Kyaw" in replies[-1]
    assert "buyer" in replies[-1]


def test_h7_deduct_needs_explicit_confirm(mock_bot, isolated_state):
    from bot_app.handlers.menu import handle_admin_deduct_confirm, handle_all_messages
    from bot_app.services.states import get_admin_deduct_state, set_admin_deduct_state

    update_user_balance(CUSTOMER_ID, 5000)
    set_admin_deduct_state(ADMIN_ID, {"type": "all", "step": "ask_amount",
                                       "target_user_id": str(CUSTOMER_ID),
                                       "target_name": "Aung Kyaw"})
    handle_all_messages(_admin_message("1500"))

    assert get_user_balance(CUSTOMER_ID) == 5000  # nothing deducted yet
    assert get_admin_deduct_state(ADMIN_ID)["step"] == "confirm_deduct"

    handle_admin_deduct_confirm(_admin_callback("deduct_confirm", message_id=8))
    assert get_user_balance(CUSTOMER_ID) == 3500
    assert get_admin_deduct_state(ADMIN_ID) is None


def test_h7_deduct_cancel_deducts_nothing(mock_bot, isolated_state):
    from bot_app.handlers.menu import handle_admin_deduct_confirm, handle_all_messages
    from bot_app.services.states import get_admin_deduct_state, set_admin_deduct_state

    update_user_balance(CUSTOMER_ID, 5000)
    set_admin_deduct_state(ADMIN_ID, {"type": "all", "step": "ask_amount",
                                       "target_user_id": str(CUSTOMER_ID),
                                       "target_name": "Aung Kyaw"})
    handle_all_messages(_admin_message("1500"))
    handle_admin_deduct_confirm(_admin_callback("deduct_cancel", message_id=8))

    assert get_user_balance(CUSTOMER_ID) == 5000
    assert get_admin_deduct_state(ADMIN_ID) is None


# ── H10: replacement without a parseable expiry stops ──────────────────────

def test_h10_replacement_without_expiry_is_refused(mock_bot, isolated_state, monkeypatch):
    import bot_app.handlers.menu as menu
    from bot_app.services.states import set_replacement_state

    monkeypatch.setattr(menu, "get_configured_servers",
                        lambda: [{"id": "1", "api_url": "https://srv.example"}])
    monkeypatch.setattr(
        menu, "fetch_key_from_server",
        lambda api_url, key: ({"name": "Aung (12345678901)", "id": "7",
                               "dataLimit": {"bytes": 25 * 1000 ** 3}}, {"7": 0}, "1"),
    )
    set_replacement_state(CUSTOMER_ID, True)
    menu.handle_all_messages(_customer_message("ss://fake-key"))

    sent_texts = [t for _, t in mock_bot.calls["send_message"]]
    assert not any("KEY REPLACEMENT REQUEST" in t for t in sent_texts)
    assert not any("30.09.2026" in t for t in sent_texts)
    customer_msgs = [t for cid, t in mock_bot.calls["send_message"] if str(cid) == str(CUSTOMER_ID)]
    assert any("သက်တမ်းကုန်ဆုံးရက်" in t and "ဖတ်မရ" in t for t in customer_msgs)


def test_h10_replacement_with_expiry_still_reaches_admin(mock_bot, isolated_state, monkeypatch):
    import bot_app.handlers.menu as menu
    from bot_app.services.states import set_replacement_state

    monkeypatch.setattr(menu, "get_configured_servers",
                        lambda: [{"id": "1", "api_url": "https://srv.example"}])
    monkeypatch.setattr(
        menu, "fetch_key_from_server",
        lambda api_url, key: ({"name": "Aung (12345678901) 01.01.2027", "id": "7",
                               "dataLimit": {"bytes": 25 * 1000 ** 3}}, {"7": 0}, "1"),
    )
    set_replacement_state(CUSTOMER_ID, True)
    menu.handle_all_messages(_customer_message("ss://fake-key"))

    sent_texts = [t for _, t in mock_bot.calls["send_message"]]
    assert any("KEY REPLACEMENT REQUEST" in t for t in sent_texts)
    assert any("01.01.2027" in t for t in sent_texts)


# ── M17: shared redeem-code claim under a per-code lock ────────────────────

def _shared_code(remaining=5000):
    return {"SHARED1": {"type": "wallet", "amount": 5000, "mode": "shared",
                        "remaining": remaining, "validity_days": 7,
                        "claimed_users": []}}


def test_m17_shared_claim_succeeds_and_spends_remaining(mock_bot, isolated_state):
    from bot_app.handlers.menu import handle_all_messages
    from bot_app.services.states import set_redeem_state

    save_redeem_codes(_shared_code(5000))
    set_redeem_state(ADMIN_ID, True)
    handle_all_messages(_admin_message("SHARED1"))

    codes = load_redeem_codes()
    remaining = codes["SHARED1"]["remaining"] if "SHARED1" in codes else 0
    assert 0 <= remaining < 5000  # one random 1,000/2,000/3,000 award spent
    assert str(ADMIN_ID) in (codes.get("SHARED1") or {}).get("claimed_users", [str(ADMIN_ID)])


def test_m17_shared_claim_lock_held_tells_admin_to_retry(mock_bot, isolated_state, monkeypatch):
    import bot_app.handlers.menu as menu
    from bot_app.services.states import set_redeem_state

    save_redeem_codes(_shared_code(5000))
    monkeypatch.setattr(menu, "redis_set_nx", lambda key, ttl: False)
    set_redeem_state(ADMIN_ID, True)
    menu.handle_all_messages(_admin_message("SHARED1"))

    assert load_redeem_codes()["SHARED1"]["remaining"] == 5000  # nothing spent
    admin_msgs = [t for cid, t in mock_bot.calls["send_message"] if str(cid) == str(ADMIN_ID)]
    assert any("ထပ်ကြိုးစားပေး" in t for t in admin_msgs)


def test_m17_shared_claim_lock_service_down_fails_closed(mock_bot, isolated_state, monkeypatch):
    import bot_app.handlers.menu as menu
    from bot_app.services.states import set_redeem_state

    save_redeem_codes(_shared_code(5000))
    monkeypatch.setattr(menu, "redis_set_nx", lambda key, ttl: None)
    monkeypatch.setattr(menu, "kv_configured", lambda: True)
    set_redeem_state(ADMIN_ID, True)
    menu.handle_all_messages(_admin_message("SHARED1"))

    assert load_redeem_codes()["SHARED1"]["remaining"] == 5000  # nothing spent
