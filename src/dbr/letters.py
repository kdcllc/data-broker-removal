"""Removal letters: the fixed core, and the owner's own intro and closing around it.

Letters come from fixed templates, not from a model, so they can never promise, claim or
cite something untrue. The request agent (``dbr.agents.request``) and the web UI's
previews both compose them here, so a preview is the letter a cycle writes.

The letter's legal core is not editable and is never built from the owner's words: the
opener that says what the request rests on (from ``dbr.legal``), the
listing block (page, name, places), the fixed "Please confirm by reply once it is
done." and the signer all come from code. The owner's intro goes after "Hello," and
before the opener; the closing after the fixed sentence and before the signer.

Registered data brokers (``kind: registered_broker``, most from the state registries in
``dbr/catalog/registry.yaml``) hold data with no people-search page to find first, so a
cycle writes them a registry letter for each person without a found listing
(``registry_requests``, the approach f-ck_data_brokers takes): the same fixed core, with
the details to find the records (name, places) where the listing block would be, and a
stable key per (broker, person) (``registry_key``).

The owner's words go only in letters the owner signs: their own (the household's owner is
its first member with consent ``self``, who also signs for a minor) and those for a
minor in their care. Another adult's letter is signed with that adult's name, so it
keeps the default wording: the owner's words are never put in someone else's mouth.

The rules keep the words to a short, plain note that cannot pass for part of the letter's
core or reach anyone. The text is NFKC-normalised first (so full-width or other look-alike
forms become plain ones, and a no-break space a space), and curly quotes become plain
ones. Then an allowlist: ASCII letters and digits, the accented Latin letters U+00C0 to
U+00FF (but not the signs for times and divide), space, newline and the punctuation
``. , ; : ' " ! ? ( ) -``; nothing else. Within that: no dot or ``@`` between two
letters or digits (a domain, an email address, an IP address or a version number), no
``://`` or ``mailto:``/``data:``-style schemes, no line that starts with a label and a
colon (a mail header, ``Bcc:x``) or that imitates the listing block (``- Page``,
``- Name``, ``- Places``, in any form), and no legal claims: law words (``act``,
``code``, ``section``, ``rights`` ...), US state names in any case and the two-letter
postal codes written in capitals (``CA``, ``VA``), since the fixed opener already says
what the request rests on (``CLAUDE.md``: never cite a law the person lacks or claim a
residency they do not have). A rule that fails is named, never the text: it may hold
personal details.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass

from dbr.legal import legal_basis
from dbr.models import (
    ActionStatus,
    Broker,
    BrokerKind,
    Channel,
    Consent,
    Household,
    LegalBasis,
    MatchResult,
    PersonProfile,
    RemovalAction,
)

MAX_CHARS = 600
MAX_LINES = 8

# Letters a word may hold: ASCII, and the accented Latin letters of U+00C0..U+00FF.
_LETTER = r"A-Za-z0-9À-ÖØ-öø-ÿ"
# Every character the owner's words may hold, after NFKC (see the module docstring).
_ALLOWED = re.compile(rf"[{_LETTER} \n.,;:'\"!?()\-]*")
# Curly quotes, as phones type them, read as the plain ones.
_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})
# A dot or "@" between two letters or digits: "example.test", "a@b", "10.0.0.1",
# "example.c0m", "1798.105".
_JOINED = re.compile(rf"[{_LETTER}][.@][{_LETTER}]")
_SCHEME = re.compile(r"://|\b(?:https?|ftp|file|mailto|data|javascript|tel|sms)\s*:", re.I)
# A line that starts with a label and a colon ("Bcc: x", "Bcc:x", "Reply-To:").
_HEADER = re.compile(rf"^\s*-?\s*[{_LETTER}][{_LETTER}-]*\s*:", re.MULTILINE)
# A line that imitates a line of the listing block ("- Page", "- Page - x", "-Name").
_LISTING = re.compile(r"^\s*-+\s*(?:pages?|names?|places?)\b", re.IGNORECASE | re.MULTILINE)
_STATES = (
    "alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|"
    "georgia|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|"
    "massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|"
    r"new\s+hampshire|new\s+jersey|new\s+mexico|new\s+york|north\s+carolina|"
    r"north\s+dakota|ohio|oklahoma|oregon|pennsylvania|rhode\s+island|south\s+carolina|"
    r"south\s+dakota|tennessee|texas|utah|vermont|virginia|washington|west\s+virginia|"
    r"wisconsin|wyoming|district\s+of\s+columbia"
)
_POSTAL = (
    "AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|"
    "NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC"
)
# Words that would make the owner's text a legal claim. Whole words, any case...
_LEGAL = re.compile(
    r"(?<![" + _LETTER + r"])(?:laws?|legal|legally|statutes?|statutory|regulations?|"
    r"acts?|codes?|sections?|rights?|protected|protections?|privacy\s+law|"
    r"consumer\s+privacy|ccpa|cpra|gdpr|residents?|residency|attorneys?|lawyers?|"
    r"courts?|lawsuits?|sue|litigation|" + _STATES + r")(?![" + _LETTER + r"])",
    re.IGNORECASE,
)
# ... and a state's postal code, only written in capitals ("in" and "me" are words).
_POSTAL_CODE = re.compile(rf"(?<![{_LETTER}])(?:{_POSTAL})(?![{_LETTER}])")

FIELDS = {"letter_intro": "intro", "letter_closing": "closing"}


@dataclass(frozen=True)
class LetterWording:
    """The owner's intro and closing; None means none (the default letter)."""

    intro: str | None = None
    closing: str | None = None


