"""Bot Update #33: duplicate-slip guard at submission time.

A customer re-submitting the same receipt while the first copy is
still PENDING used to create a brand-new pending slip (and a fresh
admin alert) every time — duplicate detection only ran at agent-review
time (2026-12-12: one 3,000 Ks KBZ slip submitted four times). Now
every intake (Telegram bot, native app, Mini App) checks
``find_pending_duplicate`` before alerting admins, and ``record_slip``
refuses a second pending record as a race backstop. The customer is
told immediately that the slip they already sent is being checked.
Once the pending slip is approved or rejected, new submissions flow
normally again. Admins are exempt.
"""

import io
from datetime import timedelta

import bot_app.routes_app as ra
import bot_app.routes_user as ru
from bot_app.services.slips import (
    find_pending_duplicate,
    load_all_slips,
    record_slip,
    review_slip,
    save_all_slips,
)
from bot_app.timeutil import myanmar_now

ADMIN_ID = 111000111
CUSTOMER_ID = 555444333
OTHER_ID = 555444444


def _age_slip(slip_id, minutes):
    """Backdate a stored slip's created_at (Myanmar time string)."""
    slips = load_all_slips()
    slips[slip_id]["created_at"] = (
        myanmar_now() - timedelta(minutes=minutes)
    ).strftime("%Y-%m-%d %H:%M:%S")
    save_all_slips(slips)


# ── find_pending_duplicate: the rule itself ───────────────────────────────

def test_same_amount_pending_is_duplicate(isolated_state):
    record_slip(slip_id="#111111", chat_id=CUSTOMER_ID, amount=3000)
    dup = find_pending_duplicate(CUSTOMER_ID, 3000)
    assert dup is not None
    assert dup["id"] == "#111111"


def test_different_amount_is_not_duplicate(isolated_state):
    record_slip(slip_id="#111111", chat_id=CUSTOMER_ID, amount=3000)
    assert find_pending_duplicate(CUSTOMER_ID, 5000) is None


def test_other_customer_same_amount_is_not_duplicate(isolated_state):
    record_slip(slip_id="#111111", chat_id=CUSTOMER_ID, amount=3000)
    assert find_pending_duplicate(OTHER_ID, 3000) is None


def test_approved_slip_no_longer_blocks(isolated_state, mock_bot):
    record_slip(slip_id="#111111", chat_id=CUSTOMER_ID, amount=3000)
    review_slip("#111111", "APPROVE", reviewed_by=ADMIN_ID)
    assert find_pending_duplicate(CUSTOMER_ID, 3000) is None


def test_rejected_slip_no_longer_blocks(isolated_state, mock_bot):
    record_slip(slip_id="#111111", chat_id=CUSTOMER_ID, amount=3000)
    review_slip("#111111", "REJECT", reviewed_by=ADMIN_ID, reason="bad slip")
    assert find_pending_duplicate(CUSTOMER_ID, 3000) is None


def test_old_pending_same_amount_outside_window_is_allowed(isolated_state):
    record_slip(slip_id="#111111", chat_id=CUSTOMER_ID, amount=3000)
    _age_slip("#111111", 20)
    assert find_pending_duplicate(CUSTOMER_ID, 3000) is None


def test_same_full_tx_ref_blocks_at_any_age_and_amount(isolated_state):
    record_slip(
        slip_id="#181406", chat_id=CUSTOMER_ID, amount=3000,
        extracted_tx_id="181406",
        extracted_tx_ref="01004363061530181406",
    )
    _age_slip("#181406", 120)
    dup = find_pending_duplicate(
        CUSTOMER_ID, 9999,
        tx_ref_full="01004363061530181406", tx_ref="181406",
    )
    assert dup is not None
    assert dup["id"] == "#181406"


