"""Core rotation state machine.

Deliberately has zero dependency on RingCentral, Signal, Flask, or
anything else with a network call — that's what makes it trivially unit
testable and safe to reason about in isolation. Everything else in the
app (the RingCentral driver, the Signal bot, the web dashboard) is a
thin adapter that calls into a RotationManager instance.

Persistence format (data/state.json):
{
  "order": ["fr_bugnini", "fr_youngtrad", "fr_martin"],   # ring order, id list
  "history": [
    {"timestamp": "...", "action": "rotate", "order_before": [...],
     "order_after": [...], "triggered_by": "signal:+1916...", "reason": "..."},
    ...
  ],
  "availability": {
    "fr_bugnini": {"manual_disabled": false, "day_off": "Tuesday",
                   "vacations": [{"start": "2026-08-20", "end": "2026-08-27"}],
                   "day_of_recollection": {"ordinal": 2}},
    ...
  },
  "pending_confirmations": {
    "fr_youngtrad": {"type": "day_off_confirm", "vacationing_priest": "fr_bugnini",
                 "current_day_off": null, "next_priest_id": "fr_martin"}
  },
  "automation_enabled": true,
  "last_applied_order": ["fr_bugnini", "fr_youngtrad"],
  "last_daily_run": "2026-08-12",
  "last_weekly_audit": "2026-08-10",
  "audit_in_progress": false,
  "audit_success_notices_remaining": 4,
  "audit_log": [
    {"timestamp": "...", "week_monday": "2026-08-17", "result": "pass", "problems": []}
  ]
}

Availability (manual disable / recurring day off / vacation / monthly
day of recollection) is operational state that changes often, so it
lives here rather than in config/priests.yaml (see config_store.py's
docstring on that split). pending_confirmations is how the Signal bot
resolves a plain-text reply ("KEEP", a weekday name, "Y"/"N", a menu
choice) to what's actually being asked, since Signal itself has no
message threading. automation_enabled is a single app-wide switch: when
false, day_off/vacation/day_of_recollection stop being evaluated (but
manual_disabled still is - see set_global_automation).
"""
from __future__ import annotations

import calendar
import fcntl
import json
import logging
import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Iterator

from app.config_store import load_priests, save_priests
from app.localtime import (
    as_california_datetime,
    california_now,
    california_today,
    effective_ring_date,
    week_monday,
)


logger = logging.getLogger(__name__)


class RotationError(Exception):
    pass


WEEKDAY_ORDER = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
VALID_WEEKDAYS = set(WEEKDAY_ORDER)
WEDNESDAY_INDEX = 2  # date.weekday(): Monday=0 ... Sunday=6
# A removed priest can be restored for this long, then is forgotten.
DELETED_KEEP_DAYS = 30


def _digits(phone: str | None) -> str:
    return "".join(ch for ch in (phone or "") if ch.isdigit())




