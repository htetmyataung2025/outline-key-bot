"""Customer-facing ID formats (owner 2026-12-22).

* Top-Up (slip) ID: ``TP-`` + the transaction reference's last 7
  digits (e.g. ``TP-1234567``) so the admin/customer can match the
  alert to the receipt at a glance. When OCR read no usable
  reference, ``TP-`` + 7 random alphanumerics instead. If the
  tx-derived ID is already taken by another slip, a ``-2``, ``-3`` …
  suffix is appended — a slip record is never overwritten.
* Plan purchase order ID: ``PD-`` + 6 random alphanumerics
  (e.g. ``PD-A3K9X2``), checked unique against existing orders/sales
  by the callers that pass ``existing_ids``.
"""

import re
import secrets
import string

_ALPHANUM = string.ascii_uppercase + string.digits


def _random_alphanum(length: int) -> str:
    return "".join(secrets.choice(_ALPHANUM) for _ in range(length))


def topup_id_candidate(tx_ref_full: str = "", tx_ref: str = "") -> str | None:
    """``TP-<tx last 7 digits>``, or None when no reference has 7+ digits.

    The full reference wins; ``tx_ref`` is accepted for callers that
    only kept a (long enough) tail. A last-6 tail alone is NOT enough
    — the 7th digit cannot be invented, so those fall back to random.
    """
    for ref in (tx_ref_full, tx_ref):
        digits = re.sub(r"\D", "", str(ref or ""))
        if len(digits) >= 7:
            return f"TP-{digits[-7:]}"
    return None


def unique_topup_id(existing_ids=None, tx_ref_full: str = "",
                    tx_ref: str = "") -> str:
    """A Top-Up ID no stored slip already uses.

    Tx-derived when possible (collision → ``-2``, ``-3`` … suffix);
    random ``TP-XXXXXXX`` when OCR read no transaction reference.
    """
    taken = {str(i) for i in (existing_ids or ())}
    candidate = topup_id_candidate(tx_ref_full, tx_ref)
    if candidate is not None:
        if candidate not in taken:
            return candidate
        n = 2
        while f"{candidate}-{n}" in taken:
            n += 1
        return f"{candidate}-{n}"
    while True:
        candidate = "TP-" + _random_alphanum(7)
        if candidate not in taken:
            return candidate


def plan_order_id(existing_ids=None) -> str:
    """``PD-`` + 6 random alphanumerics, unique vs ``existing_ids``.

    Retries on collision; after repeated collisions the random part
    grows rather than ever re-using an ID (which would merge two
    purchases in history / save_order).
    """
    taken = {str(i) for i in (existing_ids or ())}
    for length in (6, 6, 6, 6, 6, 6, 6, 6, 8, 10):
        candidate = "PD-" + _random_alphanum(length)
        if candidate not in taken:
            return candidate
    while True:
        candidate = "PD-" + _random_alphanum(12)
        if candidate not in taken:
            return candidate