def test_same_last6_blocks_when_no_full_ref_stored(isolated_state):
    # App / Mini App slips store only the last-6 reference.
    record_slip(
        slip_id="#181406", chat_id=CUSTOMER_ID, amount=3000,
        extracted_tx_id="181406",
    )
    _age_slip("#181406", 120)
    dup = find_pending_duplicate(CUSTOMER_ID, 9999, tx_ref="181406")
    assert dup is not None
    assert dup["id"] == "#181406"


def test_different_full_ref_same_last6_is_not_duplicate(isolated_state):
    # Audit M5: two different payments can share their last six digits;
    # when both full references are known they decide.
    record_slip(
        slip_id="#181406", chat_id=CUSTOMER_ID, amount=3000,
        extracted_tx_id="181406",
        extracted_tx_ref="01004363061530181406",
    )
    _age_slip("#181406", 120)
    assert find_pending_duplicate(
        CUSTOMER_ID, 9999,
        tx_ref_full="01009999999999181406", tx_ref="181406",
    ) is None


def test_admin_is_exempt(isolated_state):
    record_slip(slip_id="#111111", chat_id=ADMIN_ID, amount=3000)
    assert find_pending_duplicate(ADMIN_ID, 3000) is None


# ── record_slip race backstop ─────────────────────────────────────────────

def test_record_slip_refuses_second_pending_duplicate(isolated_state):
    record_slip(slip_id="#181406", chat_id=CUSTOMER_ID, amount=3000)
    returned = record_slip(slip_id="ABCD1234", chat_id=CUSTOMER_ID, amount=3000)
    assert returned.get("duplicate_pending") is True
    assert returned["id"] == "#181406"
    assert len(load_all_slips()) == 1
    assert "duplicate_pending" not in load_all_slips()["#181406"]


def test_record_slip_allows_new_slip_after_review(isolated_state, mock_bot):
    record_slip(slip_id="#181406", chat_id=CUSTOMER_ID, amount=3000)
    review_slip("#181406", "APPROVE", reviewed_by=ADMIN_ID)
    returned = record_slip(slip_id="ABCD1234", chat_id=CUSTOMER_ID, amount=3000)
    assert returned.get("duplicate_pending") is None
    assert len(load_all_slips()) == 2


def test_record_slip_admin_can_record_twice(isolated_state):
    record_slip(slip_id="#111111", chat_id=ADMIN_ID, amount=3000)
    returned = record_slip(slip_id="#222222", chat_id=ADMIN_ID, amount=3000)
    assert returned.get("duplicate_pending") is None
    assert len(load_all_slips()) == 2


# ── Telegram bot intake ───────────────────────────────────────────────────

def test_bot_intake_blocks_resubmission_without_second_alert(mock_bot, isolated_state):
    from bot_app.handlers import topup

    topup._finalize_topup_slip(
        CUSTOMER_ID, "Test", "@tester", 3000,
        "#181406", "181406", "01004363061530181406", 3000, "fid_big",
    )
    # Same receipt sent again (the 2026-12-12 four-times case).
    topup._finalize_topup_slip(
        CUSTOMER_ID, "Test", "@tester", 3000,
        "#181406", "181406", "01004363061530181406", 3000, "fid_big",
    )

    assert len(load_all_slips()) == 1
    # Admin alert went out once per admin (2 test admins), not twice.
    assert len(mock_bot.calls["send_photo"]) == 2
    replies = [t for _, t in mock_bot.calls["send_message"]]
    assert any("စစ်ဆေးနေဆဲ" in t for t in replies)


def test_bot_intake_allows_different_amount(mock_bot, isolated_state):
    from bot_app.handlers import topup

    topup._finalize_topup_slip(
        CUSTOMER_ID, "Test", "@tester", 3000,
        "#181406", "181406", "01004363061530181406", 3000, "fid_big",
    )
    topup._finalize_topup_slip(
        CUSTOMER_ID, "Test", "@tester", 5000,
        "#222222", "222222", "01004363061530222222", 5000, "fid_big2",
    )
    assert len(load_all_slips()) == 2


# ── Native app intake ─────────────────────────────────────────────────────

_PNG_1PX = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="


