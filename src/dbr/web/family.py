"""Family member forms: parse a posted form into a profile and check it with the models.

Error messages name the field and the rule, never the value typed in.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from dbr.models import Consent, Household, PersonProfile
from dbr.profiles import ProfileError, validate_household

LIST_FIELDS = ("other_names", "phones", "emails", "relatives")
MAX_LINES = 20
MAX_LENGTH = 200
CONSENT_CHOICES = [str(c) for c in Consent]
LAST_MEMBER = "A household needs at least one member; add another first."
# The 50 states, DC and the inhabited territories (USPS codes).
US_STATE_CODES = frozenset(
    [
        "AL",
        "AK",
        "AZ",
        "AR",
        "CA",
        "CO",
        "CT",
        "DE",
        "FL",
        "GA",
        "HI",
        "ID",
        "IL",
        "IN",
        "IA",
        "KS",
        "KY",
        "LA",
        "ME",
        "MD",
        "MA",
        "MI",
        "MN",
        "MS",
        "MO",
        "MT",
        "NE",
        "NV",
        "NH",
        "NJ",
        "NM",
        "NY",
        "NC",
        "ND",
        "OH",
        "OK",
        "OR",
        "PA",
        "RI",
        "SC",
        "SD",
        "TN",
        "TX",
        "UT",
        "VT",
        "VA",
        "WA",
        "WV",
        "WI",
        "WY",
        "DC",
        "AS",
        "GU",
        "MP",
        "PR",
        "VI",
    ]
)


def file_version(path: Path) -> str:
    """A short hash of the household file, so a form posted after the file changed is
    refused instead of overwriting someone else's edit."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except FileNotFoundError:
        return "none"


@dataclass
class MemberForm:
    """The form's text, as typed, for showing the form again."""

    id: str = ""
    full_name: str = ""
    other_names: str = ""
    birth_year: str = ""
    addresses: str = ""
    phones: str = ""
    emails: str = ""
    relatives: str = ""
    consent: str = str(Consent.NONE)
    errors: list[str] = field(default_factory=list)

    @classmethod
    def from_member(cls, m: PersonProfile) -> MemberForm:
        return cls(
            id=m.id,
            full_name=m.full_name,
            other_names="\n".join(m.other_names),
            birth_year="" if m.birth_year is None else str(m.birth_year),
            addresses="\n".join(f"{a.city}, {a.state}" for a in m.addresses),
            phones="\n".join(m.phones),
            emails="\n".join(m.emails),
            relatives="\n".join(m.relatives),
            consent=str(m.consent),
        )

    @classmethod
    def from_post(cls, form: Any, *, person_id: str | None = None) -> MemberForm:
        def text(name: str) -> str:
            value = form.get(name)
            return value if isinstance(value, str) else ""

        return cls(
            id=person_id if person_id is not None else text("id").strip(),
            full_name=text("full_name").strip(),
            other_names=text("other_names"),
            birth_year=text("birth_year").strip(),
            addresses=text("addresses"),
            phones=text("phones"),
            emails=text("emails"),
            relatives=text("relatives"),
            consent=text("consent").strip(),
        )


def _lines(value: str, name: str, errors: list[str]) -> list[str]:
    lines = [x.strip() for x in value.replace("\r", "\n").split("\n") if x.strip()]
    if len(lines) > MAX_LINES:
        errors.append(f"{name}: at most {MAX_LINES} lines")
    if any(len(x) > MAX_LENGTH for x in lines):
        errors.append(f"{name}: each line at most {MAX_LENGTH} characters")
    return lines[:MAX_LINES]


def _member_data(form: MemberForm, existing: PersonProfile | None) -> tuple[dict, list[str]]:
    errors: list[str] = []
    data: dict[str, Any] = {"id": form.id, "full_name": form.full_name}
    if not form.full_name.strip():
        errors.append("full_name: required")
    elif len(form.full_name) > MAX_LENGTH:
        errors.append(f"full_name: at most {MAX_LENGTH} characters")
    for name in LIST_FIELDS:
        data[name] = _lines(getattr(form, name), name, errors)
    if form.birth_year:
        if not (form.birth_year.isascii() and form.birth_year.isdigit()):
            errors.append("birth_year: a year like 1980, or empty")
        else:
            data["birth_year"] = int(form.birth_year)
    # Keep a street or postal code already in the file for the same city and state:
    # the form edits cities and states only.
    kept = {(a.city.lower(), a.state): a for a in (existing.addresses if existing else [])}
    addresses = []
    for line in _lines(form.addresses, "addresses", errors):
        city, sep, state = line.rpartition(",")
        city, state = city.strip(), state.strip().upper()
        if not sep or not city:
            errors.append("addresses: one per line, as City, ST")
            continue
        if state not in US_STATE_CODES:
            errors.append("addresses: the state must be a US state, DC or territory code, like NC")
            continue
        old = kept.get((city.lower(), state))
        address: dict[str, Any] = {"city": city, "state": state}
        if old is not None:
            address.update(street=old.street, postal_code=old.postal_code)
        addresses.append(address)
    data["addresses"] = addresses
    if form.consent not in CONSENT_CHOICES:
        errors.append("consent: choose one of " + ", ".join(CONSENT_CHOICES))
    data["consent"] = form.consent
    return data, errors


