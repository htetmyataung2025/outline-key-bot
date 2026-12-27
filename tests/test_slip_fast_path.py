"""Hybrid slip fast-path (2026-12-28): OCR all-match -> instant approve."""
import os

from bot_app.services.ocr import slip_fast_facts
from bot_app.services.slips import fast_path_eligible


def _slip(**over):
    base = {
        "id": "TP-1", "status": "PENDING", "amount": 20000,
        "ocr_amount": 20000, "selected_amount": 20000,
        "extracted_tx_id": "745555", "tx_duplicate": False,
        "image_duplicate": False, "unverified_photo": False,
        "ocr_receiver_ok": True, "ocr_brand": "KBZ", "method": "KBZ PAY",
        "ocr_datetime": "2026-12-28 02:20:11",
        "created_at": "2026-12-28 02:21:10",
    }
    base.update(over)
    return base


def test_all_match_eligible():
    assert fast_path_eligible(_slip()) is True


def test_each_doubt_blocks():
    for over in (
        {"unverified_photo": True}, {"ocr_amount": 10000},
        {"ocr_amount": None}, {"selected_amount": 10000},
        {"extracted_tx_id": ""}, {"tx_duplicate": True},
        {"image_duplicate": True}, {"ocr_receiver_ok": False},
        {"ocr_brand": "WAVE"}, {"ocr_brand": ""}, {"method": "AYA"},
        {"ocr_datetime": None},
        {"ocr_datetime": "2026-12-26 02:20:11"},   # >24h old
        {"ocr_datetime": "2026-12-28 05:20:11"},   # future >1h
        {"status": "APPROVED"},
    ):
        assert fast_path_eligible(_slip(**over)) is False, over


def test_old_record_without_facts_blocked():
    old = _slip()
    for k in ("ocr_receiver_ok", "ocr_datetime", "ocr_brand"):
        old.pop(k)
    assert fast_path_eligible(old) is False


def test_ocr_facts_extraction():
    phone = os.environ.get("MY_PAYMENT_PHONES", "0999999999").split(",")[0]
    f = slip_fast_facts(
        f"KBZPay Amount 20,000 Ks To Htet Myat Aung {phone} "
        "28/12/2026 02:20:11 Transaction 01004378050334745555")
    assert f["ocr_receiver_ok"] is True
    assert f["ocr_brand"] == "KBZ"
    assert f["ocr_datetime"] == "2026-12-28 02:20:11"
    f2 = slip_fast_facts("Wave Money 5,000 Ks 27 Dec 2026 10:15 AM")
    assert f2["ocr_brand"] == "WAVE"
    assert f2["ocr_datetime"] == "2026-12-27 10:15:00"
    assert slip_fast_facts("random photo")["ocr_receiver_ok"] is False
    assert slip_fast_facts("")["ocr_datetime"] is None


def test_sb_key_apikey_only(monkeypatch):
    from bot_app.storage import supabase
    monkeypatch.setenv("SUPABASE_URL", "https://x.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "sb_secret_dummy")
    h = supabase._headers()
    assert h["apikey"] == "sb_secret_dummy" and "Authorization" not in h
    monkeypatch.setenv("SUPABASE_KEY", "eyJlegacyjwt")
    h = supabase._headers()
    assert h["Authorization"] == "Bearer eyJlegacyjwt"
