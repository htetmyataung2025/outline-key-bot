"""Payment-slip OCR via OCR.space + transaction-id extraction."""

import base64
import json
import os
import random
import re
import string

import requests

from bot_app.config import GEMINI_API_KEY, MY_PAYMENT_PHONES, OCR_API_KEY, TELEGRAM_TOKEN


def fetch_telegram_file_bytes(file_path):
    try:
        file_url = f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}"
        img_resp = requests.get(file_url, timeout=12)
        if img_resp.status_code == 200:
            return img_resp.content
    except Exception as e:
        print("Telegram file fetch error:", e)
    return b""


def parse_slip_ocr(file_path, img_bytes=None):
    try:
        content = img_bytes if img_bytes is not None else fetch_telegram_file_bytes(file_path)
        if content:
            files = {'file': ('slip.jpg', content, 'image/jpeg')}
            payload = {
                'apikey': OCR_API_KEY,
                'language': 'eng',
                'isOverlayRequired': False,
                'OCREngine': '2'
            }
            res = requests.post('https://api.ocr.space/parse/image', files=files, data=payload, timeout=20)
            if res.status_code == 200:
                result = res.json()
                if result.get("IsErroredOnProcessing") == False:
                    parsed_results = result.get("ParsedResults", [])
                    if parsed_results:
                        return parsed_results[0].get("ParsedText", "")
    except Exception as e:
        print("OCR API Error:", e)
    return ""

def clean_ocr_text_thoroughly(text):
    if not text:
        return ""
    mm_map = {
        '၀': '0', '၁': '1', '၂': '2', '၃': '3', '၄': '4',
        '၅': '5', '၆': '6', '၇': '7', '၈': '8', '၉': '9'
    }
    for mm_char, en_char in mm_map.items():
        text = text.replace(mm_char, en_char)
    return text

# Labels that mark the transaction-reference line on KBZPay / Wave Money /
# AYA Pay / CB receipts — English and Burmese variants the OCR tends to emit.
TX_KEYWORDS = [
    "transaction", "trx", "txn", "reference", "ref", "receipt", "invoice",
    "statement", "လုပ်ဆောင်ချက်", "လုပ်ဆောင်မှု", "ကိုးကား", "အတည်ပြုကုဒ်", "အမှတ်",
]

# Myanmar mobile numbers: 09 + 7-9 digits, or 94-99 + 6-9 digits. The bare
# fallback must never mistake one for a transaction id (that produced ids
# like #912520 taken from the recipient phone line).
_PHONE_LIKE = re.compile(r'^0?9[4-9]\d{6,9}$')
# 8-digit dates DDMMYYYY / YYYYMMDD (e.g. "29/08/2026" after dash cleanup).
_DATE_LIKE = re.compile(
    r'^(?:[0-2]?\d|3[01])(?:0[1-9]|1[0-2])(?:19|20)\d{2}$'
    r'|^(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:[0-2]?\d|3[01])$'
)


# Date/time shapes that appear on wallet receipts. Their digits must never
# be mistaken for a transaction reference: on 2026-11-23 a KBZ slip's
# "23/11/2026 08:29" fused (after space cleanup) into "202608" — year +
# hour — and was returned as the tx ref, so the duplicate check ran
# against a number that was never a reference (Bot Update #23).
_DATE_TIME_RES = [
    re.compile(r'\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}'),           # 23/11/2026
    re.compile(r'\d{4}[/.\-]\d{1,2}[/.\-]\d{1,2}'),             # 2026/11/23
    re.compile(r'\d{1,2}:\d{2}(?::\d{2})?'),                    # 08:29 / 13:16:50
    # 12 Nov 2026 / 09 November 2026 (Wave, AYA, UAB receipts)
    re.compile(r'\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{4}', re.I),
    re.compile(r'(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2},?\s+\d{4}', re.I),
]


def _mask_dates_times(text):
    """Blank out date/time substrings so their digits can never fuse into
    a fake reference. Bare digit runs carry no separators or month names,
    so real refs are untouched — including UAB's date-prefixed ids like
    121120266442341, which must survive masking whole."""
    for rx in _DATE_TIME_RES:
        text = rx.sub(" ", text)
    return text