def normalize(text: str | None) -> str:
    """NFKC-normalised (full-width and other compatibility forms made plain, a no-break
    space a space), curly quotes made plain, line ends made ``\n``, trailing spaces and
    blank lines at either end removed."""
    text = unicodedata.normalize("NFKC", text or "").translate(_QUOTES)
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def check_text(field: str, text: str | None) -> tuple[str | None, list[str]]:
    """``text`` normalized, or None when blank (the default), and the rules it breaks.
    Each error names ``field`` and the rule, never the text."""
    clean = normalize(text)
    if not clean:
        return None, []
    errors: list[str] = []
    if len(clean) > MAX_CHARS:
        errors.append(f"{field}: at most {MAX_CHARS} characters")
    lines = clean.split("\n")
    if len(lines) > MAX_LINES:
        errors.append(f"{field}: at most {MAX_LINES} lines")
    if not _ALLOWED.fullmatch(clean):
        # Also refuses tabs, control characters, invisible format characters (bidi
        # controls, zero-width joiners), look-alike letters from other scripts, "@",
        # "/", "_", braces and every other sign.
        errors.append(
            f"{field}: letters, digits, spaces and the punctuation . , ; : ' \" ! ? ( ) - "
            "only (accented Latin letters are fine; no other signs or scripts)"
        )
    if _SCHEME.search(clean) or _JOINED.search(clean):
        errors.append(
            f"{field}: no web addresses, domain names, email addresses or numbers with "
            "dots (no dot or @ between two letters or digits)"
        )
    if _HEADER.search(clean):
        errors.append(f"{field}: no lines that start with a label and a colon (like a mail header)")
    if _LISTING.search(clean):
        errors.append(f"{field}: no lines that look like the listing (- Page, - Name, - Places)")
    if _LEGAL.search(clean) or _POSTAL_CODE.search(clean):
        errors.append(
            f"{field}: no legal claims (laws, acts, codes, rights, residency, states, "
            "lawyers or courts); the fixed opener already says what the request rests on"
        )
    return (None if errors else clean), errors


def check_wording(intro: str | None, closing: str | None) -> tuple[LetterWording, list[str]]:
    """Both fields checked; the wording holds only the fields that passed."""
    good_intro, intro_errors = check_text("letter_intro", intro)
    good_closing, closing_errors = check_text("letter_closing", closing)
    return LetterWording(good_intro, good_closing), intro_errors + closing_errors


# --- the letter -----------------------------------------------------------------------

_OPENERS = {
    LegalBasis.CCPA: (
        "I am a California resident. Under the California Consumer Privacy Act I request "
        "that you delete the personal information you hold about me and stop selling or "
        "sharing it."
    ),
    LegalBasis.STATE_PRIVACY_LAW: (
        "Under the consumer privacy law of my state of residence I request that you "
        "delete the personal information you hold about me and stop selling or sharing it."
    ),
    LegalBasis.VOLUNTARY: (
        "I am asking you to remove my listing and delete the personal information you "
        "hold about me, and to stop selling or sharing it. Thank you for honoring this "
        "request."
    ),
}


