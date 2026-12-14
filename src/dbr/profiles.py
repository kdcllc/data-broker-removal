"""Load a household (the family's profiles) from a file kept outside the repo.

In Azure the same YAML is stored as a Key Vault secret and mounted into the job; locally
it is a file under the data directory. ``examples/household.example.yaml`` is fictional.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from dbr.models import Household


class ProfileError(ValueError):
    pass


def load_household(path: Path) -> Household:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ProfileError(f"household file not found: {path}") from exc
    if not isinstance(raw, dict):
        raise ProfileError("household file must hold a mapping")
    household = Household.model_validate(raw)
    ids = [m.id for m in household.members]
    if len(ids) != len(set(ids)):
        raise ProfileError("each family member needs a unique id")
    return household