def _digit_runs_after_keyword(clean_line):
    """All digit runs that appear AFTER a tx keyword inside one cleaned line.

    Position-aware so a phone number sitting before the label on the same
    line ("Receiver 09xxx Transaction 112233445566") is not picked up.
    """
    lowered = clean_line.lower()
    for kw in TX_KEYWORDS:
        idx = lowered.find(kw)
        if idx != -1:
            return re.findall(r'\d{6,24}', clean_line[idx + len(kw):])
    return []


def _plausible_ref(run):
    return not _PHONE_LIKE.match(run) and not _DATE_LIKE.match(run)


def extract_transaction_ref(ocr_text):
    """Full transaction reference (digit string) from slip OCR text.

    Same search as :func:`extract_transaction_last6` but returns the whole
    reference — KBZPay ``010…`` refs run 15–23 digits, Wave 10, AYA 12,
    UAB 15 — so two different payments that merely share their last six
    digits are never confused (audit M5). Returns None when no plausible
    reference is found.
    """
    if not ocr_text:
        return None

    normalized_text = clean_ocr_text_thoroughly(ocr_text)
    for ph in MY_PAYMENT_PHONES:
        normalized_text = normalized_text.replace(ph, "")
    masked_text = _mask_dates_times(normalized_text)

    # 1) KBZPay refs are unambiguous: "010" + 12-20 digits (15-23 total),
    #    and nothing else on a receipt looks like that. Search the
    #    space-stripped text so a ref split by an OCR space still hits,
    #    and run this FIRST so a date/time line sitting next to the
    #    အမှတ် label can never win over the real reference.
    kpay_match = re.search(r'(?<!\d)(010\d{12,20})(?!\d)', masked_text.replace(" ", ""))
    if kpay_match:
        return kpay_match.group(1)

    # 2) Keyword-anchored candidates: digit runs after a tx label on the
    #    same line, or on the line right after a label line — collected on
    #    the date/time-masked text. Keep the longest plausible one: real
    #    refs are 10-20 digits (Wave 10, AYA 12, UAB 15, KBZ 20).
    candidates = []
    lines = masked_text.splitlines()
    for i, line in enumerate(lines):
        clean_l = line.replace(" ", "").replace("-", "")
        candidates.extend(_digit_runs_after_keyword(clean_l))
        if any(k in clean_l.lower() for k in TX_KEYWORDS) and i + 1 < len(lines):
            next_l = lines[i + 1].replace(" ", "").replace("-", "")
            candidates.extend(re.findall(r'\d{6,24}', next_l))
    candidates = [c for c in candidates if _plausible_ref(c)]
    if candidates:
        return max(candidates, key=len)

    # 3) Last resort: first long digit run that is not a phone or a date.
    for num in re.findall(r'(?<!\d)\d{8,15}(?!\d)', masked_text.replace("-", " ")):
        if _PHONE_LIKE.match(num) or _DATE_LIKE.match(num):
            continue
        return num

    return None


def extract_transaction_last6(ocr_text):
    """Last six digits of the transaction reference, or None.

    Display / slip-id use only — duplicate detection must use the full
    reference from :func:`extract_transaction_ref` (audit M5).
    """
    ref = extract_transaction_ref(ocr_text)
    return ref[-6:] if ref else None


# ---------------------------------------------------------------------------
# Slip amount extraction (Bot Update #20)
#
# Customers pick the top-up amount BEFORE uploading the slip, and many pick
# the wrong one (e.g. select 1,000 Ks, send a 5,000 Ks slip). The slip photo
# itself is the truth, so at intake the OCR text is also mined for the
# transfer amount and — when one is confidently read — it replaces the
# customer-selected amount on the recorded slip.
# ---------------------------------------------------------------------------

AMOUNT_LABELS = [
    "amount", "total", "ပမာဏ", "ငွေပမာဏ", "လွှဲငွေ", "ပေးချေ",
]

