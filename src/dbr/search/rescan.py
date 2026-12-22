"""Re-scan policy: when a person/broker pair is due for another search.

Each pair gets a stable gap of 30-45 days, derived from its ids so pairs spread out.
The policy is built from evidence-log lines; malformed lines are ignored, never raised.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any

RESCAN_MIN_DAYS = 30
RESCAN_MAX_DAYS = 45


def rescan_days(household_id: str, person_id: str, broker_id: str) -> int:
    """Stable gap in days, within [RESCAN_MIN_DAYS, RESCAN_MAX_DAYS], for one pair."""
    digest = sha256(f"{household_id}|{person_id}|{broker_id}".encode()).digest()
    span = RESCAN_MAX_DAYS - RESCAN_MIN_DAYS + 1
    return RESCAN_MIN_DAYS + int.from_bytes(digest[:4], "big") % span


def _aware(value: datetime, what: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{what} must be timezone-aware")
    return value


def _parse_at(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    if at.tzinfo is None or at.utcoffset() is None:
        return None
    return at


class RescanPolicy:
    def __init__(
        self,
        household_id: str,
        last_loaded: Mapping[tuple[str, str], datetime],
        now: datetime,
        rechecks: Mapping[tuple[str, str], datetime] | None = None,
    ) -> None:
        self.household_id = household_id
        self.now = _aware(now, "now")
        self.last_loaded = {k: _aware(v, "last_loaded value") for k, v in last_loaded.items()}
        self._recheck = {k: _aware(v, "recheck value") for k, v in (rechecks or {}).items()}

    def next_due(self, person_id: str, broker_id: str) -> datetime | None:
        last = self.last_loaded.get((person_id, broker_id))
        if last is None:
            return None
        return last + timedelta(days=rescan_days(self.household_id, person_id, broker_id))

    def due(self, person_id: str, broker_id: str) -> bool:
        key = (person_id, broker_id)
        last = self.last_loaded.get(key)
        if last is None:
            return True
        recheck = self._recheck.get(key)
        if recheck is not None and recheck >= last:
            return True
        nxt = self.next_due(person_id, broker_id)
        return nxt is None or self.now >= nxt

    @classmethod
    def from_evidence(
        cls, lines: Iterable[Mapping[str, Any]], household_id: str, now: datetime
    ) -> RescanPolicy:
        loaded: dict[tuple[str, str], datetime] = {}
        rechecks: dict[tuple[str, str], datetime] = {}
        for line in lines:
            try:
                if line.get("household_id") != household_id:
                    continue
                person, broker = line.get("person_id"), line.get("broker_id")
                if not isinstance(person, str) or not isinstance(broker, str):
                    continue
                at = _parse_at(line.get("at"))
                if at is None:
                    continue
                key = (person, broker)
                step = line.get("step")
                if step == "search" and line.get("status") in {"found", "none"}:
                    if key not in loaded or at > loaded[key]:
                        loaded[key] = at
                elif (
                    step == "match"
                    and line.get("decision") == "recheck"
                    and (key not in rechecks or at > rechecks[key])
                ):
                    rechecks[key] = at
            except (AttributeError, TypeError):
                continue
        return cls(household_id, loaded, now, rechecks)
