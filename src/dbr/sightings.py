"""Listings seen on broker sites, tracked between passes.

A sighting is a URL and a match label, never page text. A listing that two passes in a
row do not find, after the broker was sent a letter, is marked gone; if it shows up again
it is marked back. Imports nothing from ``dbr.search``: the store takes ``MatchedHit``
records only.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from dbr.filemode import restrict_fd
from dbr.locks import exclusive
from dbr.models import (
    MatchedHit,
    MatchLabel,
    PersonSearch,
    Sighting,
    SightingsFile,
)

SEARCH_INTERVAL = timedelta(days=30)
ATTEMPT_INTERVAL = timedelta(hours=24)
GONE_AFTER_MISSES = 2

_RANK = {MatchLabel.POSSIBLE: 0, MatchLabel.LIKELY: 1, MatchLabel.CONFIRMED: 2}
_BAD_REASON = re.compile(r"[^a-z0-9_+,]")


class SightingsError(RuntimeError):
    """The sightings file is unreadable or belongs to another household. The message
    never carries file content."""


class PassResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    new: int
    seen: int
    gone: int
    back: int


def sightings_path(data_dir: Path, household_id: str) -> Path:
    return data_dir / "sightings" / f"{household_id}.json"


def status(s: Sighting) -> Literal["seen", "gone", "back"]:
    if s.gone_since is not None:
        return "gone"
    if s.back_at is not None:
        return "back"
    return "seen"


def _reason(text: str) -> str:
    return _BAD_REASON.sub("_", text.lower())[:80]


class SightingStore:
    def __init__(self, data_dir: Path, household_id: str) -> None:
        self.data_dir = data_dir
        self.household_id = household_id

    @property
    def path(self) -> Path:
        return sightings_path(self.data_dir, self.household_id)

    @property
    def _lock(self) -> Path:
        return self.path.with_suffix(".lock")

    def load(self) -> SightingsFile:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return SightingsFile(household_id=self.household_id)
        except (OSError, UnicodeDecodeError):
            raise SightingsError("the sightings file cannot be read") from None
        try:
            data = SightingsFile.model_validate(json.loads(raw))
        except (ValueError, ValidationError):
            raise SightingsError("the sightings file is corrupt") from None
        if data.household_id != self.household_id:
            raise SightingsError("the sightings file belongs to another household")
        return data

    def _write(self, data: SightingsFile) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".sightings-", suffix=".tmp")
        try:
            restrict_fd(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data.model_dump_json(indent=2))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    @staticmethod
    def _find(data: SightingsFile, person_id: str) -> PersonSearch | None:
        return next((p for p in data.people if p.person_id == person_id), None)

    def _put_person(self, data: SightingsFile, person_id: str, **changes: object) -> SightingsFile:
        cur = self._find(data, person_id) or PersonSearch(
            household_id=self.household_id, person_id=person_id
        )
        people = [p for p in data.people if p.person_id != person_id]
        people.append(cur.model_copy(update=changes))
        return data.model_copy(update={"people": people})

    def _due(self, data: SightingsFile, person_id: str, now: datetime) -> bool:
        person = self._find(data, person_id)
        if person is None:
            return True
        if person.last_attempt_at is not None and now - person.last_attempt_at < ATTEMPT_INTERVAL:
            return False
        return person.last_searched_at is None or now - person.last_searched_at >= SEARCH_INTERVAL

    def due(self, person_id: str, now: datetime) -> bool:
        return self._due(self.load(), person_id, now)

    def claim(self, person_id: str, now: datetime) -> bool:
        with exclusive(self._lock):
            data = self.load()
            if not self._due(data, person_id, now):
                return False
            self._write(self._put_person(data, person_id, last_attempt_at=now))
            return True

    def record_pass(
        self,
        person_id: str,
        hits: list[MatchedHit],
        letters_sent: Mapping[str, datetime],
        now: datetime,
    ) -> PassResult:
        best: dict[str, MatchedHit] = {}
        for hit in hits:
            if hit.label is MatchLabel.NOT_ME:
                continue
            cur = best.get(hit.url)
            if cur is None or _RANK[hit.label] > _RANK[cur.label]:
                best[hit.url] = hit
        new = seen = gone = back = 0
        with exclusive(self._lock):
            data = self.load()
            others = [s for s in data.sightings if s.person_id != person_id]
            mine = {s.url: s for s in data.sightings if s.person_id == person_id}
            out: list[Sighting] = []
            for url, hit in best.items():
                s = mine.pop(url, None)
                if s is None:
                    out.append(
                        Sighting(
                            household_id=self.household_id,
                            person_id=person_id,
                            broker_id=hit.broker_id,
                            url=url,
                            label=hit.label,
                            reason=_reason(hit.reason),
                            first_seen=now,
                            last_seen=now,
                        )
                    )
                    new += 1
                    continue
                upd: dict[str, object] = {"last_seen": now, "misses": 0}
                if _RANK[hit.label] > _RANK[s.label]:
                    upd.update(label=hit.label, reason=_reason(hit.reason))
                if s.gone_since is not None:
                    upd.update(gone_since=None, back_at=now)
                    back += 1
                else:
                    seen += 1
                out.append(s.model_copy(update=upd))
            for s in mine.values():
                sent = letters_sent.get(s.broker_id)
                if s.label is not MatchLabel.POSSIBLE and sent is not None and sent < now:
                    misses = s.misses + 1
                    upd = {"misses": misses}
                    if misses >= GONE_AFTER_MISSES and s.gone_since is None:
                        upd.update(gone_since=now, back_at=None)
                        gone += 1
                    s = s.model_copy(update=upd)
                out.append(s)
            data = data.model_copy(update={"sightings": [*others, *out]})
            person = self._find(data, person_id)
            passes = person.passes if person else 0
            data = self._put_person(data, person_id, last_searched_at=now, passes=passes + 1)
            self._write(data)
        return PassResult(new=new, seen=seen, gone=gone, back=back)

    def forget(self, keep_person_ids: set[str]) -> int:
        if not self.path.exists():
            return 0
        with exclusive(self._lock):
            data = self.load()
            people = [p for p in data.people if p.person_id in keep_person_ids]
            sightings = [s for s in data.sightings if s.person_id in keep_person_ids]
            removed = (len(data.people) - len(people)) + (len(data.sightings) - len(sightings))
            if removed:
                self._write(data.model_copy(update={"people": people, "sightings": sightings}))
            return removed
