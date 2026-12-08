"""Listen loop: priests text the bot number to trigger a rotation, manage
their own availability through a short text menu. (Visit counting was
removed on 24 Sep 2026; rotation is ROTATE only.)

Recognized inputs (case-insensitive, sent as the whole message body).
HELP always works immediately, even mid-menu, without disturbing
whatever's currently pending. Checked in this order otherwise:
    <pending confirmation reply>  -> KEEP / a weekday name (day-off
                                      confirm) or a menu reply (see below)
    <a trip report>                -> "visits are no longer tracked" reply
    ROTATE                         -> rotate to the next priest in line
    STATUS                         -> reply with current order + availability
    DISABLE / ENABLE               -> app-wide toggle for automatic
                                       day-off/vacation/recollection disabling
    SETTINGS                       -> availability, add/remove priest, audit log
    ABOUT                          -> full plain-language explanation
    HELP                           -> reply with the command list

Only numbers listed in the active priest roster are allowed to trigger
anything - anyone else's message is logged and ignored (with a polite
"you're not authorized" reply) rather than silently dropped, so a wrong
number doesn't look like a bug.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from app.audit import format_audit_log_message
from app.failsafe import RecoveryWatch, announce_failsafe_cleared, check_recovery, enter_manual_failsafe
from app.localtime import (
    as_california_datetime,
    california_now,
    california_today,
    effective_ring_date,
    format_california,
    week_monday,
)
from app.notifier import Notifier
from app import call_log, doctor, troubleshoot
from app.ops_journal import journal
from app.onboarding import LATER_NOTE, NEXT_STEP, STEP_PROMPTS, WELCOME_BACK_TEXT, WELCOME_SETUP
from app.rc_sync import admit_ring_leg, check_rc_hand_edits, live_ring_view, send_welcome
from app.ringcentral_client import RingCentralDriver, RingCentralDriverError
from app.rotation import (
    DELETED_KEEP_DAYS,
    RotationError,
    RotationManager,
    next_recollection_date,
    parse_weekday_input,
)
from app.scheduler import send_day_off_confirm_prompt
from app.signal_client import SignalClient
from app.signal_update import deliver_offer as deliver_signal_update_offer
from app.signal_update import handle_reply as handle_signal_update_reply
from app.welcome import send_one_time_welcome

logger = logging.getLogger(__name__)

HELP_TEXT = (
    "Sacramental Emergency Line bot (Signal Messenger only):\n"
    "ROTATE - move the current lead priest to the back of the line\n"
    "STATUS - show the current ring order\n"
    "FIRST <name> - put that priest first on the line today only (back to normal at 8 PM)\n"
    "SKIP / UNSKIP - stay on the line for your next day off (or recollection) / put it back\n"
    "AWAY 10/20-10/27 - add a trip for yourself (AWAY alone lists your trips)\n"
    "DISABLE / ENABLE - turn automatic day-off/vacation/recollection disabling off/on for everyone\n"
    "SETTINGS - availability, set the order, add, remove or restore a priest, audit log\n"
    "TROUBLESHOOT - something's wrong? Checks and fixes common problems, or sends a report\n"
    "CALLS - the last 3 calls to the line (past 24 hours), with date, time and number (CALLS ALL = every call in 24 hours, CALLS 30 = last 30 days, CALLS REPORT = statistics)\n"
    "ABOUT - a full explanation of how this all works\n"
    "HELP - show this message\n"
    "CANCEL - leave any menu without saving"
)

TRIP_REPORT_RETIRED_TEXT = "Visits are no longer tracked. To change who's first, text ROTATE."

_TRIP_REPORT_RE = re.compile(r"^\s*(\d+)\s+(.+?)\s*$")

SETTINGS_MENU_TEXT = (
    "Settings:\n"
    "1. Add priest\n"
    "2. Remove priest\n"
    "3. Restore recently deleted\n"
    "4. View audit log\n"
    "5. Availability\n"
    "6. Set order\n"
    "Reply 1-6, or the option name. Type CANCEL to leave."
)

UNAUTHORIZED_TEXT = (
    "Sorry, this number isn't authorized to manage the rotation. If you are a new priest, "
    "please ask one of the other priests to add you to the system through the Signal bot."
)

PENDING_TIMEOUT_SECONDS = 300
WELCOME_SETUP_TIMEOUT_SECONDS = 60 * 60
# An unknown number that isn't on the RingCentral ring isn't looked up
# again for this long, so a stranger texting repeatedly can't hammer RC.
RING_LOOKUP_RETRY_SECONDS = 10 * 60
_ring_lookup_misses: dict[str, float] = {}
COVER_PROMPT_TIMEOUT_SECONDS = 24 * 60 * 60

AVAILABILITY_OPTIONS_TEXT = (
    "VACATION or AWAY - add or cancel trips (dates away)\n"
    "DAY OFF - set/clear a recurring weekly day off\n"
    "RECOLLECTION - set/clear a monthly day of recollection"
)

AVAILABILITY_MENU_TEXT = (
    "Availability options:\n"
    f"{AVAILABILITY_OPTIONS_TEXT}\n"
    "Reply with one of these, or HELP."
)

_ORDINAL_WORDS = {1: "1st", 2: "2nd", 3: "3rd", 4: "4th", 5: "5th"}

# MM/DD-MM/DD, or with years: MM/DD/YYYY-MM/DD/YYYY (YY also accepted).
_VACATION_RANGE_RE = re.compile(
    r"^\s*(\d{1,2})/(\d{1,2})(?:/(\d{4}|\d{2}))?\s*[-\u2013\u2014]\s*(\d{1,2})/(\d{1,2})(?:/(\d{4}|\d{2}))?\s*$"
)
# Answer to "which year?": one year (2027) or two (2026-2027).
_YEAR_ANSWER_RE = re.compile(r"^\s*(\d{4})\s*$")
_YEARS_ANSWER_RE = re.compile(r"^\s*(\d{4})\s*(?:[-\u2013\u2014/,]|\s)\s*(\d{4})\s*$")
# A trip can be entered at most this many years ahead (guards fat-finger years).
VACATION_MAX_YEARS_AHEAD = 3

_NAME_TITLE_RE = re.compile(r"\b(fr|father)\b\.?", re.IGNORECASE)


def _ordinal_word(n: int) -> str:
    return _ORDINAL_WORDS.get(n, f"{n}th")


def _normalize_name(text: str) -> str:
    return re.sub(r"\s+", " ", _NAME_TITLE_RE.sub("", text.strip().lower())).strip()


def _match_priest_by_name(text: str, priests: list[dict]) -> str | None:
    """Match free text against a priest's name ("Bugnini", "Fr Bugnini SSPX",
    "father bugnini" all match "Fr Bugnini SSPX"), same spirit as
    parse_weekday_input. Returns the priest id on a unique match,
    "AMBIGUOUS" if more than one priest matches, None if none do."""
    normalized = _normalize_name(text)
    if not normalized:
        return None
    matches = []
    for p in priests:
        priest_normalized = _normalize_name(p["name"])
        if normalized in priest_normalized or priest_normalized in normalized:
            matches.append(p["id"])
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        return "AMBIGUOUS"
    return None


def _possessive(target_id: str, sender_id: str, target_name: str, capitalize: bool = False) -> str:
    """'your'/'Your' if the target is the sender, else "{name}'s" - used
    to phrase confirmations correctly when someone sets availability on
    another priest's behalf (see AVAILABILITY -> menu_who)."""
    if target_id == sender_id:
        return "Your" if capitalize else "your"
    return f"{target_name}'s"


def _notify_target_if_different(
    signal_client: SignalClient, rotation: RotationManager, actor: dict, target_id: str, target_name: str, message: str
) -> None:
    """Direct heads-up to the target priest when someone else changed
    their availability - not a broadcast, so it's sent even if they're
    muted (same reasoning as why a priest's own interactive prompts are
    never muted)."""
    if target_id == actor["id"]:
        return
    target = next((p for p in rotation.current_order() if p["id"] == target_id), None)
    if target and target.get("cell_number"):
        signal_client.send([target["cell_number"]], message)


def _parse_trip_report(text: str) -> tuple[int, str | None] | None:
    """A (retired) trip report: a count, or a count plus a location note.
    Still recognized so the bot can say visits are no longer tracked.

    Returns (count, None) if they sent only a number (need a note),
    (count, note) if complete, or None if this is not a trip report.
    """
    stripped = text.strip()
    if stripped.isdigit():
        return int(stripped), None
    match = _TRIP_REPORT_RE.match(stripped)
    if not match:
        return None
    count = int(match.group(1))
    note = match.group(2).strip()
    if count < 1 or not note:
        return None
    return count, note


def _mmdd(iso_date: str) -> str:
    try:
        return date.fromisoformat(iso_date).strftime("%m/%d")
    except (TypeError, ValueError):
        return iso_date


def _mdy(iso_date: str) -> str:
    """MM/DD/YYYY: used for vacation dates, which can be in another year."""
    try:
        return date.fromisoformat(iso_date).strftime("%m/%d/%Y")
    except (TypeError, ValueError):
        return iso_date


def _format_status(order: list[dict], automation_enabled: bool = True) -> str:
    lines: list[str] = []
    if not automation_enabled:
        lines.append("Automatic day-off/vacation/recollection disabling is currently OFF.")
        lines.append("")
    lines.append("Current ring order:")
    for i, p in enumerate(order):
        line = f"{i + 1}. {p['name']}"
        if not p.get("available_today", True):
            reason = p.get("off_reason")
            line += f" (inactive: {reason})" if reason else " (inactive)"
        lines.append(line)

    lines.append("")
    lines.append("Day off:")
    for p in order:
        line = f"{p['name']}: {p.get('day_off') or 'none'}"
        move = p.get("day_off_move")
        if move:
            line += f" (this week only: {move['weekday']} {_mmdd(move['when'])})"
        skipped = p.get("day_off_skipped")
        if skipped:
            line += f" (skipped {', '.join(_mmdd(d) for d in skipped)})"
        lines.append(line)

    lines.append("")
    lines.append("Vacation/Away:")
    for p in order:
        trips = p.get("vacations") or ([p["vacation"]] if p.get("vacation") else [])
        if trips:
            spans = ", ".join(f"{_mdy(v['start'])} until {_mdy(v['end'])}" for v in trips)
            lines.append(f"{p['name']}: {spans}")
        else:
            lines.append(f"{p['name']}: Nothing scheduled")

    lines.append("")
    lines.append("Recollection:")
    for p in order:
        rec = p.get("day_of_recollection")
        if rec and rec.get("ordinal"):
            line = f"{p['name']}: {_ordinal_word(rec['ordinal'])} Wed"
        else:
            line = f"{p['name']}: none"
        move = p.get("recollection_move")
        if move:
            line += f" (this month only: {_ordinal_word(move['ordinal'])} Wed, {_mmdd(move['when'])})"
        lines.append(line)

    disabled = [p["name"] for p in order if p.get("manual_disabled")]
    if disabled:
        lines.append("")
        lines.append("Disabled: " + ", ".join(disabled))

    return "\n".join(lines)


def _format_about() -> str:
    return (
        "About this bot\n\n"
        "The priests on the roster rotate covering the Sacramental Emergency Line. "
        "Whoever's #1 gets called first.\n"
        "Rotating: Text ROTATE to move #1 to the back of the line and #2 becomes priest on call. "
        "Everyone gets a text that the order has changed. Nothing rotates on its own. "
        "To put the priests in any order you like, text SETTINGS and choose Set order.\n\n"
        "Time off: Text SETTINGS and choose Availability to edit your day off, a monthly day of recollection, "
        "or add an upcoming vacation - for yourself or for one of the others (it'll ask which). "
        "During these days, your phone will not be rung. This will start 8:00 PM the evening "
        "before and end at 8:00 PM on the day itself.\n\n"
        "There must always be at least one priest on the line — if you are the only one, "
        "you remain on despite your day off. If someone is going away on vacation or trip, "
        "the remaining priests are asked two days before whether they want to SKIP or move "
        "their days off; no reply after 24 hours defaults in skipping days off until he returns. "
        "If an absence continues into the next week, that reminder is sent again at 3:00 PM Sunday. "
        "The app always keeps at least one priest covering the line, so a change that would leave "
        "no one available gets rejected. Whenever the priest on call changes - for any reason, "
        "automatic or manual - the new priest on call and the one going off call each get a text.\n\n"
        "Text DISABLE to turn off all automatic day-off/vacation/recollection skipping for "
        "everyone at once (e.g. if the line truly needs full coverage regardless of anyone's normal "
        "schedule). Text ENABLE to turn it back on - the live ring is immediately updated to whoever "
        "should be covering right now (including a day off or recollection that started while it was off).\n\n"
        "Something wrong? Text TROUBLESHOOT: it checks the usual problems, fixes what it safely can, "
        "and can send you a full report to give to an AI chat or whoever looks after the server.\n\n"
        "Anytime: STATUS shows the current order, HELP shows the short command list, ABOUT shows this."
    )


def _try_apply_effective_order(
    rotation: RotationManager, rc_driver: RingCentralDriver, notifier: Notifier, failure_message: str
) -> bool:
    """Push the availability-filtered ring to RingCentral. Returns True
    if the live line now matches (or the driver is a no-op). On failure
    last_applied_order is left unchanged so the next poll retries."""
    names = [p["name"] for p in rotation.effective_order()]
    try:
        rc_driver.apply_order(rotation.effective_order())
    except RingCentralDriverError as exc:
        logger.exception("RingCentral apply_order failed")
        journal(rotation, "rc_write_failed", failure_message, error=str(exc), order=names)
        return False
    rotation.mark_applied_order([p["id"] for p in rotation.effective_order()])
    journal(rotation, "rc_write", "Ring order written: " + " -> ".join(names),
            first=names[0] if names else None, order=names)
    return True


