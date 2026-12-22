"""Per-household settings: what the owner chooses on the web UI's Run page, and what
the jobs record about their runs.

One small YAML file per household, in the data directory next to the evidence log and
inbox state (on Azure, the data share the jobs and the web UI both mount):

    <data dir>/settings/<household id>.yaml

    household_id: my-family
    schedule: weekly                 # off | weekly | monthly (default off)
    run_requested_at: ...            # "Start a cycle" pressed, waiting for the check
    inbox_requested_at: ...          # "Read the inbox" pressed, waiting for the check
    last_cycle_started_at: ...       # written by `dbr scheduled` when a cycle starts
    last_cycle_finished_at: ...      # ... and when it ends, with its exit code
    last_cycle_exit: 0
    last_inbox_started_at: ...       # the same for the inbox read
    last_inbox_finished_at: ...
    last_inbox_exit: 0
    sending_requested: false         # the household's half of the send gate (default off)
    sending_requested_at: ...        # when the owner turned it on, after the previews
    sending_requested_by: owner      # "owner" (local) or a hash of the signed-in id
    sending_fingerprint: 0123abcd...   # the letters' fingerprint when it was turned on
    disabled_brokers: [radaris]      # catalog brokers turned off for this household
    enabled_brokers: [acme]          # opt-ins for catalog brokers that are off by default
    last_letters_started_at: ...     # the daily letters pass, as for a cycle
    last_letters_finished_at: ...
    last_letters_exit: 0
    letter_intro: ...                # the owner's own words in each letter (dbr.letters)
    letter_closing: ...
    search_requested: false          # the household's half of listing search (default off)
    search_requested_at: ...         # when the owner turned it on
    search_requested_by: owner       # "owner" (local) or a hash of the signed-in id

Kept apart from the household file because it holds no personal data (apart from the
owner's own letter words, if they write any) and is written by the jobs too, many times
a day, while the household file is the owner's alone. It sits beside the household file
in the data directory and is never logged. Every
write goes through ``update_settings``: it holds the lock file ``<household id>.yaml.lock``
next to the settings file (``dbr.locks``; an ``O_EXCL`` create, which works on the Azure
Files share where ``flock`` does not) from the read to the write, so two writers never
interleave, and writes atomically, with the previous version kept in
``<data dir>/backups/settings-*.yaml`` (the same rules as the household file's
backups). A field this code does not know is kept on every write, so an older image
rolled back to never drops a newer setting (except ``RETIRED_KEYS``, which are dropped).

The owner's sending switch, broker choices and letter wording are read leniently: a
value that is not valid is replaced by its default and a note says which field (never
the value), so a hand edit can never stop the job. The defaults are the safe ones:
sending not requested, no broker turned off, no own words. While any such note stands
the household's half of the send gate counts as off (``dbr.gate.SendGate``): a
broken choice is not taken as the owner's yes. ``disabled_brokers`` holds the brokers
turned off, not the ones turned on, so a broker added to the catalog later is on for
every household, as it would be with no settings file at all; the preview on the
Sending page lists it before the owner turns sending on. A write over a file with such a
note also turns the household's sending switch off (``update_settings``), since the
write makes the default stick.

``sending_fingerprint`` is the fingerprint of the letters (``dbr.preview``) the owner
read when they turned sending on. The send gate counts the household's switch as on only
while the letters' fingerprint computed now (from the household file, catalog, broker
choices and wording) equals it: a family edit, a change of state or a new catalog holds
sending until the owner reads the new previews and turns it on again.

The web UI starts no job. Its Run page only writes a request (``run_requested_at`` or
``inbox_requested_at``); the main job runs ``dbr scheduled`` every 15 minutes, which
honours a request, clearing it first, whatever the schedule (``off`` included: the
owner asked for it). A request older than ``REQUEST_TTL`` is dropped instead: a request
that waited that long is no longer what the owner is waiting for. A check decides from
its first read, then claims the work under the lock (``claim_work``): work whose start
time or request changed since that read (another check got there first) is dropped, and
only the claimed work runs.

A time more than ``FUTURE_SKEW`` ahead of the reader's clock is not valid: it is ignored
(a request in the future is dropped by the next check, a start time in the future does
not hold the schedule back) and the Run page shows it as not valid, so a bad clock or a
hand edit cannot block work for ever.

Schedule: ``weekly`` runs a cycle at the first check on or after the 7th day (UTC
dates) since the last cycle started, ``monthly`` on or after the 30th day; a fixed day
count, not a calendar month, so a cycle started on the 31st does not slip or bunch up.
While the schedule is ``weekly`` or ``monthly`` the inbox is also read once a UTC day.
``off`` runs nothing by itself. A cycle started on request counts as the last cycle, so
the clock starts again.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Collection
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)

from dbr.letters import LetterWording, check_text
from dbr.locks import LockHeld, exclusive
from dbr.models import Broker, Slug
from dbr.profiles import write_with_backup


class Schedule(StrEnum):
    OFF = "off"
    WEEKLY = "weekly"
    MONTHLY = "monthly"


INTERVAL_DAYS = {Schedule.WEEKLY: 7, Schedule.MONTHLY: 30}
# How often the main job runs `dbr scheduled` (its cron in Terraform Container Apps).
CHECK_INTERVAL = timedelta(minutes=15)
# A request older than this when a check finds it is dropped, not honoured: a start
# that never came must not turn into a cycle hours later.
REQUEST_TTL = timedelta(hours=2)
# Each Run-page button writes a request at most once per this time.
START_INTERVAL = timedelta(minutes=10)
# A time further ahead of the reader's clock than this is not valid (see the docstring).
FUTURE_SKEW = timedelta(minutes=5)
# The jobs' longest run (`replica_timeout_in_seconds`, the container_app_job module's
# default): a start with no finish recorded after this did not finish.
JOB_TIMEOUT = timedelta(hours=1)
# The lock around a read-change-write of the settings file (see dbr.locks).
LOCK_WAIT_SECONDS = 10.0
LOCK_STALE_SECONDS = 60.0
# The fields the owner sets. The form's stale-write check covers only these, so a job
# recording a start time does not make the owner's open page stale.
OWNER_FIELDS = ("schedule",)
# The household's half of the send gate and the owner's letter and broker choices. Read
# leniently (see the module docstring).
SENDING_FIELDS = (
    "sending_requested",
    "sending_requested_at",
    "sending_requested_by",
    "sending_fingerprint",
)
BROKER_FIELDS = ("disabled_brokers", "enabled_brokers")
# Keys an older version wrote and this one no longer reads: dropped on load, so they are
# not written back (the one exception to "a field this code does not know is kept").
RETIRED_KEYS = frozenset({"letter_mode"})
LETTER_FIELDS = ("letter_intro", "letter_closing")
# Who turned sending on: "owner" (loopback, no sign-in) or 12 hex characters of a hash
# of the signed-in principal id (never the id itself).
RequestedBy = Annotated[str, StringConstraints(pattern=r"^(?:owner|[0-9a-f]{12})$")]
# The letters' fingerprint the owner turned sending on for (``dbr.preview``): 16 hex.
Fingerprint = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]
BACKUP_PREFIX = "settings-"
# The request field and the start-time field of each kind of work.
Work = Literal["cycle", "inbox", "letters"]
# The letters pass has no request button, so no request field.
REQUEST_FIELD: dict[str, str] = {"cycle": "run_requested_at", "inbox": "inbox_requested_at"}
STARTED_FIELD: dict[str, str] = {
    "cycle": "last_cycle_started_at",
    "inbox": "last_inbox_started_at",
    "letters": "last_letters_started_at",
}
FINISHED_FIELD: dict[str, str] = {
    "cycle": "last_cycle_finished_at",
    "inbox": "last_inbox_finished_at",
    "letters": "last_letters_finished_at",
}
EXIT_FIELD: dict[str, str] = {
    "cycle": "last_cycle_exit",
    "inbox": "last_inbox_exit",
    "letters": "last_letters_exit",
}
RequestState = Literal["pending", "stale", "invalid"]
RunState = Literal["never", "running", "finished", "did_not_finish", "invalid"]


class SettingsError(ValueError):
    """The settings file could not be read or is not valid. The message names the field
    and the rule, never a value."""


def in_future(at: datetime | None, now: datetime) -> bool:
    """Whether ``at`` is more than ``FUTURE_SKEW`` ahead of ``now`` (not valid)."""
    return at is not None and at - now > FUTURE_SKEW


def valid(at: datetime | None, now: datetime) -> datetime | None:
    """``at``, or None when it is too far ahead of ``now`` to be valid."""
    return None if in_future(at, now) else at


def request_state(at: datetime | None, now: datetime) -> RequestState | None:
    """A request's state at ``now``: ``pending`` (to honour), ``stale`` (older than
    ``REQUEST_TTL``, to drop), ``invalid`` (more than ``FUTURE_SKEW`` ahead of this
    clock, to drop) or None (no request). A time slightly ahead of this clock (clocks
    differ a little) is pending."""
    if at is None:
        return None
    if in_future(at, now):
        return "invalid"
    return "stale" if now - at > REQUEST_TTL else "pending"


class HouseholdSettings(BaseModel):
    # Unknown fields are kept (see the module docstring), never dropped.
    model_config = ConfigDict(extra="allow")

    household_id: Slug
    schedule: Schedule = Schedule.OFF
    run_requested_at: AwareDatetime | None = None
    inbox_requested_at: AwareDatetime | None = None
    last_cycle_started_at: AwareDatetime | None = None
    last_cycle_finished_at: AwareDatetime | None = None
    last_cycle_exit: int | None = None
    last_inbox_started_at: AwareDatetime | None = None
    last_inbox_finished_at: AwareDatetime | None = None
    last_inbox_exit: int | None = None
    last_letters_started_at: AwareDatetime | None = None
    last_letters_finished_at: AwareDatetime | None = None
    last_letters_exit: int | None = None
    sending_requested: bool = False
    sending_requested_at: AwareDatetime | None = None
    sending_requested_by: RequestedBy | None = None
    sending_fingerprint: Fingerprint | None = None
    disabled_brokers: list[Slug] = Field(default_factory=list)
    enabled_brokers: list[Slug] = Field(default_factory=list)
    letter_intro: str | None = None
    letter_closing: str | None = None
    search_requested: bool = False
    search_requested_at: AwareDatetime | None = None
    search_requested_by: RequestedBy | None = None
    # Which lenient fields were not valid in the file and were read as their default
    # (field names and rules only). Not written back.
    _notes: list[str] = PrivateAttr(default_factory=list)
    # The same for the search fields, kept apart: a bad search field never holds sending.
    _search_notes: list[str] = PrivateAttr(default_factory=list)

    @property
    def notes(self) -> list[str]:
        return list(self._notes)

    @property
    def search_notes(self) -> list[str]:
        return list(self._search_notes)

    @property
    def wording(self) -> LetterWording:
        """The owner's own words for the letters (``dbr.letters``)."""
        return LetterWording(self.letter_intro, self.letter_closing)

    def owner_version(self, fields: Collection[str] = OWNER_FIELDS) -> str:
        """A short hash of the owner's ``fields``, for a form's stale-write check."""
        owned = self.model_dump(mode="json", include=set(fields))
        return hashlib.sha256(json.dumps(owned, sort_keys=True).encode()).hexdigest()[:16]

    def requested_at(self, work: Work) -> datetime | None:
        field = REQUEST_FIELD.get(work)
        return getattr(self, field) if field else None

    def started_at(self, work: Work) -> datetime | None:
        return getattr(self, STARTED_FIELD[work])

    def finished_at(self, work: Work) -> datetime | None:
        return getattr(self, FINISHED_FIELD[work])

    def exit_code(self, work: Work) -> int | None:
        return getattr(self, EXIT_FIELD[work])

    def request(self, work: Work, now: datetime) -> RequestState | None:
        """The state of the Run page's request for ``work`` (see ``request_state``)."""
        return request_state(self.requested_at(work), now)

    def stale_requests(self, now: datetime) -> list[Work]:
        """The kinds of work whose request is not to be honoured (too old, or not valid
        because it is ahead of this clock), to drop."""
        return [w for w in ("cycle", "inbox") if self.request(w, now) in ("stale", "invalid")]

    def run_state(self, work: Work, now: datetime) -> RunState:
        """How the last run of ``work`` went, as the Run page shows it: ``never``,
        ``running`` (started, no finish yet, within ``JOB_TIMEOUT``), ``finished`` (see
        ``finished_at`` and ``exit_code``), ``did_not_finish`` (no finish recorded
        within ``JOB_TIMEOUT``) or ``invalid`` (a start time ahead of this clock)."""
        started = self.started_at(work)
        if started is None:
            return "never"
        if in_future(started, now):
            return "invalid"
        finished = valid(self.finished_at(work), now)
        if finished is not None and finished >= started:
            return "finished"
        return "did_not_finish" if now - started > JOB_TIMEOUT else "running"

    def cycle_reason(self, now: datetime) -> str | None:
        """Why a check should run a cycle now (``requested`` or ``due``), or None."""
        if self.request("cycle", now) == "pending":
            return "requested"
        if self.schedule is Schedule.OFF:
            return None
        next_on = self.next_cycle_on(now)
        if next_on is None or now.astimezone(UTC).date() >= next_on:
            return "due"
        return None

    def inbox_reason(self, now: datetime) -> str | None:
        """Why a check should read the inbox now (``requested`` or ``daily``), or None.
        The daily read is due once a UTC day, only while the schedule is not off."""
        if self.request("inbox", now) == "pending":
            return "requested"
        if self.schedule is Schedule.OFF:
            return None
        last = valid(self.last_inbox_started_at, now)
        if last is None or last.astimezone(UTC).date() < now.astimezone(UTC).date():
            return "daily"
        return None

    def letters_reason(self, now: datetime) -> str | None:
        """Why a check should run the letters pass now (``daily``), or None: due once a
        UTC day, only while the schedule is not off."""
        if self.schedule is Schedule.OFF:
            return None
        last = valid(self.last_letters_started_at, now)
        if last is None or last.astimezone(UTC).date() < now.astimezone(UTC).date():
            return "daily"
        return None

    def brokers_off(self, brokers: Collection[Broker]) -> set[str]:
        """The brokers that are off: ``disabled_brokers``, and each ``default_off`` broker
        the owner has not opted into (``enabled_brokers``)."""
        opted_in = set(self.enabled_brokers)
        return set(self.disabled_brokers) | {
            i for i in default_off_ids(brokers) if i not in opted_in
        }

    def next_cycle_on(self, now: datetime) -> date | None:
        """The UTC date from which the schedule runs the next cycle; None when it is off
        or no cycle has run yet, or the last start is not valid (the next check then
        runs one)."""
        started = valid(self.last_cycle_started_at, now)
        if self.schedule is Schedule.OFF or started is None:
            return None
        return started.astimezone(UTC).date() + timedelta(days=INTERVAL_DAYS[self.schedule])