_MONEY_TOKEN_RE = re.compile(r"\d[\d,]*\d(?:\.\d{1,2})?|\d(?:\.\d{1,2})?")
_CURRENCY_RE = re.compile(r"(?:ks|mmk|ကျပ်)", re.IGNORECASE)


def _money_value(token):
    """Parse one OCR number token into an int Ks amount, or None.

    Accepts comma-grouped ("4,000.00"), decimal ("4000.00") and plain
    round numbers ("5000"). Rejects fragments of dates, times, phone
    numbers and transaction references: those are either too long, not
    round, or outside the plausible top-up range.
    """
    token = (token or "").strip()
    if not token:
        return None
    has_comma = "," in token
    has_decimal = "." in token
    try:
        value = float(token.replace(",", ""))
    except ValueError:
        return None
    if value != int(value):
        return None
    amount = int(value)
    if amount < 100 or amount > 1_000_000:
        return None
    int_part = token.replace(",", "").split(".")[0]
    if len(int_part) > 7:
        return None  # phone numbers / transaction references
    if not (has_comma or has_decimal or amount % 100 == 0):
        return None  # bare non-round numbers are usually dates / ids
    return amount


def _amounts_in_line(line):
    out = []
    for m in _MONEY_TOKEN_RE.finditer(line):
        v = _money_value(m.group(0))
        if v is not None:
            out.append(v)
    return out


def extract_slip_amount(ocr_text):
    """Best-effort transfer amount (int Ks) from slip OCR text, or None."""
    if not ocr_text:
        return None
    text = clean_ocr_text_thoroughly(ocr_text)
    for ph in MY_PAYMENT_PHONES:
        text = text.replace(ph, "")
    lines = text.splitlines()

    # 1) Label-anchored: the amount printed next to an amount label, or on
    #    the line directly under it (some receipts stack label and value).
    for i, line in enumerate(lines):
        lowered = line.lower()
        if "balance" in lowered:
            continue  # a balance line is never the transfer amount
        if any(lbl in lowered for lbl in AMOUNT_LABELS):
            vals = _amounts_in_line(line)
            if vals:
                return vals[0]
            if i + 1 < len(lines):
                vals = _amounts_in_line(lines[i + 1])
                if vals:
                    return vals[0]

    # 2) Currency-anchored: numbers sitting next to Ks / MMK / ကျပ်.
    #    Balance lines are excluded here too (audit M1): a "Balance
    #    50,000 Ks" line is never the transfer amount.
    anchored = []
    for line in lines:
        if "balance" in line.lower():
            continue
        for m in _MONEY_TOKEN_RE.finditer(line):
            window = line[max(0, m.start() - 4): m.end() + 5]
            if _CURRENCY_RE.search(window):
                v = _money_value(m.group(0))
                if v is not None:
                    anchored.append(v)
    if anchored:
        # Most repeated value wins; ties go to the first one seen.
        return max(set(anchored), key=lambda v: (anchored.count(v), -anchored.index(v)))
    return None


def parse_slip_ocr_bytes(img_bytes):
    """OCR raw image bytes via OCR.space (base64), same engine as slips."""
    if not img_bytes:
        return ""
    try:
        payload = {
            'apikey': OCR_API_KEY,
            'base64Image': "data:image/jpeg;base64," + base64.b64encode(img_bytes).decode(),
            'language': 'eng',
            'isOverlayRequired': False,
            'OCREngine': '2',
        }
        res = requests.post('https://api.ocr.space/parse/image', data=payload, timeout=20)
        if res.status_code == 200:
            result = res.json()
            if result.get("IsErroredOnProcessing") == False:
                parsed_results = result.get("ParsedResults", [])
                if parsed_results:
                    return parsed_results[0].get("ParsedText", "")
    except Exception as e:
        print("OCR API Error (bytes):", e)
    return ""


