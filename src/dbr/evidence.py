"""Append-only evidence log, one JSON line per step, per household.

Lines hold ids, counts and statuses only: never names, addresses, phones or emails. The
log supports a complaint if a broker ignores a request, so it is never rewritten.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from dbr.models import utcnow

_FORBIDDEN_KEYS = {
    "name",
    "full_name",
    "address",
    "addresses",
    "phone",
    "phones",
    "email",
    "emails",
    "body",
    "relatives",
}


class EvidenceLog:
    def __init__(self, data_dir: Path, household_id: str) -> None:
        self.path = data_dir / "evidence" / f"{household_id}.jsonl"
        self.household_id = household_id

    def write(self, step: str, **fields: Any) -> None:
        bad = _FORBIDDEN_KEYS & fields.keys()
        if bad:
            raise ValueError(f"evidence log takes ids only, not {sorted(bad)}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = {"at": utcnow().isoformat(), "household_id": self.household_id, "step": step}
        line.update(fields)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, sort_keys=True, default=str) + "\n")

    def read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [json.loads(x) for x in lines if x]
