# -*- coding: utf-8 -*-
"""Per-order UPI payment intents, and the QR images that carry them.

Before this existed, every book payment was collected with one static QR that
named no amount and no order. Two things followed from that, and both cost real
money:

  * the customer typed the amount themselves, so they could pay the wrong one;
  * the payment arrived carrying nothing that tied it to an order, so matching
    it was a person reading a reference off a bank app by eye. An order whose
    payer mistyped that reference could not be verified at all.

A UPI intent fixes both. `am` locks the amount, and `tr` carries the order code,
so the payment identifies itself. Everything here builds that one string; the
QR is only a way of handing it to a phone camera.

    upi://pay?pa=<vpa>&pn=<payee>&am=325.00&cu=INR&tn=<note>&tr=<order code>

WHAT THIS DOES NOT DO: it does not tell anyone the money arrived. It makes
reconciliation *possible* — the daily SIB statement can be matched against
`tr` — but nothing here watches a bank. Until that match is built, a payment is
still confirmed by a person.

UNVERIFIED, and worth knowing before leaning on it: whether SIB surfaces `tr`
back on the statement for a BHQR merchant collection. The spec says it should.
One test payment settles it. Until someone has looked at a statement and seen
the reference, treat `tr` as a hope, not a fact — the amount lock and the note
stand on their own either way.
"""
import io
import os
import re
from urllib.parse import quote

# The single payee for book money: Printosky's own SIB merchant account, read off
# the QR stand the owner photographed on 2027-01-02. It is NOT
# bhqr.2323001A@sib, which is Oxygen Students Paradise's account and was used
# here by mistake until that day.
PAYEE_VPA  = os.environ.get("UPI_PAYEE_VPA", "msqr.printosky@sib")
PAYEE_NAME = os.environ.get("UPI_PAYEE_NAME", "PRINTOSKY")
# Merchant category the bank registered for that account. Sent only with it.
PAYEE_MCC  = {"msqr.printosky@sib": "2741"}

# UPI caps the reference; the spec allows 35 characters. An order code is 19
# once its hyphens are gone, so this is headroom, not a constraint we meet.
_TR_MAX = 35


class UpiIntentError(ValueError):
    """The intent could not be built, so there is nothing safe to show."""


def clean_reference(order_code: str) -> str:
    """Order code → the `tr` value: uppercase letters and digits only.

    UPI references are alphanumeric, so `XTR-20270101-F6BA4733` has to lose its
    hyphens. The mapping back is unambiguous, which is the point: a reference
    read off a statement must identify exactly one order.
    """
    ref = re.sub(r"[^A-Za-z0-9]", "", str(order_code or "")).upper()
    return ref[:_TR_MAX]


def build_intent(order_code: str, amount: float, *,
                 vpa: str | None = None, payee: str | None = None,
                 note: str | None = None) -> str:
    """Build the `upi://pay?…` string for one payment.

    `amount` is what the customer is being asked for now. The caller states it,
    because on a part-paid order that is the balance and not the order total.

    Raises UpiIntentError rather than returning a half-built string: a payment
    link that is wrong in a way nobody notices is worse than no link, because
    the customer pays and believes they are done.
    """
    ref = clean_reference(order_code)
    if not ref:
        raise UpiIntentError(f"order code has no usable reference: {order_code!r}")
    try:
        amt = round(float(amount), 2)
    except (TypeError, ValueError):
        raise UpiIntentError(f"amount is not a number: {amount!r}")
    if amt <= 0:
        raise UpiIntentError(f"amount must be positive, got {amt}")
    # UPI apps reject more than two decimals, and a rupee figure never needs
    # more. Formatting (rather than trusting the float) also keeps 325 from
    # going out as "325.0", which some apps read as malformed.
    # A blank override means "not given" — fall back to the house account
    # rather than raising, and treat whitespace the same as empty.
    target_vpa = (vpa or "").strip() or PAYEE_VPA.strip()
    if "@" not in target_vpa:
        raise UpiIntentError(f"payee VPA looks wrong: {target_vpa!r}")
    params = [
        ("pa", target_vpa),
        ("pn", (payee or PAYEE_NAME).strip()),
        ("am", f"{amt:.2f}"),
        ("cu", "INR"),
        ("tn", (note or f"Printosky {order_code}").strip()),
        ("tr", ref),
    ]
    if target_vpa in PAYEE_MCC:
        params.append(("mc", PAYEE_MCC[target_vpa]))
    # safe="" so that @ in the VPA and any space in the payee name or note are
    # percent-encoded. An unencoded space silently truncates the intent in some
    # apps, dropping everything after it — including the amount.
    return "upi://pay?" + "&".join(f"{k}={quote(str(v), safe='')}" for k, v in params)


def build_qr_png(intent: str, *, scale: int = 8, border: int = 4) -> bytes:
    """Render an intent as a PNG.

    Error correction 'm' (~15%): a payment QR is scanned off a phone screen or
    a printed slip, not a scuffed carton, and a denser code is harder for an
    older camera to lock onto.

    border=4 is the quiet zone the QR spec requires, and it is not decorative:
    at 3 the symbol still *looks* right and still renders, but decoders that
    hold to the spec fail to find it at all. Verified here — OpenCV reads the
    4-module version and cannot even locate the finder patterns at 3.
    """
    import segno                      # imported here: only the QR path needs it
    buf = io.BytesIO()
    segno.make(intent, error="m").save(buf, kind="png", scale=scale, border=border)
    return buf.getvalue()


def qr_data_uri(intent: str, *, scale: int = 8, border: int = 4) -> str:
    """The same PNG as a `data:` URI, for embedding straight into a page."""
    import base64
    return "data:image/png;base64," + base64.b64encode(
        build_qr_png(intent, scale=scale, border=border)).decode("ascii")


def payment_links(order_code: str, amount: float, **kw) -> dict:
    """Everything a page or a message needs to ask for one payment.

    Returns {intent, qr_data_uri, amount, reference, vpa}. The caller decides
    how to show it: on a phone the intent is a tappable link that opens the
    payment app with the amount already filled, which beats asking someone to
    scan a code on the screen they are holding.
    """
    intent = build_intent(order_code, amount, **kw)
    return {
        "intent":       intent,
        "qr_data_uri":  qr_data_uri(intent),
        "amount":       round(float(amount), 2),
        "reference":    clean_reference(order_code),
        "vpa":          (kw.get("vpa") or "").strip() or PAYEE_VPA.strip(),
    }
