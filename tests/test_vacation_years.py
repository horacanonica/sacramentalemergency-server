"""Vacation dates never guess the year (Fr. Franco's rule, 30 Oct 2026).

Dates later this year are taken as this year. A start date that has
already passed this year, or a range that crosses New Year's, gets a
"which year?" question instead. Full dates with years are accepted as
typed. The clock is frozen on Friday 30 Oct 2026, noon California time."""
from __future__ import annotations

from datetime import datetime

import pytest

from app.localtime import CALIFORNIA_TZ
from app.onboarding import WELCOME_SETUP
from app.rotation import vacation_list
from app.signal_bot import _poll_once
from tests.test_signal_bot import (
    NUM_MARTIN,
    FakeSignalClient,
    ManualModeDriver,
    make_manager,
    make_notifier,
    open_availability,
)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = datetime(2026, 10, 30, 12, 0, tzinfo=CALIFORNIA_TZ)
    monkeypatch.setattr("app.localtime.california_now", lambda: now)
    monkeypatch.setattr("app.rotation.california_now", lambda: now)
    monkeypatch.setattr("app.signal_bot.california_now", lambda: now, raising=False)


class Chat:
    def __init__(self, priests_config, state_path):
        self.rotation = make_manager(priests_config, state_path)
        self.client = FakeSignalClient()
        self.notifier = make_notifier(self.client)
        self.driver = ManualModeDriver()

    def say(self, *texts: str) -> str:
        for text in texts:
            self.client.queue_incoming(NUM_MARTIN, text)
            _poll_once(self.client, self.rotation, self.driver, self.notifier)
        return self.last()

    def last(self, back: int = 1) -> str:
        mine = [msg for nums, msg in self.client.sent if nums == [NUM_MARTIN]]
        return mine[-back]

    def open_vacation_menu(self) -> None:
        open_availability(self.client, self.rotation, self.driver, self.notifier)
        self.say("ME", "VACATION")

    def trips(self) -> list[dict]:
        return vacation_list(self.rotation._get_availability("fr_martin"))

    def pending(self) -> dict | None:
        return self.rotation.pending_confirmation("fr_martin")


@pytest.fixture
def chat(priests_config, state_path):
    return Chat(priests_config, state_path)


PAST_START_QUESTION = (
    "10/20 has already passed this year. Which year do you mean?\n"
    "1. 10/20/2026–11/05/2026\n"
    "2. 10/20/2027–11/05/2027\n"
    "Reply 1 or 2, or type the year (e.g. 2027), or CANCEL."
)
NEW_YEAR_QUESTION = (
    "12/20-01/05 crosses New Year's. Which years do you mean?\n"
    "1. 12/20/2026–01/05/2027\n"
    "2. 12/20/2027–01/05/2028\n"
    "Reply 1 or 2, or type both years (e.g. 2026-2027), or CANCEL."
)


def test_dates_later_this_year_are_saved_without_a_question(chat):
    chat.open_vacation_menu()
    assert chat.say("11/10-11/15") == "Your vacation is set from 11/10/2026 to 11/15/2026. Add another trip? Y/N"
    assert chat.trips() == [{"start": "2026-11-10", "end": "2026-11-15"}]


def test_start_today_counts_as_this_year(chat):
    chat.open_vacation_menu()
    assert chat.say("10/30-11/02").startswith("Your vacation is set from 10/30/2026 to 11/02/2026.")


def test_start_already_passed_asks_which_year_then_1_keeps_this_year(chat):
    chat.open_vacation_menu()
    assert chat.say("10/20-11/05") == PAST_START_QUESTION
    assert chat.trips() == []
    assert chat.pending()["year_question"] == {"md": [10, 20, 11, 5], "cross": False}
    assert chat.say("1") == "Your vacation is set from 10/20/2026 to 11/05/2026. Add another trip? Y/N"
    assert chat.trips() == [{"start": "2026-10-20", "end": "2026-11-05"}]
    assert chat.pending()["type"] == "menu_vacation_more"


