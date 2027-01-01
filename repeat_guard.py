"""Never send a customer the same message twice.

Every automated message to a customer passes through here on its way out
(whatsapp_notify._send and the button/list sender). conversation_log already
holds what was said, so it is the memory; nothing new is stored per customer.

The rule depends on why the message is going out:

* **Answering a customer** (inside `customer_turn`): the text is a repeat if it
  is what the bot said last time. Saying it again means the bot did not
  understand, so if the turn ends with nothing said, the customer gets the
  Printosky number instead (once) and staff are alerted. A prompt may come back
  later in an order, after other messages: tapping "Edit" a second time has to
  reopen the edit menu.
* **Anything else** (crons, payment webhooks, the store PC): the text is a
  repeat if the customer has not written since it was last sent.
* **The handoff text itself**: once in 24 hours, whatever happens.

Two webhooks for one customer often run at the same instant, and neither sees
the other's message in the log. So each send also claims a row in
processed_webhooks, whose primary key lets exactly one through.

Not guarded: staff numbers, `repeats_ok()` (a person typed it, or a login code),
files, and approved templates (each has its own once-only marker).

If the log cannot be read the message is SENT, and the failure is reported: a
repeat is a smaller harm than a customer left without an answer.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import logging
import os
from datetime import datetime, timedelta, timezone

from customer_contact import HANDOFF_TEXT

logger = logging.getLogger(__name__)

LOOKBACK_DAYS = 30
REPLY_WINDOW = timedelta(hours=24)
BATCH_GAP = timedelta(seconds=30)   # messages of one bot answer leave together
MAX_ROWS = 60
BODY_MAX = 2000                     # db_cloud.log_message stores this much

_turn: contextvars.ContextVar = contextvars.ContextVar("customer_turn", default=None)
_repeats_ok: contextvars.ContextVar = contextvars.ContextVar("repeats_ok", default=False)
_lookup_failed = False


def _digits(phone) -> str:
    d = "".join(ch for ch in str(phone or "").split("@")[0] if ch.isdigit())
    return "91" + d if len(d) == 10 else d


def _staff_numbers() -> set[str]:
    nums = {
        os.environ.get("PAYMENT_VERIFIER_PHONE", "919072034907"),
        os.environ.get("ANU_ALERT_PHONE", ""),
        os.environ.get("STORE_WHATSAPP_PHONE", "919495706405"),
        os.environ.get("OWNER_ALERT_PHONE", "918089699436"),
        os.environ.get("OWNER_PHONE", ""),
        os.environ.get("BOOK_ALERT_PHONE", "919446903907"),
    }
    return {_digits(n) for n in nums if n}


class Turn:
    """One customer message being answered."""

    def __init__(self, phone: str, text: str | None):
        self.phone = _digits(phone)
        self.text = text
        self.sent = False       # something reached the customer
        self.held = False       # a repeat was held back


class Ticket:
    """Leave to send one message. `key` is the claim to release if it fails."""

    def __init__(self, phone: str, key: str | None = None):
        self.phone = phone
        self.key = key


@contextlib.contextmanager
def repeats_ok():
    """The same text may go out again: a person typed it, or asked for it."""
    token = _repeats_ok.set(True)
    try:
        yield
    finally:
        _repeats_ok.reset(token)


@contextlib.contextmanager
def customer_turn(phone: str, text: str | None = None):
    """Wrap the handling of one inbound message.

    `text` is what they typed; None for a button tap or a file, where a held
    repeat needs no follow-up because the answer is the message just above.
    """
    turn = Turn(phone, text)
    token = _turn.set(turn)
    try:
        yield turn
        if turn.held and not turn.sent and turn.text is not None:
            from routing.handoff import bot_is_stuck
            bot_is_stuck(turn)
    finally:
        _turn.reset(token)


def _when(row: dict) -> datetime:
    ts = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _last_answer(rows: list[dict]) -> list[dict]:
    """What the bot said last time, from rows newest first.

    The handoff text is stepped over: after "menu, handoff", the menu is still
    the last thing said, or the two would alternate for ever.
    """
    batch: list[dict] = []
    for row in rows:
        if row.get("direction") == "inbound":
            if batch:
                break
            continue
        if row.get("body") == HANDOFF_TEXT:
            continue
        if batch and _when(batch[-1]) - _when(row) > BATCH_GAP:
            break
        batch.append(row)
    return batch


def is_repeat(rows: list[dict], body: str, *, replying: bool,
              now: datetime | None = None) -> bool:
    """Pure decision. `rows` is this customer's log, newest first."""
    now = now or datetime.now(timezone.utc)
    body = body[:BODY_MAX]
    if body == HANDOFF_TEXT:
        return any(r.get("direction") == "outbound" and r.get("body") == body
                   and now - _when(r) < REPLY_WINDOW for r in rows)
    if replying:
        return any(r.get("body") == body and now - _when(r) < REPLY_WINDOW
                   for r in _last_answer(rows))
    for row in rows:
        if row.get("direction") == "inbound":
            return False
        if row.get("body") == body:
            return True
    return False


