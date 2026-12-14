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
