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
    last_inbox_started_at: ...       # written by `dbr scheduled` when an inbox read starts

Kept apart from the household file because it holds no personal data and is written by
the jobs too, many times a day, while the household file is the owner's alone. Every
write is atomic, with the previous version kept in ``<data dir>/backups/settings-*.yaml``
(the same rules as the household file's backups). Later settings (the sending switch,
broker choices, letter wording) are added as fields here: a field this code does not
know is kept on every write, so an older image rolled back to never drops a newer
setting.

The web UI starts no job. Its Run page only writes a request (``run_requested_at`` or
``inbox_requested_at``); the main job runs ``dbr scheduled`` every 15 minutes, which
honours a request, clearing it first, whatever the schedule (``off`` included: the
owner asked for it). A request older than ``REQUEST_TTL`` is dropped instead: a request
that waited that long is no longer what the owner is waiting for.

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
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError

from dbr.models import Slug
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
# The fields the owner sets. The form's stale-write check covers only these, so a job
# recording a start time does not make the owner's open page stale.
OWNER_FIELDS = ("schedule",)
BACKUP_PREFIX = "settings-"
# The request field and the start-time field of each kind of work.
Work = Literal["cycle", "inbox"]
REQUEST_FIELD: dict[str, str] = {"cycle": "run_requested_at", "inbox": "inbox_requested_at"}
STARTED_FIELD: dict[str, str] = {
    "cycle": "last_cycle_started_at",
    "inbox": "last_inbox_started_at",
}


class SettingsError(ValueError):
    """The settings file could not be read or is not valid. The message names the field
    and the rule, never a value."""


def request_state(at: datetime | None, now: datetime) -> Literal["pending", "stale"] | None:
    """A request's state at ``now``: ``pending`` (to honour), ``stale`` (older than
    ``REQUEST_TTL``, to drop) or None (no request). A time ahead of this clock is
    pending."""
    if at is None:
        return None
    return "stale" if now - at > REQUEST_TTL else "pending"


class HouseholdSettings(BaseModel):
    # Unknown fields are kept (see the module docstring), never dropped.
    model_config = ConfigDict(extra="allow")

    household_id: Slug
    schedule: Schedule = Schedule.OFF
    run_requested_at: AwareDatetime | None = None
    inbox_requested_at: AwareDatetime | None = None
    last_cycle_started_at: AwareDatetime | None = None
    last_inbox_started_at: AwareDatetime | None = None

    def owner_version(self) -> str:
        """A short hash of the owner's fields, for the form's stale-write check."""
        owned = self.model_dump(mode="json", include=set(OWNER_FIELDS))
        return hashlib.sha256(json.dumps(owned, sort_keys=True).encode()).hexdigest()[:16]

    def requested_at(self, work: Work) -> datetime | None:
        return getattr(self, REQUEST_FIELD[work])

    def started_at(self, work: Work) -> datetime | None:
        return getattr(self, STARTED_FIELD[work])

    def request(self, work: Work, now: datetime) -> Literal["pending", "stale"] | None:
        """The state of the Run page's request for ``work`` (see ``request_state``)."""
        return request_state(self.requested_at(work), now)

    def stale_requests(self, now: datetime) -> list[Work]:
        """The kinds of work whose request is too old to honour, to drop."""
        return [w for w in ("cycle", "inbox") if self.request(w, now) == "stale"]

    def cycle_reason(self, now: datetime) -> str | None:
        """Why a check should run a cycle now (``requested`` or ``due``), or None."""
        if self.request("cycle", now) == "pending":
            return "requested"
        if self.schedule is Schedule.OFF:
            return None
        next_on = self.next_cycle_on()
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
        last = self.last_inbox_started_at
        if last is None or last.astimezone(UTC).date() < now.astimezone(UTC).date():
            return "daily"
        return None

    def next_cycle_on(self) -> date | None:
        """The UTC date from which the schedule runs the next cycle; None when it is off
        or no cycle has run yet (the next check then runs one)."""
        if self.schedule is Schedule.OFF or self.last_cycle_started_at is None:
            return None
        last = self.last_cycle_started_at.astimezone(UTC).date()
        return last + timedelta(days=INTERVAL_DAYS[self.schedule])


def settings_path(data_dir: Path, household_id: str) -> Path:
    return data_dir / "settings" / f"{household_id}.yaml"


def _parse(text: str, household_id: str) -> HouseholdSettings:
    failure: str | None = None
    parsed: HouseholdSettings | None = None
    try:
        raw = yaml.safe_load(text)
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise SettingsError("the settings file must hold a mapping")
        parsed = HouseholdSettings.model_validate({"household_id": household_id, **raw})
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
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)


def update_settings(
    data_dir: Path,
    household_id: str,
    change: Callable[[HouseholdSettings], HouseholdSettings],
    *,
    now: datetime | None = None,
) -> HouseholdSettings:
    """Read, change and write the settings, atomically, with a backup of the previous
    file. The web UI and the jobs both write this file: just before the write the file
    is read again, and if someone else wrote it meanwhile the change is applied again
    to their version, so neither write is lost. Raises SettingsError or OSError."""
    path = settings_path(data_dir, household_id)
    for _ in range(3):
        before = path.read_bytes() if path.exists() else None
        current = (
            _parse(before.decode("utf-8"), household_id)
            if before is not None
            else HouseholdSettings(household_id=household_id)
        )
        updated = HouseholdSettings.model_validate(change(current).model_dump(warnings=False))
        text = dump_settings(updated)
        after = path.read_bytes() if path.exists() else None
        if after != before:
            continue
        write_with_backup(path, text, data_dir / "backups", BACKUP_PREFIX, now or datetime.now(UTC))
        return updated
    raise SettingsError("the settings file kept changing while it was being saved; try again")


def recent(at: datetime | None, now: datetime) -> bool:
    """Whether a request or start at ``at`` was less than ``START_INTERVAL`` ago (or is
    ahead of this clock, which counts as recent)."""
    return at is not None and now - at < START_INTERVAL
