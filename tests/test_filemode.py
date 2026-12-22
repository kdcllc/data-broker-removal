"""Writes on the Azure Files share: the mount owns every file, so chmod is refused.

On SMB the container's user is not the files' owner and os.chmod / os.fchmod raise
PermissionError. Every writer must still write (the mode protects nothing there); any
other error must still surface.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from dbr import filemode
from dbr.household_settings import load_settings, settings_path, update_settings
from dbr.ledger import Ledger
from dbr.models import LetterKind, direct_key
from dbr.sightings import SightingStore, sightings_path

HID = "fam"
NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


@pytest.fixture
def smb(monkeypatch):
    """chmod and fchmod refused, as on the share; counts the refusals."""
    calls: list[str] = []

    def refuse(*_args, **_kwargs):
        calls.append("refused")
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "chmod", refuse)
    monkeypatch.setattr(os, "fchmod", refuse)
    return calls


def test_the_settings_file_is_written_when_chmod_is_refused(tmp_path, smb):
    # The web UI's Sightings switch: a first write, then a second (with a backup).
    for on in (True, False):
        update_settings(
            tmp_path,
            HID,
            lambda s, on=on: s.model_copy(update={"search_requested": on}),
            now=NOW,
        )
        assert load_settings(tmp_path, HID).search_requested is on
    assert settings_path(tmp_path, HID).exists()
    assert list((tmp_path / "backups").glob("settings-*.yaml"))
    assert smb  # the refusals happened and were ignored
    assert not list(settings_path(tmp_path, HID).parent.glob("*.tmp"))


def test_the_sightings_store_writes_when_chmod_is_refused(tmp_path, smb):
    store = SightingStore(tmp_path, HID)
    assert store.claim("ada", NOW) is True
    assert sightings_path(tmp_path, HID).exists()
    assert store.load().people[0].person_id == "ada"
    assert smb


def test_the_ledger_writes_when_chmod_is_refused(tmp_path, smb):
    key = direct_key(HID, "ada", "spokeo")
    Ledger(tmp_path, HID).queue(LetterKind.DIRECT, "ada", "spokeo", key, None, NOW)
    assert Ledger(tmp_path, HID).thread(key) is not None
    assert smb


def test_other_errors_still_surface(monkeypatch, tmp_path):
    def missing(*_args, **_kwargs):
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(os, "chmod", missing)
    with pytest.raises(FileNotFoundError):
        filemode.restrict(tmp_path / "x", 0o600)
    monkeypatch.setattr(os, "fchmod", missing)
    with pytest.raises(FileNotFoundError):
        filemode.restrict_fd(0, 0o600)


def test_the_mode_is_still_set_where_the_filesystem_allows_it(tmp_path):
    path = tmp_path / "f"
    path.write_text("x")
    filemode.restrict(path, 0o600)
    assert (path.stat().st_mode & 0o777) == 0o600
    fd = os.open(path, os.O_RDONLY)
    try:
        filemode.restrict_fd(fd, 0o640)
    finally:
        os.close(fd)
    assert (Path(path).stat().st_mode & 0o777) == 0o640
