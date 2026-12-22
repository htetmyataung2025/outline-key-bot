"""Monthly per-server sales stock caps (Bot Update #25).

Some VPS plans meter transfer as inbound + outbound combined, so a
"5 TB" server can only carry about half that in customer quota before
overage charges ($0.01/GB) dwarf the plan price. For those servers the
owner caps how much plan quota may be SOLD per calendar month
(Myanmar time): once the month's sold GB reaches the cap, every buy
channel (Telegram bot, native app, Mini App) refuses further sales on
that server with a friendly "stock out for this month" message, and
sales reopen automatically on the 1st of the next month.

Accounting: a Redis counter ``stock_issued:<server>:<YYYY-MM>`` holds
the GB sold this month. It is incremented ONLY after a key has been
created successfully, and only for non-admin sales (admin purchases
are exempt and uncounted, mirroring the promo-cap rule in #18.1).
Renewals count (they sell another month of quota); key replacements
do not (the same quota moves server — they never pass through the buy
flows anyway). Points redemption counts too, in every channel (bot,
app, Mini App): the customer chooses the server, so a JP/US points
key consumes capped stock exactly like a paid Starter. Promo keys
mint on the first enabled server (preferring Server 1) and are not
stock-checked.

Caps come from the system settings key ``server_stock_gb``
(e.g. ``{"3": 2500, "4": 2500}``) when present, else the defaults
below. Servers absent from the table are uncapped. When Redis is
unreachable the check fails OPEN (sales continue) — the cap is a
business guardrail, not a payment control.
"""

import json
import os
import re

from bot_app.storage.kv import kv_configured, redis_incrby_with_expiry
from bot_app.timeutil import myanmar_now

DEFAULT_SERVER_STOCK_GB = {"3": 2500, "4": 2500}

# Sales Redis could not record (outage) wait here for reconciliation
# (audit M21). JSON list of {"server", "month", "gb", "ts"}. The
# isolated_state test fixture redirects this like every other *_FILE.
PENDING_STOCK_FILE = "/tmp/pending_stock_sales.json"

# A monthly counter touched on the month's last day must outlive the
# month itself; 70 days also keeps last month's figure readable for a
# while after rollover.
_COUNTER_TTL_SECONDS = 70 * 24 * 3600


def _caps():
    """The active {server_id: cap_gb} table.

    Audit M2: the settings override MERGES over the defaults — an admin
    editing one server's cap must never silently uncap the others.
    """
    caps = dict(DEFAULT_SERVER_STOCK_GB)
    try:
        from bot_app.services.settings import get_system_settings

        raw = (get_system_settings() or {}).get("server_stock_gb")
        if isinstance(raw, dict) and raw:
            for key, value in raw.items():
                try:
                    caps[str(key)] = int(value)
                except (TypeError, ValueError):
                    continue
    except Exception:
        pass
    return caps


def stock_cap_gb(server_num):
    """Monthly sales cap in GB for a server, or None when uncapped."""
    return _caps().get(str(server_num))


def plan_gb(plan):
    """A plan's quota in whole GB (0 when it cannot be determined)."""
    if not plan:
        return 0
    raw_bytes = plan.get("bytes")
    if raw_bytes:
        try:
            return int(raw_bytes) // 1000**3
        except (TypeError, ValueError):
            pass
    match = re.search(r"(\d+)\s*GB", str(plan.get("data") or ""), re.IGNORECASE)
    return int(match.group(1)) if match else 0


def _counter_key(server_num, now=None):
    moment = now or myanmar_now()
    return f"stock_issued:{server_num}:{moment:%Y-%m}"


def stock_used_gb(server_num):
    """GB already sold on this server in the current month.

    Reads the counter with a zero increment (atomic, cache-free).
    Returns 0 when the counter does not exist or Redis is unreachable.

    Audit M21: when sales are queued in the pending file, reconcile the
    counter from sales history first (best-effort — a failed reconcile
    leaves the queue in place and the read below still works).
    """
    if _load_pending_stock():
        try:
            reconcile_stock_counter(server_num)
        except Exception as e:
            print(f"STOCK-RECONCILE-ERROR server={server_num}: {e}")
    value = redis_incrby_with_expiry(_counter_key(server_num), 0, _COUNTER_TTL_SECONDS)
    return int(value) if value is not None else 0


def stock_available(server_num, plan):
    """True when selling ``plan`` on ``server_num`` stays within the cap."""
    cap = stock_cap_gb(server_num)
    if cap is None:
        return True
    add = plan_gb(plan)
    if add <= 0:
        return True
    return stock_used_gb(server_num) + add <= cap