def channel_for(broker: Broker) -> tuple[Channel, str | None]:
    """How a request reaches ``broker``, from the catalog only."""
    if broker.privacy_email:
        return Channel.EMAIL, broker.privacy_email
    if broker.opt_out_url:
        return Channel.WEB_FORM, broker.opt_out_url
    return Channel.NONE, None


_GUARDIAN_OPENER = (
    "I am the parent or guardian of {name}, a minor, and I am writing on their behalf. "
    "Please remove their listing, delete the personal information you hold about them, "
    "and stop selling or sharing it."
)


CONFIRM = "Please confirm by reply once it is done."

# Registry letters: a registered broker holds data with no listing page to point at, so
# the request asks it to find the records by name and places. The voluntary and guardian
# openers speak of records, not of a listing; the CCPA and state openers already do.
_REGISTRY_OPENERS = {
    **_OPENERS,
    LegalBasis.VOLUNTARY: (
        "I am asking you to delete the personal information you hold about me, and to stop "
        "selling or sharing it. Thank you for honoring this request."
    ),
}
_GUARDIAN_REGISTRY_OPENER = (
    "I am the parent or guardian of {name}, a minor, and I am writing on their behalf. "
    "Please delete the personal information you hold about them, and stop selling or "
    "sharing it."
)
REGISTRY_BLOCK = "The details to find the records are:"


def _places(person: PersonProfile) -> str:
    return ", ".join(sorted({f"{a.city}, {a.state}" for a in person.addresses})) or "n/a"


def _letter(
    person: PersonProfile,
    basis: LegalBasis,
    household: Household,
    wording: LetterWording | None,
    block: list[str],
    *,
    registry: bool,
) -> str:
    """The fixed core around ``block`` (the listing, or the details to find records),
    with the owner's words only in a letter the owner signs."""
    if person.consent is Consent.GUARDIAN:
        template = _GUARDIAN_REGISTRY_OPENER if registry else _GUARDIAN_OPENER
        opener = template.format(name=person.full_name)
        signer = _guardian_signer(household)
    else:
        opener = (_REGISTRY_OPENERS if registry else _OPENERS)[basis]
        signer = person.full_name
    if not signed_by_owner(household, person):
        # Another adult signs this letter: the owner's words are not put in their mouth.
        wording = None
    wording = wording or LetterWording()
    intro = [wording.intro, ""] if wording.intro else []
    closing = [wording.closing, ""] if wording.closing else []
    return "\n".join(
        [
            "Hello,",
            "",
            *intro,
            opener,
            "",
            *block,
            "",
            CONFIRM,
            "",
            *closing,
            signer,
        ]
    )


def compose_body(
    person: PersonProfile,
    match: MatchResult,
    basis: LegalBasis,
    household: Household,
    wording: LetterWording | None = None,
) -> str:
    """The letter for a found listing. ``wording`` adds the owner's intro and closing,
    already checked by ``check_text``, only to a letter the owner signs
    (``signed_by_owner``); they are separate paragraphs, so the fixed lines stay whole."""
    block = [
        "The listing is:",
        f"- Page: {match.listing.url}",
        f"- Name: {person.full_name}",
        f"- Places: {_places(person)}",
    ]
    return _letter(person, basis, household, wording, block, registry=False)


def compose_registry_body(
    person: PersonProfile,
    basis: LegalBasis,
    household: Household,
    wording: LetterWording | None = None,
) -> str:
    """The letter to a registered broker: no listing page, the name and places to find
    the records by. The same fixed core and wording rules as ``compose_body``."""
    block = [
        REGISTRY_BLOCK,
        f"- Name: {person.full_name}",
        f"- Places: {_places(person)}",
    ]
    return _letter(person, basis, household, wording, block, registry=True)


def subject_for(broker: Broker, listing_key: str) -> str:
    # The ref token ties a broker's reply to this request without any name.
    return f"Personal information deletion request ({broker.name}) [ref {listing_key[:10]}]"


def basis_for(household: Household, person: PersonProfile) -> LegalBasis:
    if person.consent is Consent.GUARDIAN:
        # A minor's request goes from the guardian; no law is cited on their behalf.
        return LegalBasis.VOLUNTARY
    return legal_basis(household.residence_state, person)