def _off_call_message(rotation: RotationManager, priest_id: str, lead: dict | None, status: str) -> str:
    """Text to the priest who just stopped being live #1. "Silenced" when
    he no longer rings at all (day off, vacation, recollection, disabled);
    otherwise his place in the live ring."""
    ringing = [p["id"] for p in rotation.effective_order()]
    handed_to = f" {lead['name']} is now on call." if lead else ""
    place = f"#{ringing.index(priest_id) + 1} on the ring list" if priest_id in ringing else "silenced"
    return f"Duty complete.{handed_to} You are {place}. 🫡\n\n{status}"


def _notify_new_on_call(
    rotation: RotationManager, signal_client: SignalClient, lead_id: str, previous_lead_id: str | None = None
) -> None:
    """Heads-up to the priest who just became live #1 and to the one he
    replaced. Direct texts, not broadcasts, so sent even if muted."""
    by_id = {p["id"]: p for p in rotation.current_order()}
    lead = by_id.get(lead_id)
    status = _format_status(
        rotation.live_view(), rotation.automation_enabled
    )
    if lead is not None and lead.get("cell_number"):
        signal_client.send([lead["cell_number"]], f"You are now on call.\n\n{status} 🫡")
    previous = by_id.get(previous_lead_id) if previous_lead_id != lead_id else None
    if previous is not None and previous.get("cell_number"):
        signal_client.send([previous["cell_number"]], _off_call_message(rotation, previous["id"], lead, status))


def _sync_automatic_ring(
    rotation: RotationManager,
    signal_client: SignalClient,
    rc_driver: RingCentralDriver,
    notifier: Notifier,
) -> None:
    """Keep the live RingCentral ring and on-call texts in sync with
    today's availability. Runs every poll cycle so a day off, vacation,
    recollection, or DISABLE/ENABLE taking effect overnight actually
    changes who the line rings — not just who the bot says is on call.

    A failed RingCentral push drops the system to manual failsafe
    (DISABLE + everyone back on) instead of retrying forever."""
    if rotation.failsafe_active or rotation.audit_in_progress:
        return

    # Once per ring day (8 PM), before tomorrow's ring is written: adopt
    # any hand edits made in RingCentral since the bot last wrote it.
    ring_day = effective_ring_date()
    if rotation.last_rc_check != ring_day.isoformat():
        check_rc_hand_edits(rotation, rc_driver, signal_client, ring_day)

    effective = rotation.effective_order()
    ids = [p["id"] for p in effective]
    new_lead_id = ids[0] if ids else None
    order_changed = ids != rotation.last_applied_order
    lead_changed = new_lead_id != rotation.last_notified_lead_id

    if order_changed and not _try_apply_effective_order(
        rotation, rc_driver, notifier, "Automatic RingCentral update failed"
    ):
        enter_manual_failsafe(
            rotation,
            signal_client,
            rc_driver,
            "Automatic RingCentral update failed",
            notifier=notifier,
        )
        return

    if not lead_changed and not order_changed:
        return

    if lead_changed:
        previous_lead_id = rotation.last_notified_lead_id
        synced_lead = rotation.sync_lead_notification_state()
        if synced_lead is None:
            return
        _notify_new_on_call(rotation, signal_client, synced_lead, previous_lead_id)


def run_bot_loop(
    signal_client: SignalClient,
    rotation: RotationManager,
    rc_driver: RingCentralDriver,
    notifier: Notifier,
    poll_interval_seconds: int = 10,
) -> None:
    logger.info("Signal bot listening (poll every %ss)...", poll_interval_seconds)
    recovery = RecoveryWatch()
    while True:
        try:
            _poll_once(signal_client, rotation, rc_driver, notifier)
        except Exception as exc:  # noqa: BLE001 - a single bad poll must not kill the loop
            logger.exception("Error during signal bot poll; will retry next cycle.")
            recovery.reset()
            enter_manual_failsafe(
                rotation,
                signal_client,
                rc_driver,
                "Signal bot poll failed: see logs on host.",
                notifier=notifier,
                cause=exc,
            )
        else:
            # After a connection-type failsafe: one "back online, text
            # ENABLE" notice once the connection has been stable a while.
            try:
                check_recovery(rotation, signal_client, rc_driver, recovery)
            except Exception:  # noqa: BLE001 - never let the notice kill the loop
                logger.exception("Recovery check failed.")
        time.sleep(poll_interval_seconds)


def _poll_once(
    signal_client: SignalClient,
    rotation: RotationManager,
    rc_driver: RingCentralDriver,
    notifier: Notifier,
) -> None:
    # Pick up anything changed via the web dashboard (separate
    # RotationManager instance, same state.json) before acting on
    # anything this cycle - see RotationManager.reload().
    rotation.reload()
    if rotation.audit_in_progress:
        return
    _expire_stale_menus(rotation, signal_client)
    _expire_unanswered_cover_prompts(rotation, signal_client)
    _expire_welcome_setup(rotation, signal_client)
    doctor.announce_host_result(rotation, signal_client)
    _sync_automatic_ring(rotation, signal_client, rc_driver, notifier)
    deliver_signal_update_offer(rotation, signal_client)

    # The roster is the allowlist: add a priest and that cell can text
    # the bot; remove them and it cannot. Reloaded every poll from disk.
    by_number = {p["cell_number"]: p for p in rotation.current_order() if p.get("cell_number")}

    for msg in signal_client.receive():
        priest = by_number.get(msg.sender_number)
        if priest is None and _admit_if_on_ring(msg.sender_number, rotation, rc_driver, signal_client):
            # Welcomed and asked the first setup question; his first
            # message is not treated as a command.
            by_number = {p["cell_number"]: p for p in rotation.current_order() if p.get("cell_number")}
            continue
        if priest is None:
            logger.warning("Ignoring message from unrecognized number %s: %r", msg.sender_number, msg.text)
            signal_client.send([msg.sender_number], UNAUTHORIZED_TEXT)
            continue

        text = msg.text.strip()
        pending = rotation.pending_confirmation(priest["id"])

        if pending is not None and text.upper() in ("CANCEL", "STOP"):
            rotation.pop_pending_confirmation(priest["id"])
            signal_client.send([priest["cell_number"]], "Cancelled.")
            continue

        if pending is not None and text.upper() == "HELP":
            # HELP always works immediately, without disturbing whatever's pending.
            rotation.touch_pending_confirmation(priest["id"])
            signal_client.send([priest["cell_number"]], HELP_TEXT)
            continue

        if pending is not None:
            rotation.touch_pending_confirmation(priest["id"])
            pending = rotation.pending_confirmation(priest["id"]) or pending
            ptype = pending.get("type")
            if ptype == troubleshoot.PENDING_TYPE:
                troubleshoot.handle(
                    text, priest, pending, rotation,
                    _troubleshoot_tools(rotation, signal_client, rc_driver, notifier),
                )
            elif ptype == WELCOME_SETUP:
                _handle_welcome_setup(text, priest, pending, signal_client, rotation)
            elif ptype in ("day_off_confirm", "absence_cover_confirm"):
                _handle_pending_confirmation(text, priest, pending, signal_client, rotation, rc_driver, notifier)
            elif ptype in (
                "menu_who",
                "menu_availability",
                "menu_skip_which",
                "menu_unskip_which",
                "menu_day_off",
                "menu_day_off_scope",
                "menu_day_off_move_day",
                "menu_recollection",
                "menu_recollection_scope",
                "menu_vacation",
                "menu_vacation_more",
                "menu_settings",
                "menu_add_priest_name",
                "menu_add_priest_cell",
                "menu_add_priest_confirm",
                "menu_remove_priest",
                "menu_remove_priest_confirm",
                "menu_restore_priest",
                "menu_restore_priest_confirm",
                "menu_set_order",
                "menu_finished",
            ):
                changes_before = rotation.change_count
                _handle_menu_pending(text, priest, pending, ptype, signal_client, rotation, rc_driver, notifier)
                _ask_if_finished(priest, pending, ptype, changes_before, signal_client, rotation)
            elif ptype == "first_confirm":
                _handle_first_confirm(text, priest, pending, rotation, rc_driver, notifier)
            elif ptype == "menu_set_order_confirm":
                changes_before = rotation.change_count
                _handle_set_order_confirm(text, priest, pending, rotation, rc_driver, notifier)
                _ask_if_finished(priest, pending, ptype, changes_before, signal_client, rotation)
            else:
                # Unknown pending type shouldn't happen, but don't leave the
                # priest stuck unable to use the bot for anything else.
                rotation.pop_pending_confirmation(priest["id"])
            continue

        # Y/N to a host "Signal update available" offer (app/signal_update.py).
        # Only reached with nothing else pending, so it can't steal a rotate Y.
        if handle_signal_update_reply(text, priest, rotation, signal_client):
            continue

        if _parse_trip_report(text) is not None:
            # Visit counting was removed (24 Sep 2026); nothing is recorded.
            signal_client.send([priest["cell_number"]], TRIP_REPORT_RETIRED_TEXT)
            continue

        command = text.upper()
        all_numbers = rotation.notifiable_numbers()
        if command == "ROTATE":
            _handle_rotate(priest["name"], rotation, rc_driver, notifier, all_numbers, sender_id=priest["id"])
        elif command == "STATUS":
            signal_client.send(
                [priest["cell_number"]],
                _format_status(live_ring_view(rotation, rc_driver), rotation.automation_enabled),
            )
        elif command == "HELP":
            signal_client.send([priest["cell_number"]], HELP_TEXT)
        elif command == "ABOUT":
            signal_client.send([priest["cell_number"]], _format_about())
        elif command == "DISABLE":
            _handle_set_global_automation(False, priest, rotation, rc_driver, notifier, signal_client)
        elif command == "ENABLE":
            _handle_set_global_automation(True, priest, rotation, rc_driver, notifier, signal_client)
        elif command == "SETTINGS":
            rotation.set_pending_confirmation(priest["id"], {"type": "menu_settings"})
            signal_client.send([priest["cell_number"]], SETTINGS_MENU_TEXT)
        elif command == "FIRST" or command.startswith("FIRST "):
            _handle_first(text[5:], priest, rotation, signal_client)
        elif command in ("SKIP", "UNSKIP"):
            carry = {"target_priest_id": priest["id"], "target_priest_name": priest["name"]}
            _handle_menu_availability(command, priest, carry, signal_client, rotation)
        elif command in ("AWAY", "VACATION") or command.startswith(("AWAY ", "VACATION ")):
            _handle_away_shortcut(text.split(None, 1)[1] if " " in text.strip() else "", priest, signal_client, rotation)
        elif command == "HISTORY":  # old name for CALLS, not shown in HELP
            _handle_calls("CALLS", priest, rotation, signal_client)
        elif command == "CALLS" or command.startswith("CALLS "):
            _handle_calls(command, priest, rotation, signal_client)
        elif command in ("TROUBLESHOOT", "TROUBLE", "HELP ME", "FIX"):
            troubleshoot.start(rotation, priest, _troubleshoot_tools(rotation, signal_client, rc_driver, notifier))
        elif command == "EXECUTE ORDER 66":
            _handle_execute_order_66(priest, rotation, signal_client, rc_driver, notifier)
        else:
            signal_client.send([priest["cell_number"]], f"Unrecognized command. \n\n{HELP_TEXT}")


def _handle_pending_confirmation(
    text: str,
    priest: dict,
    pending: dict,
    signal_client: SignalClient,
    rotation: RotationManager,
    rc_driver: RingCentralDriver,
    notifier: Notifier,
) -> None:
    ptype = pending.get("type")
    if ptype == "day_off_confirm":
        _handle_day_off_confirm_reply(text, priest, pending, signal_client, rotation)
    elif ptype == "absence_cover_confirm":
        _handle_absence_cover_reply(text, priest, pending, signal_client, rotation)
    else:
        rotation.pop_pending_confirmation(priest["id"])


def _handle_day_off_confirm_reply(
    text: str,
    priest: dict,
    pending: dict,
    signal_client: SignalClient,
    rotation: RotationManager,
) -> None:
    reply = text.strip()

    if reply.upper() == "KEEP":
        pass  # no change to make
    elif parse_weekday_input(reply) not in (None, "AMBIGUOUS"):
        try:
            rotation.set_day_off(
                priest["id"],
                parse_weekday_input(reply),
                triggered_by=f"signal:{priest['name']}",
                reason="shifted during vacation day-off confirmation",
            )
        except RotationError as exc:
            signal_client.send([priest["cell_number"]], f"Couldn't change your day off: {exc}")
            return  # keep the pending entry so they can try a different day
    else:
        signal_client.send(
            [priest["cell_number"]],
            "Reply KEEP to keep your current day off, or a day of the week (e.g. TUESDAY) to change it.",
        )
        return  # keep the pending entry, let them retry

    entry = rotation.pop_pending_confirmation(priest["id"])
    signal_client.send([priest["cell_number"]], "Got it, thanks.")

    next_priest_id = (entry or pending).get("next_priest_id")
    if next_priest_id:
        vacationing_id = (entry or pending)["vacationing_priest"]
        vacationing_name = (entry or pending)["vacationing_priest_name"]
        vacation_end = (entry or pending)["vacation_end"]
        send_day_off_confirm_prompt(
            rotation, signal_client, next_priest_id, vacationing_id, vacationing_name, vacation_end, None
        )


COVER_CHOICES_HELP = (
    "Reply 1 (keep day off), 2 (skip, stay on the line that week) or "
    "3 (move to a different day of the week), or a weekday (e.g. THURSDAY)."
)


def _cover_keep_day_off(
    priest: dict, pending: dict, week_start: date, signal_client: SignalClient, rotation: RotationManager
) -> None:
    """Cover prompt '1 Keep day off': during a peer's vacation week the
    remaining priests' day offs are skipped automatically unless they
    recorded a one-week move, so keeping it = a one-week move to his own
    standing day."""
    standing = pending.get("current_day_off") or rotation.standing_day_off(priest["id"])
    if not standing:
        rotation.pop_pending_confirmation(priest["id"])
        signal_client.send([priest["cell_number"]], "You don't have a day off set, so there's nothing to keep.")
        return
    try:
        rotation.set_week_day_off_override(
            week_start, priest["id"], "move", weekday=standing, triggered_by=f"signal:{priest['name']}"
        )
    except RotationError as exc:
        signal_client.send([priest["cell_number"]], f"Couldn't keep it: {exc} " + COVER_CHOICES_HELP)
        return
    rotation.pop_pending_confirmation(priest["id"])
    signal_client.send([priest["cell_number"]], f"Got it — you'll keep your {standing} day off that week.")


