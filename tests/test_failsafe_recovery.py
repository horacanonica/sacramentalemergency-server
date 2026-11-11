"""Failsafe "back online" notice and the ENABLE broadcast (11 Nov 2026).

On 8 Nov 2026 the server's WiFi dropped; the failsafe turned switching
off but its text could not go out. Once the connection has been stable
for 5 minutes the bot now texts every priest (muted too) once per
incident, and when someone texts ENABLE everyone hears who did it.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import requests

from app.failsafe import (
    RECOVERY_STABLE_SECONDS,
    RecoveryWatch,
    check_recovery,
    enter_manual_failsafe,
    format_when,
)
from app.localtime import CALIFORNIA_TZ
from app.ringcentral_client import RingCentralDriverError
from app.rotation import RotationManager
from app.signal_bot import _poll_once
from app.signal_client import IncomingMessage

NUM_MARTIN = "+19165550001"
NUM_BUGNINI = "+19165550002"
NUM_YOUNGTRAD = "+19165550003"
ALL = [NUM_MARTIN, NUM_BUGNINI, NUM_YOUNGTRAD]

FAILSAFE_AT = datetime(2026, 11, 8, 20, 0, tzinfo=CALIFORNIA_TZ)  # Sun Nov 8, 8:00 PM
BACK_AT = datetime(2026, 11, 11, 8, 0, tzinfo=CALIFORNIA_TZ)  # Wed Nov 11, 8:00 AM


class FakeSignal:
    def __init__(self) -> None:
        self.sent: list[tuple[list[str], str, bool]] = []
        self.healthy = True
        self._inbox: list[IncomingMessage] = []

    def is_healthy(self) -> bool:
        return self.healthy

    def queue_incoming(self, sender: str, text: str) -> None:
        self._inbox.append(IncomingMessage(sender_number=sender, text=text, timestamp=0))

    def receive(self):
        msgs, self._inbox = self._inbox, []
        return msgs

    def send(self, to_numbers, message, *, force=False, attachments=None) -> None:
        self.sent.append((list(to_numbers), message, force))


class FakeRC:
    requires_manual_step = False

    def __init__(self) -> None:
        self.reachable = True
        self.applied: list[list[str]] = []

    def read_order(self):
        if not self.reachable:
            raise requests.ConnectionError("network is unreachable")
        return list(ALL)

    def read_ring_list(self):
        return None

    def apply_order(self, ordered):
        if not self.reachable:
            raise RingCentralDriverError("unreachable")
        self.applied.append([p["id"] for p in ordered])

    def send_sms(self, numbers, message):
        if not self.reachable:
            raise RingCentralDriverError("unreachable")


def _manager(priests_config, state_path) -> RotationManager:
    return RotationManager(config_path=priests_config, state_path=state_path)


def _offline_failsafe(rotation, monkeypatch, reason="Signal bot poll failed: see logs on host.", cause=None):
    """Enter failsafe at Sun Nov 8 8:00 PM while nothing can be sent."""
    monkeypatch.setattr("app.rotation.california_now", lambda: FAILSAFE_AT)
    dead = FakeSignal()
    dead.healthy = False
    enter_manual_failsafe(
        rotation, None, None, reason,
        cause=cause if cause is not None else requests.ConnectionError("Network is unreachable"),
    )
    assert rotation.failsafe_active and not rotation.automation_enabled


def _notices(signal: FakeSignal) -> list[tuple[list[str], str, bool]]:
    return [s for s in signal.sent if "back online" in s[1]]


def _run_checks(rotation, signal, rc, watch, start, minutes):
    """One check a minute from `start` for `minutes` minutes."""
    for m in range(minutes + 1):
        check_recovery(rotation, signal, rc, watch, now=start + timedelta(minutes=m))


EXPECTED = (
    "Sacramental Line: Automatic switching was turned off on Sun Nov 8 at 8:00 PM "
    "because the server lost its connection. It's back online as of Wed Nov 11 at 8:00 AM. "
    "Everyone is on the line for now. Text ENABLE to turn the rotation back on."
)


def test_format_when():
    assert format_when(FAILSAFE_AT) == "Sun Nov 8 at 8:00 PM"
    assert format_when(datetime(2026, 11, 11, 0, 5, tzinfo=CALIFORNIA_TZ)) == "Wed Nov 11 at 12:05 AM"
    # Stored UTC-offset timestamps are shown in California time.
    assert format_when("2026-11-09T04:00:00+00:00") == "Sun Nov 8 at 8:00 PM"


def test_notice_sent_once_after_stable_recovery(priests_config, state_path, monkeypatch):
    rotation = _manager(priests_config, state_path)
    _offline_failsafe(rotation, monkeypatch)
    signal, rc, watch = FakeSignal(), FakeRC(), RecoveryWatch()

    # Not before the connection has been good for 5 minutes.
    _run_checks(rotation, signal, rc, watch, BACK_AT, 4)
    assert _notices(signal) == []

    assert check_recovery(rotation, signal, rc, watch, now=BACK_AT + timedelta(seconds=RECOVERY_STABLE_SECONDS))
    notices = _notices(signal)
    assert len(notices) == 1
    numbers, text, force = notices[0]
    assert sorted(numbers) == sorted(ALL)
    assert force is True
    assert text == EXPECTED

    # Never again for this incident, and switching stays off.
    _run_checks(rotation, signal, rc, watch, BACK_AT + timedelta(minutes=6), 30)
    assert len(_notices(signal)) == 1
    assert rotation.failsafe_active and not rotation.automation_enabled
    assert rotation.failsafe_incident["recovery_notice_sent_at"]


def test_not_sent_while_connection_still_failing(priests_config, state_path, monkeypatch):
    rotation = _manager(priests_config, state_path)
    _offline_failsafe(rotation, monkeypatch)
    signal, rc, watch = FakeSignal(), FakeRC(), RecoveryWatch()

    rc.reachable = False
    _run_checks(rotation, signal, rc, watch, BACK_AT, 30)
    assert _notices(signal) == []

    # Flapping: a failed check in the middle restarts the 5-minute window.
    rc.reachable = True
    start = BACK_AT + timedelta(hours=1)
    _run_checks(rotation, signal, rc, watch, start, 3)
    rc.reachable = False
    check_recovery(rotation, signal, rc, watch, now=start + timedelta(minutes=4))
    rc.reachable = True
    _run_checks(rotation, signal, rc, watch, start + timedelta(minutes=5), 4)
    assert _notices(signal) == []

    # Signal daemon down counts as not recovered too.
    signal.healthy = False
    _run_checks(rotation, signal, rc, watch, start + timedelta(minutes=10), 10)
    assert _notices(signal) == []

    signal.healthy = True
    _run_checks(rotation, signal, rc, watch, start + timedelta(minutes=30), 5)
    assert len(_notices(signal)) == 1
    assert "back online as of Wed Nov 11 at 9:30 AM" in _notices(signal)[0][1]


def test_notice_reaches_muted_priests(priests_config, state_path, monkeypatch):
    rotation = _manager(priests_config, state_path)
    rotation.set_notifications_muted("fr_bugnini", True, triggered_by="test")
    rotation.set_notifications_muted("fr_youngtrad", True, triggered_by="test")
    assert rotation.notifiable_numbers() == [NUM_MARTIN]
    _offline_failsafe(rotation, monkeypatch)
    signal, rc, watch = FakeSignal(), FakeRC(), RecoveryWatch()

    _run_checks(rotation, signal, rc, watch, BACK_AT, 5)
    notices = _notices(signal)
    assert len(notices) == 1
    assert NUM_BUGNINI in notices[0][0] and NUM_YOUNGTRAD in notices[0][0]
    assert notices[0][2] is True  # force: bypasses mute / audit pause


def test_not_resent_after_restart(priests_config, state_path, monkeypatch):
    rotation = _manager(priests_config, state_path)
    _offline_failsafe(rotation, monkeypatch)
    signal, rc = FakeSignal(), FakeRC()
    _run_checks(rotation, signal, rc, RecoveryWatch(), BACK_AT, 5)
    assert len(_notices(signal)) == 1

    # Bot restarts: fresh RotationManager from state.json and a fresh watch.
    restarted = _manager(priests_config, state_path)
    assert restarted.failsafe_active
    signal2 = FakeSignal()
    _run_checks(restarted, signal2, rc, RecoveryWatch(), BACK_AT + timedelta(hours=1), 30)
    assert _notices(signal2) == []


def test_incident_survives_restart_before_notice(priests_config, state_path, monkeypatch):
    rotation = _manager(priests_config, state_path)
    _offline_failsafe(rotation, monkeypatch)
    signal, rc = FakeSignal(), FakeRC()
    _run_checks(rotation, signal, rc, RecoveryWatch(), BACK_AT, 3)  # restarted 3 min in
    assert _notices(signal) == []

    restarted = _manager(priests_config, state_path)
    watch = RecoveryWatch()
    start = BACK_AT + timedelta(minutes=10)
    # The 5-minute window starts over with the new process.
    _run_checks(restarted, signal, rc, watch, start, 4)
    assert _notices(signal) == []
    _run_checks(restarted, signal, rc, watch, start + timedelta(minutes=5), 0)
    notices = _notices(signal)
    assert len(notices) == 1
    assert "turned off on Sun Nov 8 at 8:00 PM" in notices[0][1]


def test_failed_send_is_retried_not_lost(priests_config, state_path, monkeypatch):
    from app.signal_client import SignalError

    rotation = _manager(priests_config, state_path)
    _offline_failsafe(rotation, monkeypatch)
    rc, watch = FakeRC(), RecoveryWatch()

    class FlakySignal(FakeSignal):
        fail = True

        def send(self, to_numbers, message, *, force=False, attachments=None):
            if self.fail:
                raise SignalError("timeout")
            super().send(to_numbers, message, force=force)

    signal = FlakySignal()
    _run_checks(rotation, signal, rc, watch, BACK_AT, 5)
    assert rotation.failsafe_incident["recovery_notice_sent_at"] is None
    signal.fail = False
    _run_checks(rotation, signal, rc, watch, BACK_AT + timedelta(minutes=6), 6)
    assert len(_notices(signal)) == 1


def test_no_notice_for_non_connection_failsafes(priests_config, state_path, monkeypatch):
    signal, rc = FakeSignal(), FakeRC()
    # Coverage floor: the failsafe text went out normally; nothing to recover from.
    rotation = _manager(priests_config, state_path)
    _offline_failsafe(rotation, monkeypatch, reason="No priests were available to cover the line.",
                      cause=KeyError("x"))
    _run_checks(rotation, signal, rc, RecoveryWatch(), BACK_AT, 20)
    assert _notices(signal) == []

    # A poll crash from a bug (not a network error) does not claim "back online".
    rotation.set_global_automation(True, triggered_by="test")
    rotation.set_failsafe_active(False)
    _offline_failsafe(rotation, monkeypatch, cause=KeyError("bug"))
    _run_checks(rotation, signal, rc, RecoveryWatch(), BACK_AT, 20)
    assert _notices(signal) == []


def test_ringcentral_write_failure_gets_notice_with_plain_reason(priests_config, state_path, monkeypatch):
    rotation = _manager(priests_config, state_path)
    monkeypatch.setattr("app.rotation.california_now", lambda: FAILSAFE_AT)
    enter_manual_failsafe(rotation, None, None, "Automatic RingCentral update failed")
    signal, rc = FakeSignal(), FakeRC()
    _run_checks(rotation, signal, rc, RecoveryWatch(), BACK_AT, 5)
    notices = _notices(signal)
    assert len(notices) == 1
    assert "because the bot couldn't update RingCentral." in notices[0][1]


def test_legacy_failsafe_without_incident_is_rebuilt(priests_config, state_path, monkeypatch):
    rotation = _manager(priests_config, state_path)
    _offline_failsafe(rotation, monkeypatch)
    state = json.loads(state_path.read_text())
    del state["failsafe_incident"]  # state.json written before this feature
    state_path.write_text(json.dumps(state))

    restarted = _manager(priests_config, state_path)
    incident = restarted.failsafe_incident
    assert incident["started_at"] == FAILSAFE_AT.isoformat()
    signal, rc = FakeSignal(), FakeRC()
    _run_checks(restarted, signal, rc, RecoveryWatch(), BACK_AT, 5)
    assert len(_notices(signal)) == 1


def test_enable_clears_incident(priests_config, state_path, monkeypatch):
    rotation = _manager(priests_config, state_path)
    _offline_failsafe(rotation, monkeypatch)
    rotation.set_global_automation(True, triggered_by="test")
    assert rotation.failsafe_incident is None
    signal, rc = FakeSignal(), FakeRC()
    _run_checks(rotation, signal, rc, RecoveryWatch(), BACK_AT, 10)
    assert _notices(signal) == []
    assert json.loads(state_path.read_text())["failsafe_incident"] is None


def _notifier(signal):
    from app.notifier import EmailConfig, Notifier

    cfg = EmailConfig(smtp_host="", smtp_port=587, smtp_username="", smtp_password="", smtp_from="", alert_to=[])
    return Notifier(signal, cfg, alert_numbers=ALL, numbers_provider=lambda: ALL)


def test_enable_after_failsafe_tells_every_priest_including_muted(priests_config, state_path, monkeypatch):
    rotation = _manager(priests_config, state_path)
    rotation.set_notifications_muted("fr_youngtrad", True, triggered_by="test")
    _offline_failsafe(rotation, monkeypatch)
    signal, rc = FakeSignal(), FakeRC()

    signal.queue_incoming(NUM_BUGNINI, "ENABLE")
    _poll_once(signal, rotation, rc, _notifier(signal))

    assert rotation.automation_enabled and not rotation.failsafe_active
    broadcasts = [s for s in signal.sent if "turned automatic switching back ON" in s[1]]
    assert len(broadcasts) == 1
    numbers, text, force = broadcasts[0]
    assert sorted(numbers) == sorted([NUM_MARTIN, NUM_YOUNGTRAD])  # sender gets his own reply
    assert force is True
    assert text == (
        "Sacramental Line: Fr Bugnini SSPX turned automatic switching back ON. "
        "The failsafe is cleared and the ring follows the normal day-off, "
        "vacation and recollection schedule again."
    )
    sender_replies = [s for s in signal.sent if s[0] == [NUM_BUGNINI]]
    assert any("scheduling is back ON" in s[1] for s in sender_replies)


def test_plain_enable_without_failsafe_is_unchanged(priests_config, state_path):
    rotation = _manager(priests_config, state_path)
    rotation.set_global_automation(False, triggered_by="test")
    signal, rc = FakeSignal(), FakeRC()

    signal.queue_incoming(NUM_BUGNINI, "ENABLE")
    _poll_once(signal, rotation, rc, _notifier(signal))

    assert rotation.automation_enabled
    assert not [s for s in signal.sent if "turned automatic switching back ON" in s[1]]


def test_bot_loop_checks_recovery_only_after_a_good_poll(priests_config, state_path, monkeypatch):
    import pytest

    import app.signal_bot as bot

    rotation = _manager(priests_config, state_path)
    calls: list[str] = []
    polls = iter(["ok", "fail", "ok"])

    def fake_poll(*args):
        if next(polls) == "fail":
            raise requests.ConnectionError("down")

    class Stop(Exception):
        pass

    def fake_sleep(_):
        if len(calls) >= 3:
            raise Stop

    def fake_check(rot, sig, rc, watch, now=None):
        calls.append("check")

    def fake_failsafe(*args, **kwargs):
        calls.append("failsafe:" + type(kwargs.get("cause")).__name__)

    monkeypatch.setattr(bot, "_poll_once", fake_poll)
    monkeypatch.setattr(bot, "check_recovery", fake_check)
    monkeypatch.setattr(bot, "enter_manual_failsafe", fake_failsafe)
    monkeypatch.setattr(bot.time, "sleep", fake_sleep)
    with pytest.raises(Stop):
        bot.run_bot_loop(FakeSignal(), rotation, FakeRC(), _notifier(FakeSignal()), poll_interval_seconds=0)
    assert calls == ["check", "failsafe:ConnectionError", "check"]
