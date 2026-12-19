"""Bot Update #37: Gemini fallback only when OCR cannot read Myanmar."""
import json

from bot_app.services import ocr


class FakeResp:
    status_code = 200
    def __init__(self, payload): self._p = payload
    def json(self): return self._p


def _gemini_resp(amount=8000):
    text = json.dumps({"amount": amount, "tx_ref": "3451384641", "method": "Wave Pay"})
    return FakeResp({"candidates": [{"content": {"parts": [{"text": text}]}}]})


def test_no_key_no_call(monkeypatch):
    monkeypatch.setattr(ocr, "GEMINI_API_KEY", "")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert ocr._gemini_needed("၈,၀၀၀ ကျပ်", 9000) is False


def test_clean_english_receipt_never_calls_gemini(monkeypatch):
    monkeypatch.setattr(ocr, "GEMINI_API_KEY", "k")
    assert ocr._gemini_needed("KBZ Pay Amount 5,000.00 MMK", 5000) is False


def test_myanmar_or_unknown_amount_calls_gemini(monkeypatch):
    monkeypatch.setattr(ocr, "GEMINI_API_KEY", "k")
    assert ocr._gemini_needed("၈,၀၀၀ ကျပ်", 9000) is True
    assert ocr._gemini_needed("Wave 9,000 Ks", 9000) is True
    assert ocr._gemini_needed("Wave Pay receipt", 4000) is True  # Wave = Myanmar digits, always Gemini
    assert ocr._gemini_needed("blurry", None) is False  # OCR miss alone never calls Gemini (owner rule)


def test_gemini_corrects_wave_amount(monkeypatch):
    monkeypatch.setattr(ocr, "GEMINI_API_KEY", "k")
    monkeypatch.setattr(ocr.requests, "post", lambda *a, **kw: _gemini_resp())
    amount, tx = ocr._apply_gemini(b"img", "Wave 9,000 Ks", 9000, None)
    assert amount == 8000
    assert tx == "3451384641"


def test_multiple_keys_rotate_on_limit(monkeypatch):
    monkeypatch.setattr(ocr, "GEMINI_API_KEY", "key1,key2,key3")
    calls = []
    def fake_post(*a, **kw):
        calls.append(kw["headers"]["x-goog-api-key"])
        if kw["headers"]["x-goog-api-key"] == "key1":
            r = FakeResp({}); r.status_code = 429; return r
        return _gemini_resp()
    monkeypatch.setattr(ocr.requests, "post", fake_post)
    got = ocr.gemini_read_slip(b"img")
    assert calls == ["key1", "key2"]
    assert got["amount"] == 8000