def test_start_already_passed_typed_year(chat):
    chat.open_vacation_menu()
    chat.say("10/20-11/05")
    assert chat.say("2027").startswith("Your vacation is set from 10/20/2027 to 11/05/2027.")
    assert chat.trips() == [{"start": "2027-10-20", "end": "2027-11-05"}]


def test_both_dates_passed_only_offers_future_years_and_rejects_bad_answers(chat):
    chat.open_vacation_menu()
    question = chat.say("03/01-03/05")
    assert question == (
        "03/01 has already passed this year. Which year do you mean?\n"
        "1. 03/01/2027–03/05/2027\n"
        "2. 03/01/2028–03/05/2028\n"
        "Reply 1 or 2, or type the year (e.g. 2027), or CANCEL."
    )
    assert chat.say("2026") == "Those dates are already over. " + question
    assert chat.say("next year please") == "Didn't recognize that. " + question
    assert chat.say("3") == "Didn't recognize that. " + question
    assert chat.say("2031") == "2031 is more than 3 years away; please check the year. " + question
    assert chat.trips() == []
    assert chat.pending()["type"] == "menu_vacation"
    assert chat.say("1").startswith("Your vacation is set from 03/01/2027 to 03/05/2027.")


def test_range_across_new_year_asks_for_both_years(chat):
    chat.open_vacation_menu()
    assert chat.say("12/20-01/05") == NEW_YEAR_QUESTION
    assert chat.say("2026-2028") == (
        "The second year should be the year after the first (e.g. 2026-2027). " + NEW_YEAR_QUESTION
    )
    assert chat.say("2026") == "Didn't recognize that. " + NEW_YEAR_QUESTION
    assert chat.say("2026-2027") == "Your vacation is set from 12/20/2026 to 01/05/2027. Add another trip? Y/N"
    assert chat.trips() == [{"start": "2026-12-20", "end": "2027-01-05"}]


def test_range_across_new_year_option_2(chat):
    chat.open_vacation_menu()
    chat.say("12/20-01/05")
    assert chat.say("2").startswith("Your vacation is set from 12/20/2027 to 01/05/2028.")


def test_full_dates_with_years_are_taken_as_typed(chat):
    chat.open_vacation_menu()
    assert chat.say("12/20/2026-01/05/2027").startswith("Your vacation is set from 12/20/2026 to 01/05/2027.")
    chat.say("Y")
    assert chat.say("10/20/26-11/05/26").startswith("Your vacation is set from 10/20/2026 to 11/05/2026.")
    assert chat.trips() == [
        {"start": "2026-10-20", "end": "2026-11-05"},
        {"start": "2026-12-20", "end": "2027-01-05"},
    ]


def test_full_dates_that_make_no_sense_are_refused(chat):
    chat.open_vacation_menu()
    assert chat.say("08/01/2026-08/05/2026").startswith("Those dates are already over. Reply with start and end dates")
    assert chat.say("11/05/2026-11/01/2026").startswith("The end date is before the start date.")
    assert chat.say("11/05/2026-11/10").startswith("Give the year on both dates")
    assert chat.say("02/30-03/02").startswith("That isn't a real date.")
    assert chat.trips() == []
    assert chat.pending()["type"] == "menu_vacation"


def test_new_dates_typed_during_the_question_start_over(chat):
    chat.open_vacation_menu()
    chat.say("10/20-11/05")
    assert chat.say("11/20-11/25").startswith("Your vacation is set from 11/20/2026 to 11/25/2026.")
    assert chat.trips() == [{"start": "2026-11-20", "end": "2026-11-25"}]


def test_cancel_during_the_question_saves_nothing(chat):
    chat.open_vacation_menu()
    chat.say("10/20-11/05")
    assert chat.say("CANCEL") == "Cancelled."
    assert chat.trips() == []
    assert chat.pending() is None