def _cover_skip(
    priest: dict, week_start: date, signal_client: SignalClient, rotation: RotationManager
) -> None:
    rotation.set_week_day_off_override(week_start, priest["id"], "skip", triggered_by=f"signal:{priest['name']}")
    rotation.pop_pending_confirmation(priest["id"])
    signal_client.send([priest["cell_number"]], "Got it — you'll stay on the line that week.")


def _cover_move(
    priest: dict, week_start: date, weekday: str, signal_client: SignalClient, rotation: RotationManager
) -> None:
    try:
        rotation.set_week_day_off_override(
            week_start, priest["id"], "move", weekday=weekday, triggered_by=f"signal:{priest['name']}"
        )
    except RotationError as exc:
        signal_client.send([priest["cell_number"]], f"Couldn't move it: {exc} Reply with another day, or CANCEL.")
        return
    rotation.pop_pending_confirmation(priest["id"])
    signal_client.send([priest["cell_number"]], f"Got it — for that week only, your day off is {weekday}.")


def _handle_absence_cover_reply(
    text: str, priest: dict, pending: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    """Vacation cover prompt. First question: 1 keep day off / 2 skip /
    3 move to a different day of the week (then 1 Mon ... 5 Fri). The old
    replies still work: SKIP, or a weekday name to move it that week."""
    week_start = date.fromisoformat(pending["week_start"])
    reply = text.strip()
    upper = reply.upper()
    cell = [priest["cell_number"]]

    if pending.get("step") == "move_day":
        weekday = _move_day_choice(reply)
        if weekday in (None, "AMBIGUOUS"):
            signal_client.send(cell, "Reply with a number 1-5 from the list, or CANCEL.\n" + MOVE_DAY_CHOICES_TEXT)
            return
        _cover_move(priest, week_start, weekday, signal_client, rotation)
        return

    if upper in ("1", "KEEP", "KEEP DAY OFF", "KEEP IT"):
        _cover_keep_day_off(priest, pending, week_start, signal_client, rotation)
        return
    if upper in ("2", "SKIP"):
        _cover_skip(priest, week_start, signal_client, rotation)
        return
    if upper == "3" or _is_move_request(upper):
        rotation.set_pending_confirmation(priest["id"], {**pending, "step": "move_day"})
        signal_client.send(cell, MOVE_DAY_CHOICES_TEXT)
        return
    parsed = parse_weekday_input(reply)
    if parsed == "AMBIGUOUS":
        signal_client.send(cell, "That could mean more than one day — reply with a fuller weekday (e.g. THURSDAY).")
        return
    if parsed is None:
        signal_client.send(cell, COVER_CHOICES_HELP)
        return
    _cover_move(priest, week_start, parsed, signal_client, rotation)


def _handle_menu_pending(
    text: str,
    priest: dict,
    pending: dict,
    ptype: str,
    signal_client: SignalClient,
    rotation: RotationManager,
    rc_driver: RingCentralDriver,
    notifier: Notifier,
) -> None:
    if ptype == "menu_who":
        _handle_menu_who(text, priest, signal_client, rotation)
    elif ptype == "menu_availability":
        _handle_menu_availability(text, priest, pending, signal_client, rotation)
    elif ptype == "menu_skip_which":
        _handle_menu_skip_which(text, priest, pending, signal_client, rotation)
    elif ptype == "menu_unskip_which":
        _handle_menu_unskip_which(text, priest, pending, signal_client, rotation)
    elif ptype == "menu_day_off":
        _handle_menu_day_off(text, priest, pending, signal_client, rotation)
    elif ptype == "menu_day_off_scope":
        _handle_menu_day_off_scope(text, priest, pending, signal_client, rotation)
    elif ptype == "menu_day_off_move_day":
        _handle_menu_day_off_move_day(text, priest, pending, signal_client, rotation)
    elif ptype == "menu_recollection":
        _handle_menu_recollection(text, priest, pending, signal_client, rotation)
    elif ptype == "menu_recollection_scope":
        _handle_menu_recollection_scope(text, priest, pending, signal_client, rotation)
    elif ptype == "menu_vacation":
        _handle_menu_vacation(text, priest, pending, signal_client, rotation)
    elif ptype == "menu_vacation_more":
        _handle_menu_vacation_more(text, priest, pending, signal_client, rotation)
    elif ptype == "menu_settings":
        _handle_menu_settings(text, priest, signal_client, rotation, rc_driver)
    elif ptype == "menu_add_priest_name":
        _handle_menu_add_priest_name(text, priest, signal_client, rotation)
    elif ptype == "menu_add_priest_cell":
        _handle_menu_add_priest_cell(text, priest, pending, signal_client, rotation)
    elif ptype == "menu_add_priest_confirm":
        _handle_menu_add_priest_confirm(text, priest, pending, signal_client, rotation)
    elif ptype == "menu_remove_priest":
        _handle_menu_remove_priest(text, priest, signal_client, rotation)
    elif ptype == "menu_remove_priest_confirm":
        _handle_menu_remove_priest_confirm(text, priest, pending, signal_client, rotation, rc_driver, notifier)
    elif ptype == "menu_restore_priest":
        _handle_menu_restore_priest(text, priest, signal_client, rotation)
    elif ptype == "menu_restore_priest_confirm":
        _handle_menu_restore_priest_confirm(text, priest, pending, signal_client, rotation, rc_driver, notifier)
    elif ptype == "menu_set_order":
        _handle_menu_set_order(text, priest, signal_client, rotation, rc_driver)
    elif ptype == "menu_finished":
        _handle_menu_finished(text, priest, pending, signal_client, rotation)


_AVAILABILITY_MENU_TYPES = frozenset(
    {
        "menu_availability",
        "menu_skip_which",
        "menu_unskip_which",
        "menu_day_off",
        "menu_day_off_scope",
        "menu_day_off_move_day",
        "menu_recollection",
        "menu_recollection_scope",
        "menu_vacation",
        "menu_vacation_more",
    }
)
_SETTINGS_MENU_TYPES = frozenset(
    {
        "menu_add_priest_name",
        "menu_add_priest_cell",
        "menu_add_priest_confirm",
        "menu_remove_priest",
        "menu_remove_priest_confirm",
        "menu_restore_priest",
        "menu_restore_priest_confirm",
        "menu_set_order",
        "menu_set_order_confirm",
    }
)


def _ask_if_finished(
    priest: dict, pending: dict, ptype: str, changes_before: int, signal_client: SignalClient,
    rotation: RotationManager,
) -> None:
    """After an Availability reply that saved something and ended
    the conversation, ask "Finished with ...? Y/N" instead of dropping the
    priest out of the menu. N goes back to that menu. (Settings changes
    no longer ask.) (Nothing is asked
    after a cancel, an error, or a plain "view".) Finishing a trip list
    (N to "Add another trip?") counts: the trips were saved earlier."""
    if ptype == "menu_finished" or rotation.pending_confirmation(priest["id"]) is not None:
        return
    if pending.get("origin") == "away":  # AWAY shortcut: no follow-up question
        return
    saved = rotation.change_count != changes_before or ptype == "menu_vacation_more"
    if not saved:
        return
    if ptype in _AVAILABILITY_MENU_TYPES and pending.get("target_priest_id"):
        target_id, target_name = pending["target_priest_id"], pending["target_priest_name"]
        rotation.set_pending_confirmation(
            priest["id"],
            {"type": "menu_finished", "branch": "availability",
             "target_priest_id": target_id, "target_priest_name": target_name},
        )
        who = "availability" if target_id == priest["id"] else f"{target_name}'s availability"
        signal_client.send([priest["cell_number"]], f"Finished with {who}? Y/N")
    # Settings changes (add / remove / restore / set order) are single steps: no question, the menu just ends.


def _handle_menu_finished(
    text: str, priest: dict, pending: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    reply = text.strip().upper()
    cell = [priest["cell_number"]]
    branch = pending.get("branch")
    if reply in ("Y", "YES", "DONE", "FINISHED"):
        rotation.pop_pending_confirmation(priest["id"])
        signal_client.send(cell, "Okay, all done. Text SETTINGS any time to make more changes.")
        return
    if reply in ("N", "NO"):
        if branch == "availability":
            target_id, target_name = pending["target_priest_id"], pending["target_priest_name"]
            rotation.set_pending_confirmation(
                priest["id"],
                {"type": "menu_availability", "target_priest_id": target_id, "target_priest_name": target_name},
            )
            signal_client.send(cell, _availability_screen(rotation, priest["id"], target_id, target_name))
        else:
            rotation.set_pending_confirmation(priest["id"], {"type": "menu_settings"})
            signal_client.send(cell, SETTINGS_MENU_TEXT)
        return
    if reply == "SETTINGS":
        rotation.set_pending_confirmation(priest["id"], {"type": "menu_settings"})
        signal_client.send(cell, SETTINGS_MENU_TEXT)
        return
    signal_client.send(cell, "Reply Y if you're finished, or N to make another change.")


def _trip_span(trip: dict) -> str:
    return f"{_mdy(trip['start'])}–{_mdy(trip['end'])}"


def _vacation_line(priest_record: dict) -> str | None:
    trips = priest_record.get("vacations") or ([priest_record["vacation"]] if priest_record.get("vacation") else [])
    try:
        spans = [_trip_span(v) for v in trips]
    except (KeyError, TypeError, ValueError):
        return None
    if not spans:
        return None
    return ("Vacation: " if len(spans) == 1 else "Vacations: ") + ", ".join(spans)


VACATION_DATES_PROMPT = (
    "Reply with start and end dates as MM/DD-MM/DD (e.g. 08/20-08/27). "
    "You can add the year: 08/20/2027-08/27/2027."
)


def _vacation_prompt(rotation: RotationManager, target_id: str, sender_id: str, target_name: str) -> str:
    trips = rotation.upcoming_vacations(target_id)
    if not trips:
        return VACATION_DATES_PROMPT
    who = "you" if target_id == sender_id else target_name
    lines = [f"Trips on file for {who}:"]
    lines += [f"{i}. {_trip_span(v)}" for i, v in enumerate(trips, start=1)]
    lines.append(
        "Reply with a new trip's start and end dates as MM/DD-MM/DD (e.g. 08/20-08/27; "
        "you can add the year: 08/20/2027-08/27/2027), "
        "or REMOVE and a number (e.g. REMOVE 1) to cancel one."
    )
    return "\n".join(lines)


def _availability_screen(
    rotation: RotationManager, sender_id: str, target_id: str, target_name: str
) -> str:
    """Schedule summary plus the availability options, after ME / a name."""
    lines: list[str] = []
    if target_id != sender_id:
        lines.append(f"Setting availability for {target_name}.")
        lines.append("")
    poss = _possessive(target_id, sender_id, target_name)
    lines.append(f"Automatic time off ({poss}):")
    targets = rotation.scheduled_skip_targets(target_id)
    if targets:
        for i, item in enumerate(targets, start=1):
            lines.append(f"{i}. {item['label']}")
    else:
        lines.append("None set.")
    skipped = rotation.skipped_targets(target_id)
    if skipped:
        lines.append("Skipped (staying on the line): " + "; ".join(i["label"] for i in skipped))
    record = next((p for p in rotation.current_order() if p["id"] == target_id), None)
    vacation_line = _vacation_line(record) if record else None
    if vacation_line:
        lines.append(vacation_line)
    lines.append("")
    lines.append("Availability options:")
    lines.append(AVAILABILITY_OPTIONS_TEXT)
    if targets:
        if len(targets) == 1:
            lines.append("SKIP - stay on the line for the day listed above")
        else:
            lines.append("SKIP - stay on the line for one numbered day above (or reply 1/2)")
    if skipped:
        lines.append("UNSKIP - put a skipped day back (it applies again)")
    lines.append("Reply with one of these, or HELP.")
    return "\n".join(lines)


def _skip_absence_confirm(item: dict) -> str:
    when = date.fromisoformat(item["when"]).strftime("%m/%d")
    if item["kind"] == "day_off":
        return f"You'll stay on the line {item['weekday']} {when} (that day off is skipped just that week)."
    return f"You'll stay on the line Wednesday {when} (that recollection is skipped just that day)."


def _apply_skip_absence(
    priest: dict,
    target_id: str,
    target_name: str,
    item: dict,
    signal_client: SignalClient,
    rotation: RotationManager,
) -> None:
    rotation.skip_scheduled_absence(target_id, item, triggered_by=f"signal:{priest['name']}")
    rotation.pop_pending_confirmation(priest["id"])
    confirm = _skip_absence_confirm(item)
    if target_id == priest["id"]:
        signal_client.send([priest["cell_number"]], confirm)
    else:
        signal_client.send([priest["cell_number"]], f"{target_name}: {confirm}")
        _notify_target_if_different(
            signal_client,
            rotation,
            priest,
            target_id,
            target_name,
            f"{priest['name']} skipped your {item['label'].split(' (')[0].lower()} — you'll stay on the line that day.",
        )


def _apply_unskip_absence(
    priest: dict,
    target_id: str,
    target_name: str,
    item: dict,
    signal_client: SignalClient,
    rotation: RotationManager,
) -> None:
    try:
        rotation.unskip_scheduled_absence(target_id, item, triggered_by=f"signal:{priest['name']}")
    except RotationError as exc:
        rotation.pop_pending_confirmation(priest["id"])
        signal_client.send([priest["cell_number"]], str(exc))
        return
    rotation.pop_pending_confirmation(priest["id"])
    when = date.fromisoformat(item["when"]).strftime("%m/%d")
    what = f"{item['weekday']} {when} day off" if item["kind"] == "day_off" else f"Wednesday {when} recollection"
    if target_id == priest["id"]:
        signal_client.send([priest["cell_number"]], f"Your {what} is back on (no longer skipped).")
    else:
        signal_client.send([priest["cell_number"]], f"{target_name}: the {what} is back on (no longer skipped).")
        _notify_target_if_different(
            signal_client, rotation, priest, target_id, target_name,
            f"{priest['name']} un-skipped your {what}: it applies again.",
        )


def _handle_menu_unskip_which(
    text: str, priest: dict, pending: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    skipped = rotation.skipped_targets(pending["target_priest_id"])
    reply = text.strip()
    if not reply.isdigit() or not skipped or not (1 <= int(reply) <= len(skipped)):
        lines = ["Reply with the number of the day to put back."]
        lines += [f"{i}. {item['label']}" for i, item in enumerate(skipped, start=1)]
        signal_client.send([priest["cell_number"]], "\n".join(lines))
        return
    _apply_unskip_absence(
        priest, pending["target_priest_id"], pending["target_priest_name"],
        skipped[int(reply) - 1], signal_client, rotation,
    )


def _handle_menu_who(text: str, priest: dict, signal_client: SignalClient, rotation: RotationManager) -> None:
    reply = text.strip().upper()
    if reply in ("ME", "MYSELF", "SELF"):
        target_id, target_name = priest["id"], priest["name"]
    else:
        roster = rotation.current_order()
        match = _match_priest_by_name(text, roster)
        if match is None:
            names = ", ".join(p["name"] for p in roster)
            signal_client.send(
                [priest["cell_number"]], f"Didn't recognize that. Reply ME for yourself, or one of: {names}."
            )
            return
        if match == "AMBIGUOUS":
            signal_client.send(
                [priest["cell_number"]], "That matches more than one priest - reply with more of their name."
            )
            return
        target = next(p for p in roster if p["id"] == match)
        target_id, target_name = target["id"], target["name"]

    rotation.set_pending_confirmation(
        priest["id"], {"type": "menu_availability", "target_priest_id": target_id, "target_priest_name": target_name}
    )
    signal_client.send(
        [priest["cell_number"]],
        _availability_screen(rotation, priest["id"], target_id, target_name),
    )


def _handle_menu_availability(
    text: str, priest: dict, pending: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    choice = text.strip().upper()
    carry = {"target_priest_id": pending["target_priest_id"], "target_priest_name": pending["target_priest_name"]}
    targets = rotation.scheduled_skip_targets(carry["target_priest_id"])
    if choice.isdigit() and targets and 1 <= int(choice) <= len(targets):
        _apply_skip_absence(
            priest, carry["target_priest_id"], carry["target_priest_name"], targets[int(choice) - 1], signal_client, rotation
        )
        return
    if choice == "SKIP":
        if not targets:
            signal_client.send(
                [priest["cell_number"]],
                "There isn't a day off or recollection to skip.",
            )
            return
        if len(targets) == 1:
            _apply_skip_absence(
                priest, carry["target_priest_id"], carry["target_priest_name"], targets[0], signal_client, rotation
            )
            return
        rotation.set_pending_confirmation(priest["id"], {"type": "menu_skip_which", **carry})
        lines = ["Which one should they stay on for?"]
        if carry["target_priest_id"] == priest["id"]:
            lines = ["Which one will you stay on for?"]
        for i, item in enumerate(targets, start=1):
            lines.append(f"{i}. {item['label']}")
        lines.append("Reply with the number.")
        signal_client.send([priest["cell_number"]], "\n".join(lines))
        return
    if choice == "UNSKIP":
        skipped = rotation.skipped_targets(carry["target_priest_id"])
        if not skipped:
            signal_client.send([priest["cell_number"]], "There isn't a skipped day to put back.")
            return
        if len(skipped) == 1:
            _apply_unskip_absence(
                priest, carry["target_priest_id"], carry["target_priest_name"], skipped[0], signal_client, rotation
            )
            return
        rotation.set_pending_confirmation(priest["id"], {"type": "menu_unskip_which", **carry})
        lines = ["Which skipped day should be put back?"]
        lines += [f"{i}. {item['label']}" for i, item in enumerate(skipped, start=1)]
        lines.append("Reply with the number.")
        signal_client.send([priest["cell_number"]], "\n".join(lines))
        return
    poss = _possessive(pending["target_priest_id"], priest["id"], pending["target_priest_name"])
    if choice in ("VACATION", "AWAY", "VACATION/AWAY"):
        rotation.set_pending_confirmation(priest["id"], {"type": "menu_vacation", **carry})
        signal_client.send(
            [priest["cell_number"]],
            _vacation_prompt(rotation, carry["target_priest_id"], priest["id"], carry["target_priest_name"]),
        )
    elif choice in ("DAY OFF", "DAYOFF"):
        rotation.set_pending_confirmation(priest["id"], {"type": "menu_day_off", **carry})
        signal_client.send([priest["cell_number"]], _day_off_prompt(poss))
    elif choice in ("RECOLLECTION", "DAY OF RECOLLECTION", "DOR"):
        rotation.set_pending_confirmation(priest["id"], {"type": "menu_recollection", **carry})
        signal_client.send(
            [priest["cell_number"]], "Which Wednesday of the month? Reply 1, 2, 3, 4, or 5. Reply NONE to clear."
        )
    else:
        signal_client.send(
            [priest["cell_number"]],
            _availability_screen(
                rotation, priest["id"], pending["target_priest_id"], pending["target_priest_name"]
            ),
        )


def _handle_menu_skip_which(
    text: str, priest: dict, pending: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    targets = rotation.scheduled_skip_targets(pending["target_priest_id"])
    reply = text.strip()
    if reply.upper() == "SKIP" and len(targets) == 1:
        _apply_skip_absence(
            priest, pending["target_priest_id"], pending["target_priest_name"], targets[0], signal_client, rotation
        )
        return
    if not reply.isdigit() or not targets or not (1 <= int(reply) <= len(targets)):
        lines = ["Reply with the number of the day to skip."]
        for i, item in enumerate(targets, start=1):
            lines.append(f"{i}. {item['label']}")
        signal_client.send([priest["cell_number"]], "\n".join(lines))
        return
    _apply_skip_absence(
        priest,
        pending["target_priest_id"],
        pending["target_priest_name"],
        targets[int(reply) - 1],
        signal_client,
        rotation,
    )


# "Move to a different day of the week" (Availability > Day off, and the
# vacation cover prompt): a numbered Monday-Friday list. One-week move,
# using the same week_day_off_overrides "move" as the cover prompt.
MOVE_DAY_CHOICES = {"1": "Monday", "2": "Tuesday", "3": "Wednesday", "4": "Thursday", "5": "Friday"}
MOVE_DAY_CHOICES_TEXT = (
    "Move to a different day of the week (this week only):\n"
    "1. Mon\n"
    "2. Tues\n"
    "3. Wed\n"
    "4. Thurs\n"
    "5. Fri\n"
    "Reply with the number (or the day), or CANCEL."
)
_MOVE_REQUESTS = frozenset(
    {
        "MOVE",
        "MOVE DAY",
        "MOVE DAY OFF",
        "MOVE TO A DIFFERENT DAY",
        "MOVE TO A DIFFERENT DAY OF THE WEEK",
        "MOVE TO ANOTHER DAY",
        "DIFFERENT DAY",
    }
)


def _is_move_request(reply_upper: str) -> bool:
    return " ".join(reply_upper.replace(".", " ").split()) in _MOVE_REQUESTS


def _move_day_choice(text: str) -> str | None:
    """Weekday from the numbered list (1-5) or a typed weekday name.
    "AMBIGUOUS" for a bare T/S; None if not recognized."""
    reply = text.strip().rstrip(".)").strip()
    if reply in MOVE_DAY_CHOICES:
        return MOVE_DAY_CHOICES[reply]
    return parse_weekday_input(reply)


def _day_off_prompt(poss: str) -> str:
    return (
        f"Which day? (e.g. Monday, Mon, M). Reply NONE to clear {poss} day off.\n"
        "Move to a different day of the week: reply MOVE (this week only)."
    )


def _handle_menu_day_off(
    text: str, priest: dict, pending: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    target_id, target_name = pending["target_priest_id"], pending["target_priest_name"]
    reply = text.strip().upper()
    if _is_move_request(reply):
        rotation.set_pending_confirmation(
            priest["id"],
            {"type": "menu_day_off_move_day", "target_priest_id": target_id, "target_priest_name": target_name},
        )
        signal_client.send([priest["cell_number"]], MOVE_DAY_CHOICES_TEXT)
        return
    if reply in ("NONE", "CLEAR"):
        rotation.set_day_off(target_id, None, triggered_by=f"signal:{priest['name']}", reason="cleared via menu")
        rotation.pop_pending_confirmation(priest["id"])
        poss = _possessive(target_id, priest["id"], target_name, capitalize=True)
        signal_client.send([priest["cell_number"]], f"{poss} day off has been cleared.")
        _notify_target_if_different(
            signal_client, rotation, priest, target_id, target_name, f"{priest['name']} cleared your day off."
        )
        return

    parsed = parse_weekday_input(text)
    if parsed == "AMBIGUOUS":
        signal_client.send(
            [priest["cell_number"]],
            "That could mean more than one day - reply with more letters "
            "(e.g. Tu for Tuesday, Th for Thursday; Sa for Saturday, Su for Sunday).",
        )
        return
    if parsed is None:
        signal_client.send(
            [priest["cell_number"]],
            "Didn't recognize that day. Reply with a day of the week (e.g. Monday, Mon, M), or NONE to clear.",
        )
        return

    current = rotation.standing_day_off(target_id)
    if current and current != parsed:
        # Changing an existing day off: just this week, or for good?
        week, _ = rotation.next_day_off(target_id)
        when = "this week" if week <= week_monday(california_today()) else "next week"
        rotation.set_pending_confirmation(
            priest["id"],
            {"type": "menu_day_off_scope", "target_priest_id": target_id,
             "target_priest_name": target_name, "weekday": parsed},
        )
        poss = _possessive(target_id, priest["id"], target_name)
        signal_client.send(
            [priest["cell_number"]],
            f"What would you like to do with {poss} {current} day off?\n"
            f"1. Skip {when}'s day off (stay on the line; {current} comes back after)\n"
            f"2. Move just {when} to {parsed}\n"
            f"3. Move permanently to {parsed}\n"
            "Reply 1, 2 or 3, or CANCEL.",
        )
        return
    _set_day_off_permanently(priest, target_id, target_name, parsed, signal_client, rotation)


def _set_day_off_permanently(
    priest: dict, target_id: str, target_name: str, weekday: str, signal_client: SignalClient,
    rotation: RotationManager, suffix: str = "",
) -> bool:
    try:
        rotation.set_day_off(target_id, weekday, triggered_by=f"signal:{priest['name']}", reason="set via menu")
    except RotationError as exc:
        signal_client.send([priest["cell_number"]], f"Couldn't set that: {exc}")
        return False
    rotation.pop_pending_confirmation(priest["id"])
    poss = _possessive(target_id, priest["id"], target_name, capitalize=True)
    signal_client.send([priest["cell_number"]], f"{poss} day off is now set to {weekday}{suffix}.")
    _notify_target_if_different(
        signal_client, rotation, priest, target_id, target_name,
        f"{priest['name']} set your day off to {weekday}{suffix}.",
    )
    return True


_SCOPE_SKIP_RE = re.compile(r"^(?:1|SKIP\b.*|STAY\b.*)$")
_SCOPE_ONCE_RE = re.compile(r"^(?:2|(?:MOVE )?(?:JUST |ONLY )?(?:THIS |NEXT )?(?:WEEK|MONTH)(?: ONLY)?)$")
_SCOPE_PERMANENT_RE = re.compile(r"^(?:3|(?:MOVE )?PERM\w*|ALWAYS|FOREVER|FOR GOOD)$")
_SCOPE_REPLY_HELP = "Reply 1 (skip), 2 (move just once) or 3 (move permanently), or CANCEL."


def _parse_scope(text: str) -> str | None:
    """'skip', 'once' (this week / this month only), 'permanent', or None."""
    reply = text.strip().upper()
    for scope, pattern in (("skip", _SCOPE_SKIP_RE), ("once", _SCOPE_ONCE_RE), ("permanent", _SCOPE_PERMANENT_RE)):
        if pattern.match(reply):
            return scope
    return None


def _skip_next(
    kind: str, priest: dict, target_id: str, target_name: str, signal_client: SignalClient, rotation: RotationManager
) -> None:
    """Scope 'skip': stay on the line for the next day off / recollection;
    the standing setting is untouched."""
    item = next((t for t in rotation.scheduled_skip_targets(target_id) if t["kind"] == kind), None)
    if item is None:
        rotation.pop_pending_confirmation(priest["id"])
        signal_client.send([priest["cell_number"]], "There isn't one coming up to skip.")
        return
    _apply_skip_absence(priest, target_id, target_name, item, signal_client, rotation)


def _handle_menu_day_off_scope(
    text: str, priest: dict, pending: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    target_id, target_name, weekday = pending["target_priest_id"], pending["target_priest_name"], pending["weekday"]
    cell = [priest["cell_number"]]
    scope = _parse_scope(text)
    if scope is None:
        signal_client.send(cell, _SCOPE_REPLY_HELP)
        return
    if scope == "skip":
        _skip_next("day_off", priest, target_id, target_name, signal_client, rotation)
        return
    if scope == "permanent":
        _set_day_off_permanently(priest, target_id, target_name, weekday, signal_client, rotation, ", permanently")
        return
    before = rotation.standing_day_off(target_id)
    try:
        day = rotation.move_day_off_this_week(target_id, weekday, triggered_by=f"signal:{priest['name']}")
    except RotationError as exc:
        # Stay in the day-off question so a different day can be sent.
        rotation.set_pending_confirmation(
            priest["id"], {"type": "menu_day_off", "target_priest_id": target_id, "target_priest_name": target_name}
        )
        signal_client.send(cell, f"Couldn't set that: {exc} Reply with another day, or CANCEL.")
        return
    rotation.pop_pending_confirmation(priest["id"])
    poss = _possessive(target_id, priest["id"], target_name, capitalize=True)
    signal_client.send(
        cell, f"Okay, {poss} day off that week is moved to {weekday} {day:%m/%d} only. It goes back to {before} after that."
    )
    _notify_target_if_different(
        signal_client, rotation, priest, target_id, target_name,
        f"{priest['name']} moved your day off to {weekday} {day:%m/%d} for that week only (back to {before} after).",
    )


def _handle_menu_day_off_move_day(
    text: str, priest: dict, pending: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    """Availability > Day off > MOVE > 1-5: move the day off to that
    weekday for one week only (same one-week override as the vacation
    cover prompt)."""
    target_id, target_name = pending["target_priest_id"], pending["target_priest_name"]
    cell = [priest["cell_number"]]
    weekday = _move_day_choice(text)
    if weekday in (None, "AMBIGUOUS"):
        signal_client.send(cell, "Reply with a number 1-5 from the list, or CANCEL.\n" + MOVE_DAY_CHOICES_TEXT)
        return
    before = rotation.standing_day_off(target_id)
    try:
        day = rotation.move_day_off_for_week_of(target_id, weekday, triggered_by=f"signal:{priest['name']}")
    except RotationError as exc:
        signal_client.send(cell, f"Couldn't set that: {exc} Pick another day, or CANCEL.")
        return
    rotation.pop_pending_confirmation(priest["id"])
    poss = _possessive(target_id, priest["id"], target_name, capitalize=True)
    back = f" It goes back to {before} after that." if before and before != weekday else ""
    signal_client.send(cell, f"Okay, {poss} day off is moved to {weekday} {day:%m/%d} only.{back}")
    _notify_target_if_different(
        signal_client, rotation, priest, target_id, target_name,
        f"{priest['name']} moved your day off to {weekday} {day:%m/%d} for that week only"
        + (f" (back to {before} after)." if before and before != weekday else "."),
    )


def _handle_menu_recollection(
    text: str, priest: dict, pending: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    target_id, target_name = pending["target_priest_id"], pending["target_priest_name"]
    reply = text.strip().upper()
    if reply in ("NONE", "CLEAR"):
        rotation.set_day_of_recollection(
            target_id, None, triggered_by=f"signal:{priest['name']}", reason="cleared via menu"
        )
        rotation.pop_pending_confirmation(priest["id"])
        poss = _possessive(target_id, priest["id"], target_name, capitalize=True)
        signal_client.send([priest["cell_number"]], f"{poss} day of recollection has been cleared.")
        _notify_target_if_different(
            signal_client,
            rotation,
            priest,
            target_id,
            target_name,
            f"{priest['name']} cleared your day of recollection.",
        )
        return

    stripped = text.strip()
    if not stripped.isdigit() or not (1 <= int(stripped) <= 5):
        signal_client.send(
            [priest["cell_number"]], "Reply with 1, 2, 3, 4, or 5 (which Wednesday of the month), or NONE to clear."
        )
        return

    ordinal = int(stripped)
    current = rotation.standing_recollection(target_id)
    if current and current != ordinal:
        # Changing an existing recollection: just this month, or for good?
        upcoming = rotation.next_recollection(target_id)
        month = upcoming.strftime("%B") if upcoming else california_today().strftime("%B")
        when = "this month" if upcoming is None or upcoming.month == california_today().month else "next month"
        rotation.set_pending_confirmation(
            priest["id"],
            {"type": "menu_recollection_scope", "target_priest_id": target_id,
             "target_priest_name": target_name, "ordinal": ordinal},
        )
        poss = _possessive(target_id, priest["id"], target_name)
        signal_client.send(
            [priest["cell_number"]],
            f"What would you like to do with {poss} {_ordinal_word(current)} Wednesday day of recollection?\n"
            f"1. Skip {when}'s recollection ({month}; stay on the line, the {_ordinal_word(current)} Wednesday comes back after)\n"
            f"2. Move just {when} to the {_ordinal_word(ordinal)} Wednesday\n"
            f"3. Move permanently to the {_ordinal_word(ordinal)} Wednesday\n"
            "Reply 1, 2 or 3, or CANCEL.",
        )
        return
    _set_recollection_permanently(priest, target_id, target_name, ordinal, signal_client, rotation)


def _set_recollection_permanently(
    priest: dict, target_id: str, target_name: str, ordinal: int, signal_client: SignalClient,
    rotation: RotationManager, suffix: str = "",
) -> bool:
    try:
        rotation.set_day_of_recollection(
            target_id, ordinal, triggered_by=f"signal:{priest['name']}", reason="set via menu"
        )
    except RotationError as exc:
        signal_client.send([priest["cell_number"]], f"Couldn't set that: {exc}")
        return False
    rotation.pop_pending_confirmation(priest["id"])
    next_date = rotation.next_recollection(target_id) or next_recollection_date(ordinal, california_today())
    poss = _possessive(target_id, priest["id"], target_name)
    signal_client.send(
        [priest["cell_number"]],
        f"Okay, {poss} next day of recollection will be {next_date.strftime('%m/%d')}, "
        f"which is the {_ordinal_word(ordinal)} Wednesday of the month{suffix}. "
        f"It starts at 8:00 PM the evening before and ends at 8:00 PM that day.",
    )
    _notify_target_if_different(
        signal_client,
        rotation,
        priest,
        target_id,
        target_name,
        f"{priest['name']} set your day of recollection to the {_ordinal_word(ordinal)} Wednesday"
        f"{' permanently' if suffix else ''} (next: {next_date.strftime('%m/%d')}, 8pm the evening before through 8pm that day).",
    )
    return True


def _handle_menu_recollection_scope(
    text: str, priest: dict, pending: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    target_id, target_name, ordinal = pending["target_priest_id"], pending["target_priest_name"], pending["ordinal"]
    cell = [priest["cell_number"]]
    scope = _parse_scope(text)
    if scope is None:
        signal_client.send(cell, _SCOPE_REPLY_HELP)
        return
    if scope == "skip":
        _skip_next("recollection", priest, target_id, target_name, signal_client, rotation)
        return
    if scope == "permanent":
        _set_recollection_permanently(priest, target_id, target_name, ordinal, signal_client, rotation, ", permanently")
        return
    before = rotation.standing_recollection(target_id)
    try:
        day = rotation.move_recollection_this_month(target_id, ordinal, triggered_by=f"signal:{priest['name']}")
    except RotationError as exc:
        # Stay in the recollection question so a different Wednesday can be sent.
        rotation.set_pending_confirmation(
            priest["id"],
            {"type": "menu_recollection", "target_priest_id": target_id, "target_priest_name": target_name},
        )
        signal_client.send(cell, f"Couldn't set that: {exc} Reply with another number (1-5), or CANCEL.")
        return
    rotation.pop_pending_confirmation(priest["id"])
    poss = _possessive(target_id, priest["id"], target_name)
    signal_client.send(
        cell,
        f"Okay, {poss} day of recollection for {day:%B} is moved to {day:%m/%d} (the {_ordinal_word(ordinal)} "
        f"Wednesday) only. It goes back to the {_ordinal_word(before)} Wednesday after that. "
        "It starts at 8:00 PM the evening before and ends at 8:00 PM that day.",
    )
    _notify_target_if_different(
        signal_client, rotation, priest, target_id, target_name,
        f"{priest['name']} moved your day of recollection for {day:%B} to {day:%m/%d} only "
        f"(back to the {_ordinal_word(before)} Wednesday after).",
    )


def _full_year(raw: str) -> int:
    year = int(raw)
    return year + 2000 if year < 100 else year


def _year_check(start: date, end: date) -> dict | None:
    """Problem with a trip whose years are known, or None if it's fine."""
    today = california_today()
    if end < start:
        return {"kind": "invalid", "why": "The end date is before the start date."}
    if end < today:
        return {"kind": "invalid", "why": "Those dates are already over."}
    if start.year > today.year + VACATION_MAX_YEARS_AHEAD:
        return {"kind": "invalid", "why": f"{start.year} is more than {VACATION_MAX_YEARS_AHEAD} years away; please check the year."}
    return None


def _read_vacation_dates(text: str) -> dict | None:
    """Read MM/DD-MM/DD (or MM/DD/YYYY-MM/DD/YYYY). None if it isn't in
    that shape at all. Otherwise one of:
      {"kind": "ok", "start": date, "end": date}
      {"kind": "invalid", "why": "..."}
      {"kind": "ask", "question": {...}}  - the year has to be confirmed.
    No guessing (Fr. Franco's rule, 30 Oct 2026): dates later this year
    are taken as this year; a start date that has already passed this
    year, or a range that crosses New Year's, is asked about instead."""
    match = _VACATION_RANGE_RE.match(text)
    if not match:
        return None
    sm, sd, sy, em, ed, ey = match.groups()
    sm, sd, em, ed = int(sm), int(sd), int(em), int(ed)
    if sy and ey:
        try:
            start, end = date(_full_year(sy), sm, sd), date(_full_year(ey), em, ed)
        except ValueError:
            return {"kind": "invalid", "why": "That isn't a real date."}
        return _year_check(start, end) or {"kind": "ok", "start": start, "end": end}
    if sy or ey:
        return {"kind": "invalid", "why": "Give the year on both dates (e.g. 12/20/2026-01/05/2027), or on neither."}
    # Is it a real month/day at all (Feb 29 checked against a leap year)?
    try:
        date(2028, sm, sd), date(2028, em, ed)
    except ValueError:
        return {"kind": "invalid", "why": "That isn't a real date."}
    md = [sm, sd, em, ed]
    if (em, ed) < (sm, sd):
        return {"kind": "ask", "question": {"md": md, "cross": True}}
    today = california_today()
    try:
        start, end = date(today.year, sm, sd), date(today.year, em, ed)
    except ValueError:  # Feb 29 outside a leap year
        return {"kind": "ask", "question": {"md": md, "cross": False}}
    if start < today:
        return {"kind": "ask", "question": {"md": md, "cross": False}}
    return {"kind": "ok", "start": start, "end": end}


def _dates_for_year(question: dict, start_year: int) -> tuple[date, date] | None:
    sm, sd, em, ed = question["md"]
    end_year = start_year + 1 if question.get("cross") else start_year
    try:
        return date(start_year, sm, sd), date(end_year, em, ed)
    except ValueError:
        return None


def _year_options(question: dict) -> list[tuple[date, date]]:
    """Up to two choices, soonest first, that haven't already ended."""
    today = california_today()
    options = []
    for year in range(today.year - 1, today.year + VACATION_MAX_YEARS_AHEAD + 1):
        dates = _dates_for_year(question, year)
        if dates and dates[1] >= today and _year_check(*dates) is None:
            options.append(dates)
        if len(options) == 2:
            break
    return options


def _year_question_text(question: dict, skip_word: str = "CANCEL") -> str:
    sm, sd, em, ed = question["md"]
    this_year = california_today().year
    options = _year_options(question)
    lines = []
    if question.get("cross"):
        lines.append(f"{sm:02d}/{sd:02d}-{em:02d}/{ed:02d} crosses New Year's. Which years do you mean?")
    else:
        try:
            date(this_year, sm, sd)
            lines.append(f"{sm:02d}/{sd:02d} has already passed this year. Which year do you mean?")
        except ValueError:
            lines.append(f"{sm:02d}/{sd:02d} isn't a date in {this_year}. Which year do you mean?")
    lines += [f"{i}. {s:%m/%d/%Y}–{e:%m/%d/%Y}" for i, (s, e) in enumerate(options, start=1)]
    if question.get("cross"):
        typed = f"type both years (e.g. {this_year}-{this_year + 1})"
    else:
        typed = f"type the year (e.g. {this_year + 1})"
    if options:
        numbers = " or ".join(str(i) for i in range(1, len(options) + 1))
        lines.append(f"Reply {numbers}, or {typed}, or {skip_word}.")
    else:
        lines.append(f"Please {typed}, or {skip_word}.")
    return "\n".join(lines)


def _answer_year_question(text: str, question: dict) -> dict | None:
    """Reply to the "which year?" question. New dates typed instead
    start over. None if the reply isn't recognized."""
    if _VACATION_RANGE_RE.match(text):
        return _read_vacation_dates(text)
    reply = text.strip()
    options = _year_options(question)
    if reply.isdigit() and len(reply) == 1:
        n = int(reply)
        if 1 <= n <= len(options):
            start, end = options[n - 1]
            return {"kind": "ok", "start": start, "end": end}
        return None
    if question.get("cross"):
        match = _YEARS_ANSWER_RE.match(reply)
        if not match:
            return None
        start_year, end_year = int(match.group(1)), int(match.group(2))
        if end_year != start_year + 1:
            return {"kind": "invalid", "why": "The second year should be the year after the first (e.g. 2026-2027)."}
    else:
        match = _YEAR_ANSWER_RE.match(reply)
        if not match:
            return None
        start_year = int(match.group(1))
    dates = _dates_for_year(question, start_year)
    if dates is None:
        return {"kind": "invalid", "why": f"That date doesn't exist in {start_year}."}
    return _year_check(*dates) or {"kind": "ok", "start": dates[0], "end": dates[1]}


def _resolve_vacation_dates(text: str, question: dict | None) -> dict | None:
    if question:
        return _answer_year_question(text, question)
    return _read_vacation_dates(text)


_REMOVE_TRIP_RE = re.compile(r"^\s*(?:REMOVE|CANCEL|DELETE)\s*#?\s*(\d+)\s*$", re.IGNORECASE)


def _handle_menu_vacation(
    text: str, priest: dict, pending: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    target_id, target_name = pending["target_priest_id"], pending["target_priest_name"]
    carry = {"target_priest_id": target_id, "target_priest_name": target_name}
    cell = [priest["cell_number"]]
    remove = _REMOVE_TRIP_RE.match(text)
    if remove:
        trips = rotation.upcoming_vacations(target_id)
        n = int(remove.group(1))
        if not 1 <= n <= len(trips):
            signal_client.send(cell, "There's no trip with that number. " + _vacation_prompt(rotation, target_id, priest["id"], target_name))
            return
        trip = trips[n - 1]
        try:
            rotation.remove_vacation(
                target_id,
                date.fromisoformat(trip["start"]),
                date.fromisoformat(trip["end"]),
                triggered_by=f"signal:{priest['name']}",
                reason="removed via menu",
            )
        except RotationError as exc:
            signal_client.send(cell, f"Couldn't remove that: {exc}")
            return
        rotation.pop_pending_confirmation(priest["id"])
        poss = _possessive(target_id, priest["id"], target_name, capitalize=True)
        signal_client.send(cell, f"{poss} {_trip_span(trip)} trip is cancelled.")
        _notify_target_if_different(
            signal_client, rotation, priest, target_id, target_name,
            f"{priest['name']} cancelled your {_trip_span(trip)} trip.",
        )
        return
    origin = pending.get("origin")
    if origin:
        carry["origin"] = origin
    question = pending.get("year_question")
    result = _resolve_vacation_dates(text, question)
    if result is None or result["kind"] == "invalid":
        why = "Didn't recognize that." if result is None else result["why"]
        if question:
            again = _year_question_text(question)
        elif origin == "away":
            again = "Text e.g. AWAY 08/20-08/27, or CANCEL."
        else:
            again = _vacation_prompt(rotation, target_id, priest["id"], target_name)
        signal_client.send(cell, f"{why} {again}")
        return
    if result["kind"] == "ask":
        rotation.set_pending_confirmation(
            priest["id"], {"type": "menu_vacation", **carry, "year_question": result["question"]}
        )
        signal_client.send(cell, _year_question_text(result["question"]))
        return
    start, end = result["start"], result["end"]
    reason = "AWAY command" if origin == "away" else "set via menu"
    try:
        trip = rotation.add_vacation(target_id, start, end, triggered_by=f"signal:{priest['name']}", reason=reason)
    except RotationError as exc:
        if origin == "away":
            rotation.pop_pending_confirmation(priest["id"])
        elif question:
            rotation.set_pending_confirmation(priest["id"], {"type": "menu_vacation", **carry})
        signal_client.send(cell, f"Couldn't set that: {exc}")
        return
    if origin == "away":
        rotation.pop_pending_confirmation(priest["id"])
        signal_client.send(cell, _away_set_text(trip, start, end))
        return
    poss = _possessive(target_id, priest["id"], target_name, capitalize=True)
    span_from, span_to = _mdy(trip["start"]), _mdy(trip["end"])
    joined = ""
    if (trip["start"], trip["end"]) != (start.isoformat(), end.isoformat()):
        joined = " (joined with the trip already on file)"
    rotation.set_pending_confirmation(priest["id"], {"type": "menu_vacation_more", **carry})
    signal_client.send(cell, f"{poss} vacation is set from {span_from} to {span_to}{joined}. Add another trip? Y/N")
    _notify_target_if_different(
        signal_client, rotation, priest, target_id, target_name,
        f"{priest['name']} set your vacation from {span_from} to {span_to}.",
    )


def _handle_menu_vacation_more(
    text: str, priest: dict, pending: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    target_id, target_name = pending["target_priest_id"], pending["target_priest_name"]
    reply = text.strip().upper()
    if reply in ("Y", "YES"):
        rotation.set_pending_confirmation(
            priest["id"], {"type": "menu_vacation", "target_priest_id": target_id, "target_priest_name": target_name}
        )
        signal_client.send([priest["cell_number"]], _vacation_prompt(rotation, target_id, priest["id"], target_name))
        return
    if reply in ("N", "NO", "DONE"):
        rotation.pop_pending_confirmation(priest["id"])
        trips = rotation.upcoming_vacations(target_id)
        who = "you" if target_id == priest["id"] else target_name
        spans = ", ".join(_trip_span(v) for v in trips) or "none"
        signal_client.send([priest["cell_number"]], f"Done. Trips on file for {who}: {spans}.")
        return
    if _VACATION_RANGE_RE.match(text):
        # Typed the next trip's dates straight away instead of Y.
        _handle_menu_vacation(
            text, priest, {"target_priest_id": target_id, "target_priest_name": target_name}, signal_client, rotation
        )
        return
    signal_client.send([priest["cell_number"]], "Reply Y to add another trip, or N if you're done.")


def _settings_priest_choices(rotation: RotationManager) -> list[dict]:
    """Stable numbered list: Bugnini, Martin, Youngtrad (by name)."""
    return sorted(rotation.current_order(), key=lambda p: p["name"])



def _start_availability_menu(
    priest: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    rotation.set_pending_confirmation(priest["id"], {"type": "menu_who"})
    signal_client.send(
        [priest["cell_number"]],
        "Are you updating availability for yourself, or for another priest? "
        "Reply ME for yourself, or a priest's name.",
    )


def _handle_menu_settings(
    text: str,
    priest: dict,
    signal_client: SignalClient,
    rotation: RotationManager,
    rc_driver: RingCentralDriver | None = None,
) -> None:
    reply = text.strip().upper()
    if reply in ("1", "ADD", "ADD PRIEST"):
        rotation.set_pending_confirmation(priest["id"], {"type": "menu_add_priest_name"})
        signal_client.send([priest["cell_number"]], "Enter name")
    elif reply in ("2", "REMOVE", "REMOVE PRIEST"):
        rotation.set_pending_confirmation(priest["id"], {"type": "menu_remove_priest"})
        signal_client.send([priest["cell_number"]], _remove_priest_menu_text(rotation))
    elif reply in ("3", "RESTORE", "RESTORE PRIEST", "RESTORE RECENTLY DELETED"):
        if not rotation.deleted_priests():
            rotation.pop_pending_confirmation(priest["id"])
            signal_client.send(
                [priest["cell_number"]],
                f"No priests were deleted in the last {DELETED_KEEP_DAYS} days.",
            )
            return
        rotation.set_pending_confirmation(priest["id"], {"type": "menu_restore_priest"})
        signal_client.send([priest["cell_number"]], _restore_priest_menu_text(rotation))
    elif reply in ("4", "AUDIT", "AUDIT LOG", "VIEW AUDIT", "VIEW AUDIT LOG", "LOG"):
        rotation.pop_pending_confirmation(priest["id"])
        signal_client.send([priest["cell_number"]], format_audit_log_message(rotation))
    elif reply in ("5", "AVAILABILITY", "AVAIL"):
        _start_availability_menu(priest, signal_client, rotation)
    elif reply in ("6", "ORDER", "SET ORDER"):
        rotation.set_pending_confirmation(priest["id"], {"type": "menu_set_order"})
        signal_client.send([priest["cell_number"]], _set_order_prompt(rotation, rc_driver))
    else:
        signal_client.send([priest["cell_number"]], SETTINGS_MENU_TEXT)






def _priest_id_from_name(name: str) -> str:
    stripped = _NAME_TITLE_RE.sub("", name).strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "_", stripped).strip("_")
    if not slug:
        slug = "priest"
    return slug if slug.startswith("fr_") else f"fr_{slug}"


def _normalize_cell(text: str) -> str | None:
    digits = re.sub(r"\D", "", text)
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    if text.strip().startswith("+") and 10 <= len(digits) <= 15:
        return "+" + digits
    return None


def _unique_priest_id(rotation: RotationManager, base_id: str) -> str:
    existing = {p["id"] for p in rotation.current_order()}
    if base_id not in existing:
        return base_id
    n = 2
    while f"{base_id}_{n}" in existing:
        n += 1
    return f"{base_id}_{n}"


def _remove_priest_menu_text(rotation: RotationManager) -> str:
    lines = ["Remove which priest?"]
    for i, p in enumerate(_settings_priest_choices(rotation), start=1):
        lines.append(f"({i}) {p['name']}")
    lines.append("Reply with the number, or CANCEL.")
    return "\n".join(lines)


def _expire_stale_menus(rotation: RotationManager, signal_client: SignalClient) -> None:
    expired = rotation.expire_stale_pendings(
        PENDING_TIMEOUT_SECONDS, skip_types={"absence_cover_confirm", WELCOME_SETUP}
    )
    if not expired:
        return
    by_id = {p["id"]: p for p in rotation.current_order()}
    for pid, entry in expired:
        target = by_id.get(pid)
        if target and target.get("cell_number"):
            if entry.get("type") == "menu_vacation_more":
                # The trip was already saved; only the "another?" question lapsed.
                continue
            signal_client.send(
                [target["cell_number"]],
                "Cancelled — no reply for 5 minutes.",
            )



def _expire_welcome_setup(rotation: RotationManager, signal_client: SignalClient) -> None:
    expired = rotation.expire_stale_pendings(WELCOME_SETUP_TIMEOUT_SECONDS, only_types={WELCOME_SETUP})
    by_id = {p["id"]: p for p in rotation.current_order()}
    for pid, _entry in expired:
        target = by_id.get(pid)
        if target and target.get("cell_number"):
            signal_client.send([target["cell_number"]], f"No reply for an hour, so the setup was skipped. {LATER_NOTE}")


def _admit_if_on_ring(
    sender: str, rotation: RotationManager, rc_driver: RingCentralDriver, signal_client: SignalClient
) -> bool:
    """An unknown number texted the bot. If someone put him on the
    RingCentral ring by hand, add him now (rather than at the 8 PM
    check), tell the others, and start his welcome setup."""
    if rc_driver is None or getattr(rc_driver, "requires_manual_step", False):
        return False
    digits = re.sub(r"\D", "", sender)
    if time.time() - _ring_lookup_misses.get(digits, 0) < RING_LOOKUP_RETRY_SECONDS:
        return False
    try:
        ring = rc_driver.read_ring_list() or []
    except Exception:  # noqa: BLE001 - fall through to the normal rejection
        logger.exception("Could not check RingCentral for unknown number %s", sender)
        return False
    leg = next((l for l in ring if re.sub(r"\D", "", l["phone"]) == digits), None)
    if leg is None:
        _ring_lookup_misses[digits] = time.time()
        return False
    record, restored = admit_ring_leg(rotation, leg, triggered_by="signal-unknown-number-on-ring")
    record = dict(record, cell_number=sender)
    others = [n for n in rotation.notifiable_numbers() if n != sender]
    if others:
        verb = "is back" if restored else "was added in RingCentral and has joined"
        signal_client.send(
            others, f"{record['name']} {_pretty_phone(sender)} {verb} the Emergency Line bot."
        )
    send_welcome(rotation, signal_client, record, restored)
    return True


def _handle_welcome_setup(
    text: str, priest: dict, pending: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    reply = text.strip().upper()
    cell = [priest["cell_number"]]
    step = pending.get("step", "day_off")
    by = f"signal:{priest['name']}"
    if reply in ("SKIP ALL", "SKIPALL"):
        rotation.pop_pending_confirmation(priest["id"])
        signal_client.send(cell, f"No problem - setup skipped. {LATER_NOTE}")
        return
    note = ""
    if reply not in ("SKIP", "NONE", "NO"):
        try:
            if step == "day_off":
                parsed = parse_weekday_input(text)
                if parsed in (None, "AMBIGUOUS"):
                    signal_client.send(cell, "Didn't recognize that day. " + STEP_PROMPTS[step])
                    return
                rotation.set_day_off(priest["id"], parsed, triggered_by=by, reason="welcome setup")
                note = f"Day off set to {parsed}."
            elif step == "recollection":
                if not reply.isdigit() or not 1 <= int(reply) <= 5:
                    signal_client.send(cell, STEP_PROMPTS[step])
                    return
                rotation.set_day_of_recollection(priest["id"], int(reply), triggered_by=by, reason="welcome setup")
                note = f"Day of recollection set to the {_ordinal_word(int(reply))} Wednesday."
            else:
                question = pending.get("year_question")
                result = _resolve_vacation_dates(text, question)
                if result is None or result["kind"] == "invalid":
                    why = "Didn't recognize that." if result is None else result["why"]
                    again = _year_question_text(question, "SKIP") if question else STEP_PROMPTS[step]
                    signal_client.send(cell, f"{why} {again}")
                    return
                if result["kind"] == "ask":
                    rotation.set_pending_confirmation(
                        priest["id"], {"type": WELCOME_SETUP, "step": step, "year_question": result["question"]}
                    )
                    signal_client.send(cell, _year_question_text(result["question"], "SKIP"))
                    return
                start, end = result["start"], result["end"]
                rotation.add_vacation(priest["id"], start, end, triggered_by=by, reason="welcome setup")
                note = f"Vacation set from {start:%m/%d/%Y} to {end:%m/%d/%Y}."
        except RotationError as exc:
            note = f"Couldn't set that ({exc}); skipped for now."
    following = NEXT_STEP[step]
    if following is None:
        rotation.pop_pending_confirmation(priest["id"])
        signal_client.send(cell, " ".join(filter(None, [note, "All set!", LATER_NOTE])))
        return
    rotation.set_pending_confirmation(priest["id"], {"type": WELCOME_SETUP, "step": following})
    signal_client.send(cell, " ".join(filter(None, [note, STEP_PROMPTS[following]])))


def _expire_unanswered_cover_prompts(rotation: RotationManager, signal_client: SignalClient) -> None:
    expired = rotation.expire_stale_pendings(
        COVER_PROMPT_TIMEOUT_SECONDS, only_types={"absence_cover_confirm"}
    )
    if not expired:
        return
    by_id = {p["id"]: p for p in rotation.current_order()}
    for pid, entry in expired:
        week_raw = entry.get("week_start")
        end_raw = entry.get("vacation_end")
        if week_raw and end_raw:
            try:
                rotation.skip_days_off_until(
                    pid,
                    date.fromisoformat(week_raw),
                    date.fromisoformat(end_raw),
                    triggered_by="system-cover-timeout",
                )
            except (RotationError, ValueError):
                logger.exception("Could not auto-skip day off after cover-prompt timeout")
        target = by_id.get(pid)
        if target and target.get("cell_number"):
            signal_client.send(
                [target["cell_number"]],
                "No reply for 24 hours — your day off is skipped until they return.",
            )


def _handle_menu_add_priest_name(
    text: str, priest: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    name = text.strip()
    if not name:
        signal_client.send([priest["cell_number"]], "Enter name")
        return
    rotation.set_pending_confirmation(
        priest["id"], {"type": "menu_add_priest_cell", "new_priest_name": name}
    )
    signal_client.send([priest["cell_number"]], "Enter cell phone")


def _handle_menu_add_priest_cell(
    text: str, priest: dict, pending: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    cell = _normalize_cell(text)
    if cell is None:
        signal_client.send(
            [priest["cell_number"]],
            "Didn't recognize that number. Enter cell phone (e.g. 9165551234 or +19165551234).",
        )
        return
    used = {p["cell_number"] for p in rotation.current_order() if p.get("cell_number")}
    if cell in used:
        signal_client.send(
            [priest["cell_number"]],
            "That number is already on the roster. Enter a different cell phone, or CANCEL.",
        )
        return
    name = pending["new_priest_name"]
    rotation.set_pending_confirmation(
        priest["id"],
        {"type": "menu_add_priest_confirm", "new_priest_name": name, "new_priest_cell": cell},
    )
    signal_client.send(
        [priest["cell_number"]],
        f"{name} {cell} — is this correct? Y/N",
    )


def _handle_menu_add_priest_confirm(
    text: str, priest: dict, pending: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    reply = text.strip().upper()
    if reply in ("N", "NO"):
        rotation.set_pending_confirmation(priest["id"], {"type": "menu_add_priest_name"})
        signal_client.send([priest["cell_number"]], "Enter name")
        return
    if reply not in ("Y", "YES"):
        signal_client.send(
            [priest["cell_number"]],
            f"{pending['new_priest_name']} {pending['new_priest_cell']} — is this correct? Y/N",
        )
        return
    name = pending["new_priest_name"]
    cell = pending["new_priest_cell"]
    priest_id = _unique_priest_id(rotation, _priest_id_from_name(name))
    try:
        rotation.add_priest(
            {
                "id": priest_id,
                "name": name,
                "extension": "",
                "cell_number": cell,
                "ring_count": 4,
                "active": True,
            },
            triggered_by=f"signal:{priest['name']}",
        )
    except RotationError as exc:
        signal_client.send([priest["cell_number"]], f"Couldn't add that priest: {exc}")
        rotation.pop_pending_confirmation(priest["id"])
        return
    rotation.pop_pending_confirmation(priest["id"])
    signal_client.send(
        [priest["cell_number"]],
        f"Saved. {name} ({cell}) is on the roster and can text the bot in Signal.",
    )


def _handle_menu_remove_priest(
    text: str, priest: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    choices = _settings_priest_choices(rotation)
    reply = text.strip()
    if not reply.isdigit() or not (1 <= int(reply) <= len(choices)):
        signal_client.send([priest["cell_number"]], _remove_priest_menu_text(rotation))
        return
    target = choices[int(reply) - 1]
    rotation.set_pending_confirmation(
        priest["id"],
        {
            "type": "menu_remove_priest_confirm",
            "target_priest_id": target["id"],
            "target_priest_name": target["name"],
        },
    )
    signal_client.send([priest["cell_number"]], _remove_priest_warning(target["name"]))


def _remove_priest_warning(name: str) -> str:
    return (
        f"{name} will be deleted from the system. His name and number will be kept for "
        f"{DELETED_KEEP_DAYS} days, and he can be restored under SETTINGS > 3 Restore recently "
        f"deleted. After {DELETED_KEEP_DAYS} days they are erased, and he would need to be "
        "added back manually to be in the rotation again. Confirm? Y/N"
    )


def _pretty_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10:
        return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"
    return phone


def _restore_priest_menu_text(rotation: RotationManager) -> str:
    lines = [f"Restore which priest? (deleted in the last {DELETED_KEEP_DAYS} days)"]
    for i, entry in enumerate(rotation.deleted_priests(), start=1):
        record = entry["priest"]
        deleted = as_california_datetime(datetime.fromisoformat(entry["deleted_at"]))
        erased = deleted + timedelta(days=DELETED_KEEP_DAYS)
        lines.append(
            f"{i}. {record['name']} {_pretty_phone(record.get('cell_number', ''))} "
            f"(deleted {deleted:%b} {deleted.day}, erased {erased:%b} {erased.day})"
        )
    lines.append("Reply with a number, or CANCEL.")
    return "\n".join(lines)


def _handle_menu_restore_priest(
    text: str, priest: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    choices = rotation.deleted_priests()
    reply = text.strip()
    if not reply.isdigit() or not (1 <= int(reply) <= len(choices)):
        signal_client.send([priest["cell_number"]], _restore_priest_menu_text(rotation))
        return
    target = choices[int(reply) - 1]["priest"]
    rotation.set_pending_confirmation(
        priest["id"],
        {
            "type": "menu_restore_priest_confirm",
            "target_cell": target["cell_number"],
            "target_priest_name": target["name"],
        },
    )
    signal_client.send(
        [priest["cell_number"]],
        f"Restore {target['name']} {_pretty_phone(target['cell_number'])} with his old schedule? Y/N",
    )


def _handle_menu_restore_priest_confirm(
    text: str,
    priest: dict,
    pending: dict,
    signal_client: SignalClient,
    rotation: RotationManager,
    rc_driver: RingCentralDriver,
    notifier: Notifier,
) -> None:
    reply = text.strip().upper()
    name = pending["target_priest_name"]
    if reply in ("N", "NO"):
        rotation.pop_pending_confirmation(priest["id"])
        signal_client.send([priest["cell_number"]], "Cancelled.")
        return
    if reply not in ("Y", "YES"):
        signal_client.send([priest["cell_number"]], f"Restore {name}? Y/N")
        return
    rotation.pop_pending_confirmation(priest["id"])
    signal_client.send(
        [priest["cell_number"]],
        _restore_priest_now(priest, pending["target_cell"], rotation, rc_driver, notifier, signal_client),
    )


def _restore_priest_now(
    priest: dict, cell: str, rotation: RotationManager, rc_driver: RingCentralDriver,
    notifier: Notifier, signal_client: SignalClient,
) -> str:
    """Restore a deleted priest, put him on the ring, welcome him back.
    Returns the reply for the priest who asked."""
    try:
        record = rotation.restore_priest(cell, triggered_by=f"signal:{priest['name']}")
    except RotationError as exc:
        return f"Couldn't restore him: {exc}"
    ring_note = ""
    if not _try_apply_effective_order(rotation, rc_driver, notifier, f"Restoring {record['name']} FAILED"):
        ring_note = " RingCentral could not be updated yet; the bot will retry."
    signal_client.send([cell], WELCOME_BACK_TEXT)
    return f"{record['name']} is back in the rotation and can text the bot again.{ring_note}"


def _handle_calls(command: str, priest: dict, rotation: RotationManager, signal_client: SignalClient) -> None:
    """CALLS: last 3 calls of the past 24 hours with full numbers. CALLS ALL:
    every call in the past 24 hours. CALLS <days>: last 4 digits only. CALLS REPORT: year-to-date statistics plus the call log as a file."""
    data_dir = rotation.state_path.parent
    arg = command[len("CALLS"):].strip()
    cell = [priest["cell_number"]]
    if not arg:
        signal_client.send(cell, call_log.history_text(data_dir))
    elif arg == "ALL":
        signal_client.send(cell, call_log.recent_text(data_dir))
    elif arg.isdigit() and 1 <= int(arg) <= 366:
        signal_client.send(cell, call_log.days_text(data_dir, int(arg)))
    elif arg in ("REPORT", "STATS"):
        text, path = call_log.write_report_files(rotation)
        signal_client.send(cell, text + "\n\nThe attached file lists every call this year "
                           "(last 4 digits only); it opens in Excel or Google Sheets.",
                           attachments=[str(path)])
    else:
        signal_client.send(cell, "CALLS = last 3 calls, CALLS ALL = last 24 hours, CALLS 30 = last 30 days, CALLS REPORT = statistics.")


def _troubleshoot_tools(
    rotation: RotationManager, signal_client: SignalClient, rc_driver: RingCentralDriver, notifier: Notifier
) -> troubleshoot.Tools:
    def admit(priest: dict, leg: dict) -> str:
        record, restored = admit_ring_leg(rotation, leg, triggered_by=f"signal:{priest['name']}")
        send_welcome(rotation, signal_client, record, restored)
        return f"{record['name']} was added and has been sent a welcome text."

    return troubleshoot.Tools(
        rc_driver=rc_driver,
        signal_client=signal_client,
        enable=lambda p: _handle_set_global_automation(True, p, rotation, rc_driver, notifier, signal_client),
        restore=lambda p, cell: _restore_priest_now(p, cell, rotation, rc_driver, notifier, signal_client),
        admit=admit,
    )


def _handle_menu_remove_priest_confirm(
    text: str,
    priest: dict,
    pending: dict,
    signal_client: SignalClient,
    rotation: RotationManager,
    rc_driver: RingCentralDriver,
    notifier: Notifier,
) -> None:
    """The only path that deletes a priest, from the roster and from the
    RingCentral ring list. Rotation and absences only toggle legs off."""
    reply = text.strip().upper()
    if reply in ("N", "NO"):
        rotation.set_pending_confirmation(priest["id"], {"type": "menu_remove_priest"})
        signal_client.send([priest["cell_number"]], _remove_priest_menu_text(rotation))
        return
    if reply not in ("Y", "YES"):
        signal_client.send([priest["cell_number"]], _remove_priest_warning(pending["target_priest_name"]))
        return
    target_id = pending["target_priest_id"]
    target_cell = next(
        (p.get("cell_number") for p in rotation.current_order() if p["id"] == target_id), None
    )
    target_name = pending["target_priest_name"]
    if len(rotation.current_order()) <= 2:
        rotation.pop_pending_confirmation(priest["id"])
        signal_client.send(
            [priest["cell_number"]],
            "Need at least two priests on the roster. Couldn't remove them.",
        )
        return
    try:
        rotation.remove_priest(target_id, triggered_by=f"signal:{priest['name']}")
    except RotationError as exc:
        signal_client.send([priest["cell_number"]], f"Couldn't remove them: {exc}")
        rotation.pop_pending_confirmation(priest["id"])
        return
    rotation.pop_pending_confirmation(priest["id"])
    # Ring the remaining priests first, which switches his leg off, then
    # delete the leg, so the line is never left ringing nobody.
    ring_note = ""
    if not _try_apply_effective_order(
        rotation, rc_driver, notifier, f"Removing {target_name} FAILED"
    ):
        ring_note = (
            f" RingCentral could not be updated; {target_name} may still be on the "
            "ring list. The bot will retry; check the RingCentral app."
        )
    elif target_cell:
        try:
            rc_driver.delete_leg(target_cell)
        except RingCentralDriverError:
            logger.exception("RingCentral delete_leg failed")
            ring_note = (
                f" {target_name} is switched off in RingCentral but could not be deleted "
                "from the ring list there; delete him by hand in the RingCentral app."
            )
    signal_client.send(
        [priest["cell_number"]],
        f"{target_name} has been deleted and can no longer text the bot. His name and number "
        f"are kept for {DELETED_KEEP_DAYS} days under SETTINGS > 3 Restore recently deleted.{ring_note}",
    )


def _handle_set_global_automation(
    enabled: bool,
    priest: dict,
    rotation: RotationManager,
    rc_driver: RingCentralDriver,
    notifier: Notifier,
    signal_client: SignalClient,
) -> None:
    was_failsafe = rotation.failsafe_active
    try:
        rotation.set_global_automation(enabled, triggered_by=f"signal:{priest['name']}")
    except RotationError as exc:
        signal_client.send([priest["cell_number"]], f"Couldn't do that: {exc}")
        return
    journal(
        rotation,
        "automation_on" if enabled else "automation_off",
        f"{'ENABLE' if enabled else 'DISABLE'} by {priest['name']}"
        + (" (failsafe cleared)" if enabled and was_failsafe else ""),
    )
    # Conform the live ring immediately to whoever should be covering
    # right now (a day off / recollection / vacation that started while
    # automation was off, or everyone back on after DISABLE).
    _sync_automatic_ring(rotation, signal_client, rc_driver, notifier)
    if enabled:
        signal_client.send(
            [priest["cell_number"]],
            "Automatic day-off/vacation/recollection scheduling is back ON. "
            "The ring now matches who is actually available.",
        )
        if was_failsafe:
            # Everyone was told switching was off (failsafe / recovery
            # notice, muted too), so everyone hears who turned it back on.
            announce_failsafe_cleared(rotation, signal_client, priest["name"], [priest["cell_number"]])
    else:
        signal_client.send(
            [priest["cell_number"]],
            "Automatic day-off/vacation/recollection disabling is now OFF for everyone. "
            "Anyone who was disabled has been re-enabled. Text ENABLE to turn it back on.",
        )


ORDER_66_ENABLE_FLAG = "order66-enable-automation"


def _handle_execute_order_66(
    priest: dict,
    rotation: RotationManager,
    signal_client: SignalClient,
    rc_driver: RingCentralDriver,
    notifier: Notifier,
) -> None:
    """Hidden command (not in HELP/ABOUT): toggle broadcast
    notifications for every other priest. Only the sender is texted.

    One-time extras when it un-mutes (24 Sep 2026 go-live): the welcome
    text (app/welcome.py) and, if data/order66-enable-automation exists,
    the same thing as texting ENABLE. Each deletes its own file once done,
    after which Order 66 is back to a plain mute toggle."""
    result = rotation.execute_order_66(priest["id"], triggered_by=f"signal:{priest['name']}")
    ids = result.get("priest_ids") or []
    if not ids:
        return
    by_id = {p["id"]: p for p in rotation.current_order()}
    names = " and ".join(by_id[pid]["name"] for pid in ids if pid in by_id)
    action = result.get("action") or "enabled"
    note = ""
    if action == "enabled":
        # One-time onboarding text (app/welcome.py); inert once it has been sent.
        welcome = send_one_time_welcome(rotation, signal_client, ids)
        note = {
            "sent": " Welcome message sent.",
            "draft": " Welcome message NOT sent: it is still marked DRAFT.",
            "failed": " Welcome message FAILED to send; it is kept for another try.",
        }.get(welcome, "")
    signal_client.send(
        [priest["cell_number"]],
        f"It shall be done my lord.(notifications {action} for {names}){note}",
    )
    flag = rotation.state_path.parent / ORDER_66_ENABLE_FLAG
    if action == "enabled" and flag.exists():
        _handle_set_global_automation(True, priest, rotation, rc_driver, notifier, signal_client)
        if rotation.automation_enabled:
            flag.unlink()
            logger.info("One-time Order 66 ENABLE done; %s deleted.", flag.name)
        else:
            logger.warning("One-time Order 66 ENABLE was refused; keeping %s for another try.", flag.name)








def _handle_rotate(
    sender_name: str,
    rotation: RotationManager,
    rc_driver: RingCentralDriver,
    notifier: Notifier,
    all_numbers: list[str],
    sender_id: str | None = None,
) -> None:
    previous_lead_id = rotation.last_notified_lead_id
    try:
        # A today-only order would hide the rotation's effect on the live ring.
        rotation.clear_ring_override(triggered_by=f"signal:{sender_name}", reason="ROTATE")
        new_order = rotation.rotate(triggered_by=f"signal:{sender_name}", reason="manual trigger via Signal")
    except RotationError as exc:
        logger.exception("Rotation failed")
        notifier.alert(f"Rotation triggered by {sender_name} FAILED: {exc}")
        return
    if not _try_apply_effective_order(
        rotation, rc_driver, notifier, f"Rotation triggered by {sender_name} FAILED"
    ):
        enter_manual_failsafe(
            rotation,
            notifier.signal_client,
            rc_driver,
            f"Rotation triggered by {sender_name} failed to update RingCentral.",
            notifier=notifier,
        )
        return

    _finish_rotation_notices(sender_name, rotation, notifier.signal_client, rc_driver, previous_lead_id, sender_id)



def _set_order_prompt(rotation: RotationManager, rc_driver: RingCentralDriver | None = None) -> str:
    """The saved order (the numbers in a reply refer to it) and, whenever a
    rule changes who rings (day off, skipped day off, vacation, recollection,
    today-only order), the LIVE ring as RingCentral has it."""
    order = rotation.current_order()
    live = live_ring_view(rotation, rc_driver)
    unchanged = [p["id"] for p in live] == [p["id"] for p in order] and all(p["available_today"] for p in live)
    lines = ["Current order:" if unchanged else "Saved order:"]
    lines += [f"{i}. {p['name']}" for i, p in enumerate(order, start=1)]
    if not unchanged:
        lines.append("")
        lines.append("Live ring right now (same numbers; a day off, skipped day off, vacation or today-only order changes it):")
        saved_number = {p["id"]: i for i, p in enumerate(order, start=1)}
        for p in live:
            tag = ""
            if not p["available_today"]:
                tag = f" (inactive: {p['off_reason']})" if p.get("off_reason") else " (inactive)"
            lines.append(f"{saved_number[p['id']]}. {p['name']}{tag}")
    example = " ".join(str(i) for i in [*range(2, len(order) + 1), 1]) if len(order) > 1 else "1"
    lines.append("")
    lines.append(
        f"Reply with the new order using the saved-order numbers (e.g. {example}) or names, first to last. CANCEL to leave."
        if not unchanged
        else f"Reply with the new order using those numbers (e.g. {example}) or names, first to last. CANCEL to leave."
    )
    return "\n".join(lines)


def _parse_new_order(text: str, order: list[dict]) -> list[str] | None:
    """Every priest exactly once, as current-order numbers ("3 1 2",
    "3,1,2", "312") or names ("Youngtrad Martin Bugnini"). None if invalid."""
    raw = text.strip()
    tokens = re.findall(r"[A-Za-z]+|\d", raw) if re.fullmatch(r"[\d\s,]+", raw) else re.findall(r"[A-Za-z.]+|\d+", raw)
    picked: list[str] = []
    last_was_name = False
    for token in tokens:
        if token.isdigit():
            last_was_name = False
            i = int(token)
            if not 1 <= i <= len(order):
                return None
            picked.append(order[i - 1]["id"])
            continue
        word = token.strip(".").lower()
        if word in ("fr", "father", ""):
            continue
        matches = [p["id"] for p in order if word in p["name"].lower().replace(".", " ").split()]
        if len(matches) != 1:
            return None
        # "James Martin SJ" is one priest written as three words.
        if not (last_was_name and picked and picked[-1] == matches[0]):
            picked.append(matches[0])
        last_was_name = True
    if len(picked) != len(order) or set(picked) != {p["id"] for p in order}:
        return None
    return picked


def _handle_menu_set_order(
    text: str,
    priest: dict,
    signal_client: SignalClient,
    rotation: RotationManager,
    rc_driver: RingCentralDriver | None = None,
) -> None:
    order = rotation.current_order()
    new_ids = _parse_new_order(text, order)
    if new_ids is None:
        signal_client.send(
            [priest["cell_number"]],
            f"Please list every priest exactly once.\n\n{_set_order_prompt(rotation, rc_driver)}",
        )
        return
    if new_ids == [p["id"] for p in order] and not rotation.has_ring_override_today():
        rotation.pop_pending_confirmation(priest["id"])
        signal_client.send([priest["cell_number"]], "That is already the order. Nothing changed.")
        return
    names = {p["id"]: p["name"] for p in order}
    rotation.set_pending_confirmation(priest["id"], {"type": "menu_set_order_confirm", "new_order": new_ids})
    lines = ["New order:"] + [f"{i}. {names[pid]}" for i, pid in enumerate(new_ids, start=1)]
    lines += [
        "Apply it:",
        "1. Today only (back to the saved order at 8 PM)",
        "2. Permanent (until the next ROTATE)",
        "Reply 1 or 2, or N to cancel.",
    ]
    signal_client.send([priest["cell_number"]], "\n".join(lines))


def _handle_first(
    arg: str, priest: dict, rotation: RotationManager, signal_client: SignalClient
) -> None:
    """FIRST <name>: put that priest first on the live ring for today only
    (until 8 PM); everyone else keeps their current live order."""
    cell = [priest["cell_number"]]
    roster = rotation.current_order()
    if not arg.strip():
        signal_client.send(cell, "Text FIRST and a name, e.g. FIRST " + roster[0]["name"].split()[-1] + ".")
        return
    match = _match_priest_by_name(arg, roster)
    if match is None:
        signal_client.send(cell, "Didn't recognize that name. Priests: " + ", ".join(p["name"] for p in roster) + ".")
        return
    if match == "AMBIGUOUS":
        signal_client.send(cell, "That matches more than one priest - use more of the name.")
        return
    live = rotation.live_view()
    target = next(p for p in live if p["id"] == match)
    if not target["available_today"]:
        signal_client.send(
            cell,
            f"{target['name']} is off the line right now (day off, vacation or recollection), so he can't be first. "
            "For a day off, SKIP (for yourself) or SETTINGS > 5 Availability puts him back on the line.",
        )
        return
    if live[0]["id"] == match:
        signal_client.send(cell, f"{target['name']} is already first on the line.")
        return
    new_order = [match] + [p["id"] for p in live if p["id"] != match]
    ringing = [target] + [p for p in live if p["id"] != match and p["available_today"]]
    rotation.set_pending_confirmation(
        priest["id"], {"type": "first_confirm", "new_order": new_order, "target_priest_name": target["name"]}
    )
    lines = [f"Put {target['name']} first today only? Back to the normal order at 8 PM.", "The line would ring:"]
    lines += [f"{i}. {p['name']}" for i, p in enumerate(ringing, start=1)]
    lines.append("Y/N")
    signal_client.send(cell, "\n".join(lines))


def _handle_first_confirm(
    text: str,
    priest: dict,
    pending: dict,
    rotation: RotationManager,
    rc_driver: RingCentralDriver,
    notifier: Notifier,
) -> None:
    reply = text.strip().upper()
    if reply in ("N", "NO"):
        rotation.pop_pending_confirmation(priest["id"])
        notifier.signal_client.send([priest["cell_number"]], "Okay, order unchanged.")
        return
    if reply not in ("Y", "YES"):
        notifier.signal_client.send(
            [priest["cell_number"]], f"Put {pending['target_priest_name']} first today only? Reply Y or N."
        )
        return
    _apply_new_order(priest, pending["new_order"], True, rotation, rc_driver, notifier, reason="FIRST command")


def _handle_away_shortcut(
    arg: str, priest: dict, signal_client: SignalClient, rotation: RotationManager
) -> None:
    """AWAY MM/DD-MM/DD adds a trip for the sender; AWAY alone opens his trip list."""
    cell = [priest["cell_number"]]
    if not arg.strip():
        rotation.set_pending_confirmation(
            priest["id"], {"type": "menu_vacation", "target_priest_id": priest["id"], "target_priest_name": priest["name"]}
        )
        signal_client.send(cell, _vacation_prompt(rotation, priest["id"], priest["id"], priest["name"]))
        return
    result = _read_vacation_dates(arg)
    if result is None:
        signal_client.send(cell, "Didn't recognize those dates. Text e.g. AWAY 08/20-08/27, or AWAY alone to see your trips.")
        return
    if result["kind"] == "invalid":
        signal_client.send(cell, f"{result['why']} Text e.g. AWAY 08/20-08/27, or AWAY alone to see your trips.")
        return
    if result["kind"] == "ask":
        # Same question as the menu; the answer is handled by _handle_menu_vacation
        # with origin "away" (no "Add another trip?" afterwards).
        rotation.set_pending_confirmation(
            priest["id"],
            {"type": "menu_vacation", "target_priest_id": priest["id"], "target_priest_name": priest["name"],
             "origin": "away", "year_question": result["question"]},
        )
        signal_client.send(cell, _year_question_text(result["question"]))
        return
    start, end = result["start"], result["end"]
    try:
        trip = rotation.add_vacation(priest["id"], start, end, triggered_by=f"signal:{priest['name']}", reason="AWAY command")
    except RotationError as exc:
        signal_client.send(cell, f"Couldn't set that: {exc}")
        return
    signal_client.send(cell, _away_set_text(trip, start, end))


def _away_set_text(trip: dict, start: date, end: date) -> str:
    joined = ""
    if (trip["start"], trip["end"]) != (start.isoformat(), end.isoformat()):
        joined = " (joined with the trip already on file)"
    return f"Your vacation is set from {_mdy(trip['start'])} to {_mdy(trip['end'])}{joined}."


def _handle_set_order_confirm(
    text: str,
    priest: dict,
    pending: dict,
    rotation: RotationManager,
    rc_driver: RingCentralDriver,
    notifier: Notifier,
) -> None:
    """1 = today only (live ring until 8 PM), 2 = permanent (saved order,
    same function as the dashboard's manual override). Either pushes to
    RingCentral and texts everyone like ROTATE."""
    signal_client = notifier.signal_client
    reply = text.strip().upper()
    if reply in ("N", "NO"):
        rotation.pop_pending_confirmation(priest["id"])
        signal_client.send([priest["cell_number"]], "Okay, order unchanged.")
        return
    if reply in ("1", "TODAY", "TODAY ONLY", "ONLY TODAY"):
        today_only = True
    elif reply in ("2", "PERMANENT", "PERM", "PERMANENTLY"):
        today_only = False
    else:
        signal_client.send([priest["cell_number"]], "Reply 1 (today only), 2 (permanent), or N to cancel.")
        return
    _apply_new_order(priest, pending["new_order"], today_only, rotation, rc_driver, notifier)


def _apply_new_order(
    priest: dict,
    new_order: list[str],
    today_only: bool,
    rotation: RotationManager,
    rc_driver: RingCentralDriver,
    notifier: Notifier,
    reason: str = "set order via Signal",
) -> None:
    """Save a new order (permanent) or a today-only live ring, push it to
    RingCentral, and text everyone like ROTATE."""
    signal_client = notifier.signal_client
    rotation.pop_pending_confirmation(priest["id"])
    sender_name = priest["name"]
    previous_lead_id = rotation.last_notified_lead_id
    try:
        if today_only:
            rotation.set_ring_override_today(
                new_order, triggered_by=f"signal:{sender_name}", reason=f"{reason} (today only)"
            )
        else:
            rotation.manual_override(new_order, triggered_by=f"signal:{sender_name}", reason=reason)
    except RotationError as exc:
        signal_client.send([priest["cell_number"]], f"Couldn't set that order: {exc}")
        return
    # Pre-sync, as rotate() does, so the next poll doesn't send a second
    # "you are now on call" on top of the notices below.
    rotation.sync_lead_notification_state()
    if not _try_apply_effective_order(rotation, rc_driver, notifier, f"New order set by {sender_name} FAILED"):
        enter_manual_failsafe(
            rotation,
            signal_client,
            rc_driver,
            f"New order set by {sender_name} failed to update RingCentral.",
            notifier=notifier,
        )
        return
    _finish_rotation_notices(sender_name, rotation, signal_client, rc_driver, previous_lead_id, priest["id"])


def _finish_rotation_notices(
    sender_name: str,
    rotation: RotationManager,
    signal_client: SignalClient,
    rc_driver: RingCentralDriver,
    previous_lead_id: str | None = None,
    sender_id: str | None = None,
) -> None:
    """Silenced priests (not ringing: day off, vacation, recollection,
    disabled) get no rotation update until they ring again, except the
    one who asked for the change and the outgoing #1."""
    effective = rotation.effective_order()
    ringing = {p["id"] for p in effective}
    new_lead = effective[0] if effective else None
    status = _format_status(
        live_ring_view(rotation, rc_driver), rotation.automation_enabled
    )
    if rc_driver.requires_manual_step:
        status += (
            "\n\nNOTE: RingCentral is still in manual mode - please also update the "
            "ring order by hand in the Admin Portal to match."
        )
    new_lead_id = new_lead["id"] if new_lead else None
    for priest in rotation.current_order():
        if not priest.get("cell_number"):
            continue
        if priest["id"] == new_lead_id:
            signal_client.send([priest["cell_number"]], f"You are now on call.\n\n{status} 🫡")
        elif priest["id"] == previous_lead_id:
            signal_client.send([priest["cell_number"]], _off_call_message(rotation, priest["id"], new_lead, status))
        elif priest["id"] in ringing or priest["id"] == sender_id:
            signal_client.send(
                [priest["cell_number"]],
                f"The priest on call has changed.\n\n{status}",
            )
