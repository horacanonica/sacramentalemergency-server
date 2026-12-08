"""'Move to a different day of the week' (1 Mon ... 5 Fri):
- Availability > Day off > MOVE
- the vacation cover prompt: 1 keep day off / 2 skip / 3 move
Both reuse the one-week "move" in week_day_off_overrides."""
from __future__ import annotations

from datetime import date, datetime

import pytest

from app.localtime import CALIFORNIA_TZ
from app.scheduler import _cover_prompt_message
from app.signal_bot import _poll_once
from tests.test_signal_bot import (
    NUM_BUGNINI,
    NUM_MARTIN,
    FakeSignalClient,
    ManualModeDriver,
    make_manager,
    make_notifier,
    open_availability,
)


def at(day: int, hour: int = 12, month: int = 12) -> datetime:
    return datetime(2026, month, day, hour, 0, tzinfo=CALIFORNIA_TZ)


@pytest.fixture
def clock(monkeypatch):
    # Monday 7 Dec 2026, 9 PM: after 8 PM, so the ring day is Tue 8 Dec.
    state = {"now": at(7, 21)}
    monkeypatch.setattr("app.localtime.california_now", lambda: state["now"])
    monkeypatch.setattr("app.rotation.california_now", lambda: state["now"])

    def set_now(value: datetime) -> None:
        state["now"] = value

    return set_now


def off(mgr, pid, day: datetime) -> bool:
    return not mgr.is_available(pid, day)


def _say(signal_client, rotation, rc_driver, notifier, *texts, sender=NUM_MARTIN):
    for text in texts:
        signal_client.queue_incoming(sender, text)
        _poll_once(signal_client, rotation, rc_driver, notifier)


# ------------------------------------------------ rotation: this-week move


def test_move_after_skip_uses_this_week_not_next(priests_config, state_path, clock):
    mgr = make_manager(priests_config, state_path)
    mgr.set_day_off("fr_martin", "Tuesday", triggered_by="test")
    mgr.set_week_day_off_override(date(2026, 12, 7), "fr_martin", "skip", triggered_by="test")
    assert not off(mgr, "fr_martin", at(8))  # skipped Tuesday

    moved = mgr.move_day_off_for_week_of("fr_martin", "Wednesday", triggered_by="test")
    assert moved == date(2026, 12, 9)
    assert not off(mgr, "fr_martin", at(8))  # Tue 8 Dec: available
    assert off(mgr, "fr_martin", at(8, 21))  # Tue 8 PM starts Wednesday's day off
    assert off(mgr, "fr_martin", at(9))  # Wed 9 Dec: off
    assert not off(mgr, "fr_martin", at(9, 21))
    assert off(mgr, "fr_martin", at(15))  # next Tuesday: standing day off back
    assert mgr.standing_day_off("fr_martin") == "Tuesday"


def test_move_to_day_already_passed_goes_to_next_week(priests_config, state_path, clock):
    mgr = make_manager(priests_config, state_path)
    mgr.set_day_off("fr_martin", "Thursday", triggered_by="test")
    moved = mgr.move_day_off_for_week_of("fr_martin", "Monday", triggered_by="test")
    assert moved == date(2026, 12, 14)


# --------------------------------------- Signal: Availability > Day off > MOVE


def _availability(priests_config, state_path):
    rotation = make_manager(priests_config, state_path)
    sc = FakeSignalClient()
    notifier = make_notifier(sc)
    rc = ManualModeDriver()
    open_availability(sc, rotation, rc, notifier)
    _say(sc, rotation, rc, notifier, "ME")
    return rotation, sc, notifier, rc


def test_day_off_prompt_offers_move_line(priests_config, state_path, clock):
    rotation, sc, notifier, rc = _availability(priests_config, state_path)
    _say(sc, rotation, rc, notifier, "DAY OFF")
    assert "Which day?" in sc.sent[-1][1]
    assert "Move to a different day of the week: reply MOVE" in sc.sent[-1][1]


def test_move_menu_numbered_days_moves_this_week_only(priests_config, state_path, clock):
    rotation, sc, notifier, rc = _availability(priests_config, state_path)
    rotation.set_day_off("fr_martin", "Tuesday", triggered_by="test")
    rotation.set_week_day_off_override(date(2026, 12, 7), "fr_martin", "skip", triggered_by="test")
    _say(sc, rotation, rc, notifier, "DAY OFF", "MOVE")
    assert rotation.pending_confirmation("fr_martin")["type"] == "menu_day_off_move_day"
    menu = sc.sent[-1][1]
    for line in ("1. Mon", "2. Tues", "3. Wed", "4. Thurs", "5. Fri"):
        assert line in menu

    _say(sc, rotation, rc, notifier, "3")
    assert "Wednesday 12/09 only" in sc.sent[-2][1]
    assert rotation.standing_day_off("fr_martin") == "Tuesday"
    assert not off(rotation, "fr_martin", at(8))
    assert off(rotation, "fr_martin", at(9))
    assert off(rotation, "fr_martin", at(15))


