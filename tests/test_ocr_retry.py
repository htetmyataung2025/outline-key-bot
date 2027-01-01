"""OCR retry + mime sniffing (2027-01-01 TP-JFZQ4D0 transient failure)."""

from bot_app.services import ocr

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 32
JPG = b"\xff\xd8\xff\xe0" + b"x" * 32


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload or {}

    def json(self):
        return self._payload


def _ok(text="KBZPay 1000 Ks"):
    return _Resp(200, {"IsErroredOnProcessing": False,
                       "ParsedResults": [{"ParsedText": text}]})


def _empty():
    return _Resp(200, {"IsErroredOnProcessing": False,
                       "ParsedResults": [{"ParsedText": ""}]})


def test_mime_sniffing():
    assert ocr._sniff_image_mime(PNG) == ("image/png", "png")
    assert ocr._sniff_image_mime(JPG) == ("image/jpeg", "jpg")


def test_retry_recovers_after_empty(monkeypatch):
    calls = []
    seq = [_empty(), _empty(), _ok()]

    def fake_post(url, files=None, data=None, timeout=None):
        calls.append(files["file"])
        return seq[len(calls) - 1]

    monkeypatch.setattr(ocr.requests, "post", fake_post)
    monkeypatch.setattr(ocr.time, "sleep", lambda s: None)
    assert ocr.parse_slip_ocr_bytes(PNG) == "KBZPay 1000 Ks"
    assert len(calls) == 3
    # PNG declared as PNG, not JPEG
    assert calls[0][0] == "slip.png" and calls[0][2] == "image/png"


def test_retry_gives_up_after_max_attempts(monkeypatch):
    calls = []

    def fake_post(url, files=None, data=None, timeout=None):
        calls.append(1)
        return _Resp(500)

    monkeypatch.setattr(ocr.requests, "post", fake_post)
    monkeypatch.setattr(ocr.time, "sleep", lambda s: None)
    assert ocr.parse_slip_ocr_bytes(JPG) == ""
    assert len(calls) == ocr.OCR_MAX_ATTEMPTS


def test_no_retry_on_first_success(monkeypatch):
    calls = []

    def fake_post(url, files=None, data=None, timeout=None):
        calls.append(1)
        return _ok()

    monkeypatch.setattr(ocr.requests, "post", fake_post)
    assert ocr.parse_slip_ocr_bytes(JPG) == "KBZPay 1000 Ks"
    assert len(calls) == 1