def default_off_ids(brokers: Collection[Broker]) -> set[str]:
    """Ids of the brokers that are off until the owner opts in; what is off with no
    settings file at all."""
    return {b.id for b in brokers if b.default_off}


def settings_path(data_dir: Path, household_id: str) -> Path:
    return data_dir / "settings" / f"{household_id}.yaml"


_LENIENT: dict[str, TypeAdapter[Any]] = {
    "sending_requested": TypeAdapter(bool),
    "sending_requested_at": TypeAdapter(AwareDatetime | None),
    "sending_requested_by": TypeAdapter(RequestedBy | None),
    "sending_fingerprint": TypeAdapter(Fingerprint | None),
    "disabled_brokers": TypeAdapter(list[Slug]),
    "enabled_brokers": TypeAdapter(list[Slug]),
    "letter_intro": TypeAdapter(str | None),
    "letter_closing": TypeAdapter(str | None),
}


_SEARCH_LENIENT: dict[str, TypeAdapter[Any]] = {
    "search_requested": TypeAdapter(bool),
    "search_requested_at": TypeAdapter(AwareDatetime | None),
    "search_requested_by": TypeAdapter(RequestedBy | None),
}


def _search_lenient(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """``raw`` with each search field that is not valid removed (read as its default),
    and a note per removed field (names only). Never touches the sending notes."""
    kept = dict(raw)
    notes: list[str] = []
    for field, adapter in _SEARCH_LENIENT.items():
        if field not in kept:
            continue
        try:
            adapter.validate_python(kept[field], strict=field == "search_requested")
        except ValidationError:
            del kept[field]
            notes.append(f"{field}: not valid, read as the default")
    return kept, notes


def _lenient(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """``raw`` with each owner choice that is not valid removed (so it reads as its
    default), and a note per removed field. Names the field and the rule only."""
    kept = {k: v for k, v in raw.items() if k not in RETIRED_KEYS}
    notes: list[str] = []
    for field, adapter in _LENIENT.items():
        if field not in kept:
            continue
        try:
            value = adapter.validate_python(kept[field], strict=field == "sending_requested")
        except ValidationError:
            del kept[field]
            notes.append(f"{field}: not valid, read as the default")
            continue
        if field in LETTER_FIELDS:
            checked, errors = check_text(field, value)
            if errors:
                del kept[field]
                notes.append(f"{field}: breaks a wording rule, read as none")
                continue
            kept[field] = checked
    return kept, notes


def _parse(text: str, household_id: str) -> HouseholdSettings:
    failure: str | None = None
    parsed: HouseholdSettings | None = None
    try:
        raw = yaml.safe_load(text)
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise SettingsError("the settings file must hold a mapping")
        raw, notes = _lenient(raw)
        raw, search_notes = _search_lenient(raw)
        parsed = HouseholdSettings.model_validate({"household_id": household_id, **raw})
        parsed._notes = notes
        parsed._search_notes = search_notes
    except SettingsError:
        raise
    except ValidationError as exc:
        # Names the fields and the rules, never the values.
        where = "; ".join(f"{'.'.join(str(x) for x in e['loc'])}: {e['msg']}" for e in exc.errors())
        failure = where
    except yaml.YAMLError as exc:
        failure = type(exc).__name__
    if failure is not None:
        raise SettingsError(f"the settings file is not valid ({failure})")
    assert parsed is not None
    if parsed.household_id != household_id:
        raise SettingsError("the settings file belongs to another household")
    return parsed


def load_settings(data_dir: Path, household_id: str) -> HouseholdSettings:
    """The household's settings; the defaults (schedule off) when there is no file yet.
    Raises SettingsError when the file is not valid, OSError when it cannot be read."""
    path = settings_path(data_dir, household_id)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return HouseholdSettings(household_id=household_id)
    return _parse(text, household_id)


def dump_settings(settings: HouseholdSettings) -> str:
    data: dict[str, Any] = settings.model_dump(mode="json", exclude_none=True)
    if not data.get("search_requested"):
        # Off is the default: the key appears only once the owner turns search on.
        data.pop("search_requested", None)
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)


def lock_path(data_dir: Path, household_id: str) -> Path:
    """The lock file held around every read-change-write of the settings file."""
    path = settings_path(data_dir, household_id)
    return path.with_name(path.name + ".lock")


def update_settings(
    data_dir: Path,
    household_id: str,
    change: Callable[[HouseholdSettings], HouseholdSettings],
    *,
    now: datetime | None = None,
) -> HouseholdSettings:
    """Read, change and write the settings, with a backup of the previous file. The web
    UI and the jobs both write this file, so the read, ``change`` and the write happen
    while holding the settings lock (``lock_path``; another writer waits up to
    ``LOCK_WAIT_SECONDS``, a lock older than ``LOCK_STALE_SECONDS`` is taken over). The
    write itself is atomic (a temporary file, then a rename). As a last guard against a
    writer that does not take the lock (a hand edit), the file is read again just
    before the write and, if it changed, ``change`` is applied again to the new
    version; ``change`` may therefore run more than once and must decide from what it
    is given. Raises SettingsError (also when the lock stays held) or OSError."""
    path = settings_path(data_dir, household_id)
    try:
        with exclusive(
            lock_path(data_dir, household_id), wait=LOCK_WAIT_SECONDS, stale=LOCK_STALE_SECONDS
        ):
            for _ in range(3):
                before = path.read_bytes() if path.exists() else None
                current = (
                    _parse(before.decode("utf-8"), household_id)
                    if before is not None
                    else HouseholdSettings(household_id=household_id)
                )
                changed = change(current)
                if current.notes:
                    # The file held a broken owner choice, read as its default. Writing
                    # would make that default stick, so the household's sending switch
                    # is turned off with it: a default is never taken as the owner's yes.
                    changed = changed.model_copy(
                        update={f: None for f in SENDING_FIELDS[1:]} | {"sending_requested": False}
                    )
                updated = HouseholdSettings.model_validate(changed.model_dump(warnings=False))
                text = dump_settings(updated)
                after = path.read_bytes() if path.exists() else None
                if after != before:
                    continue
                write_with_backup(
                    path, text, data_dir / "backups", BACKUP_PREFIX, now or datetime.now(UTC)
                )
                return updated
    except LockHeld:
        raise SettingsError(
            "the settings file is locked by another writer; try again in a minute"
        ) from None
    raise SettingsError("the settings file kept changing while it was being saved; try again")


def claim_work(
    data_dir: Path,
    household_id: str,
    seen: HouseholdSettings,
    start: Collection[Work],
    clear: Collection[Work],
    *,
    now: datetime,
) -> set[Work]:
    """Claim, in one locked write, the work a check decided on from its first read
    (``seen``), and return the work it may run. For each kind in ``start`` the start
    time is recorded (and its request cleared) only if the file still holds the start
    time and the request ``seen`` held: if either changed, another check (or the owner)
    got there first and that work is dropped. The requests in ``clear`` (too old, not
    valid, or honoured) are cleared only if they still hold the value ``seen`` held, so
    a newer request is kept for the next check."""
    claimed: set[Work] = set()

    def change(current: HouseholdSettings) -> HouseholdSettings:
        claimed.clear()  # this may run again on a newer file
        update: dict[str, object] = {}
        for work in clear:
            if current.requested_at(work) == seen.requested_at(work):
                update[REQUEST_FIELD[work]] = None
        for work in start:
            if current.started_at(work) != seen.started_at(work):
                continue
            if current.requested_at(work) != seen.requested_at(work):
                continue
            update[STARTED_FIELD[work]] = now
            claimed.add(work)
        return current.model_copy(update=update)

    update_settings(data_dir, household_id, change, now=now)
    return set(claimed)


def record_finish(
    data_dir: Path,
    household_id: str,
    work: Work,
    started: datetime,
    code: int,
    *,
    now: datetime,
) -> bool:
    """Record that the run of ``work`` begun at ``started`` ended with ``code``. Not
    written (returns False) when a newer run has started since: its finish is its own."""
    written = False

    def change(current: HouseholdSettings) -> HouseholdSettings:
        nonlocal written
        written = current.started_at(work) == started
        if not written:
            return current
        return current.model_copy(update={FINISHED_FIELD[work]: now, EXIT_FIELD[work]: code})

    update_settings(data_dir, household_id, change, now=now)
    return written


def recent(at: datetime | None, now: datetime) -> bool:
    """Whether a request or start at ``at`` was less than ``START_INTERVAL`` ago. A time
    slightly ahead of this clock counts as recent; one more than ``FUTURE_SKEW`` ahead
    is not valid and does not count."""
    return at is not None and not in_future(at, now) and now - at < START_INTERVAL