# ---------------------------------------------------------------------------
# Slip-photo gate (Bot Update #21)
#
# Some customers upload a photo that is not a payment slip at all (an app
# install screenshot, a random picture) — usually because something else
# went wrong and the top-up upload is the only photo channel they find.
# Those photos used to land in the admin review queue as fake slips. The
# gate checks the OCR text of every slip photo for ANY sign of a real
# wallet receipt — a transaction reference, a transfer amount, the
# shop's own receiving number/name, or a wallet brand (KBZ / Wave / AYA /
# CB / UAB). The check is deliberately generous: a photo is bounced only
# when NOTHING slip-like is found, so a genuine but blurry receipt still
# passes (and each flow offers an explicit "this IS a real slip" escape
# hatch that records it flagged as unverified).
# ---------------------------------------------------------------------------

SLIP_BRAND_MARKERS = (
    "kbz", "kpay", "wave", "aya", "cbpay", "cb pay", "uab", "onepay",
)

# Shown when a photo is bounced by the gate. The bot variant (HTML) is
# paired with an inline "this IS a real slip" button; the plain variant
# goes into the app / Mini App JSON responses.
NOT_A_SLIP_NOTICE_BOT = (
    "⚠️ <b>ဒီပုံက ငွေလွှဲပြေစာ မဟုတ်ပါဘူး ခင်ဗျာ။</b>\n\n"
    "KBZ Pay / Wave Pay / AYA Pay စတဲ့ Pay app ထဲက ငွေလွှဲ ပြီးသား "
    "ပြေစာ ပုံကို ပို့ပေးပါ။\n\n"
    "ပြေစာ အစစ် ဖြစ်ပြီး ပုံ မှုန်နေလို့ စနစ်က ဖတ်မရတာဆိုရင် "
    "အောက်က ခလုတ်ကို နှိပ်ပြီး Admin စစ်ပေးဖို့ ပို့နိုင်ပါတယ်။"
)

NOT_A_SLIP_MESSAGE = (
    "ဒီပုံက ငွေလွှဲပြေစာ မဟုတ်ပါဘူး ခင်ဗျာ။ KBZ Pay / Wave Pay / AYA Pay "
    "ထဲက ငွေလွှဲ ပြီးသား ပြေစာ ပုံကို ပို့ပေးပါ။ ပြေစာ အစစ် ဖြစ်ပါက "
    "Telegram Bot (@H_E_FEATURE_Bot) မှတစ်ဆင့် ပြန်ပို့နိုင်ပါတယ်။"
)


def slip_photo_is_probable(ocr_text):
    """True when the OCR text shows ANY sign of a real payment slip."""
    if not ocr_text:
        return False
    if extract_transaction_last6(ocr_text):
        return True
    if extract_slip_amount(ocr_text) is not None:
        return True
    cleaned = clean_ocr_text_thoroughly(ocr_text)
    squashed = cleaned.replace(" ", "").replace("-", "")
    for ph in MY_PAYMENT_PHONES:
        digits = re.sub(r"\D", "", str(ph))
        if digits and digits in squashed:
            return True
    lowered = cleaned.lower()
    if "htet myat aung" in lowered:
        return True
    return any(marker in lowered for marker in SLIP_BRAND_MARKERS)


# ---------------------------------------------------------------------------
# Gemini fallback for Myanmar-script receipts (Bot Update #37)
#
# OCR.space cannot read Myanmar script: a Wave receipt showing
# "၈,၀၀၀.၀၀ ကျပ်" (8,000 Ks) comes back as 9,000. Gemini reads Myanmar
# digits exactly, but its quota must be saved for when it is really
# needed — so it is called ONLY when OCR looks unreliable: Myanmar
# script in the OCR text, no amount read, or an amount that is not a
# known top-up price. English-digit receipts that OCR reads cleanly
# never touch Gemini. No GEMINI_API_KEY set -> fallback is a no-op.
# ---------------------------------------------------------------------------

_MYANMAR_RE = re.compile(r"[\u1000-\u109F]")


def _gemini_api_keys():
    """All configured Gemini keys, in order.

    GEMINI_API_KEY may hold several keys separated by commas (owner:
    up to ~5) so when one hits its quota limit the next one takes
    over. GEMINI_API_KEY_2..5 are also accepted.
    """
    keys = []
    raw = GEMINI_API_KEY or os.environ.get("GEMINI_API_KEY", "")
    keys.extend(k.strip() for k in str(raw).split(",") if k.strip())
    for i in range(2, 6):
        k = os.environ.get(f"GEMINI_API_KEY_{i}", "").strip()
        if k and k not in keys:
            keys.append(k)
    return keys


