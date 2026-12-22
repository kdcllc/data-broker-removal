"""Load and save a household (the family's profiles) kept outside the repo.

In Azure the YAML lives on the encrypted data share and is mounted into the job and
the web UI; locally it is a file under the data directory.
``examples/household.example.yaml`` is fictional.
"""

from __future__ import annotations

import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel

from dbr.filemode import restrict
from dbr.models import Address, Household, PersonProfile

MAX_BACKUPS = 20
MAX_BACKUP_AGE = timedelta(days=30)
BACKUP_STAMP = "%Y%m%dT%H%M%S%fZ"


class ProfileError(ValueError):
    pass


def validate_household(raw: Any) -> Household:
    """Check a household mapping: the model's rules plus unique member ids."""
    if not isinstance(raw, dict):
        raise ProfileError("household file must hold a mapping")
    household = Household.model_validate(raw)
    ids = [m.id for m in household.members]
    if len(ids) != len(set(ids)):
        raise ProfileError("each family member needs a unique id")
    return household


def load_household(path: Path) -> Household:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ProfileError(f"household file not found: {path}") from exc
    return validate_household(raw)


def _compact(model: type[BaseModel], data: dict[str, Any]) -> dict[str, Any]:
    """Leave out empty optional fields; a required field is always kept, even empty."""
    out: dict[str, Any] = {}
    for key, value in data.items():
        field = model.model_fields.get(key)
        if value in (None, [], {}) and field is not None and not field.is_required():
            continue
        out[key] = value
    return out


def dump_household(household: Household) -> str:
    """The household as YAML, empty optional fields left out, in the model's field order.

    Required keys (``id``, ``residence_state``, ``members``) are always written."""
    data = _compact(Household, household.model_dump(mode="json"))
    members = []
    for member in data.get("members") or []:
        m = _compact(PersonProfile, member)
        if "addresses" in m:
            m["addresses"] = [_compact(Address, a) for a in m["addresses"]]
        members.append(m)
    data["members"] = members
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)


def _write_atomic(path: Path, text: str, prefix: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=prefix, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        restrict(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _backup_time(path: Path, prefix: str = "household-") -> datetime:
    """When a backup was taken: from its name, else from the file's modification time."""
    stamp = path.stem.removeprefix(prefix)
    try:
        return datetime.strptime(stamp, BACKUP_STAMP).replace(tzinfo=UTC)
    except ValueError:
        return datetime.fromtimestamp(path.stat().st_mtime, UTC)


def _prune_backups(backup_dir: Path, now: datetime, prefix: str = "household-") -> None:
    backups = sorted(backup_dir.glob(f"{prefix}*.yaml"))
    for old in backups[:-MAX_BACKUPS]:
        old.unlink(missing_ok=True)
    for kept in backups[-MAX_BACKUPS:]:
        if now - _backup_time(kept, prefix) > MAX_BACKUP_AGE:
            kept.unlink(missing_ok=True)


def write_with_backup(
    path: Path, text: str, backup_dir: Path, prefix: str, now: datetime
) -> Path | None:
    """Write ``text`` to ``path`` atomically, first copying the previous file, if any, to
    ``backup_dir/<prefix><stamp>.yaml``. The directory is made mode 0700 and the files
    0600, which keeps them owner-only on a local disk; on the Azure Files share (SMB) the
    mount decides every file's mode and these calls protect nothing. Backups with the same
    prefix older than ``MAX_BACKUP_AGE`` are deleted and at most the newest
    ``MAX_BACKUPS`` are kept. Returns the backup's path."""
    backup: Path | None = None
    if path.exists():
        backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        restrict(backup_dir, 0o700)
        backup = backup_dir / f"{prefix}{now.strftime(BACKUP_STAMP)}.yaml"
        _write_atomic(backup, path.read_text(encoding="utf-8"), ".backup-")
        _prune_backups(backup_dir, now, prefix)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(path, text, f".{prefix}")
    return backup


def save_household(
    path: Path, household: Household, backup_dir: Path, *, now: datetime | None = None
) -> Path | None:
    """Write the household atomically (temp file, then ``os.replace``).

    The text to be written is loaded and checked again first, so a write can never leave
    a file that ``load_household`` refuses (a household needs at least one member). The
    previous file, if any, is first copied to ``backup_dir`` (inside the data directory,
    never the repo, mode 0700); backups older than ``MAX_BACKUP_AGE`` are deleted and at
    most the newest ``MAX_BACKUPS`` are kept. Returns the backup's path."""
    text = dump_household(household)
    checked = validate_household(yaml.safe_load(text))
    if not checked.members:
        raise ProfileError("a household needs at least one member")
    return write_with_backup(path, text, backup_dir, "household-", now or datetime.now(UTC))
