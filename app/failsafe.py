"""On a switching failure, drop to manual: DISABLE automation, put
everyone back on the line, and tell the priests to change RingCentral
by hand. One notification per incident until someone texts ENABLE.

Recovery notice (11 Nov 2026, Fr. Franco): a failsafe caused by a lost
connection (WiFi drop on 8 Nov 2026: the failsafe text could not go out)
gets ONE "back online" text to every priest, muted or not, once Signal
and RingCentral have both worked for RECOVERY_STABLE_SECONDS. It never
turns switching back on; a priest still texts ENABLE. The incident and
"notice sent" are kept in state.json, so a restart neither re-sends nor
forgets it; the stable-connection window itself restarts with the bot.
When ENABLE clears a failsafe, every other priest (muted or not) is told
who did it (announce_failsafe_cleared).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

import requests

from app.localtime import as_california_datetime, california_now
from app.notifier import Notifier, brand_alert
from app.ops_journal import journal
from app.ringcentral_client import RingCentralDriver, RingCentralDriverError
from app.rotation import RotationManager
from app.signal_client import SignalClient, SignalError

logger = logging.getLogger(__name__)

FAILSAFE_MESSAGE = (
    "ALERT: Automatic switching is DISABLED. "
    "Everyone who was skipped (day off, recollection, vacation, or disable) "
    "is back on in the app. Make ring-order changes by hand in RingCentral "
    "until someone texts ENABLE.\n\n"
    "Reason: {reason}"
)


def enter_manual_failsafe(
    rotation: RotationManager,
    signal_client: SignalClient | None,
    rc_driver: RingCentralDriver | None,
    reason: str,
    notifier: Notifier | None = None,
    cause: BaseException | None = None,
) -> bool:
    """Returns True if this call newly entered failsafe (and notified).

    cause: the exception behind it, when there is one; it decides whether
    a "back online" notice applies later (recovery_reason_for)."""
    if rotation.failsafe_active:
        return False

    if rotation.automation_enabled:
        rotation.set_global_automation(False, triggered_by="system-failsafe", reason=reason)
    rotation.set_failsafe_active(True, reason=reason, recovery_reason=recovery_reason_for(reason, cause))
    journal(rotation, "failsafe", "Automatic switching DISABLED (failsafe)", reason=reason)

    if rc_driver is not None:
        try:
            rc_driver.apply_order(rotation.effective_order())
            rotation.mark_applied_order([p["id"] for p in rotation.effective_order()])
        except (RingCentralDriverError, Exception):  # noqa: BLE001 - RC may be why we failed
            logger.exception("Failsafe could not update RingCentral; priests must change it by hand.")

    numbers = [p["cell_number"] for p in rotation.current_order() if p.get("cell_number")]
    message = FAILSAFE_MESSAGE.format(reason=reason)
    if notifier is not None:
        notifier.alert(message)
    else:
        branded = brand_alert(message)
        if signal_client is not None and numbers:
            try:
                signal_client.send(numbers, branded, force=True)
            except SignalError:
                logger.exception("Failsafe Signal notification failed.")
        if rc_driver is not None and numbers:
            try:
                rc_driver.send_sms(numbers, branded)
            except RingCentralDriverError:
                logger.exception("Failsafe SMS notification failed.")
    logger.error("Entered manual failsafe: %s", reason)
    return True


# ---------- recovery notice ----------

RECOVERY_STABLE_SECONDS = 5 * 60
RECOVERY_CHECK_SECONDS = 60

LOST_CONNECTION = "the server lost its connection"
RC_UPDATE_FAILED = "the bot couldn't update RingCentral"
UNKNOWN_ERROR = "the bot ran into an error"

RECOVERY_MESSAGE = (
    "Sacramental Line: Automatic switching was turned off{off_at} because {reason}. "
    "It's back online as of {back_at}. Everyone is on the line for now. "
    "Text ENABLE to turn the rotation back on."
)

FAILSAFE_CLEARED_MESSAGE = (
    "Sacramental Line: {name} turned automatic switching back ON. "
    "The failsafe is cleared and the ring follows the normal day-off, "
    "vacation and recollection schedule again."
)

_CONNECTION_ERRORS = (requests.RequestException, OSError, SignalError)


def _is_connection_error(exc: BaseException | None) -> bool:
    seen = 0
    while exc is not None and seen < 10:
        if isinstance(exc, _CONNECTION_ERRORS):
            return True
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return False


def recovery_reason_for(reason: str, cause: BaseException | None) -> str | None:
    """Plain words for the recovery notice, or None when it does not apply.

    Applies to connection-type failures (network / Signal / RingCentral
    errors) and failed RingCentral writes. Not to a coverage-floor failsafe
    or a failed Monday self-audit: those happen while the server is online,
    so the failsafe text itself already reached everyone. A loop crash
    from a non-network error (a bug) does not get one either: the
    connection checks would pass at once and "back online" would mislead."""
    if _is_connection_error(cause):
        return LOST_CONNECTION
    low = (reason or "").lower()
    if low.startswith("monday self-audit") or "no priests were available" in low:
        return None
    if "ringcentral" in low and ("fail" in low or "could not" in low):
        return RC_UPDATE_FAILED
    if isinstance(cause, RingCentralDriverError):
        return RC_UPDATE_FAILED
    if cause is None and ("signal bot poll failed" in low or "daily scheduler check failed" in low):
        # Only an incident from before this feature (no cause recorded).
        return UNKNOWN_ERROR
    return None


def format_when(value: str | datetime) -> str:
    """'Sun Nov 8 at 8:00 PM' in California time."""
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    dt = as_california_datetime(dt)
    hour = dt.hour % 12 or 12
    return f"{dt:%a %b} {dt.day} at {hour}:{dt:%M} {'AM' if dt.hour < 12 else 'PM'}"


def recovery_message(incident: dict, back_at: datetime) -> str:
    started = incident.get("started_at")
    off_at = ""
    if started:
        try:
            off_at = " on " + format_when(started)
        except ValueError:
            off_at = ""
    return RECOVERY_MESSAGE.format(
        off_at=off_at,
        reason=incident.get("recovery_reason") or UNKNOWN_ERROR,
        back_at=format_when(back_at),
    )


@dataclass
class RecoveryWatch:
    """In-memory only: when the connection was first seen working again
    (healthy_since) and when it was last checked. Held by the bot loop."""

    healthy_since: datetime | None = None
    last_check: datetime | None = None

    def reset(self) -> None:
        self.healthy_since = None


def _connection_ok(signal_client: SignalClient | None, rc_driver: RingCentralDriver | None) -> bool:
    if signal_client is None:
        return False
    try:
        if not getattr(signal_client, "is_healthy", lambda: True)():
            return False
    except Exception:  # noqa: BLE001
        return False
    if rc_driver is not None:
        try:
            rc_driver.read_order()  # read-only GET; None in manual mode
        except Exception:  # noqa: BLE001 - any failure means not recovered yet
            return False
    return True


def check_recovery(
    rotation: RotationManager,
    signal_client: SignalClient | None,
    rc_driver: RingCentralDriver | None,
    watch: RecoveryWatch,
    now: datetime | None = None,
) -> bool:
    """Call after each successful Signal bot poll. Checks the connection at
    most every RECOVERY_CHECK_SECONDS; after RECOVERY_STABLE_SECONDS of
    consecutive good checks, texts every priest (muted too) once per
    incident. Returns True when the notice was sent."""
    now = now or california_now()
    incident = rotation.failsafe_incident if rotation.failsafe_active else None
    if (
        incident is None
        or not incident.get("recovery_reason")
        or incident.get("recovery_notice_sent_at")
    ):
        watch.reset()
        return False
    if rotation.audit_in_progress:
        return False
    if watch.last_check is not None and now - watch.last_check < timedelta(seconds=RECOVERY_CHECK_SECONDS):
        return False
    watch.last_check = now
    if not _connection_ok(signal_client, rc_driver):
        watch.reset()
        return False
    if watch.healthy_since is None:
        watch.healthy_since = now
        return False
    if now - watch.healthy_since < timedelta(seconds=RECOVERY_STABLE_SECONDS):
        return False

    numbers = [p["cell_number"] for p in rotation.current_order() if p.get("cell_number")]
    if not numbers:
        return False
    message = recovery_message(incident, watch.healthy_since)
    # Mark first: a crash after the send must not send it twice.
    rotation.mark_recovery_notice_sent(now.isoformat())
    try:
        signal_client.send(numbers, message, force=True)
    except SignalError:
        logger.exception("Recovery notice could not be sent; will try again.")
        rotation.mark_recovery_notice_sent(None)
        watch.reset()
        return False
    journal(rotation, "failsafe_recovered", "Back online after failsafe; priests asked to text ENABLE",
            reason=incident.get("reason"), back_online_at=watch.healthy_since.isoformat())
    logger.warning("Recovery notice sent: %s", message)
    return True


def announce_failsafe_cleared(
    rotation: RotationManager,
    signal_client: SignalClient | None,
    by_name: str,
    exclude_numbers: list[str] | None = None,
) -> None:
    """Tell every priest (muted or not) who turned switching back on after
    a failsafe. The one who did it gets his own reply instead."""
    if signal_client is None:
        return
    skip = set(exclude_numbers or [])
    numbers = [
        p["cell_number"] for p in rotation.current_order()
        if p.get("cell_number") and p["cell_number"] not in skip
    ]
    if not numbers:
        return
    try:
        signal_client.send(numbers, FAILSAFE_CLEARED_MESSAGE.format(name=by_name), force=True)
    except SignalError:
        logger.exception("Could not tell the priests that the failsafe was cleared.")