def _gemini_needed(ocr_text, amount, method=None):
    if not _gemini_api_keys():
        return False
    # Owner rule: OCR always first; Gemini ONLY for Myanmar receipts.
    # OCR.space cannot read Myanmar digits — they come back as a wrong
    # amount that is not a known top-up price (e.g. ၈,၀၀၀ -> 9,000),
    # which is how a Myanmar receipt is detected. A plain OCR miss
    # (amount None, English receipt) never calls Gemini.
    if ocr_text and _MYANMAR_RE.search(ocr_text):
        return True
    # Wave receipts are in Myanmar digits (၀၁၂၃၄၅၆၇၈၉) — OCR cannot
    # read them at all, so a Wave receipt ALWAYS goes to Gemini
    # (owner rule), whatever amount OCR guessed.
    if ocr_text and "wave" in ocr_text.lower():
        return True
    if method and "wave" in str(method).lower():
        return True
    return amount is not None and amount not in KNOWN_TOPUP_PRICES


def gemini_read_slip(img_bytes):
    """Read a slip image with Gemini. Returns dict or None.

    Keys: amount (int Ks or None), tx_ref (str or None),
    method (str or None). Any failure returns None — the caller keeps
    the OCR result, so a Gemini outage never blocks a top-up.
    """
    api_keys = _gemini_api_keys()
    if not api_keys or not img_bytes:
        return None
    prompt = (
        "This is a Myanmar mobile-money payment receipt (KBZ Pay, Wave Pay, "
        "AYA Pay, UAB Pay or CB Pay). Read it exactly, including Myanmar "
        "digits (၀၁၂၃၄၅၆၇၈၉). Reply with ONLY a JSON object: "
        '{"amount": <transfer amount in Ks as integer, ignore fee and '
        'balance>, "tx_ref": "<transaction reference digits or null>", '
        '"method": "<KBZ Pay|Wave Pay|AYA Pay|UAB Pay|CB Pay|null>"}'
    )
    for api_key in api_keys:
      try:
        res = requests.post(
            "https://generativelanguage.googleapis.com/v1beta/models/"
            "gemini-2.5-flash:generateContent",
            headers={"x-goog-api-key": api_key},
            json={"contents": [{"parts": [
                {"text": prompt},
                {"inline_data": {"mime_type": "image/jpeg",
                                 "data": base64.b64encode(img_bytes).decode()}},
            ]}]},
            timeout=25,
        )
        print("Gemini slip read status:", res.status_code)
        if res.status_code in (400, 403, 429):
            continue  # bad key / quota limit -> try the next key
        if res.status_code != 200:
            continue
        text = res.json()["candidates"][0]["content"]["parts"][0]["text"]
        data = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
        amount = data.get("amount")
        amount = int(amount) if amount and 100 <= int(amount) <= 1_000_000 else None
        tx_ref = re.sub(r"\D", "", str(data.get("tx_ref") or "")) or None
        return {"amount": amount, "tx_ref": tx_ref, "method": data.get("method")}
      except Exception as e:
        print("Gemini slip read error:", e)
        continue
    return None


def _apply_gemini(img_bytes, ocr_text, amount, tx_ref, method=None):
    """(amount, tx_ref) possibly corrected by Gemini, per owner rule."""
    if not _gemini_needed(ocr_text, amount, method):
        return amount, tx_ref
    got = gemini_read_slip(img_bytes)
    if not got:
        return amount, tx_ref
    if got.get("amount"):
        amount = got["amount"]
    if got.get("tx_ref") and not tx_ref:
        tx_ref = got["tx_ref"]
    return amount, tx_ref