def owner_of(household: Household) -> PersonProfile | None:
    """The household's owner: its first member with consent ``self``. The owner signs
    their own letters and those for a minor; None when no member is ``self``."""
    for m in household.members:
        if m.consent is Consent.SELF:
            return m
    return None


def signed_by_owner(household: Household, person: PersonProfile) -> bool:
    """Whether the owner signs ``person``'s letter (theirs, or a minor's), so the
    owner's own words go in it. Another adult's letter keeps the default wording."""
    owner = owner_of(household)
    if owner is None:
        return False
    return person.id == owner.id or person.consent is Consent.GUARDIAN


def _guardian_signer(household: Household) -> str:
    """The household member acting as owner signs for a minor."""
    owner = owner_of(household)
    return owner.full_name if owner is not None else "Parent or guardian"


def compose_request(
    household: Household, broker: Broker, match: MatchResult, wording: LetterWording | None = None
) -> RemovalAction:
    """The removal request for ``match`` at ``broker``: channel and address from the
    catalog only, the legal basis from ``dbr.legal``, the letter from ``compose_body``."""
    person = household.member(match.person_id)
    basis = basis_for(household, person)
    channel, to = channel_for(broker)
    common = {
        "household_id": household.id,
        "person_id": person.id,
        "broker_id": broker.id,
        "listing_key": match.listing.key,
        "channel": channel,
        "legal_basis": basis,
        "to": to,
        "subject": subject_for(broker, match.listing.key),
    }
    if channel is Channel.NONE:
        return RemovalAction(
            **common,
            body="",
            status=ActionStatus.SKIPPED,
            status_reason="no channel in catalog yet",
        )
    return RemovalAction(**common, body=compose_body(person, match, basis, household, wording))


# --- registry letters -----------------------------------------------------------------


def is_registry(broker: Broker) -> bool:
    """Whether ``broker`` gets a request for each person without a found listing (a
    registered data broker holds data with no people-search page)."""
    return broker.kind is BrokerKind.REGISTERED_BROKER


def registry_key(household_id: str, broker_id: str, person_id: str) -> str:
    """The stable key of a registry request for (broker, person): the same every cycle,
    so the evidence log, the outbox's 45-day check and the inbox's ``[ref ...]`` all see
    one request. Ids only, hashed like a listing key."""
    text = f"registry|{household_id}|{broker_id}|{person_id}"
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def registry_skip_reason(broker: Broker, household: Household, disabled: set[str]) -> str | None:
    """Why ``broker`` (a registered broker) gets no letter for this household, or None
    when each person who may be acted for gets one."""
    if broker.id in disabled:
        return "turned off"
    if not broker.covers(household.residence_state):
        return "not your state"
    channel, _ = channel_for(broker)
    if channel is Channel.WEB_FORM:
        return "web form only"
    if channel is Channel.NONE:
        return "no channel"
    return None


def compose_registry_request(
    household: Household,
    broker: Broker,
    person: PersonProfile,
    wording: LetterWording | None = None,
) -> RemovalAction:
    """The request to registered ``broker`` for ``person``: no listing needed. Channel and
    address from the catalog only, the legal basis from ``dbr.legal``."""
    basis = basis_for(household, person)
    channel, to = channel_for(broker)
    key = registry_key(household.id, broker.id, person.id)
    return RemovalAction(
        household_id=household.id,
        person_id=person.id,
        broker_id=broker.id,
        listing_key=key,
        channel=channel,
        legal_basis=basis,
        to=to,
        subject=subject_for(broker, key),
        body=compose_registry_body(person, basis, household, wording),
    )


def registry_requests(
    household: Household,
    brokers: list[Broker],
    disabled: set[str] | frozenset[str] = frozenset(),
    wording: LetterWording | None = None,
) -> list[RemovalAction]:
    """Every registry request a cycle writes: one per person who may be acted for, per
    registered broker that is on for the household, covers its state of residence and
    has a removal email. Broker by broker, so each broker's letters for the family go
    out on the same day. Web-form-only brokers get none until the browser worker exists."""
    people = [m for m in household.members if m.may_act]
    off = set(disabled)
    out: list[RemovalAction] = []
    for broker in brokers:
        if not is_registry(broker) or registry_skip_reason(broker, household, off):
            continue
        for person in people:
            out.append(compose_registry_request(household, broker, person, wording))
    return out
