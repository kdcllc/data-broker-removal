"""The broker catalog shipped with the package.

Entries hold public facts only (name, domain, kind, known hurdles). Contact channels are
filled from the broker's own privacy page by a later import step; an entry with no
channel is recorded and skipped, never guessed.
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path

import yaml

from dbr.models import Broker


def load_catalog(path: Path | None = None) -> list[Broker]:
    if path is None:
        text = resources.files("dbr.catalog").joinpath("brokers.yaml").read_text("utf-8")
    else:
        text = path.read_text("utf-8")
    raw = yaml.safe_load(text) or {}
    brokers = [Broker.model_validate(b) for b in raw.get("brokers", [])]
    ids = [b.id for b in brokers]
    if len(ids) != len(set(ids)):
        raise ValueError("broker ids must be unique")
    return brokers