def extract_slip_facts(file_path=None):
    """One OCR pass returning ``(order_id, tx_last6, tx_ref, amount, probable)``.

    ``amount`` is the transfer amount read off the slip (int Ks) or None
    when OCR could not read one confidently. ``tx_ref`` is the FULL
    transaction reference (``tx_last6`` is its last six digits, for
    display and slip-id use only — audit M5). ``probable`` is the Bot
    Update #21 gate verdict: whether the photo looks like a payment
    slip at all.
    """
    ocr_text = parse_slip_ocr(file_path) if file_path else ""
    amount = extract_slip_amount(ocr_text)
    tx_ref = extract_transaction_ref(ocr_text)
    if file_path and _gemini_needed(ocr_text, amount):
        img_bytes = fetch_telegram_file_bytes(file_path)
        amount, tx_ref = _apply_gemini(img_bytes, ocr_text, amount, tx_ref)
    last6 = tx_ref[-6:] if tx_ref else None
    probable = slip_photo_is_probable(ocr_text) or bool(amount and tx_ref)
    if last6 and len(last6) == 6:
        return f"#{last6}", last6, tx_ref, amount, probable
    chars = string.ascii_uppercase + string.digits
    rand_part = ''.join(random.choices(chars, k=6))
    return f"#{rand_part}", "", tx_ref or "", amount, probable


def extract_amount_and_tx_from_bytes(img_bytes, method=None):
    """``(tx_last6, amount, probable)`` for flows that receive raw bytes."""
    ocr_text = parse_slip_ocr_bytes(img_bytes)
    amount = extract_slip_amount(ocr_text)
    tx_ref = extract_transaction_ref(ocr_text)
    amount, tx_ref = _apply_gemini(img_bytes, ocr_text, amount, tx_ref, method)
    if not ocr_text and amount is None:
        return "", None, False
    return (
        (tx_ref[-6:] if tx_ref else ""),
        amount,
        slip_photo_is_probable(ocr_text) or amount is not None,
    )


def resolve_slip_amount(selected, detected):
    """Decide the amount to record for a slip: ``(final_amount, status)``.

    Status ``"ocr"`` — OCR read the slip and its amount is plausible, so
    it wins (this is the auto-fill that stops a wrong customer selection
    being recorded). Status ``"selected"`` — OCR found nothing
    trustworthy; keep the customer's amount and let the admin/agent
    verify from the photo (all three intakes flag this case for human
    review with the "OCR ပမာဏ ဖတ်မရ" note).

    Plausibility (audit M1, Bot Update #31): a detected amount is only
    trusted when it equals the selected amount, is a known plan/top-up
    price, or sits within ±10% of the selection. Anything else — e.g. a
    "Balance 50,000 Ks" line or a "Service Fee 500 Ks" line misread as
    the transfer — is treated as a misread: the selection stands and
    the slip is flagged. A detected amount under the 500 Ks minimum
    top-up is never trusted.
    """
    try:
        selected = int(selected or 0)
    except (TypeError, ValueError):
        selected = 0
    if detected is not None and detected >= 500 and _plausible_slip_amount(selected, detected):
        return detected, "ocr"
    return selected, "selected"


# Prices a customer can legitimately pay: the plan prices plus the two
# larger top-up steps. An OCR amount outside this set (and far from the
# customer's own selection) is far more likely a balance/fee misread
# than a real transfer.
KNOWN_TOPUP_PRICES = frozenset({1000, 2000, 3000, 4000, 5000, 7000, 10000, 20000, 60000})


def _plausible_slip_amount(selected, detected):
    """True when an OCR-detected amount may replace the selection."""
    try:
        detected = int(detected)
    except (TypeError, ValueError):
        return False
    if detected == selected:
        return True
    if detected in KNOWN_TOPUP_PRICES:
        return True
    if selected > 0 and abs(detected - selected) <= selected // 10:
        return True
    return False


def extract_order_id_and_tx(file_path=None):
    """Return ``(order_id, tx_last6)``.

    ``tx_last6`` is the transaction reference the id was derived from
    (empty string when the id fell back to random) so the dashboard can
    show and audit what OCR actually read.
    """
    order_id, tx_last6, _tx_ref, _amount, _probable = extract_slip_facts(file_path)
    return order_id, tx_last6


def generate_order_id_from_slip(file_path=None):
    return extract_order_id_and_tx(file_path)[0]