def test_move_menu_bad_reply_asks_again(priests_config, state_path, clock):
    rotation, sc, notifier, rc = _availability(priests_config, state_path)
    rotation.set_day_off("fr_martin", "Tuesday", triggered_by="test")
    _say(sc, rotation, rc, notifier, "DAY OFF", "Move to a different day of the week", "9")
    assert rotation.pending_confirmation("fr_martin")["type"] == "menu_day_off_move_day"
    assert "1-5" in sc.sent[-1][1]


def test_day_off_weekday_reply_still_asks_scope(priests_config, state_path, clock):
    rotation, sc, notifier, rc = _availability(priests_config, state_path)
    rotation.set_day_off("fr_martin", "Tuesday", triggered_by="test")
    _say(sc, rotation, rc, notifier, "DAY OFF", "Fri")
    assert rotation.pending_confirmation("fr_martin")["type"] == "menu_day_off_scope"


# --------------------------------------------- Signal: vacation cover prompt


def _cover(priests_config, state_path):
    rotation = make_manager(priests_config, state_path)
    rotation.set_day_off("fr_bugnini", "Tuesday", triggered_by="test")
    rotation.set_vacation("fr_youngtrad", date(2026, 12, 7), date(2026, 12, 11), triggered_by="test")
    rotation.set_pending_confirmation(
        "fr_bugnini",
        {
            "type": "absence_cover_confirm",
            "week_start": "2026-12-07",
            "current_day_off": "Tuesday",
            "away_names": ["Fr Youngtrad FSSP"],
            "vacation_end": "2026-12-11",
        },
    )
    sc = FakeSignalClient()
    return rotation, sc, make_notifier(sc), ManualModeDriver()


def test_cover_prompt_lists_keep_skip_move():
    text = _cover_prompt_message(
        {"away_names": ["Fr. X"], "vacation_end": "2026-12-11", "day_off": "Tuesday"}
    )
    assert "1. Keep day off" in text
    assert "2. Skip" in text
    assert "3. Move to a different day of the week" in text


def test_cover_keep_keeps_day_off_during_peer_vacation(priests_config, state_path, clock):
    rotation, sc, notifier, rc = _cover(priests_config, state_path)
    assert not off(rotation, "fr_bugnini", at(8))  # peer vacation: auto-skipped
    _say(sc, rotation, rc, notifier, "1", sender=NUM_BUGNINI)
    assert rotation.pending_confirmation("fr_bugnini") is None
    assert "keep your Tuesday" in sc.sent[-1][1]
    assert off(rotation, "fr_bugnini", at(8))
    assert rotation.standing_day_off("fr_bugnini") == "Tuesday"


def test_cover_skip_number(priests_config, state_path, clock):
    rotation, sc, notifier, rc = _cover(priests_config, state_path)
    _say(sc, rotation, rc, notifier, "2", sender=NUM_BUGNINI)
    assert "stay on the line" in sc.sent[-1][1].lower()
    override = rotation._week_day_off_overrides["2026-12-07"]["fr_bugnini"]
    assert override["action"] == "skip"


def test_cover_move_number_then_day(priests_config, state_path, clock):
    rotation, sc, notifier, rc = _cover(priests_config, state_path)
    _say(sc, rotation, rc, notifier, "3", sender=NUM_BUGNINI)
    pending = rotation.pending_confirmation("fr_bugnini")
    assert pending["type"] == "absence_cover_confirm" and pending["step"] == "move_day"
    for line in ("1. Mon", "2. Tues", "3. Wed", "4. Thurs", "5. Fri"):
        assert line in sc.sent[-1][1]
    _say(sc, rotation, rc, notifier, "4", sender=NUM_BUGNINI)  # 4 = Thursday here, not a menu choice
    assert rotation.pending_confirmation("fr_bugnini") is None
    assert "your day off is Thursday" in sc.sent[-1][1]
    override = rotation._week_day_off_overrides["2026-12-07"]["fr_bugnini"]
    assert override == {"action": "move", "weekday": "Thursday"}
    assert rotation.standing_day_off("fr_bugnini") == "Tuesday"


def test_cover_old_replies_still_work(priests_config, state_path, clock):
    rotation, sc, notifier, rc = _cover(priests_config, state_path)
    _say(sc, rotation, rc, notifier, "WEDNESDAY", sender=NUM_BUGNINI)
    assert rotation._week_day_off_overrides["2026-12-07"]["fr_bugnini"]["weekday"] == "Wednesday"