def _app_post(client, user_id, amount=3000):
    token = ra._make_app_token(user_id)
    return client.post(
        "/api/app/topup",
        headers={"Authorization": f"Bearer {token}"},
        json={"amount": amount, "method": "KBZ", "image_base64": _PNG_1PX},
    )


def test_app_intake_blocks_resubmission(client, isolated_state, mock_bot, monkeypatch):
    monkeypatch.setattr(
        ra, "extract_slip_facts_full_from_bytes", lambda b: {"topup_id": '', "tx_ref": '181406', "tx_ref_full": '0100181406', "ocr_amount": 3000, "probable": True, "ocr_receiver_ok": False, "ocr_datetime": None, "ocr_brand": ""}
    )
    first = _app_post(client, 555000790)
    assert first.status_code == 200
    assert first.get_json()["success"] is True

    second = _app_post(client, 555000790)
    assert second.status_code == 400
    data = second.get_json()
    assert data["success"] is False
    assert data["error"] == "duplicate_pending"
    assert "စစ်ဆေးနေဆဲ" in data["message"]
    assert data["slip_id"] == first.get_json()["slip_id"]  # random unique id
    assert len(load_all_slips()) == 1
    # Admin alert went out once per admin, not for the duplicate.
    assert len(mock_bot.calls["send_photo"]) == 2


def test_app_intake_allows_after_approval(client, isolated_state, mock_bot, monkeypatch):
    monkeypatch.setattr(
        ra, "extract_slip_facts_full_from_bytes", lambda b: {"topup_id": '', "tx_ref": '181406', "tx_ref_full": '0100181406', "ocr_amount": 3000, "probable": True, "ocr_receiver_ok": False, "ocr_datetime": None, "ocr_brand": ""}
    )
    _first = _app_post(client, 555000791)
    assert _first.status_code == 200
    review_slip(_first.get_json()["slip_id"], "APPROVE", reviewed_by=ADMIN_ID)
    # A genuine second top-up of the same amount flows once the first
    # slip is decided.
    monkeypatch.setattr(
        ra, "extract_slip_facts_full_from_bytes", lambda b: {"topup_id": '', "tx_ref": '333333', "tx_ref_full": '0100333333', "ocr_amount": 3000, "probable": True, "ocr_receiver_ok": False, "ocr_datetime": None, "ocr_brand": ""}
    )
    resp = _app_post(client, 555000791)
    assert resp.status_code == 200
    assert len(load_all_slips()) == 2


# ── Mini App intake ───────────────────────────────────────────────────────

def _mini_post(client, make_telegram_init_data, user_id, amount="3000"):
    init_data = make_telegram_init_data(user_id=user_id)
    form = {"amount": amount, "method": "KBZ",
            "file": (io.BytesIO(b"\x89PNG fake"), "photo.png")}
    return client.post(
        "/api/user/topup-slip",
        headers={"X-Telegram-Init-Data": init_data},
        data=form,
        content_type="multipart/form-data",
    )


def test_miniapp_intake_blocks_resubmission(
    client, isolated_state, mock_bot, monkeypatch, make_telegram_init_data
):
    monkeypatch.setattr(
        ru, "extract_slip_facts_full_from_bytes", lambda b: {"topup_id": '', "tx_ref": '181406', "tx_ref_full": '0100181406', "ocr_amount": 3000, "probable": True, "ocr_receiver_ok": False, "ocr_datetime": None, "ocr_brand": ""}
    )
    first = _mini_post(client, make_telegram_init_data, 555000792)
    assert first.status_code == 200
    assert first.get_json()["success"] is True

    second = _mini_post(client, make_telegram_init_data, 555000792)
    assert second.status_code == 400
    data = second.get_json()
    assert data["success"] is False
    assert data["error"] == "duplicate_pending"
    assert "စစ်ဆေးနေဆဲ" in data["message"]
    assert len(load_all_slips()) == 1
    assert len(mock_bot.calls["send_photo"]) == 2
