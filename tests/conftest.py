from __future__ import annotations

from pathlib import Path

import pytest

from dbr.catalog import load_catalog
from dbr.models import Broker, Household
from dbr.profiles import load_household

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
EXAMPLE = ROOT / "examples" / "household.example.yaml"
NAMES = ["Avery", "Jordan", "Riley", "Springfield", "555-0100", "avery@example.test"]


@pytest.fixture
def household() -> Household:
    return load_household(EXAMPLE)


@pytest.fixture
def brokers() -> list[Broker]:
    return load_catalog(FIXTURES / "catalog.yaml")


def household_switch_on(data_dir: Path, household_id: str = "example-family") -> None:
    """Turn the household's key of the send gate on in its settings file (the Azure key is
    DBR_SENDING_ENABLED). Both keys must be on for anything to go out."""
    from datetime import UTC, datetime

    from dbr.household_settings import update_settings

    at = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    update_settings(
        data_dir,
        household_id,
        lambda s: s.model_copy(
            update={
                "sending_requested": True,
                "sending_requested_at": at,
                "sending_requested_by": "owner",
            }
        ),
        now=at,
    )
