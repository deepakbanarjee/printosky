# -*- coding: utf-8 -*-
"""One board for every book order, whichever stream it came in through.

Orders arrive from WhatsApp, the website form, the counter/phone and the
teacher's forwards. They all land in `book_orders`, but until this module the
console could only show one status at a time, so "what needs doing?" meant
opening eight filters and remembering what was in each.

`classify()` answers that question for one order; `summarise()` adds it up by
stream. Both are pure — no clock, no database — and the admin board and the
daily digest both read them, so the two cannot disagree about what is waiting.

Two rules worth knowing before changing a number here:

* **Shop work never ages out.** A payment to check, a book to pack or a packed
  parcel stays on the board until somebody does it, however old it gets.
* **Waiting on someone else does.** An unpaid order or a parcel with no delivery
  confirmation stops counting after OLD_DAYS. On the day this was written there
  were 74 parcels from June–August nobody had ever marked delivered; counted,
  they would bury today's two payments. They are reported as `old`, separately,
  rather than dropped: a number that quietly leaves things out is the failure
  this board exists to end.
"""
from __future__ import annotations

from datetime import datetime, timezone

# ── Streams ───────────────────────────────────────────────────────────────────
STREAMS = {
    "whatsapp":    "WhatsApp",
    "website":     "Website",
    "walk_in":     "Counter / phone",
    "divya":       "Teacher",
    "replacement": "Replacement",
}
OTHER_STREAM = "other"

# ── Reasons, in the order staff should work them ──────────────────────────────
VERIFY, PACK, COURIER, TRACKING, UNPAID, DELIVERY, RETURN, UNKNOWN = (
    "verify_payment", "to_pack", "to_courier", "no_tracking",
    "unpaid", "confirm_delivery", "open_return", "unknown_status")

REASONS = {
    VERIFY:   "Payment to check",
    PACK:     "To pack",
    COURIER:  "Packed, waiting for courier",
    TRACKING: "Dispatched without a tracking number",
    UNPAID:   "Unpaid or balance due, follow up",
    DELIVERY: "Delivery not confirmed",
    RETURN:   "Open return",
    UNKNOWN:  "Status not recognised",
}

# Hours in a state before it goes on the board at all.
_AFTER_H = {VERIFY: 0, PACK: 0, COURIER: 24, TRACKING: 24,
            UNPAID: 24, DELIVERY: 10 * 24, RETURN: 0, UNKNOWN: 0}
# Hours in a state before it is late enough to message the owner about.
_LATE_H = {VERIFY: 12, PACK: 48, COURIER: 48, TRACKING: 48,
           UNPAID: 72, DELIVERY: 14 * 24, RETURN: 7 * 24, UNKNOWN: 0}
# Waiting on someone outside the shop; these stop counting after OLD_DAYS.
_AGES_OUT = {TRACKING, UNPAID, DELIVERY}
OLD_DAYS = 45

# Nothing to do: finished, or a cart the nudge sweep already looks after.
_QUIET = {"delivered", "cancelled", "rejected", "collecting"}
CLOSED_STATUSES = ("delivered", "cancelled", "rejected")


def stream_of(order: dict) -> str:
    """The stream an order belongs to. An unrecognised source is its own bucket,
    so a new intake path shows up as 'Other' instead of vanishing."""
    source = (order.get("source") or "").strip()
    return source if source in STREAMS else OTHER_STREAM


def _ships_on_trust(order: dict) -> bool:
    """Does this order go out before the money arrives?

    Only the teacher stream does. Kept as one predicate because the board, the
    pick list and the settlement statement all have to agree about it; the
    status list it mirrors is db_cloud.DIVYA_TRUST_STATUSES.
    """
    return (order.get("source") or "").strip() == "divya"


def _parse(ts) -> datetime | None:
    if not ts:
        return None
    try:
        dt = ts if isinstance(ts, datetime) else \
            datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _hours_since(order: dict, now: datetime, *fields: str) -> float | None:
    """Hours since the first of `fields` that holds a usable timestamp."""
    for field in (*fields, "created_at"):
        dt = _parse(order.get(field))
        if dt:
            return max(0.0, (now - dt).total_seconds() / 3600.0)
    return None


def _result(reason: str, hours: float | None) -> dict | None:
    # No usable timestamp: show it, and treat it as late. Unknown age is a
    # reason to look at an order, not a reason to hide it.
    if hours is None:
        return {"reason": reason, "label": REASONS[reason],
                "age_hours": None, "late": True, "old": False}
    if hours < _AFTER_H[reason]:
        return None
    old = reason in _AGES_OUT and hours > OLD_DAYS * 24
    return {"reason": reason, "label": REASONS[reason], "age_hours": round(hours, 1),
            "late": not old and hours >= _LATE_H[reason], "old": old}


