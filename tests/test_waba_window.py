# -*- coding: utf-8 -*-
"""Keeping the verifier's 24h WhatsApp window open (waba_window.py).

The failure this guards against is a silent one: when Anu's window shuts, the
bot's sends to her still report success and the messages simply never arrive.
So the tests care as much about the alert as about the reminder.
"""
from datetime import datetime, timedelta, timezone

import pytest

import waba_window as ww

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)


def _state(hours_ago, **kw):
    return ww.window_state(NOW - timedelta(hours=hours_ago), NOW, **kw)


# ── the pure window maths ─────────────────────────────────────────────────────

@pytest.mark.unit
@pytest.mark.parametrize("hours_ago,expected_left", [
    (0, 24.0), (1, 23.0), (12, 12.0), (21, 3.0), (23.5, 0.5),
])
def test_hours_left_counts_down_from_the_last_inbound(hours_ago, expected_left):
    assert _state(hours_ago)["hours_left"] == pytest.approx(expected_left)


@pytest.mark.unit
@pytest.mark.parametrize("hours_ago", [0, 1, 12, 20, 23.9])
def test_the_window_is_open_inside_twenty_four_hours(hours_ago):
    s = _state(hours_ago)
    assert s["open"] is True and s["lapsed"] is False


@pytest.mark.unit
@pytest.mark.parametrize("hours_ago", [24, 24.1, 48, 200])
def test_the_window_is_shut_past_twenty_four_hours(hours_ago):
    s = _state(hours_ago)
    assert s["open"] is False and s["lapsed"] is True
    assert s["hours_left"] <= 0


@pytest.mark.unit
@pytest.mark.parametrize("hours_ago", [21.01, 22, 23, 23.99])
def test_it_nudges_inside_the_last_three_hours(hours_ago):
    assert _state(hours_ago)["should_remind"] is True


@pytest.mark.unit
@pytest.mark.parametrize("hours_ago", [0, 5, 15, 20.9])
def test_it_does_not_nudge_while_there_is_plenty_of_time(hours_ago):
    assert _state(hours_ago)["should_remind"] is False


@pytest.mark.unit
@pytest.mark.parametrize("hours_ago", [24, 30, 100])
def test_it_does_not_nudge_once_the_window_has_already_shut(hours_ago):
    """A nudge is preventive. Past the deadline the ops alert is the thing that
    matters, and a second message would only bury it."""
    assert _state(hours_ago)["should_remind"] is False


@pytest.mark.unit
def test_the_nudge_threshold_is_configurable():
    assert _state(20, remind_before_hours=6)["should_remind"] is True
    assert _state(20, remind_before_hours=1)["should_remind"] is False


@pytest.mark.unit
def test_no_inbound_on_record_counts_as_shut():
    """Either it genuinely is shut, or the log is not capturing her messages.
    Both need a person, and assuming "open" would hide whichever it is."""
    s = ww.window_state(None, NOW)
    assert s["lapsed"] is True and s["open"] is False
    # And no nudge: there is no window to deduplicate a nudge against, so an
    # hourly cron would send one every hour instead of once.
    assert s["should_remind"] is False


@pytest.mark.unit
def test_a_naive_timestamp_is_read_as_utc_not_rejected():
    naive = (NOW - timedelta(hours=2)).replace(tzinfo=None)
    assert ww.window_state(naive, NOW)["hours_left"] == pytest.approx(22.0)


# ── the sweep ─────────────────────────────────────────────────────────────────

@pytest.fixture
def swept(monkeypatch):
    """Stub everything the sweep touches; record what it did."""
    seen = {"alerts": [], "sent": [], "dedup_checked": False}

    import book_bot
    import db_cloud
    import ops_watchdog
    import whatsapp_notify

    monkeypatch.setattr(book_bot, "VERIFIER_PHONE", "919072034907", raising=False)
    monkeypatch.setattr(ops_watchdog, "report",
                        lambda check, ok, detail="", **k: seen["alerts"].append((check, ok, detail)) or True)
    monkeypatch.setattr(whatsapp_notify, "send_ops_alert",
                        lambda phone, summary, when, fallback=None:
                        seen["sent"].append((phone, summary)) or True)

    def _set(hours_ago, already=False, send_ok=True):
        last = None if hours_ago is None else NOW - timedelta(hours=hours_ago)
        monkeypatch.setattr(db_cloud, "last_inbound_at", lambda p: last, raising=False)

        def _dedup(p, since, marker):
            seen["dedup_checked"] = True
            return already
        monkeypatch.setattr(db_cloud, "outbound_contains_since", _dedup, raising=False)
        monkeypatch.setattr(whatsapp_notify, "send_ops_alert",
                            lambda phone, summary, when, fallback=None:
                            seen["sent"].append((phone, summary)) or send_ok)
        return ww.check_and_remind(now=NOW)

    seen["run"] = _set
    return seen


@pytest.mark.unit
def test_a_healthy_window_sends_nothing(swept):
    out = swept["run"](2)
    assert out["reminded"] is False
    assert swept["sent"] == []
    assert ("waba.verifier_window", True, ) == swept["alerts"][0][:2] + ()


@pytest.mark.unit
def test_it_nudges_her_when_the_window_is_nearly_up(swept):
    out = swept["run"](22)
    assert out["reminded"] is True
    assert len(swept["sent"]) == 1
    phone, summary = swept["sent"][0]
    assert phone == "919072034907"
    assert ww.REMINDER_MARKER in summary
    # She should be told why it matters, not just asked to tap something.
    assert "screenshot" in summary.lower()


@pytest.mark.unit
def test_one_nudge_per_window(swept):
    """The cron runs hourly and the window's last three hours span three runs.
    Without this she would be messaged three times for one window."""
    out = swept["run"](22, already=True)
    assert out["reminded"] is False and out["already"] is True
    assert swept["sent"] == []
    assert swept["dedup_checked"] is True


@pytest.mark.unit
def test_a_shut_window_raises_an_alert_naming_what_is_being_missed(swept):
    out = swept["run"](30)
    assert out["lapsed"] is True
    failed = [a for a in swept["alerts"] if a[0] == "waba.verifier_window" and a[1] is False]
    assert failed, "a shut window must alert"
    detail = failed[0][2]
    assert "NOT reaching her" in detail
    assert "succeed" in detail          # says the sends look fine, which is the trap


@pytest.mark.unit
def test_a_shut_window_sends_her_no_nudge(swept):
    swept["run"](30)
    assert swept["sent"] == []


@pytest.mark.unit
def test_an_open_window_clears_the_alert(swept):
    """report(ok=True) is how ops_watchdog announces recovery, so the console
    stops showing a window that has since reopened."""
    swept["run"](1)
    assert ("waba.verifier_window", True) in [(a[0], a[1]) for a in swept["alerts"]]


@pytest.mark.unit
def test_a_failed_nudge_is_itself_alerted(swept):
    """Silently failing to send the reminder would let the window shut with
    nobody told — the exact failure this whole sweep exists to prevent."""
    out = swept["run"](22, send_ok=False)
    assert out["reminded"] is False and out["ok"] is False
    assert any(a[0] == "waba.verifier_reminder" and a[1] is False for a in swept["alerts"])


@pytest.mark.unit
def test_no_inbound_on_record_alerts_rather_than_staying_quiet(swept):
    out = swept["run"](None)
    assert out["lapsed"] is True
    assert any(a[0] == "waba.verifier_window" and a[1] is False for a in swept["alerts"])
    # It must not crash on the missing timestamp either: this sweep runs
    # hourly, and a 500 here would fail the workflow on every run.
    assert swept["sent"] == []