def _validation_messages(exc: ValidationError) -> list[str]:
    out = []
    for err in exc.errors():
        loc = [str(x) for x in err["loc"]]
        # members.<i>.<field>[.<j>...] -> the field's name; never the input value.
        where = loc[2] if len(loc) > 2 and loc[0] == "members" else ".".join(loc)
        out.append(f"{where}: {err['msg']}")
    return sorted(set(out))


def apply_member(
    household: Household, form: MemberForm, *, replace: str | None = None
) -> tuple[Household | None, list[str]]:
    """The household with this member added (or replacing ``replace``), checked by the
    models and the loader's rules. Returns (household, []) or (None, errors)."""
    existing = None
    if replace is not None:
        existing = next((m for m in household.members if m.id == replace), None)
    data, errors = _member_data(form, existing)
    if errors:
        return None, errors
    members: list[Any] = []
    replaced = False
    for m in household.members:
        if m.id == replace:
            members.append(data)
            replaced = True
        else:
            members.append(m.model_dump(mode="json"))
    if not replaced:
        if any(m.id == form.id for m in household.members):
            return None, ["id: another family member already has this id"]
        members.append(data)
    raw = household.model_dump(mode="json")
    raw["members"] = members
    try:
        return validate_household(raw), []
    except ValidationError as exc:
        return None, _validation_messages(exc)
    except ProfileError as exc:
        return None, [str(exc)]


def remove_member(household: Household, person_id: str) -> Household:
    """The household without this member. The UI keeps at least one member: it refuses
    to remove the last one here, though the model itself does not require it."""
    if len(household.members) <= 1:
        raise ProfileError(LAST_MEMBER)
    raw = household.model_dump(mode="json")
    raw["members"] = [m for m in raw["members"] if m["id"] != person_id]
    return validate_household(raw)


# One plain address: ASCII, no spaces, quotes, angle brackets, commas or line breaks, so
# it can go into a From or Reply-To header as it is.
_ADDRESS = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}"
    r"@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+"
)
MAX_ADDRESS = 254


def plain_address(value: str) -> bool:
    """Whether ``value`` is one plain email address, like removals@example.test."""
    return len(value) <= MAX_ADDRESS and _ADDRESS.fullmatch(value) is not None


@dataclass
class HouseholdForm:
    """The household settings form: state of residence and reply address, as typed."""

    residence_state: str = ""
    contact_email: str = ""
    errors: list[str] = field(default_factory=list)

    @classmethod
    def from_household(cls, household: Household) -> HouseholdForm:
        return cls(
            residence_state=household.residence_state,
            contact_email=household.contact_email or "",
        )

    @classmethod
    def from_post(cls, form: Any) -> HouseholdForm:
        def text(name: str) -> str:
            value = form.get(name)
            return value if isinstance(value, str) else ""

        return cls(
            residence_state=text("residence_state").strip().upper(),
            contact_email=text("contact_email").strip(),
        )


def apply_household(
    household: Household, form: HouseholdForm
) -> tuple[Household | None, list[str]]:
    """The household with this state of residence and reply address, checked by the
    models and the loader's rules. An empty reply address clears it. The id and the
    members are kept as they are. Returns (household, []) or (None, errors)."""
    errors: list[str] = []
    if form.residence_state not in US_STATE_CODES:
        errors.append(
            "residence_state: the state must be a US state, DC or territory code, like NC"
        )
    if form.contact_email and not plain_address(form.contact_email):
        errors.append("contact_email: one plain email address, like removals@example.test")
    if errors:
        return None, errors
    raw = household.model_dump(mode="json")
    raw["residence_state"] = form.residence_state
    raw["contact_email"] = form.contact_email or None
    try:
        return validate_household(raw), []
    except ValidationError as exc:
        return None, _validation_messages(exc)
    except ProfileError as exc:
        return None, [str(exc)]