def _recent(phone: str) -> list[dict]:
    from db_cloud import _client
    since = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)).isoformat()
    res = (_client().table("conversation_log")
           .select("id,direction,body,created_at")
           .eq("phone", phone).eq("channel", "whatsapp")
           .gte("created_at", since)
           .order("created_at", desc=True).limit(MAX_ROWS).execute())
    return res.data or []


def _claim(key: str) -> bool:
    """True if this process is the one that may send. Raises on a real error."""
    from db_cloud import _client
    try:
        _client().table("processed_webhooks").insert(
            {"event_id": key, "handler": "outbound"}).execute()
        return True
    except Exception as exc:
        msg = str(exc).lower()
        if "duplicate" in msg or "23505" in msg:
            return False
        raise


def _health(ok: bool, detail: str = "") -> None:
    """Report the guard failing, and its recovery. Quiet while healthy."""
    global _lookup_failed
    if ok and not _lookup_failed:
        return
    _lookup_failed = not ok
    from ops_watchdog import report
    report("whatsapp.repeat_guard", ok,
           detail or "repeat check is working again")


def before_send(phone: str, body) -> Ticket | None:
    """Leave to send, or None if the customer already has this message."""
    who = _digits(phone)
    if (not isinstance(body, str) or _repeats_ok.get()
            or not os.environ.get("SUPABASE_URL") or who in _staff_numbers()):
        return Ticket(who)

    turn = _turn.get()
    replying = bool(turn and turn.phone == who)
    try:
        rows = _recent(who)
        if is_repeat(rows, body, replying=replying):
            if replying and body != HANDOFF_TEXT:
                turn.held = True
            logger.info("repeat held back for %s: %r", who, body[:60])
            return None
        # Two senders that saw the same log get the same key; only one wins.
        # The minute is there so that a failed send can be tried again.
        last = next((r.get("id") for r in rows if r.get("direction") == "outbound"
                     and r.get("body") == body[:BODY_MAX]), 0)
        minute = int(datetime.now(timezone.utc).timestamp() // 60)
        key = "say:" + hashlib.sha256(
            f"{who}|{last}|{minute}|{body}".encode()).hexdigest()[:40]
        if not _claim(key):
            logger.info("already being sent to %s: %r", who, body[:60])
            return None
        _health(True)
        return Ticket(who, key)
    except Exception as exc:
        logger.error("repeat check failed for %s: %s", who, exc)
        _health(False, f"could not check for repeats, so messages go out "
                       f"unchecked: {exc}")
        return Ticket(who)


def after_send(ticket: Ticket, ok: bool) -> None:
    if ok:
        mark_sent(ticket.phone)
    elif ticket.key:
        try:
            from db_cloud import _client
            _client().table("processed_webhooks").delete().eq(
                "event_id", ticket.key).execute()
        except Exception as exc:
            logger.error("could not release send claim %s: %s", ticket.key, exc)


def mark_sent(phone: str) -> None:
    """Something (a message or a file) reached this customer in this turn."""
    turn = _turn.get()
    if turn and turn.phone == _digits(phone):
        turn.sent = True