def test_next_trip_typed_at_add_another_also_asks(chat):
    chat.open_vacation_menu()
    chat.say("11/10-11/15")
    assert chat.say("12/20-01/05") == NEW_YEAR_QUESTION
    chat.say("1")
    assert chat.say("N").startswith("Finished with availability?")
    assert chat.last(2) == "Done. Trips on file for you: 11/10/2026–11/15/2026, 12/20/2026–01/05/2027."


def test_feb_29_is_only_offered_in_a_leap_year(chat):
    chat.open_vacation_menu()
    assert chat.say("02/29-03/02") == (
        "02/29 isn't a date in 2026. Which year do you mean?\n"
        "1. 02/29/2028–03/02/2028\n"
        "Reply 1, or type the year (e.g. 2027), or CANCEL."
    )
    assert chat.say("2027").startswith("That date doesn't exist in 2027.")
    assert chat.say("1").startswith("Your vacation is set from 02/29/2028 to 03/02/2028.")


def test_away_shortcut_future_dates(chat):
    assert chat.say("AWAY 11/10-11/15") == "Your vacation is set from 11/10/2026 to 11/15/2026."
    assert chat.pending() is None


def test_away_shortcut_asks_which_year_and_asks_nothing_after(chat):
    assert chat.say("AWAY 10/20-11/05") == PAST_START_QUESTION
    assert chat.pending()["type"] == "menu_vacation"
    assert chat.say("1") == "Your vacation is set from 10/20/2026 to 11/05/2026."
    assert chat.pending() is None  # no "Add another trip?" and no "Finished with ...?"
    assert chat.trips() == [{"start": "2026-10-20", "end": "2026-11-05"}]


def test_away_shortcut_bad_year_answer_reasks(chat):
    chat.say("AWAY 12/20-01/05")
    assert chat.say("hmm") == "Didn't recognize that. " + NEW_YEAR_QUESTION
    assert chat.say("2026-2027") == "Your vacation is set from 12/20/2026 to 01/05/2027."
    assert chat.pending() is None


def test_away_shortcut_full_dates_and_refusals(chat):
    assert chat.say("AWAY 12/20/2026-01/05/2027") == "Your vacation is set from 12/20/2026 to 01/05/2027."
    assert chat.say("AWAY 08/01/2026-08/05/2026") == (
        "Those dates are already over. Text e.g. AWAY 08/20-08/27, or AWAY alone to see your trips."
    )


def test_welcome_setup_vacation_step_asks_which_year(chat):
    chat.rotation.set_pending_confirmation("fr_martin", {"type": WELCOME_SETUP, "step": "vacation"})
    question = chat.say("12/20-01/05")
    assert question == NEW_YEAR_QUESTION.replace("or CANCEL.", "or SKIP.")
    assert chat.pending()["type"] == WELCOME_SETUP
    assert chat.say("2030-2031").startswith("2030 is more than 3 years away")
    assert chat.say("1").startswith("Vacation set from 12/20/2026 to 01/05/2027. All set!")
    assert chat.trips() == [{"start": "2026-12-20", "end": "2027-01-05"}]
    assert chat.pending() is None


def test_welcome_setup_skip_during_year_question(chat):
    chat.rotation.set_pending_confirmation("fr_martin", {"type": WELCOME_SETUP, "step": "vacation"})
    chat.say("10/20-11/05")
    assert chat.say("SKIP").startswith("All set!")
    assert chat.trips() == []


def test_welcome_setup_future_dates_saved_with_year(chat):
    chat.rotation.set_pending_confirmation("fr_martin", {"type": WELCOME_SETUP, "step": "vacation"})
    assert chat.say("11/10-11/15").startswith("Vacation set from 11/10/2026 to 11/15/2026. All set!")


def test_status_shows_trip_years(chat):
    chat.say("AWAY 12/20/2026-01/05/2027")
    body = chat.say("STATUS")
    assert "Fr James Martin SJ: 12/20/2026 until 01/05/2027" in body
