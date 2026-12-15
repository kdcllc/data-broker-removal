"""The lock file shared by the settings file and the inbox state (dbr.locks)."""

from __future__ import annotations

import os
import time

import pytest

from dbr.locks import LockHeld, exclusive


def test_held_then_removed_also_when_the_block_raises(tmp_path):
    lock = tmp_path / "state" / "x.lock"
    with exclusive(lock):
        assert lock.exists()
        with pytest.raises(LockHeld), exclusive(lock, wait=0):
            pass
    assert not lock.exists()
    with pytest.raises(ValueError), exclusive(lock):
        raise ValueError("step failed")
    assert not lock.exists()


def test_a_lock_older_than_the_stale_limit_is_taken_over(tmp_path):
    lock = tmp_path / "x.lock"
    lock.write_text("left behind")
    os.utime(lock, (time.time() - 61, time.time() - 61))
    with exclusive(lock, wait=0):
        assert lock.read_text() != "left behind"
    assert not lock.exists()


def test_a_long_holder_keeps_its_lock_fresh(tmp_path):
    lock = tmp_path / "x.lock"
    with exclusive(lock, stale=0.4, keep_fresh=True):
        time.sleep(1.0)  # longer than the stale limit
        with pytest.raises(LockHeld), exclusive(lock, wait=0, stale=0.4):
            pass
    assert not lock.exists()


def test_a_lock_taken_over_is_not_removed_by_its_old_holder(tmp_path):
    lock = tmp_path / "x.lock"
    with exclusive(lock):
        lock.write_text("someone else's")  # as if taken over meanwhile
    assert lock.read_text() == "someone else's"