def classify(order: dict, now: datetime, *, pending_since=None) -> dict | None:
    """What this order needs from staff, or None if nothing.

    `pending_since` is when its oldest undecided payment arrived, if it has one.
    Returns {reason, label, age_hours, late, old}.
    """
    status = (order.get("status") or "").strip()
    if status == "payment_review" or (status == "partially_paid" and pending_since):
        since = _parse(pending_since)
        hours = (max(0.0, (now - since).total_seconds() / 3600.0) if since
                 else _hours_since(order, now, "updated_at"))
        return _result(VERIFY, hours)
    if status in _QUIET:
        return None
    if status in ("awaiting_payment", "partially_paid"):
        # A teacher's order ships on her word, so what it needs from the shop is
        # packing, not chasing. The money is not forgotten: an unpaid balance
        # goes on the Divya statement and comes off her commission there. Listing
        # it here as well would put one order in two queues and have staff chase
        # a customer whose debt is already somebody else's to settle.
        if not _ships_on_trust(order):
            return _result(UNPAID, _hours_since(order, now))
        if order.get("packed_at"):
            return _result(COURIER, _hours_since(order, now, "packed_at"))
        return _result(PACK, _hours_since(order, now, "confirmed_at"))
    if status == "confirmed":
        if order.get("packed_at"):
            return _result(COURIER, _hours_since(order, now, "packed_at"))
        return _result(PACK, _hours_since(order, now, "confirmed_at"))
    if status == "dispatched":
        hours = _hours_since(order, now, "dispatched_at", "updated_at")
        # An office pickup has no courier, so it never has a tracking number.
        if not (order.get("tracking_no") or "").strip() \
                and order.get("delivery_method") != "xtraa_office":
            return _result(TRACKING, hours)
        return _result(DELIVERY, hours)
    return _result(UNKNOWN, _hours_since(order, now))


def classify_return(ret: dict, now: datetime) -> dict | None:
    """An open return or replacement is work too. Closed ones are not."""
    if (ret.get("status") or "") in ("closed", "cancelled"):
        return None
    return _result(RETURN, _hours_since(ret, now))


def build(orders: list, pending: dict, returns: list, now: datetime) -> dict:
    """The whole board.

    `orders`  — every order not in CLOSED_STATUSES
    `pending` — {order_code: when its oldest undecided payment arrived}
    `returns` — book_returns rows

    Returns {total, late, old, by_reason, by_stream, orders, old_orders,
    returns}. `orders` and `old_orders` carry the rows, each with an
    `attention` entry, worst first.
    """
    rank = {r: i for i, r in enumerate(REASONS)}
    live, old = [], []
    by_reason = dict.fromkeys(REASONS, 0)
    by_stream = {s: {"label": label, "open": 0, "attention": 0}
                 for s, label in {**STREAMS, OTHER_STREAM: "Other"}.items()}

    for o in orders:
        if (o.get("status") or "") in CLOSED_STATUSES:
            continue
        stream = stream_of(o)
        verdict = classify(o, now, pending_since=pending.get(o.get("order_code")))
        # Unfinished carts are not orders yet, and there are ten of them for
        # every real one.
        if o.get("status") != "collecting" and not (verdict and verdict["old"]):
            by_stream[stream]["open"] += 1
        if not verdict:
            continue
        row = {**o, "stream": stream, "attention": verdict}
        if verdict["old"]:
            old.append(row)
            continue
        live.append(row)
        by_reason[verdict["reason"]] += 1
        by_stream[stream]["attention"] += 1

    open_returns = []
    for r in returns:
        verdict = classify_return(r, now)
        if verdict:
            open_returns.append({"return_code": r.get("return_code"),
                                 "order_code": r.get("order_code"),
                                 "attention": verdict})
            by_reason[RETURN] += 1

    def worst_first(row):
        a = row["attention"]
        age = a["age_hours"]
        return (rank[a["reason"]], -(age if age is not None else float("inf")))

    live.sort(key=worst_first)
    old.sort(key=worst_first)
    verdicts = [r["attention"] for r in (*live, *open_returns)]
    return {
        "total": len(verdicts),
        "late": sum(1 for v in verdicts if v["late"]),
        "old": len(old),
        "by_reason": {r: {"label": REASONS[r], "count": n}
                      for r, n in by_reason.items() if n},
        # An empty "Other" row is noise; a non-empty one is a finding.
        "by_stream": {s: v for s, v in by_stream.items()
                      if s != OTHER_STREAM or v["open"] or v["attention"]},
        "orders": live,
        "old_orders": old,
        "returns": open_returns,
    }


def load(now: datetime | None = None) -> dict:
    """Read the database and build the board. Raises if any read fails: an
    empty board must mean 'nothing to do', never 'could not look'."""
    import db_cloud
    now = now or datetime.now(timezone.utc)
    return build(db_cloud.book_board_orders(CLOSED_STATUSES),
                 db_cloud.pending_book_payments(),
                 db_cloud.book_board_returns(), now)


def digest(board: dict) -> str | None:
    """The owner's message about late work, or None when nothing is late.

    No names, phones or addresses: the ops template needs one short line and
    the detail is on the board.
    """
    counts: dict[str, int] = {}
    for row in (*board["orders"], *board["returns"]):
        if row["attention"]["late"]:
            label = row["attention"]["label"]
            counts[label] = counts.get(label, 0) + 1
    if not counts:
        return None
    n = sum(counts.values())
    parts = ", ".join(f"{label.lower()}: {c}" for label, c in counts.items())
    return f"{n} book order{'s' if n != 1 else ''} running late ({parts})"