def record_stock_sale(server_num, plan):
    """Add a completed sale's GB to this month's counter (capped only).

    Audit M21: a Redis failure must NOT silently drop the sale — in a
    KV-configured environment the unrecorded sale is logged loudly and
    queued in the pending file for ``reconcile_stock_counter``. (In
    dev/test, where no KV backend exists, there is no live counter to
    reconcile against, so the old silent-None behaviour is kept.)
    """
    if stock_cap_gb(server_num) is None:
        return None
    add = plan_gb(plan)
    if add <= 0:
        return None
    result = redis_incrby_with_expiry(_counter_key(server_num), add, _COUNTER_TTL_SECONDS)
    if result is None and kv_configured():
        print(
            f"STOCK-SALE-UNRECORDED server={server_num} gb={add} "
            "Redis unreachable — sale queued in pending stock file for reconciliation."
        )
        _queue_pending_stock(server_num, add)
    return result


def _load_pending_stock():
    """Pending (unrecorded) stock sales, or [] when none/corrupt."""
    if not os.path.exists(PENDING_STOCK_FILE):
        return []
    try:
        with open(PENDING_STOCK_FILE, "r") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_pending_stock(entries):
    try:
        with open(PENDING_STOCK_FILE, "w") as f:
            json.dump(entries, f)
    except Exception as e:
        print(f"STOCK-PENDING-WRITE-FAILED: {e}")


def _queue_pending_stock(server_num, add_gb):
    """Append one unrecorded sale to the durable pending file."""
    entries = _load_pending_stock()
    entries.append({
        "server": str(server_num),
        "month": myanmar_now().strftime("%Y-%m"),
        "gb": int(add_gb),
        "ts": myanmar_now().strftime("%Y-%m-%d %H:%M:%S"),
    })
    _save_pending_stock(entries)


def _month_sales_gb(server_num, month):
    """GB sold on ``server_num`` in ``month`` ("YYYY-MM") per sales history.

    Sales history is written by ``save_sale_transaction`` for every
    completed sale regardless of Redis, so it is the authoritative
    record when the live counter missed sales. GB comes from the plan
    code via PLANS; rows with an unknown plan code count 0.
    """
    try:
        from bot_app.config import PLANS
        from bot_app.services.orders import load_sales_history

        sales = load_sales_history()
    except Exception:
        return 0
    total = 0
    for row in sales or []:
        if str(row.get("server")) != str(server_num):
            continue
        stamp = str(row.get("timestamp") or row.get("date") or "")
        if not stamp.startswith(month):
            continue
        total += plan_gb(PLANS.get(str(row.get("plan_code")) or ""))
    return total


def reconcile_stock_counter(server_num):
    """Re-apply this server's queued sales to the live counter (audit M21).

    Sums the current month's sales history for the server, compares it
    with the live counter, and INCRBYs the positive delta. Then drops
    that server's pending entries. Returns the applied delta (0 when
    the counter already covered the sales), or None when Redis is
    unreachable — the pending entries are kept for the next attempt.
    """
    server_num = str(server_num)
    pending = _load_pending_stock()
    if not any(str(e.get("server")) == server_num for e in pending):
        return 0
    now = myanmar_now()
    month = now.strftime("%Y-%m")
    live = redis_incrby_with_expiry(_counter_key(server_num, now), 0, _COUNTER_TTL_SECONDS)
    if live is None:
        print(
            f"STOCK-RECONCILE-FAILED server={server_num}: Redis unreachable — "
            f"{len(pending)} pending sale(s) kept for the next attempt."
        )
        return None
    expected = _month_sales_gb(server_num, month)
    delta = expected - int(live)
    if delta > 0:
        applied = redis_incrby_with_expiry(
            _counter_key(server_num, now), delta, _COUNTER_TTL_SECONDS
        )
        if applied is None:
            print(
                f"STOCK-RECONCILE-FAILED server={server_num}: could not apply "
                f"delta of {delta} GB — pending sale(s) kept."
            )
            return None
        print(f"STOCK-RECONCILED server={server_num}: +{delta} GB applied from sales history.")
    _save_pending_stock(
        [e for e in pending if str(e.get("server")) != server_num]
    )
    return max(0, delta)


def stock_out_message(server_num):
    """The customer-facing refusal shared by all three buy channels."""
    from bot_app.services.outline import get_server_label

    return (
        f"📦 {get_server_label(str(server_num))} အတွက် ခုလအတွက် "
        "Stock ကုန်သွားပါပြီ — တခြား Server ရွေးဝယ်နိုင်ပါတယ် ခင်ဗျာ။"
    )
