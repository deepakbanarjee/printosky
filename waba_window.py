# -*- coding: utf-8 -*-
"""Keep Anu's WhatsApp window open, and say so loudly when it closes.

Meta lets a business send free-form WhatsApp messages to someone only within
24 hours of that person's last message to it. Outside that window only approved
templates go through.

Anu verifies every book payment, and the bot reaches her constantly: payment
screenshots to check, Full / Part / Not-received prompts, order forwards. Those
are free-form. If she has not messaged the Printosky number in 24 hours the
window shuts and they stop arriving — and nothing about that looks like a
failure from the shop's side. The sends return success. The screenshots simply
never reach her, and orders sit in payment_review until somebody wonders why.

So she has to send one message a day. This reminds her before the window shuts,
through the approved ops template, which is the one thing that still gets
through when it already has.

The reminder deduplicates against conversation_log rather than any stored
state: a reminder already sent since her last inbound is in the log, and the
cron box is a fresh lambda every run with nothing else to remember it by.
"""
import logging
import os
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

# Meta's customer-service window.
WINDOW_HOURS = 24.0

# How long before it shuts to nudge her. Three hours is enough for her to see
# it and reply without it arriving so early that the window lapses anyway.
REMIND_BEFORE_HOURS = float(os.environ.get("WABA_REMIND_BEFORE_HOURS", "3"))

# Marks our own reminders in conversation_log so one window gets one nudge.
# It goes in the message body, so it has to read naturally to Anu too.
REMINDER_MARKER = "WhatsApp window"


def window_state(last_inbound: datetime | None, now: datetime, *,
                 window_hours: float = WINDOW_HOURS,
                 remind_before_hours: float = REMIND_BEFORE_HOURS) -> dict:
    """What state the 24h window is in. Pure: no clock, no database.

    Returns {open, lapsed, hours_left, expires_at, should_remind}.

    `hours_left` goes negative once the window has shut, which is what the
    alert quotes — "shut 5 hours ago" tells staff how much has been missed,
    where "shut" alone does not.
    """
    if last_inbound is None:
        # No inbound ever recorded. Treat it as shut: it either genuinely is,
        # or the log is not capturing her messages, and both need a person.
        #
        # No nudge, for the same reason any shut window gets none — and because
        # with no inbound there is no window to deduplicate against, so an
        # hourly cron would message her every hour instead of once.
        return {"open": False, "lapsed": True, "hours_left": None,
                "expires_at": None, "should_remind": False}
    if last_inbound.tzinfo is None:
        last_inbound = last_inbound.replace(tzinfo=timezone.utc)
    expires = last_inbound + timedelta(hours=window_hours)
    hours_left = (expires - now).total_seconds() / 3600.0
    return {
        "open":       hours_left > 0,
        "lapsed":     hours_left <= 0,
        "hours_left": hours_left,
        "expires_at": expires,
        # Only while it is still open. Once it has shut, a nudge is no longer
        # preventive and the alert below is what matters.
        "should_remind": 0 < hours_left <= remind_before_hours,
    }


def _reminder_text(hours_left: float) -> str:
    whole = max(1, int(round(hours_left)))
    return (f"Please send any message to the Printosky WhatsApp number in the next "
            f"{whole} hour{'s' if whole != 1 else ''} to keep the {REMINDER_MARKER} "
            f"open. Payment screenshots and Full/Part prompts stop reaching you "
            f"when it closes.")


def check_and_remind(*, now: datetime | None = None) -> dict:
    """One sweep: look at the window, nudge or alert as needed.

    Returns a small dict describing what it did, which the cron endpoint
    returns as its body so a failing sweep is visible in the workflow log and
    not only in WhatsApp.
    """
    import book_bot
    import db_cloud
    from ops_watchdog import report

    now = now or datetime.now(timezone.utc)
    phone = book_bot.VERIFIER_PHONE

    last_in = db_cloud.last_inbound_at(phone)
    state = window_state(last_in, now)

    # Fail loud: the window being shut is a live outage for payment
    # verification, not a tidy-up item. It recovers by itself the moment she
    # replies, and report() announces that too.
    if state["lapsed"]:
        left = state["hours_left"]
        how_long = (f"{abs(left):.0f}h ago" if left is not None else "at some point")
        report("waba.verifier_window", False,
               f"Anu's 24h WhatsApp window shut {how_long}. Payment screenshots and "
               f"Full/Part prompts are NOT reaching her — the sends succeed and the "
               f"messages do not arrive. She must message the Printosky number.")
    else:
        report("waba.verifier_window", True,
               "Anu's WhatsApp window is open; payment prompts are reaching her")

    if not state["should_remind"]:
        return {"ok": True, "reminded": False,
                "hours_left": state["hours_left"], "lapsed": state["lapsed"]}

    # One nudge per window. Her last inbound opened this one, so a reminder
    # logged after it belongs to this window and she has already had it.
    if last_in is not None and db_cloud.outbound_contains_since(
            phone, last_in, REMINDER_MARKER):
        return {"ok": True, "reminded": False, "already": True,
                "hours_left": state["hours_left"], "lapsed": False}

    from whatsapp_notify import send_ops_alert
    sent = send_ops_alert(phone, _reminder_text(state["hours_left"]),
                          now.strftime("%d %b, %I:%M %p UTC"))
    if not sent:
        report("waba.verifier_reminder", False,
               "could not send Anu the reminder to keep her WhatsApp window open. "
               "Tell her by phone, or payment verification stops when it shuts.")
    else:
        report("waba.verifier_reminder", True, "window reminders are going out")
    return {"ok": bool(sent), "reminded": bool(sent),
            "hours_left": state["hours_left"], "lapsed": False}