def parse_weekday_input(text: str) -> str | None:
    """Parse a flexible weekday reference ("Mondays", "Mon", "M",
    "monday"...) into a canonical name from WEEKDAY_ORDER, the sentinel
    "AMBIGUOUS" for a bare prefix matching more than one day (only "T"
    and "S" are ambiguous among the seven full names), or None if it
    doesn't match anything."""
    stripped = text.strip()
    if not stripped:
        return None
    normalized = stripped.capitalize()
    if len(normalized) > 1 and normalized.endswith("s"):
        normalized = normalized[:-1]
    if normalized in VALID_WEEKDAYS:
        return normalized
    matches = [day for day in WEEKDAY_ORDER if day.startswith(normalized)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        return "AMBIGUOUS"
    return None


def nth_weekday_of_month(year: int, month: int, weekday_index: int, ordinal: int) -> date | None:
    """The date of the ordinal'th (1-5) occurrence of weekday_index
    (Monday=0 ... Sunday=6) in the given year/month, or None if that
    month doesn't have that many occurrences (e.g. no 5th Wednesday)."""
    first_of_month = date(year, month, 1)
    first_weekday_offset = (weekday_index - first_of_month.weekday()) % 7
    day = 1 + first_weekday_offset + (ordinal - 1) * 7
    days_in_month = calendar.monthrange(year, month)[1]
    if day > days_in_month:
        return None
    return date(year, month, day)


def next_weekday_on_or_after(weekday: str, after: date) -> date:
    """Next calendar date on or after `after` whose weekday name matches."""
    target = WEEKDAY_ORDER.index(weekday)
    return after + timedelta(days=(target - after.weekday()) % 7)


def next_recollection_date(ordinal: int, after: date) -> date:
    """The next date (>= after) that's the ordinal'th Wednesday of its
    month, walking forward month by month if a given month doesn't have
    that many Wednesdays. Used only for the confirmation message text -
    the actual availability check is a direct same-day computation."""
    year, month = after.year, after.month
    while True:
        candidate = nth_weekday_of_month(year, month, WEDNESDAY_INDEX, ordinal)
        if candidate and candidate >= after:
            return candidate
        month += 1
        if month > 12:
            month = 1
            year += 1


def _ordinal_suffix(n: int) -> str:
    return {1: "st", 2: "nd", 3: "rd"}.get(n, "th")


def _read_json_object(path: Path) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        state = json.load(f)
    if not isinstance(state, dict):
        raise ValueError(f"{path.name} does not hold a JSON object")
    return state


# Removed with visit counting (24 Sep 2026): state keys and history entry
# types that only carried counts. Deleted from state.json on first load.
_REMOVED_COUNT_KEYS = ("call_counts", "people_counts", "rounds", "rotate_at", "anointing_log")
_REMOVED_COUNT_ACTIONS = {
    "visits_added",
    "call_count_reported",
    "call_recorded",
    "set_round_progress",
    "reset_year_totals",
}


_state_locks: dict[Path, threading.RLock] = {}
_state_locks_guard = threading.Lock()


def _state_file_lock(path: Path) -> threading.RLock:
    """One lock per state file, shared by every RotationManager in the process."""
    key = path.resolve()
    with _state_locks_guard:
        return _state_locks.setdefault(key, threading.RLock())


# A stable sidecar is necessary: state.json itself is atomically replaced.
# Per-path RLock also coordinates threads; flock covers cooperating
# processes such as app.doctor on the same local filesystem. Never hold
# either lock across Signal or RingCentral operations.
_state_transactions = threading.local()


@contextmanager
def _state_transaction(path: Path) -> Iterator[None]:
    key = path.resolve()
    with _state_file_lock(key):
        held = getattr(_state_transactions, "held", None)
        if held is None:
            held = _state_transactions.held = set()
        if key in held:
            yield
            return
        fd = os.open(key.with_suffix(".json.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            held.add(key)
            try:
                yield
            finally:
                held.remove(key)
        finally:
            os.close(fd)


def _revision(path: Path) -> tuple[int, int, int, int] | None:
    try:
        meta = path.stat()
    except FileNotFoundError:
        return None
    return meta.st_dev, meta.st_ino, meta.st_mtime_ns, meta.st_size


def _persisted_update(method):
    """Refresh and complete one local mutation under the same lock."""
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with _state_transaction(self.state_path):
            if self._updating_state:
                return method(self, *args, **kwargs)
            self._updating_state = True
            try:
                if self._loaded_revision != self._disk_revision():
                    self._load()
                result = method(self, *args, **kwargs)
                self._loaded_revision = self._disk_revision()
                return result
            except BaseException:
                # A failed write can leave dirty memory. The next operation
                # must refresh from disk before attempting another update.
                self._loaded_revision = None
                raise
            finally:
                self._updating_state = False
    return wrapped


def vacation_list(avail: dict[str, Any] | None) -> list[dict[str, str]]:
    """A priest's trips, oldest first. Reads the current `vacations` list
    and the single `vacation` it replaced (29 Sep 2026), so old state
    files, snapshots and deleted-priest records still load."""
    if not avail:
        return []
    trips = list(avail.get("vacations") or [])
    legacy = avail.get("vacation")
    if legacy and legacy not in trips:
        trips.append(legacy)
    return sorted(
        (dict(v) for v in trips if v and v.get("start") and v.get("end")),
        key=lambda v: (v["start"], v["end"]),
    )


def _normalize_vacations(avail: dict[str, Any]) -> dict[str, Any]:
    """Store trips only under `vacations`."""
    if "vacation" not in avail and "vacations" in avail:
        return avail
    out = {k: v for k, v in avail.items() if k != "vacation"}
    out["vacations"] = vacation_list(avail)
    return out


@dataclass
class RotationManager:
    config_path: Path
    state_path: Path

    _order: list[str] = field(default_factory=list, init=False)
    _history: list[dict[str, Any]] = field(default_factory=list, init=False)
    _availability: dict[str, dict[str, Any]] = field(default_factory=dict, init=False)
    _pending_confirmations: dict[str, dict[str, Any]] = field(default_factory=dict, init=False)
    _automation_enabled: bool = field(default=True, init=False)
    _order_66_executed: bool = field(default=False, init=False)
    _last_notified_lead_id: str | None = field(default=None, init=False)
    _last_applied_order: list[str] = field(default_factory=list, init=False)
    _last_daily_run: str | None = field(default=None, init=False)
    _last_weekly_audit: str | None = field(default=None, init=False)
    _audit_in_progress: bool = field(default=False, init=False)
    _audit_success_notices_remaining: int = field(default=4, init=False)
    _audit_restore: dict[str, Any] | None = field(default=None, init=False)
    _audit_log: list[dict[str, Any]] = field(default_factory=list, init=False)
    _week_day_off_overrides: dict[str, dict[str, Any]] = field(default_factory=dict, init=False)
    _recollection_skips: dict[str, list[str]] = field(default_factory=dict, init=False)
    # One-month recollection moves: {"YYYY-MM": {priest_id: ordinal}}. For
    # that month the override replaces the priest's standing ordinal; the
    # standing setting is untouched and applies again the next month.
    _recollection_month_overrides: dict[str, dict[str, int]] = field(default_factory=dict, init=False)
    _cover_prompts_sent: dict[str, str] = field(default_factory=dict, init=False)
    # Today-only manual ring order ({"day": ring day ISO, "order": [ids]}):
    # reorders the LIVE ring for that ring day, then lapses at 8 PM. The
    # saved order is untouched.
    _ring_override: dict[str, Any] | None = field(default=None, init=False)
    _failsafe_active: bool = field(default=False, init=False)
    _signal_down_alerted: bool = field(default=False, init=False)
    # The current failsafe incident (app/failsafe.py), kept so a restart
    # neither loses it nor re-sends its "back online" notice:
    # {"started_at", "reason", "recovery_reason" (plain words, or None when
    # no recovery notice applies), "recovery_notice_sent_at"}. None when
    # failsafe is off.
    _failsafe_incident: dict[str, Any] | None = field(default=None, init=False)
    # Counts logged changes in this process (not saved). The Signal menus
    # compare it before and after a reply to learn whether it changed anything.
    change_count: int = field(default=0, init=False)
    # Ring day (ISO date) of the last 8 PM check for hand edits in
    # RingCentral (app/rc_sync.py).
    _last_rc_check: str | None = field(default=None, init=False)
    # Removed priests, kept DELETED_KEEP_DAYS so they can be restored:
    # [{"priest": roster record, "availability", "deleted_at", "deleted_by"}]
    _deleted_priests: list[dict[str, Any]] = field(default_factory=list, init=False)
    # Set when state.json was unreadable and the previous save was used
    # instead: the name the damaged file was kept under (see _read_state).
    recovered_from_damage: str | None = field(default=None, init=False)

    _updating_state: bool = field(default=False, init=False, repr=False, compare=False)
    _loaded_revision: tuple | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.reload()

    def _disk_revision(self) -> tuple:
        return _revision(self.state_path), _revision(self.config_path)

    def reload(self) -> None:
        """Refresh the cached roster and state without racing an update."""
        with _state_transaction(self.state_path):
            self._loaded_revision = None
            self._load()
            self._loaded_revision = self._disk_revision()

    # ---------- persistence ----------

    def _load(self) -> None:
        priests = load_priests(self.config_path)
        active_ids = [p["id"] for p in priests if p.get("active", True)]

        state = self._read_state()
        if state is not None:
            saved_order = state.get("order", [])
            # Preserve saved order for ids that still exist and are
            # active; append any newly-active ids not yet in the order;
            # drop ids that were removed/deactivated.
            self._order = [pid for pid in saved_order if pid in active_ids]
            for pid in active_ids:
                if pid not in self._order:
                    self._order.append(pid)
            # Visit counting was removed on 24 Sep 2026 (rotation is ROTATE
            # only). Drop the old count data and count-only history entries
            # the first time an older state.json is loaded.
            purge_counts = any(key in state for key in _REMOVED_COUNT_KEYS)
            self._history = [
                h for h in state.get("history", []) if h.get("action") not in _REMOVED_COUNT_ACTIONS
            ]
            purge_counts = purge_counts or len(self._history) != len(state.get("history", []))
            self._availability = {
                pid: _normalize_vacations(avail) for pid, avail in (state.get("availability") or {}).items()
            }
            self._pending_confirmations = state.get("pending_confirmations", {})
            self._automation_enabled = state.get("automation_enabled", True)
            self._order_66_executed = state.get("order_66_executed", False)
            if "last_notified_lead_id" in state:
                self._last_notified_lead_id = state["last_notified_lead_id"]
            else:
                # First load after this feature was added to an existing
                # deployment - seed silently from the current effective
                # lead rather than firing a false "lead changed" alert
                # the first time sync_lead_notification_state() runs.
                effective = self.effective_order()
                self._last_notified_lead_id = effective[0]["id"] if effective else None
            if "last_applied_order" in state:
                self._last_applied_order = list(state["last_applied_order"])
            else:
                # Same silent seed: don't treat a first boot as "the ring
                # just changed" and PUT the live line unprompted.
                self._last_applied_order = [p["id"] for p in self.effective_order()]
            self._last_daily_run = state.get("last_daily_run")
            self._last_weekly_audit = state.get("last_weekly_audit")
            self._audit_in_progress = bool(state.get("audit_in_progress", False))
            if "audit_success_notices_remaining" in state:
                self._audit_success_notices_remaining = int(state["audit_success_notices_remaining"])
            else:
                # Existing deploy just got this feature: Martin hears the
                # next four successful Monday audits, then success is silent.
                self._audit_success_notices_remaining = 4
            self._audit_restore = state.get("audit_restore")
            self._audit_log = list(state.get("audit_log", []))
            self._week_day_off_overrides = state.get("week_day_off_overrides", {})
            self._recollection_skips = {
                key: list(ids) for key, ids in (state.get("recollection_skips") or {}).items()
            }
            self._recollection_month_overrides = {
                key: {pid: int(n) for pid, n in (moves or {}).items()}
                for key, moves in (state.get("recollection_month_overrides") or {}).items()
            }
            self._cover_prompts_sent = state.get("cover_prompts_sent", {})
            override = state.get("ring_override")
            self._ring_override = (
                {"day": override["day"], "order": list(override["order"])}
                if override and override.get("day") and override.get("order")
                else None
            )
            self._failsafe_active = bool(state.get("failsafe_active", False))
            self._signal_down_alerted = bool(state.get("signal_down_alerted", False))
            incident = state.get("failsafe_incident")
            self._failsafe_incident = dict(incident) if isinstance(incident, dict) else None
            if not self._failsafe_active:
                self._failsafe_incident = None
            elif self._failsafe_incident is None:
                # Failsafe was already on when this feature was deployed:
                # rebuild the incident from the history log.
                self._failsafe_incident = self._incident_from_history()
            self._last_rc_check = state.get("last_rc_check")
            self._deleted_priests = list(state.get("deleted_priests", []))
            purge_counts = self._purge_expired_deleted() or purge_counts
            if purge_counts:
                self._save()
        else:
            self._order = active_ids
            self._history = []
            self._availability = {}
            self._pending_confirmations = {}
            self._automation_enabled = True
            self._order_66_executed = False
            self._last_notified_lead_id = active_ids[0] if active_ids else None
            self._last_applied_order = list(active_ids)
            self._last_daily_run = None
            self._last_weekly_audit = None
            self._audit_in_progress = False
            self._audit_success_notices_remaining = 4
            self._audit_restore = None
            self._audit_log = []
            self._week_day_off_overrides = {}
            self._recollection_skips = {}
            self._recollection_month_overrides = {}
            self._cover_prompts_sent = {}
            self._ring_override = None
            self._failsafe_active = False
            self._signal_down_alerted = False
            self._failsafe_incident = None
            self._last_rc_check = None
            self._deleted_priests = []
            self._save()

    def _save(self) -> None:
        state = {
            "order": self._order,
            "history": self._history,
            "availability": self._availability,
            "pending_confirmations": self._pending_confirmations,
            "automation_enabled": self._automation_enabled,
            "order_66_executed": self._order_66_executed,
            "last_notified_lead_id": self._last_notified_lead_id,
            "last_applied_order": self._last_applied_order,
            "last_daily_run": self._last_daily_run,
            "last_weekly_audit": self._last_weekly_audit,
            "audit_in_progress": self._audit_in_progress,
            "audit_success_notices_remaining": self._audit_success_notices_remaining,
            "audit_restore": self._audit_restore,
            "audit_log": self._audit_log,
            "week_day_off_overrides": self._week_day_off_overrides,
            "recollection_skips": self._recollection_skips,
            "recollection_month_overrides": self._recollection_month_overrides,
            "cover_prompts_sent": self._cover_prompts_sent,
            "ring_override": self._ring_override,
            "failsafe_active": self._failsafe_active,
            "signal_down_alerted": self._signal_down_alerted,
            "failsafe_incident": self._failsafe_incident,
            "last_rc_check": self._last_rc_check,
            "deleted_priests": self._deleted_priests,
        }
        self._write_state(state)

    def _backup_path(self) -> Path:
        return self.state_path.with_suffix(".json.bak")

    def _read_state(self) -> dict[str, Any] | None:
        """The saved state, or None on a first run (no files yet).

        If a power cut left state.json empty or half-written, fall back to
        state.json.bak (the version before the last save), keep the damaged
        file for inspection, and write the recovered state back. At most
        the last change is lost. Raises only when neither copy is readable:
        starting over from a blank state could ring the wrong priests."""
        backup = self._backup_path()
        if not self.state_path.exists() and not backup.exists():
            return None
        try:
            return _read_json_object(self.state_path)
        except (OSError, ValueError) as exc:
            primary_error = exc
        try:
            state = _read_json_object(backup)
        except (OSError, ValueError) as exc:
            raise RuntimeError(
                f"{self.state_path.name} is unreadable ({primary_error}) and so is "
                f"{backup.name} ({exc}); restore data/ from the nightly backup (ops/RESTORE.md)"
            ) from primary_error
        damaged = None
        if self.state_path.exists():
            damaged = self.state_path.with_name(
                f"{self.state_path.name}.damaged-{datetime.now():%Y%m%d-%H%M%S}"
            )
            self.state_path.replace(damaged)
        self.recovered_from_damage = damaged.name if damaged else f"{self.state_path.name} (missing)"
        logger.error(
            "%s was unreadable (%s); recovered from %s. Damaged file kept as %s.",
            self.state_path.name, primary_error, backup.name, self.recovered_from_damage,
        )
        # The backup is the good copy here: don't replace it with the damaged file.
        self._write_state(state, rotate_backup=False)
        return state

    def _write_state(self, state: dict[str, Any], rotate_backup: bool = True) -> None:
        """Write state.json so a power cut at any moment leaves a readable
        state.json, with the previous version kept as state.json.bak.

        The Signal bot and scheduler threads both save at 8 PM, and the web
        dashboard holds its own RotationManager on the same file. On 29 Sep
        2026 two saves shared one temp file, one rename failed, and the line
        dropped into failsafe. So saves to a file are serialized by a
        per-path lock, and temp names are unique per process and thread in
        case another process (the app.doctor CLI) saves at the same time."""
        with _state_transaction(self.state_path):
            self._write_state_locked(state, rotate_backup)

    def _write_state_locked(self, state: dict[str, Any], rotate_backup: bool) -> None:
        suffix = f".{os.getpid()}.{threading.get_ident()}.tmp"
        tmp_path = self.state_path.with_suffix(".json" + suffix)
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
            f.flush()
            os.fsync(f.fileno())  # data on disk before the rename below makes it live
        if rotate_backup and self.state_path.exists():
            # Hard link, so state.json.bak becomes the current (soon previous)
            # file without copying it. Best effort: a missed backup must never
            # block saving the state itself.
            bak_tmp = self.state_path.with_suffix(".json.bak" + suffix)
            try:
                bak_tmp.unlink(missing_ok=True)
                os.link(self.state_path, bak_tmp)
                bak_tmp.replace(self._backup_path())
            except OSError:
                logger.warning("Could not update %s", self._backup_path().name, exc_info=True)
        try:
            tmp_path.replace(self.state_path)  # atomic on POSIX
        except OSError:
            tmp_path.unlink(missing_ok=True)
            raise
        dir_fd = os.open(self.state_path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)  # make the rename itself survive a power cut
        finally:
            os.close(dir_fd)

    def _priests_by_id(self) -> dict[str, dict[str, Any]]:
        return {p["id"]: p for p in load_priests(self.config_path)}

    def _log(self, action: str, triggered_by: str, reason: str = "", **extra: Any) -> None:
        entry = {
            "timestamp": california_now().isoformat(),
            "action": action,
            "triggered_by": triggered_by,
            "reason": reason,
            **extra,
        }
        self._history.append(entry)
        self.change_count += 1

    # ---------- availability ----------

    @property
    def automation_enabled(self) -> bool:
        return self._automation_enabled

    @staticmethod
    def _default_availability() -> dict[str, Any]:
        return {
            "manual_disabled": False,
            "day_off": None,
            "vacations": [],
            "day_of_recollection": None,
            "notifications_muted": False,
        }

    def _get_availability(self, priest_id: str) -> dict[str, Any]:
        return self._availability.get(priest_id, self._default_availability())

    def _recollection_ordinal_for(self, avail: dict[str, Any], priest_id: str | None, year: int, month: int) -> int | None:
        """The ordinal in force for a month: a one-month move if there is
        one, otherwise the standing setting."""
        if priest_id:
            moved = self._recollection_month_overrides.get(f"{year:04d}-{month:02d}", {}).get(priest_id)
            if moved:
                return int(moved)
        recollection = avail.get("day_of_recollection")
        return int(recollection["ordinal"]) if recollection else None

    def _is_recollection_active(self, avail: dict[str, Any], at: datetime, priest_id: str | None = None) -> bool:
        ring_day = effective_ring_date(at)
        if ring_day.weekday() != WEDNESDAY_INDEX:
            return False
        ordinal = self._recollection_ordinal_for(avail, priest_id, ring_day.year, ring_day.month)
        if not ordinal:
            return False
        return (ring_day.day - 1) // 7 + 1 == ordinal

    @staticmethod
    def _on_vacation(avail: dict[str, Any], ring_day: date) -> bool:
        return any(
            date.fromisoformat(v["start"]) <= ring_day <= date.fromisoformat(v["end"]) for v in vacation_list(avail)
        )

    def _hard_unavailable(self, avail: dict[str, Any], at: datetime, automation_enabled: bool) -> bool:
        """Away for a reason that cannot be skipped: manual disable, or vacation."""
        if avail.get("manual_disabled"):
            return True
        if not automation_enabled:
            return False
        return self._on_vacation(avail, effective_ring_date(at))

    def _peer_on_vacation(self, priest_id: str, ring_day: date) -> bool:
        return any(
            pid != priest_id and self._on_vacation(self._get_availability(pid), ring_day) for pid in self._order
        )

    def _anyone_else_hard_available(self, priest_id: str, at: datetime) -> bool:
        return any(
            pid != priest_id
            and not self._hard_unavailable(self._get_availability(pid), at, self._automation_enabled)
            for pid in self._order
        )

    def _day_off_applies(self, priest_id: str, avail: dict[str, Any], ring_day: date) -> bool:
        """Whether this priest's day off (or a one-week move) takes them
        off the ring. During someone else's vacation, day offs are skipped
        unless they explicitly moved theirs that week. No reply = everyone
        remaining stays ON."""
        override = self._week_day_off_overrides.get(week_monday(ring_day).isoformat(), {}).get(priest_id)
        if override and override.get("action") == "move":
            return ring_day.strftime("%A") == override.get("weekday")
        if override and override.get("action") == "skip":
            return False
        if self._peer_on_vacation(priest_id, ring_day):
            return False
        return bool(avail.get("day_off") and ring_day.strftime("%A") == avail["day_off"])

    def _is_available_given(
        self, avail: dict[str, Any], on_date: date | datetime, automation_enabled: bool = True, priest_id: str | None = None
    ) -> bool:
        at = as_california_datetime(on_date)
        ring_day = effective_ring_date(at)
        if self._hard_unavailable(avail, at, automation_enabled):
            return False
        if not automation_enabled:
            return True
        soft_off = self._is_recollection_active(avail, at, priest_id)
        if priest_id and soft_off and self._is_recollection_skipped(priest_id, ring_day):
            soft_off = False
        if priest_id:
            soft_off = soft_off or self._day_off_applies(priest_id, avail, ring_day)
        elif avail.get("day_off") and ring_day.strftime("%A") == avail["day_off"]:
            soft_off = True
        if not soft_off:
            return True
        # Last person on the line: skip day off / recollection so it always rings.
        if priest_id and not self._anyone_else_hard_available(priest_id, at):
            return True
        if priest_id is None and not any(
            not self._hard_unavailable(self._get_availability(pid), at, automation_enabled)
            for pid in self._order
        ):
            return True
        return False

    def is_available(self, priest_id: str, on_date: date | datetime | None = None) -> bool:
        return self._is_available_given(
            self._get_availability(priest_id),
            california_now() if on_date is None else on_date,
            self._automation_enabled,
            priest_id=priest_id,
        )

    def effective_order(self, on_date: date | datetime | None = None) -> list[dict[str, Any]]:
        """current_order() filtered to priests available at on_date
        (defaults to now, California). Day off, recollection, and
        vacation all start at 8pm the evening before and end at 8pm
        the listed day. This is what gets pushed to RingCentral."""
        at = california_now() if on_date is None else on_date
        order = [p for p in self.current_order() if self.is_available(p["id"], at)]
        ring_day = effective_ring_date(at)
        override = self._ring_override
        if override and override["day"] == ring_day.isoformat():
            rank = {pid: i for i, pid in enumerate(override["order"])}
            # Stable sort: anyone the override does not name keeps saved order, after the named ones.
            return sorted(order, key=lambda p: rank.get(p["id"], len(rank)))
        return self._apply_ring_last(order, ring_day)

    @_persisted_update
    def set_ring_override_today(self, new_order: list[str], triggered_by: str, reason: str = "") -> None:
        """Manual live ring order for today only (until 8 PM). Saved order untouched."""
        if set(new_order) != set(self._order) or len(new_order) != len(self._order):
            raise RotationError("The order must list every priest exactly once.")
        self._ring_override = {"day": effective_ring_date().isoformat(), "order": list(new_order)}
        self._log(
            "ring_override_today",
            triggered_by=triggered_by,
            reason=reason,
            day=self._ring_override["day"],
            order=list(new_order),
        )
        self._save()

    def has_ring_override_today(self) -> bool:
        return bool(self._ring_override and self._ring_override["day"] == effective_ring_date().isoformat())

    @_persisted_update
    def clear_ring_override(self, triggered_by: str, reason: str = "") -> bool:
        """Drop any today-only order. True if there was one."""
        if self._ring_override is None:
            return False
        self._ring_override = None
        self._log("ring_override_cleared", triggered_by=triggered_by, reason=reason)
        self._save()
        return True

    def _day_off_skipped(self, priest_id: str, ring_day: date) -> bool:
        """True when ring_day is nominally his day off (standing day, or
        this week's one-time move) but it is not taking him off the line:
        he skipped it, or a peer's vacation cancelled it."""
        override = self._week_day_off_overrides.get(week_monday(ring_day).isoformat(), {}).get(priest_id)
        if override and override.get("action") == "move":
            nominal = ring_day.strftime("%A") == override.get("weekday")
        else:
            standing = self._get_availability(priest_id).get("day_off")
            nominal = bool(standing) and ring_day.strftime("%A") == standing
        return nominal and not self._day_off_applies(priest_id, self._get_availability(priest_id), ring_day)

    def _apply_ring_last(self, order: list[dict[str, Any]], ring_day: date) -> list[dict[str, Any]]:
        """A priest who would ring FIRST is moved to the end of the live
        ring, so someone else takes the first call, when either:
        - the standing rule `ring_last_on: [Monday]` in config/priests.yaml
          names this weekday, or
        - this is his day off but he skipped it (stays on the line).
        Only the live ring changes, never the saved order. No effect when
        he is the only one on the line."""
        if len(order) < 2:
            return order
        first = order[0]
        ring_last = ring_day.strftime("%A") in (first.get("ring_last_on") or [])
        if not ring_last and self._automation_enabled:
            ring_last = self._day_off_skipped(first["id"], ring_day)
        return order[1:] + order[:1] if ring_last else order

    def live_view(self, live_ids: list[str] | None = None) -> list[dict[str, Any]]:
        """current_order() records re-sequenced to the LIVE ring, for
        STATUS and the dashboard: ringing priests first, in ring order,
        then everyone off the line (in saved order). live_ids is the ring
        read from RingCentral; None means the ring this app would write
        now (effective_order()). `available_today` is set from who is
        actually on the ring so the "(inactive)" tag matches it."""
        records = self.current_order()
        by_id = {p["id"]: p for p in records}
        ids = [pid for pid in (live_ids or []) if pid in by_id]
        if not ids:
            ids = [p["id"] for p in self.effective_order()]
        live = set(ids)
        ordered = [by_id[pid] for pid in ids] + [p for p in records if p["id"] not in live]
        return [
            {**p, "available_today": p["id"] in live, "off_reason": None if p["id"] in live else self.off_reason(p["id"])}
            for p in ordered
        ]

    def off_reason(self, priest_id: str, on_date: date | datetime | None = None) -> str | None:
        """Why this priest is off the line at on_date (default now): the
        first rule that takes him off, in the order manual disable,
        vacation, day of recollection, day off. None when no rule explains
        it (for example he was switched off by hand in RingCentral)."""
        at = as_california_datetime(california_now() if on_date is None else on_date)
        ring_day = effective_ring_date(at)
        avail = self._get_availability(priest_id)
        if avail.get("manual_disabled"):
            return "disabled"
        if not self._automation_enabled:
            return None
        if self._on_vacation(avail, ring_day):
            return "vacation"
        if self._is_recollection_active(avail, at, priest_id) and not self._is_recollection_skipped(priest_id, ring_day):
            return "day of recollection"
        if self._day_off_applies(priest_id, avail, ring_day):
            return "day off"
        return None

    @_persisted_update
    def sync_lead_notification_state(self) -> str | None:
        """Returns the new effective lead's id if it differs from the
        last time this was called (and records the new value), else
        None. This is what lets the bot notice an on-call change from
        ANY cause - not just an explicit rotate(), but also an
        automatic availability shift (a day off/vacation/recollection
        starting or ending, or the global automation toggle) - without
        needing to instrument every place availability can change.
        rotate() pre-syncs this itself so an
        explicit rotation's own notification isn't duplicated here."""
        current = self.effective_order()
        new_lead_id = current[0]["id"] if current else None
        if new_lead_id == self._last_notified_lead_id:
            return None
        self._last_notified_lead_id = new_lead_id
        self._save()
        return new_lead_id

    @property
    def last_notified_lead_id(self) -> str | None:
        return self._last_notified_lead_id

    @property
    def last_applied_order(self) -> list[str]:
        return list(self._last_applied_order)

    @_persisted_update
    def mark_applied_order(self, priest_ids: list[str]) -> None:
        """Record the effective ring that was successfully pushed to
        RingCentral so the next poll only PUTs if it actually changed.
        Not updated when a push fails — that is what makes a failed
        automatic update retry on the next cycle."""
        self._last_applied_order = list(priest_ids)
        self._save()

    @property
    def last_daily_run(self) -> str | None:
        return self._last_daily_run

    @_persisted_update
    def mark_daily_run(self, on_date: date) -> None:
        self._last_daily_run = on_date.isoformat()
        self._save()

    @property
    def last_weekly_audit(self) -> str | None:
        return self._last_weekly_audit

    @_persisted_update
    def mark_weekly_audit(self, on_date: date) -> None:
        """Record the Monday this week's self-audit already ran."""
        self._last_weekly_audit = on_date.isoformat()
        self._save()

    @property
    def audit_in_progress(self) -> bool:
        return self._audit_in_progress

    @_persisted_update
    def set_audit_in_progress(self, active: bool) -> None:
        self._audit_in_progress = active
        if not active:
            self._audit_restore = None
        self._save()

    @_persisted_update
    def begin_weekly_audit(self) -> dict[str, Any]:
        """Persist a restore point so a crash mid-audit can roll back."""
        snapshot = self.audit_snapshot()
        self._audit_restore = snapshot
        self._audit_in_progress = True
        self._save()
        return snapshot

    @_persisted_update
    def recover_interrupted_audit(self) -> bool:
        """Roll back a crash mid-audit. Returns True if a restore ran."""
        snapshot = self._audit_restore
        if snapshot is None and not self._audit_in_progress:
            return False
        if snapshot is not None:
            self.restore_audit_snapshot(snapshot)
        self._audit_in_progress = False
        self._audit_restore = None
        self._save()
        return True

    @property
    def audit_success_notices_remaining(self) -> int:
        return self._audit_success_notices_remaining

    @_persisted_update
    def set_audit_success_notices_remaining(self, count: int) -> None:
        self._audit_success_notices_remaining = max(0, int(count))
        self._save()

    @_persisted_update
    def take_audit_success_notice(self) -> bool:
        """True if Martin should still hear this week's successful audit."""
        if self._audit_success_notices_remaining <= 0:
            return False
        self._audit_success_notices_remaining -= 1
        self._save()
        return True

    def audit_snapshot(self) -> dict[str, Any]:
        """Copy of the bits the weekly audit may temporarily change."""
        return {
            "order": list(self._order),
            "automation_enabled": self._automation_enabled,
            "failsafe_active": self._failsafe_active,
            "last_notified_lead_id": self._last_notified_lead_id,
            "last_applied_order": list(self._last_applied_order),
            "availability": json.loads(json.dumps(self._availability)),
        }

    @_persisted_update
    def restore_audit_snapshot(self, snapshot: dict[str, Any]) -> None:
        self._order = list(snapshot["order"])
        self._automation_enabled = bool(snapshot["automation_enabled"])
        self._failsafe_active = bool(snapshot["failsafe_active"])
        if not self._failsafe_active:
            self._failsafe_incident = None
        self._last_notified_lead_id = snapshot["last_notified_lead_id"]
        self._last_applied_order = list(snapshot["last_applied_order"])
        self._availability = {
            pid: _normalize_vacations(avail)
            for pid, avail in json.loads(json.dumps(snapshot["availability"])).items()
        }
        self._save()

    @_persisted_update
    def record_audit_result(
        self,
        result: str,
        problems: list[str],
        week_start: date,
        checks: list[str] | None = None,
    ) -> None:
        self._audit_log.append(
            {
                "timestamp": california_now().isoformat(),
                "week_monday": week_start.isoformat(),
                "result": result,
                "problems": list(problems),
                "checks": list(checks or []),
            }
        )
        self._prune_audit_log()
        self._log(
            "weekly_audit",
            triggered_by="system-audit",
            reason="; ".join(problems) if problems else "passed",
            result=result,
            week_monday=week_start.isoformat(),
        )
        self._save()

    def _audit_entry_time(self, entry: dict[str, Any]) -> datetime | None:
        raw = entry.get("week_monday") or entry.get("timestamp")
        if not raw:
            return None
        try:
            text = str(raw)
            if "T" in text:
                return as_california_datetime(datetime.fromisoformat(text))
            return as_california_datetime(date.fromisoformat(text[:10]))
        except (TypeError, ValueError):
            return None

    def _prune_audit_log(self) -> None:
        cutoff = california_now() - timedelta(days=93)
        kept: list[dict[str, Any]] = []
        for entry in self._audit_log:
            when = self._audit_entry_time(entry)
            if when is None or when >= cutoff:
                kept.append(entry)
        self._audit_log = kept

    def audit_log(self, months: int = 3) -> list[dict[str, Any]]:
        """Newest-first audit results from the last `months` months."""
        cutoff = california_now() - timedelta(days=31 * months)
        rows = []
        for entry in self._audit_log:
            when = self._audit_entry_time(entry)
            if when is None or when >= cutoff:
                rows.append(entry)
        return list(reversed(rows))

    def _validate_would_keep_coverage(
        self, priest_id: str, new_avail: dict[str, Any], on_date: date | datetime | None = None
    ) -> None:
        """Raise if applying new_avail for priest_id would leave zero
        priests available on on_date. This is the "at least one active
        priest at all times" floor."""
        at = california_now() if on_date is None else on_date
        for pid in self._order:
            avail = new_avail if pid == priest_id else self._get_availability(pid)
            if self._is_available_given(avail, at, self._automation_enabled, priest_id=pid):
                return
        label = as_california_datetime(at).date().isoformat()
        raise RotationError(f"This change would leave zero priests available on {label}.")

    def _would_automation_enable_zero_coverage(self, on_date: date | datetime) -> bool:
        return not any(
            self._is_available_given(
                self._get_availability(pid), on_date, automation_enabled=True, priest_id=pid
            )
            for pid in self._order
        )

    @_persisted_update
    def set_week_day_off_override(
        self, week_start: date, priest_id: str, action: str, weekday: str | None = None, triggered_by: str = ""
    ) -> None:
        """One-week day-off exception: skip, or move to another weekday.

        A move that would leave the line empty that day is rejected."""
        if priest_id not in self._order:
            raise RotationError(f"priest id '{priest_id}' not found in active order")
        if action not in ("skip", "move"):
            raise RotationError(f"unknown week day-off action '{action}'")
        if action == "move":
            if weekday not in VALID_WEEKDAYS:
                raise RotationError(f"'{weekday}' is not a valid day of the week")
            offset = WEEKDAY_ORDER.index(weekday)
            target_day = week_start + timedelta(days=offset)
            probe = datetime(target_day.year, target_day.month, target_day.day, 12, 0)
            # Temporarily apply the move to validate coverage that day.
            key = week_start.isoformat()
            previous = self._week_day_off_overrides.get(key, {}).get(priest_id)
            week = dict(self._week_day_off_overrides.get(key, {}))
            week[priest_id] = {"action": "move", "weekday": weekday}
            self._week_day_off_overrides[key] = week
            try:
                if not self._anyone_else_hard_available(priest_id, as_california_datetime(probe)):
                    raise RotationError(
                        f"Moving your day off to {weekday} would leave no one on the line that day."
                    )
            except RotationError:
                if previous is None:
                    self._week_day_off_overrides[key].pop(priest_id, None)
                else:
                    self._week_day_off_overrides[key][priest_id] = previous
                raise
        else:
            key = week_start.isoformat()
            week = dict(self._week_day_off_overrides.get(key, {}))
            week[priest_id] = {"action": "skip"}
            self._week_day_off_overrides[key] = week
        self._log(
            "set_week_day_off_override",
            triggered_by=triggered_by,
            priest_id=priest_id,
            week_start=week_start.isoformat(),
            override_action=action,
            weekday=weekday,
        )
        self._save()

    @_persisted_update
    def skip_days_off_until(
        self, priest_id: str, from_week: date, until_date: date, triggered_by: str
    ) -> None:
        """Skip this priest's day off each week from from_week through until_date."""
        week = week_monday(from_week)
        last = week_monday(until_date)
        while week <= last:
            self.set_week_day_off_override(week, priest_id, "skip", triggered_by=triggered_by)
            week += timedelta(days=7)

    def _is_recollection_skipped(self, priest_id: str, on_date: date) -> bool:
        return priest_id in (self._recollection_skips.get(on_date.isoformat()) or [])

    @_persisted_update
    def skip_recollection(self, priest_id: str, on_date: date, triggered_by: str, reason: str = "") -> None:
        if priest_id not in self._order:
            raise RotationError(f"priest id '{priest_id}' not found in active order")
        key = on_date.isoformat()
        ids = list(self._recollection_skips.get(key, []))
        if priest_id not in ids:
            ids.append(priest_id)
        self._recollection_skips[key] = ids
        self._log(
            "skip_recollection",
            triggered_by=triggered_by,
            reason=reason,
            priest_id=priest_id,
            on_date=key,
        )
        self._save()

    # ---------- one-time moves: this week / this month ----------

    def _effective_recollection_date(self, priest_id: str, year: int, month: int) -> date | None:
        ordinal = self._recollection_ordinal_for(self._get_availability(priest_id), priest_id, year, month)
        return nth_weekday_of_month(year, month, WEDNESDAY_INDEX, ordinal) if ordinal else None

    def standing_day_off(self, priest_id: str) -> str | None:
        return self._get_availability(priest_id).get("day_off")

    def standing_recollection(self, priest_id: str) -> int | None:
        return (self._get_availability(priest_id).get("day_of_recollection") or {}).get("ordinal")

    def next_recollection(self, priest_id: str, after: date | None = None) -> date | None:
        """The next real recollection date on or after `after`, with
        one-month moves and skipped dates taken into account. None if the
        priest has no recollection."""
        after = after or effective_ring_date()
        year, month = after.year, after.month
        for _ in range(18):
            candidate = self._effective_recollection_date(priest_id, year, month)
            if candidate and candidate >= after and not self._is_recollection_skipped(priest_id, candidate):
                return candidate
            month += 1
            if month > 12:
                year, month = year + 1, 1
        return None

    def next_day_off(self, priest_id: str, after: date | None = None) -> tuple[date, date | None]:
        """(Monday of the week, the day) of this priest's next day off,
        counting one-week moves and skips. The day is None when he has no
        standing day off; the week is then the current one."""
        after = after or effective_ring_date()
        standing = self._get_availability(priest_id).get("day_off")
        week = week_monday(after)
        if not standing:
            has_move = (self._week_day_off_overrides.get(week.isoformat(), {}).get(priest_id) or {}).get("action") == "move"
            if not has_move:
                return week, None
        for _ in range(10):
            override = self._week_day_off_overrides.get(week.isoformat(), {}).get(priest_id) or {}
            if override.get("action") == "move":
                weekday = override.get("weekday")
            elif override.get("action") == "skip":
                weekday = None
            else:
                weekday = standing
            if weekday:
                day = week + timedelta(days=WEEKDAY_ORDER.index(weekday))
                if day >= after:
                    return week, day
            week += timedelta(days=7)
        return week_monday(after), None

    @_persisted_update
    def move_day_off_this_week(self, priest_id: str, weekday: str, triggered_by: str) -> date:
        """Move the next day off to `weekday` for that one week only; the
        standing day off is untouched. "This week" means the week of his
        next day off, so if this week's has already passed it is next
        week's that moves (never two days off in one week). Returns the
        date he will be off."""
        if priest_id not in self._order:
            raise RotationError(f"priest id '{priest_id}' not found in active order")
        if weekday not in VALID_WEEKDAYS:
            raise RotationError(f"'{weekday}' is not a valid day of the week")
        today = effective_ring_date()
        week, _ = self.next_day_off(priest_id, today)
        target = week + timedelta(days=WEEKDAY_ORDER.index(weekday))
        if target < today:
            raise RotationError(
                f"{weekday} ({target:%m/%d}) has already passed this week. Pick a later day, or make it permanent."
            )
        self.set_week_day_off_override(week, priest_id, "move", weekday, triggered_by=triggered_by)
        return target

    @_persisted_update
    def move_day_off_for_week_of(self, priest_id: str, weekday: str, triggered_by: str) -> date:
        """One-week move picked from the "Move to a different day of the
        week" list (Availability > Day off). Unlike
        move_day_off_this_week, it does not follow his next standing day
        off: it uses the current ring week when `weekday` in that week has
        not passed yet, otherwise next week. So a day off that was already
        skipped this week can still be moved to a later day this week.
        Standing day off untouched. Returns the date he will be off."""
        if priest_id not in self._order:
            raise RotationError(f"priest id '{priest_id}' not found in active order")
        if weekday not in VALID_WEEKDAYS:
            raise RotationError(f"'{weekday}' is not a valid day of the week")
        today = effective_ring_date()
        week = week_monday(today)
        target = week + timedelta(days=WEEKDAY_ORDER.index(weekday))
        if target < today:
            week += timedelta(days=7)
            target += timedelta(days=7)
        self.set_week_day_off_override(week, priest_id, "move", weekday, triggered_by=triggered_by)
        return target

    @_persisted_update
    def move_recollection_this_month(self, priest_id: str, ordinal: int, triggered_by: str) -> date:
        """Move the next recollection to the `ordinal`'th Wednesday of
        that month only; the standing ordinal is untouched. "This month"
        is the month of his next recollection, so once this month's has
        passed it is next month's that moves (never two in one month).
        Returns the new date."""
        if priest_id not in self._order:
            raise RotationError(f"priest id '{priest_id}' not found in active order")
        if not 1 <= ordinal <= 5:
            raise RotationError("day of recollection ordinal must be between 1 and 5")
        today = effective_ring_date()
        upcoming = self.next_recollection(priest_id, today) or today
        year, month = upcoming.year, upcoming.month
        target = nth_weekday_of_month(year, month, WEDNESDAY_INDEX, ordinal)
        month_name = calendar.month_name[month]
        if target is None:
            raise RotationError(f"{month_name} doesn't have a {ordinal}th Wednesday.")
        if target < today:
            raise RotationError(
                f"The {ordinal}{_ordinal_suffix(ordinal)} Wednesday of {month_name} ({target:%m/%d}) has already "
                "passed. Pick a later Wednesday, or make it permanent."
            )
        key = f"{year:04d}-{month:02d}"
        moves = dict(self._recollection_month_overrides.get(key, {}))
        previous = self._recollection_month_overrides.get(key)
        moves[priest_id] = ordinal
        self._recollection_month_overrides[key] = moves
        try:
            if not self._anyone_else_hard_available(priest_id, as_california_datetime(datetime(target.year, target.month, target.day, 12, 0))):
                raise RotationError(f"Moving the recollection to {target:%m/%d} would leave no one on the line that day.")
        except RotationError:
            if previous is None:
                self._recollection_month_overrides.pop(key, None)
            else:
                self._recollection_month_overrides[key] = previous
            raise
        # Moves for months already behind us are never read again.
        this_month = f"{today.year:04d}-{today.month:02d}"
        self._recollection_month_overrides = {
            k: v for k, v in self._recollection_month_overrides.items() if k >= this_month
        }
        self._log(
            "set_recollection_month_override",
            triggered_by=triggered_by,
            priest_id=priest_id,
            month=key,
            ordinal=ordinal,
            on_date=target.isoformat(),
        )
        self._save()
        return target

    def _clear_future_moves(self, priest_id: str, kind: str) -> None:
        """A permanent change replaces any pending one-time move of the
        same kind (this week's or this month's and later), so the old move
        can't quietly override the new standing setting. Skips stay."""
        today = effective_ring_date()
        if kind == "recollection":
            this_month = f"{today.year:04d}-{today.month:02d}"
            for key, moves in list(self._recollection_month_overrides.items()):
                if key >= this_month and priest_id in moves:
                    moves = {pid: n for pid, n in moves.items() if pid != priest_id}
                    if moves:
                        self._recollection_month_overrides[key] = moves
                    else:
                        del self._recollection_month_overrides[key]
        else:
            this_week = week_monday(today).isoformat()
            for key, week in list(self._week_day_off_overrides.items()):
                if key >= this_week and (week.get(priest_id) or {}).get("action") == "move":
                    week = {pid: o for pid, o in week.items() if pid != priest_id}
                    if week:
                        self._week_day_off_overrides[key] = week
                    else:
                        del self._week_day_off_overrides[key]

    def _pending_moves(self, priest_id: str, today: date) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
        """Upcoming one-time moves, for STATUS and the dashboard:
        ({"when", "weekday"} | None, {"when", "ordinal"} | None)."""
        day_move = None
        for key in sorted(self._week_day_off_overrides):
            override = self._week_day_off_overrides[key].get(priest_id) or {}
            if override.get("action") == "move":
                day = date.fromisoformat(key) + timedelta(days=WEEKDAY_ORDER.index(override["weekday"]))
                if day >= today:
                    day_move = {"when": day.isoformat(), "weekday": override["weekday"]}
                    break
        rec_move = None
        for key in sorted(self._recollection_month_overrides):
            ordinal = self._recollection_month_overrides[key].get(priest_id)
            if ordinal:
                year, month = int(key[:4]), int(key[5:7])
                day = nth_weekday_of_month(year, month, WEDNESDAY_INDEX, ordinal)
                if day and day >= today:
                    rec_move = {"when": day.isoformat(), "ordinal": ordinal}
                    break
        return day_move, rec_move

    def _skipped_day_offs(self, priest_id: str, today: date) -> list[str]:
        """Upcoming dates (ISO) of his standing day off that are skipped
        (week skip; today also when a peer's vacation cancelled it), for
        STATUS."""
        standing = self._get_availability(priest_id).get("day_off")
        if not standing:
            return []
        found: set[date] = set()
        for key in self._week_day_off_overrides:
            if (self._week_day_off_overrides[key].get(priest_id) or {}).get("action") == "skip":
                day = date.fromisoformat(key) + timedelta(days=WEEKDAY_ORDER.index(standing))
                if day >= today:
                    found.add(day)
        if self._day_off_skipped(priest_id, today):
            found.add(today)
        return [d.isoformat() for d in sorted(found)]

    def scheduled_skip_targets(self, priest_id: str, after: date | None = None) -> list[dict[str, Any]]:
        """Next skippable day-off and recollection occurrences."""
        after = after or effective_ring_date()
        items: list[dict[str, Any]] = []

        week, day = self.next_day_off(priest_id, after)
        if day is not None:
            weekday = day.strftime("%A")
            moved = (self._week_day_off_overrides.get(week.isoformat(), {}).get(priest_id) or {}).get("action") == "move"
            items.append(
                {
                    "kind": "day_off",
                    "weekday": weekday,
                    "when": day.isoformat(),
                    "week_start": week.isoformat(),
                    "label": (
                        f"Day off {weekday} (moved this week only, {day.strftime('%m/%d')})"
                        if moved
                        else f"Day off every {weekday} (next {day.strftime('%m/%d')})"
                    ),
                }
            )

        candidate = self.next_recollection(priest_id, after)
        if candidate:
            ordinal = (candidate.day - 1) // 7 + 1
            moved = candidate.strftime("%Y-%m") in self._recollection_month_overrides and priest_id in self._recollection_month_overrides[candidate.strftime("%Y-%m")]
            items.append(
                {
                    "kind": "recollection",
                    "ordinal": ordinal,
                    "when": candidate.isoformat(),
                    "label": (
                        f"Recollection: {ordinal}{_ordinal_suffix(ordinal)} Wednesday "
                        f"({'moved this month only, ' if moved else 'next '}{candidate.strftime('%m/%d')})"
                    ),
                }
            )
        return items

    @_persisted_update
    def skip_scheduled_absence(
        self, priest_id: str, item: dict[str, Any], triggered_by: str, reason: str = ""
    ) -> dict[str, Any]:
        """Skip one upcoming automatic day off or recollection. Returns the item."""
        kind = item.get("kind")
        if kind == "day_off":
            week_start = date.fromisoformat(item["week_start"])
            self.set_week_day_off_override(week_start, priest_id, "skip", triggered_by=triggered_by)
        elif kind == "recollection":
            self.skip_recollection(
                priest_id, date.fromisoformat(item["when"]), triggered_by=triggered_by, reason=reason
            )
        else:
            raise RotationError(f"unknown skip kind '{kind}'")
        return item

    def skipped_targets(self, priest_id: str, after: date | None = None) -> list[dict[str, Any]]:
        """Upcoming day offs / recollections he has skipped (what
        unskip_scheduled_absence can put back), soonest first."""
        after = after or effective_ring_date()
        items: list[dict[str, Any]] = []
        standing = self._get_availability(priest_id).get("day_off")
        if standing:
            for key in sorted(self._week_day_off_overrides):
                if (self._week_day_off_overrides[key].get(priest_id) or {}).get("action") != "skip":
                    continue
                day = date.fromisoformat(key) + timedelta(days=WEEKDAY_ORDER.index(standing))
                if day >= after:
                    items.append(
                        {
                            "kind": "day_off",
                            "week_start": key,
                            "weekday": standing,
                            "when": day.isoformat(),
                            "label": f"Day off: {standing} {day:%m/%d}",
                        }
                    )
        for key in sorted(self._recollection_skips):
            if priest_id in self._recollection_skips[key] and date.fromisoformat(key) >= after:
                items.append(
                    {
                        "kind": "recollection",
                        "when": key,
                        "label": f"Recollection: Wednesday {date.fromisoformat(key):%m/%d}",
                    }
                )
        return sorted(items, key=lambda i: i["when"])

    @_persisted_update
    def unskip_scheduled_absence(self, priest_id: str, item: dict[str, Any], triggered_by: str) -> dict[str, Any]:
        """Undo a skip: the day off / recollection applies again that day."""
        kind = item.get("kind")
        if kind == "day_off":
            key = item["week_start"]
            week = dict(self._week_day_off_overrides.get(key, {}))
            if (week.get(priest_id) or {}).get("action") != "skip":
                raise RotationError("That day off is not skipped.")
            del week[priest_id]
            if week:
                self._week_day_off_overrides[key] = week
            else:
                del self._week_day_off_overrides[key]
            self._log("unskip_week_day_off", triggered_by=triggered_by, priest_id=priest_id, week_start=key)
        elif kind == "recollection":
            key = item["when"]
            ids = [pid for pid in self._recollection_skips.get(key, []) if pid != priest_id]
            if len(ids) == len(self._recollection_skips.get(key, [])):
                raise RotationError("That recollection is not skipped.")
            if ids:
                self._recollection_skips[key] = ids
            else:
                del self._recollection_skips[key]
            self._log("unskip_recollection", triggered_by=triggered_by, priest_id=priest_id, on_date=key)
        else:
            raise RotationError(f"unknown skip kind '{kind}'")
        self._save()
        return item

    def cover_prompt_was_sent(self, week_start: date, kind: str) -> bool:
        return f"{week_start.isoformat()}:{kind}" in self._cover_prompts_sent

    @_persisted_update
    def mark_cover_prompt_sent(self, week_start: date, kind: str) -> bool:
        """Record that a cover prompt went out for this week. Returns
        False if that week+kind was already sent."""
        key = f"{week_start.isoformat()}:{kind}"
        if key in self._cover_prompts_sent:
            return False
        self._cover_prompts_sent[key] = california_now().isoformat()
        self._save()
        return True

    def cover_prompt_targets(self, week_start: date) -> list[dict[str, Any]]:
        """Priests who are not on vacation that week and have a day off
        to skip or move, plus who is away."""
        week_end = week_start + timedelta(days=6)
        away = []
        staying = []
        for pid in self._order:
            avail = self._get_availability(pid)
            on_vacation_this_week = any(
                not (date.fromisoformat(v["end"]) < week_start or date.fromisoformat(v["start"]) > week_end)
                for v in vacation_list(avail)
            )
            record = next((p for p in self.current_order() if p["id"] == pid), {"id": pid, "name": pid})
            if on_vacation_this_week:
                away.append(record)
            else:
                staying.append({**record, "day_off": avail.get("day_off")})
        if not away:
            return []
        away_names = [p["name"] for p in away]
        vacation_end = max(
            date.fromisoformat(v["end"])
            for p in away
            for v in vacation_list(self._get_availability(p["id"]))
            if not (date.fromisoformat(v["end"]) < week_start or date.fromisoformat(v["start"]) > week_end)
        )
        targets = []
        for p in staying:
            if not p.get("day_off"):
                continue
            targets.append(
                {
                    "id": p["id"],
                    "name": p["name"],
                    "cell_number": p.get("cell_number"),
                    "day_off": p["day_off"],
                    "away_names": away_names,
                    "vacation_end": vacation_end.isoformat(),
                    "week_start": week_start.isoformat(),
                }
            )
        return targets

    def upcoming_cover_weeks(self, ring_day: date) -> list[date]:
        """Weeks that should get a 2-days-ahead cover prompt today."""
        weeks = []
        seen: set[date] = set()
        for pid in self._order:
            day_offs = {
                self._get_availability(other).get("day_off") for other in self._order if other != pid
            } - {None}
            for vacation in vacation_list(self._get_availability(pid)):
                start = date.fromisoformat(vacation["start"])
                end = date.fromisoformat(vacation["end"])
                notice_day = start - timedelta(days=2)
                if notice_day <= ring_day < start:
                    # Weeks run Monday-Sunday, and a reply that moves a day
                    # off applies to the prompt's week. So the prompt is for
                    # the week of the first day off the trip actually lands
                    # on: a Saturday-Tuesday trip touches the next week's
                    # Monday, not the week that is ending.
                    first_day = next(
                        (
                            start + timedelta(days=i)
                            for i in range((end - start).days + 1)
                            if (start + timedelta(days=i)).strftime("%A") in day_offs
                        ),
                        start,
                    )
                    monday = week_monday(first_day)
                    if monday not in seen:
                        seen.add(monday)
                        weeks.append(monday)
        return weeks

    def sunday_followup_week(self, now: datetime) -> date | None:
        """If it's Sunday 3pm and an absence continues into next week,
        return that next week's Monday."""
        at = as_california_datetime(now)
        if at.strftime("%A") != "Sunday" or at.hour != 15:
            return None
        next_monday = week_monday(at.date()) + timedelta(days=7)
        for pid in self._order:
            for vacation in vacation_list(self._get_availability(pid)):
                start = date.fromisoformat(vacation["start"])
                end = date.fromisoformat(vacation["end"])
                if start < at.date() and end >= next_monday:
                    return next_monday
        return None

    @_persisted_update
    def set_manual_disable(self, priest_id: str, disabled: bool, triggered_by: str, reason: str = "") -> None:
        if priest_id not in self._order:
            raise RotationError(f"priest id '{priest_id}' not found in active order")
        new_avail = {**self._get_availability(priest_id), "manual_disabled": disabled}
        if disabled:
            self._validate_would_keep_coverage(priest_id, new_avail)
        self._availability[priest_id] = new_avail
        self._log("set_manual_disable", triggered_by=triggered_by, reason=reason, priest_id=priest_id, disabled=disabled)
        self._save()

    @_persisted_update
    def set_day_off(self, priest_id: str, weekday: str | None, triggered_by: str, reason: str = "") -> None:
        if priest_id not in self._order:
            raise RotationError(f"priest id '{priest_id}' not found in active order")
        if weekday is not None and weekday not in VALID_WEEKDAYS:
            raise RotationError(f"'{weekday}' is not a valid day of the week")
        new_avail = {**self._get_availability(priest_id), "day_off": weekday}
        if weekday is not None and effective_ring_date(california_now()).strftime("%A") == weekday:
            self._validate_would_keep_coverage(priest_id, new_avail)
        self._availability[priest_id] = new_avail
        self._clear_future_moves(priest_id, "day_off")
        self._log("set_day_off", triggered_by=triggered_by, reason=reason, priest_id=priest_id, day_off=weekday)
        self._save()

    @_persisted_update
    def set_vacation(
        self, priest_id: str, start: date | None, end: date | None, triggered_by: str, reason: str = ""
    ) -> None:
        """Replace all of a priest's trips with this one (None, None clears
        them all). Signal and the dashboard add trips with add_vacation."""
        if priest_id not in self._order:
            raise RotationError(f"priest id '{priest_id}' not found in active order")
        if (start is None) != (end is None):
            raise RotationError("vacation start and end must be set (or cleared) together")
        if start and end and start > end:
            raise RotationError("vacation start must be on or before end")
        vacation = {"start": start.isoformat(), "end": end.isoformat()} if start else None
        self._store_vacations(
            priest_id,
            [vacation] if vacation else [],
            vacation,
            action="set_vacation",
            triggered_by=triggered_by,
            reason=reason,
        )

    @_persisted_update
    def add_vacation(
        self, priest_id: str, start: date, end: date, triggered_by: str, reason: str = ""
    ) -> dict[str, str]:
        """Add a trip, keeping the others. A trip that overlaps or touches
        one already on file is merged with it. Returns the stored trip."""
        if priest_id not in self._order:
            raise RotationError(f"priest id '{priest_id}' not found in active order")
        if start > end:
            raise RotationError("vacation start must be on or before end")
        merged_start, merged_end = start, end
        kept = []
        for v in vacation_list(self._get_availability(priest_id)):
            v_start, v_end = date.fromisoformat(v["start"]), date.fromisoformat(v["end"])
            if v_start <= merged_end + timedelta(days=1) and merged_start <= v_end + timedelta(days=1):
                merged_start, merged_end = min(merged_start, v_start), max(merged_end, v_end)
            else:
                kept.append(v)
        trip = {"start": merged_start.isoformat(), "end": merged_end.isoformat()}
        self._store_vacations(
            priest_id, kept + [trip], trip, action="add_vacation", triggered_by=triggered_by, reason=reason
        )
        return trip

    @_persisted_update
    def remove_vacation(
        self, priest_id: str, start: date, end: date, triggered_by: str, reason: str = ""
    ) -> None:
        if priest_id not in self._order:
            raise RotationError(f"priest id '{priest_id}' not found in active order")
        trip = {"start": start.isoformat(), "end": end.isoformat()}
        trips = vacation_list(self._get_availability(priest_id))
        if trip not in trips:
            raise RotationError("that trip isn't on file")
        trips.remove(trip)
        self._store_vacations(priest_id, trips, trip, action="remove_vacation", triggered_by=triggered_by, reason=reason)

    def upcoming_vacations(self, priest_id: str, on_date: date | datetime | None = None) -> list[dict[str, str]]:
        """Trips that haven't ended yet, soonest first."""
        today = effective_ring_date(california_now() if on_date is None else on_date)
        return [
            v for v in vacation_list(self._get_availability(priest_id)) if date.fromisoformat(v["end"]) >= today
        ]

    def _store_vacations(
        self,
        priest_id: str,
        trips: list[dict[str, str]],
        changed: dict[str, str] | None,
        action: str,
        triggered_by: str,
        reason: str,
    ) -> None:
        ring_day = effective_ring_date(california_now())
        trips = sorted(trips, key=lambda v: (v["start"], v["end"]))
        new_avail = {**self._get_availability(priest_id), "vacations": trips}
        new_avail.pop("vacation", None)
        if (
            action != "remove_vacation"
            and changed
            and date.fromisoformat(changed["start"]) <= ring_day <= date.fromisoformat(changed["end"])
        ):
            self._validate_would_keep_coverage(priest_id, new_avail)
        self._availability[priest_id] = new_avail
        self._log(
            action,
            triggered_by=triggered_by,
            reason=reason,
            priest_id=priest_id,
            vacation_start=changed["start"] if changed else None,
            vacation_end=changed["end"] if changed else None,
        )
        self._save()

    @_persisted_update
    def set_day_of_recollection(
        self, priest_id: str, ordinal: int | None, triggered_by: str, reason: str = ""
    ) -> None:
        if priest_id not in self._order:
            raise RotationError(f"priest id '{priest_id}' not found in active order")
        if ordinal is not None and not (1 <= ordinal <= 5):
            raise RotationError("day of recollection ordinal must be between 1 and 5")

        recollection = {"ordinal": ordinal} if ordinal is not None else None
        new_avail = {**self._get_availability(priest_id), "day_of_recollection": recollection}
        if recollection and self._is_recollection_active(new_avail, california_now(), priest_id):
            self._validate_would_keep_coverage(priest_id, new_avail)
        self._availability[priest_id] = new_avail
        self._clear_future_moves(priest_id, "recollection")
        self._log(
            "set_day_of_recollection", triggered_by=triggered_by, reason=reason, priest_id=priest_id, ordinal=ordinal
        )
        self._save()

    @_persisted_update
    def set_global_automation(self, enabled: bool, triggered_by: str, reason: str = "") -> None:
        """The global Disable/Enable toggle. Turning OFF is a one-time
        action: clears manual_disabled for anyone currently set (so
        everyone's reachable immediately), then suspends automatic
        (day off / vacation / day of recollection) evaluation going
        forward - stored schedules aren't touched, just ignored while
        off. Turning back ON resumes them exactly as configured, but is
        rejected if doing so would leave zero priests available today."""
        if enabled and not self._automation_enabled and self._would_automation_enable_zero_coverage(california_now()):
            raise RotationError(
                f"Re-enabling automatic scheduling would leave zero priests available now "
                f"({california_now().isoformat()})."
            )

        cleared: list[str] = []
        if not enabled:
            for pid, avail in self._availability.items():
                if avail.get("manual_disabled"):
                    self._availability[pid] = {**avail, "manual_disabled": False}
                    cleared.append(pid)

        self._automation_enabled = enabled
        if enabled:
            self._failsafe_active = False
            self._failsafe_incident = None
        self._log(
            "set_global_automation",
            triggered_by=triggered_by,
            reason=reason,
            enabled=enabled,
            cleared_manual_disables=cleared,
        )
        self._save()

    @property
    def failsafe_active(self) -> bool:
        return self._failsafe_active

    @_persisted_update
    def set_failsafe_active(self, active: bool, reason: str = "", recovery_reason: str | None = None) -> None:
        """recovery_reason: plain words for the "back online" notice
        (app/failsafe.py), or None when that notice does not apply."""
        self._failsafe_active = active
        if active:
            self._failsafe_incident = {
                "started_at": california_now().isoformat(),
                "reason": reason,
                "recovery_reason": recovery_reason,
                "recovery_notice_sent_at": None,
            }
        else:
            self._failsafe_incident = None
        self._log("set_failsafe", triggered_by="system-failsafe", reason=reason, active=active)
        self._save()

    @property
    def failsafe_incident(self) -> dict[str, Any] | None:
        return dict(self._failsafe_incident) if self._failsafe_incident else None

    @_persisted_update
    def mark_recovery_notice_sent(self, sent_at: str | None) -> None:
        """Record (or, with None, undo after a failed send) the one
        "back online" notice for the current failsafe incident."""
        if self._failsafe_incident is None:
            return
        self._failsafe_incident = {**self._failsafe_incident, "recovery_notice_sent_at": sent_at}
        self._save()

    def _incident_from_history(self) -> dict[str, Any]:
        from app.failsafe import recovery_reason_for  # local: failsafe imports this module

        for entry in reversed(self._history):
            if entry.get("action") == "set_failsafe" and entry.get("active"):
                reason = entry.get("reason", "")
                return {
                    "started_at": entry.get("timestamp"),
                    "reason": reason,
                    "recovery_reason": recovery_reason_for(reason, None),
                    "recovery_notice_sent_at": None,
                }
        return {"started_at": None, "reason": "", "recovery_reason": None, "recovery_notice_sent_at": None}

    @property
    def signal_down_alerted(self) -> bool:
        return self._signal_down_alerted

    @_persisted_update
    def set_signal_down_alerted(self, alerted: bool) -> None:
        if self._signal_down_alerted == alerted:
            return
        self._signal_down_alerted = alerted
        self._save()

    @_persisted_update
    def set_notifications_muted(self, priest_id: str, muted: bool, triggered_by: str, reason: str = "") -> None:
        """Mute/unmute routine broadcast notifications (rotation
        announcements, vacation notices, visit-count updates) to this
        priest. Distinct from manual_disabled: a muted priest still
        participates in the ring rotation and can still text the bot
        directly and get replies - this only suppresses unsolicited
        broadcasts. System failure alerts (Notifier.alert) are
        unaffected by this - see notifiable_numbers() below."""
        if priest_id not in self._order:
            raise RotationError(f"priest id '{priest_id}' not found in active order")
        new_avail = {**self._get_availability(priest_id), "notifications_muted": muted}
        self._availability[priest_id] = new_avail
        self._log(
            "set_notifications_muted", triggered_by=triggered_by, reason=reason, priest_id=priest_id, muted=muted
        )
        self._save()

    def notifiable_numbers(self, priests: list[dict[str, Any]] | None = None) -> list[str]:
        """Cell numbers for routine broadcast notifications, excluding
        muted priests. Defaults to everyone in current_order(); pass a
        filtered list (e.g. excluding the priest who triggered the
        notification) to narrow it further."""
        if self._audit_in_progress:
            return []
        priests = priests if priests is not None else self.current_order()
        return [p["cell_number"] for p in priests if p.get("cell_number") and not p.get("notifications_muted")]

    @_persisted_update
    def execute_order_66(self, triggering_priest_id: str, triggered_by: str) -> dict[str, Any]:
        """Toggle broadcast notifications for every priest except the
        sender. If any of them are muted, unmute them all; if they are
        all unmuted, mute them all. Does not send any Signal texts —
        the caller notifies only the sender. Returns
        {"action": "enabled"|"disabled", "priest_ids": [...]}."""
        others = [pid for pid in self._order if pid != triggering_priest_id]
        if not others:
            return {"action": "enabled", "priest_ids": []}
        any_muted = any(self._get_availability(pid).get("notifications_muted") for pid in others)
        mute = not any_muted
        changed: list[str] = []
        for pid in others:
            avail = self._get_availability(pid)
            if bool(avail.get("notifications_muted")) == mute:
                continue
            self._availability[pid] = {**avail, "notifications_muted": mute}
            changed.append(pid)
        if changed:
            self._log(
                "execute_order_66",
                triggered_by=triggered_by,
                reason="disable notifications" if mute else "enable notifications",
                muted=mute,
                priest_ids=changed,
            )
            self._save()
        return {"action": "disabled" if mute else "enabled", "priest_ids": changed}

    # ---------- pending confirmations ----------

    @_persisted_update
    def set_pending_confirmation(self, priest_id: str, entry: dict[str, Any]) -> None:
        stamped = dict(entry)
        if "started_at" not in stamped:
            stamped["started_at"] = california_now().isoformat()
        self._pending_confirmations[priest_id] = stamped
        self._save()

    @_persisted_update
    def touch_pending_confirmation(self, priest_id: str) -> None:
        entry = self._pending_confirmations.get(priest_id)
        if entry is None:
            return
        entry["started_at"] = california_now().isoformat()
        self._save()

    @_persisted_update
    def expire_stale_pendings(
        self,
        timeout_seconds: int = 300,
        skip_types: set[str] | None = None,
        only_types: set[str] | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        """Drop pending menus with no reply for timeout_seconds. Returns
        (priest_id, entry) for each expired prompt."""
        now = california_now()
        expired: list[tuple[str, dict[str, Any]]] = []
        for pid, entry in list(self._pending_confirmations.items()):
            ptype = entry.get("type")
            if skip_types and ptype in skip_types:
                continue
            if only_types and ptype not in only_types:
                continue
            started = entry.get("started_at")
            if not started:
                continue
            try:
                started_dt = as_california_datetime(datetime.fromisoformat(started))
            except ValueError:
                continue
            if (now - started_dt).total_seconds() >= timeout_seconds:
                expired.append((pid, dict(entry)))
                self._pending_confirmations.pop(pid, None)
        if expired:
            self._save()
        return expired

    def pending_confirmation(self, priest_id: str) -> dict[str, Any] | None:
        return self._pending_confirmations.get(priest_id)

    @_persisted_update
    def pop_pending_confirmation(self, priest_id: str) -> dict[str, Any] | None:
        entry = self._pending_confirmations.pop(priest_id, None)
        if entry is not None:
            self._save()
        return entry

    def all_pending_confirmations(self) -> dict[str, dict[str, Any]]:
        return dict(self._pending_confirmations)

    # ---------- read ----------

    def current_order(self, on_date: date | datetime | None = None) -> list[dict[str, Any]]:
        """Ring order, each entry the full priest record plus live
        availability info. Includes unavailable priests
        (unlike effective_order()) so the dashboard can show everyone
        with a status badge rather than hiding them."""
        by_id = self._priests_by_id()
        today = effective_ring_date(california_now() if on_date is None else on_date)
        result = []
        for pid in self._order:
            record = dict(by_id.get(pid, {"id": pid, "name": pid}))
            avail = self._get_availability(pid)
            record["manual_disabled"] = avail.get("manual_disabled", False)
            record["day_off"] = avail.get("day_off")
            # A vacation is a one-time dated range, unlike the recurring
            # day-off/recollection settings - once its end date is behind
            # us, stop showing it on STATUS/the dashboard (both read this
            # method). The stored value is untouched here; SETTINGS/the
            # dashboard's "Clear vacation" button still work on the real
            # data, and a new vacation can be set over a stale one same
            # as always. Purely a display filter.
            upcoming = [v for v in vacation_list(avail) if date.fromisoformat(v["end"]) >= today]
            record["vacations"] = upcoming
            # The soonest trip, for readers that show just one.
            record["vacation"] = upcoming[0] if upcoming else None
            record["day_of_recollection"] = avail.get("day_of_recollection")
            record["day_off_move"], record["recollection_move"] = self._pending_moves(pid, today)
            record["day_off_skipped"] = self._skipped_day_offs(pid, today)
            record["notifications_muted"] = avail.get("notifications_muted", False)
            # Added through the bot and not yet seen on RingCentral: the
            # driver may create his ring leg, and the 8 PM check must not
            # read his missing leg as a hand deletion.
            record["rc_new"] = avail.get("rc_new", False)
            record["available_today"] = self.is_available(pid)
            result.append(record)
        return result

    def history(self, limit: int = 50) -> list[dict[str, Any]]:
        return list(reversed(self._history[-limit:]))

    # ---------- mutate ----------

    def _merge_effective_into_order(self, new_effective_ids: list[str]) -> None:
        """Adopt a new live ring. Priests who are off (day off,
        recollection, vacation, disable) keep their seats; only the
        currently-available names are rewritten, in the new order."""
        available = {pid for pid in self._order if self.is_available(pid)}
        if set(new_effective_ids) != available:
            raise RotationError("new ring does not match who is currently available")
        incoming = iter(new_effective_ids)
        self._order = [next(incoming) if pid in available else pid for pid in self._order]

    @_persisted_update
    def adopt_live_ring(self, live_ids: list[str], triggered_by: str = "system-audit") -> None:
        """Accept a live ring (for example from RingCentral) as correct.

        Priests on that ring are rewritten into that sequence. Anyone
        not listed keeps their seat when the live set matches who is
        available; otherwise the live names come first and the rest
        follow in their previous order. Schedules are not changed.
        """
        known = [pid for pid in live_ids if pid in self._order]
        if not known:
            return
        if known == [p["id"] for p in self.effective_order()]:
            # Already the ring we would write (including any standing
            # ring_last_on shift): nothing to adopt, and the saved order
            # must not absorb that shift.
            self._last_applied_order = list(known)
            self._last_notified_lead_id = known[0]
            self._save()
            return
        before = list(self._order)
        available = {pid for pid in self._order if self.is_available(pid)}
        if set(known) == available:
            self._merge_effective_into_order(known)
        else:
            rest = [pid for pid in self._order if pid not in known]
            self._order = known + rest
        self._last_applied_order = list(known)
        self._last_notified_lead_id = known[0]
        if before != self._order:
            self._log(
                "adopt_live_ring",
                triggered_by=triggered_by,
                reason="accepted live ring as saved order",
                order_before=before,
                order_after=list(self._order),
            )
        self._save()

    @_persisted_update
    def rotate(self, triggered_by: str, reason: str = "") -> list[dict[str, Any]]:
        """Move saved #1 to the back. Everyone shifts, including
        priests who are off. They stay off until 8pm; then they take
        whatever seat they landed in (including #1). Day off,
        recollection, and vacation settings are not edited.
        """
        if len(self._order) < 2:
            raise RotationError("Need at least 2 active priests to rotate.")

        before = list(self._order)
        first = self._order.pop(0)
        self._order.append(first)
        # Notify against who is actually ringing now (may not be saved #1).
        effective = self.effective_order()
        self._last_notified_lead_id = effective[0]["id"] if effective else self._order[0]

        self._log(
            "rotate",
            triggered_by=triggered_by,
            reason=reason,
            order_before=before,
            order_after=list(self._order),
        )
        self._save()
        return self.current_order()

    @_persisted_update
    def manual_override(self, new_order: list[str], triggered_by: str, reason: str = "") -> list[dict[str, Any]]:
        """Set an arbitrary order directly (web dashboard 'manual override')."""
        active_ids = {p["id"] for p in load_priests(self.config_path) if p.get("active", True)}
        if set(new_order) != active_ids:
            raise RotationError(
                f"manual_override order {new_order} does not match active priests {sorted(active_ids)}"
            )
        before = list(self._order)
        self._order = list(new_order)
        self._ring_override = None  # a permanent order supersedes a today-only one
        self._log(
            "manual_override",
            triggered_by=triggered_by,
            reason=reason,
            order_before=before,
            order_after=list(self._order),
        )
        self._save()
        return self.current_order()

    @_persisted_update
    def add_priest(self, priest: dict[str, Any], triggered_by: str, rc_new: bool = True) -> None:
        """rc_new=False when the priest is already on the RingCentral ring
        (adopted from a hand edit there); otherwise his leg is created on
        the next ring write."""
        priests = load_priests(self.config_path)
        if any(p["id"] == priest["id"] for p in priests):
            raise RotationError(f"priest id '{priest['id']}' already exists")
        priests.append(priest)
        save_priests(self.config_path, priests)
        if priest.get("active", True):
            self._order.append(priest["id"])
            self._availability[priest["id"]] = self._default_availability()
            if rc_new:
                self._availability[priest["id"]]["rc_new"] = True
        self._log("add_priest", triggered_by=triggered_by, priest_id=priest["id"])
        self._save()

    @_persisted_update
    def clear_rc_new(self, priest_id: str) -> None:
        avail = self._availability.get(priest_id)
        if avail and avail.pop("rc_new", None) is not None:
            self._save()

    @property
    def last_rc_check(self) -> str | None:
        return self._last_rc_check

    @_persisted_update
    def mark_rc_check(self, ring_day: date) -> None:
        self._last_rc_check = ring_day.isoformat()
        self._save()

    @_persisted_update
    def log_event(self, action: str, triggered_by: str, reason: str = "", **extra: Any) -> None:
        self._log(action, triggered_by=triggered_by, reason=reason, **extra)
        self._save()

    @_persisted_update
    def remove_priest(self, priest_id: str, triggered_by: str) -> None:
        """Take a priest off the roster (and so the Signal allowlist). His
        record and schedule are kept DELETED_KEEP_DAYS for restore_priest()."""
        priests = load_priests(self.config_path)
        remaining = [p for p in priests if p["id"] != priest_id]
        if len(remaining) == len(priests):
            raise RotationError(f"priest id '{priest_id}' not found")
        record = next(p for p in priests if p["id"] == priest_id)
        self._deleted_priests = [
            d for d in self._deleted_priests
            if _digits(d["priest"].get("cell_number")) != _digits(record.get("cell_number"))
        ]
        self._deleted_priests.append(
            {
                "priest": dict(record),
                "availability": dict(self._availability.get(priest_id, {})),
                "deleted_at": california_now().isoformat(),
                "deleted_by": triggered_by,
            }
        )
        save_priests(self.config_path, remaining)
        if priest_id in self._order:
            self._order.remove(priest_id)
        self._availability.pop(priest_id, None)
        self._pending_confirmations.pop(priest_id, None)
        self._log("remove_priest", triggered_by=triggered_by, priest_id=priest_id)
        self._save()

    def _purge_expired_deleted(self) -> bool:
        """Forget deleted priests after DELETED_KEEP_DAYS. True if any went."""
        cutoff = california_now() - timedelta(days=DELETED_KEEP_DAYS)
        keep, gone = [], []
        for entry in self._deleted_priests:
            try:
                expired = as_california_datetime(datetime.fromisoformat(entry["deleted_at"])) < cutoff
            except (KeyError, ValueError):
                expired = True
            (gone if expired else keep).append(entry)
        if not gone:
            return False
        self._deleted_priests = keep
        for entry in gone:
            self._log(
                "deleted_priest_purged",
                triggered_by="system",
                reason=f"kept {DELETED_KEEP_DAYS} days after deletion",
                priest_id=entry.get("priest", {}).get("id"),
            )
        return True

    def deleted_priests(self) -> list[dict[str, Any]]:
        """Priests removed in the last DELETED_KEEP_DAYS, newest first."""
        return sorted(self._deleted_priests, key=lambda d: d["deleted_at"], reverse=True)

    def deleted_priest_for_phone(self, phone: str | None) -> dict[str, Any] | None:
        return next(
            (d for d in self._deleted_priests if _digits(d["priest"].get("cell_number")) == _digits(phone)),
            None,
        )

    @_persisted_update
    def restore_priest(self, cell_number: str, triggered_by: str, rc_new: bool = True) -> dict[str, Any]:
        """Put a deleted priest back with his old name, number and schedule."""
        entry = self.deleted_priest_for_phone(cell_number)
        if entry is None:
            raise RotationError(f"no deleted priest with number {cell_number}")
        record = dict(entry["priest"])
        existing = {p["id"] for p in load_priests(self.config_path)}
        base, n = record["id"], 2
        while record["id"] in existing:
            record["id"], n = f"{base}_{n}", n + 1
        self.add_priest(record, triggered_by=triggered_by, rc_new=rc_new)
        avail = _normalize_vacations({**self._default_availability(), **entry.get("availability", {})})
        avail.pop("rc_new", None)
        if rc_new:
            avail["rc_new"] = True
        self._availability[record["id"]] = avail
        self._deleted_priests.remove(entry)
        self._log("restore_priest", triggered_by=triggered_by, priest_id=record["id"])
        self._save()
        return record

    @_persisted_update
    def swap(self, priest_id_a: str, priest_id_b: str, triggered_by: str) -> list[dict[str, Any]]:
        if priest_id_a not in self._order or priest_id_b not in self._order:
            raise RotationError("both priests must be in the active order to swap")
        i, j = self._order.index(priest_id_a), self._order.index(priest_id_b)
        self._order[i], self._order[j] = self._order[j], self._order[i]
        self._log(
            "swap",
            triggered_by=triggered_by,
            reason=f"{priest_id_a} <-> {priest_id_b}",
            order_after=list(self._order),
        )
        self._save()
        return self.current_order()
