"""Removal letters: the fixed core, and the owner's own intro and closing around it.

Letters come from fixed templates, not from a model, so they can never promise, claim or
cite something untrue. The request agent (``dbr.agents.request``) and the web UI's
previews both compose them here, so a preview is the letter a cycle writes.

The letter's legal core is not editable and is never built from the owner's words: the
opener that says what the request rests on (from ``dbr.legal``), the
listing block (page, name, places), the fixed "Please confirm by reply once it is
done." and the signer all come from code. The owner's intro goes after "Hello," and
before the opener; the closing after the fixed sentence and before the signer.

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

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from dbr.legal import StateLaw, legal_basis, state_law
from dbr.models import (
    ActionStatus,
    Broker,
    Channel,
    Consent,
    Household,
    LegalBasis,
    LetterKind,
    MatchResult,
    PersonProfile,
    RemovalAction,
    direct_key,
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
    ),  # fallback only: a letter that cites a state law names it (``_state_opener``)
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


def compose_body(
    person: PersonProfile,
    match: MatchResult,
    basis: LegalBasis,
    household: Household,
    wording: LetterWording | None = None,
) -> str:
    """The letter. ``wording`` adds the owner's intro and closing, already checked by
    ``check_text``, only to a letter the owner signs (``signed_by_owner``); they are
    separate paragraphs, so the fixed lines stay whole."""
    places = ", ".join(sorted({f"{a.city}, {a.state}" for a in person.addresses})) or "n/a"
    if person.consent is Consent.GUARDIAN:
        opener = _GUARDIAN_OPENER.format(name=person.full_name)
        signer = _guardian_signer(household)
    else:
        opener, signer = _opener(basis, household, person), person.full_name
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
            "The listing is:",
            f"- Page: {match.listing.url}",
            f"- Name: {person.full_name}",
            f"- Places: {places}",
            "",
            CONFIRM,
            "",
            *closing,
            signer,
        ]
    )


STATE_NAMES = {
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "IA": "Iowa", "IN": "Indiana", "KY": "Kentucky", "MD": "Maryland", "MN": "Minnesota",
    "MT": "Montana", "NE": "Nebraska", "NH": "New Hampshire", "NJ": "New Jersey",
    "OR": "Oregon", "RI": "Rhode Island", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VA": "Virginia",
}  # fmt: skip


def _state_opener(law: StateLaw) -> str:
    return (
        f"I am a resident of {STATE_NAMES.get(law.state, law.state)}. Under {law.name} I "
        "request that you delete the personal information you hold about me and stop "
        "selling or sharing it."
    )


def _opener(basis: LegalBasis, household: Household, person: PersonProfile) -> str:
    """The opener for ``basis``: a state law's names the act and the state."""
    if basis is LegalBasis.STATE_PRIVACY_LAW:
        law = state_law(household.residence_state, person)
        return _state_opener(law) if law is not None else _OPENERS[LegalBasis.VOLUNTARY]
    return _OPENERS[basis]


def law_state_for(household: Household, person: PersonProfile) -> str | None:
    """The state whose law a first letter for ``person`` cites; None for a voluntary one."""
    law = state_law(household.residence_state, person)
    return law.state if law is not None else None


def date_text(at: datetime) -> str:
    """A date as "16 December 2026", in UTC."""
    d = at.astimezone(UTC)
    return f"{d.day} {d:%B %Y}"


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
        "letter": LetterKind.LISTING,
        "listing_url": match.listing.url,
        "law_state": law_state_for(household, person),
    }
    if channel is Channel.NONE:
        return RemovalAction(
            **common,
            body="",
            status=ActionStatus.SKIPPED,
            status_reason="no channel in catalog yet",
        )
    return RemovalAction(**common, body=compose_body(person, match, basis, household, wording))


# --- the direct letter ----------------------------------------------------------------


_DIRECT_VOLUNTARY_OPENER = (
    "I am asking you to delete any personal information you hold about me, and not to "
    "sell or share it. Thank you for honoring this request."
)


def compose_direct(
    household: Household, broker: Broker, person_id: str, wording: LetterWording | None = None
) -> RemovalAction:
    """A first letter that names no listing: it covers any record matching the person's
    name and places (city and state only). ValueError for a guardian's person or one with
    no consent: only an adult who agreed gets a direct letter."""
    person = household.member(person_id)
    if person.consent not in (Consent.SELF, Consent.AGREED):
        raise ValueError("a direct letter goes only for an adult with consent self or agreed")
    basis = basis_for(household, person)
    channel, to = channel_for(broker)
    key = direct_key(household.id, person.id, broker.id)
    common = {
        "household_id": household.id,
        "person_id": person.id,
        "broker_id": broker.id,
        "listing_key": key,
        "channel": channel,
        "legal_basis": basis,
        "to": to,
        "subject": subject_for(broker, key),
        "letter": LetterKind.DIRECT,
        "law_state": law_state_for(household, person),
    }
    if channel is Channel.NONE:
        return RemovalAction(
            **common,
            body="",
            status=ActionStatus.SKIPPED,
            status_reason="no channel in catalog yet",
        )
    if not signed_by_owner(household, person):
        wording = None
    wording = wording or LetterWording()
    places = ", ".join(sorted({f"{a.city}, {a.state}" for a in person.addresses})) or "n/a"
    intro = [wording.intro, ""] if wording.intro else []
    closing = [wording.closing, ""] if wording.closing else []
    body = "\n".join(
        [
            "Hello,",
            "",
            *intro,
            _DIRECT_VOLUNTARY_OPENER
            if basis is LegalBasis.VOLUNTARY
            else _opener(basis, household, person),
            "",
            "This request covers any record you hold that matches this name and these places:",
            f"- Name: {person.full_name}",
            f"- Places: {places}",
            "",
            "Please delete any such record and do not sell or share it. Please do not let "
            "this affect anyone else who has the same name. If nothing you hold matches, "
            "please tell me so.",
            "",
            CONFIRM,
            "",
            *closing,
            person.full_name,
        ]
    )
    return RemovalAction(**common, body=body)


# --- follow-up letters ----------------------------------------------------------------

FOLLOWUP_KINDS = (
    LetterKind.REMINDER,
    LetterKind.ANSWER_ID,
    LetterKind.ANSWER_FORM,
    LetterKind.ANSWER_DETAILS,
    LetterKind.ANSWER_REFUSED,
    LetterKind.FINAL_NOTICE,
    LetterKind.RELISTED,
)
FINAL_NOTICE_DAYS = 14


@dataclass(frozen=True)
class ThreadFacts:
    """Plain values of a thread a follow-up needs (no ledger import): the thread's request
    key, the date of its first letter, the state whose law it cited (None: voluntary) and
    the listing's page while the thread is open (None: refer to date and ref only)."""

    person_id: str
    key: str
    first_sent_at: datetime
    law_state: str | None = None
    listing_url: str | None = None


def followup_law(
    household: Household, person: PersonProfile, facts: ThreadFacts
) -> StateLaw | None:
    """The law a follow-up may cite: only the one the thread cited, and only while it
    still applies to the person."""
    law = state_law(household.residence_state, person)
    if law is None or facts.law_state != law.state:
        return None
    return law


def compose_followup(
    kind: LetterKind,
    household: Household,
    broker: Broker,
    facts: ThreadFacts,
    now: datetime,
) -> RemovalAction:
    """A follow-up on a thread: "Re: " and the first letter's subject (same ref), a fixed
    text per kind, no owner wording, no personal detail the first letter lacked.
    ValueError for a first-letter kind, a person who may not be acted for, or a final
    notice where no law applies."""
    if kind not in FOLLOWUP_KINDS:
        raise ValueError(f"{kind} is not a follow-up")
    person = household.member(facts.person_id)
    if not person.may_act:
        raise ValueError("no consent: no letter goes for this person")
    law = followup_law(household, person, facts)
    if kind is LetterKind.FINAL_NOTICE and law is None:
        raise ValueError("a final notice needs a law that applies")
    guardian = person.consent is Consent.GUARDIAN
    channel, to = channel_for(broker)
    subject = "Re: " + subject_for(broker, facts.key)
    if channel is Channel.NONE:
        return RemovalAction(
            household_id=household.id,
            person_id=person.id,
            broker_id=broker.id,
            listing_key=facts.key,
            channel=channel,
            legal_basis=LegalBasis.VOLUNTARY if law is None else basis_for(household, person),
            subject=subject,
            body="",
            status=ActionStatus.SKIPPED,
            status_reason="no channel in catalog yet",
            letter=kind,
            listing_url=facts.listing_url,
            law_state=law.state if law else None,
        )
    their = "their" if guardian else "my"
    ref = facts.key[:10]
    first = date_text(facts.first_sent_at)
    page = ["", "The page is:", f"- Page: {facts.listing_url}"] if facts.listing_url else []
    refer = f"On {first} I sent you a request for removal (ref {ref})."
    basis = [f"The request rests on {law.name}."] if law else []
    lines: list[str]
    if kind is LetterKind.REMINDER:
        lines = [refer, *page, "", "I have not received a confirmation that it is done."]
        if law:
            lines += [
                f"{law.name[0].upper()}{law.name[1:]} sets {law.response_days} days for a reply."
            ]
        lines += ["Please confirm by reply once it is done."]
    elif kind is LetterKind.ANSWER_ID:
        lines = [
            "Thank you for your reply.",
            "",
            f"I decline to send identity documents. Please handle the request of "
            f"{first} (ref {ref}) without them.",
            *basis,
            CONFIRM,
        ]
    elif kind is LetterKind.ANSWER_FORM:
        lines = [
            "Thank you for your reply.",
            "",
            f"Please handle the request of {first} (ref {ref}) by email, from this "
            "message, rather than through a form or portal.",
            *basis,
            CONFIRM,
        ]
    elif kind is LetterKind.ANSWER_DETAILS:
        lines = [
            "Thank you for your reply.",
            "",
            f"I have nothing further to add to the request of {first} (ref {ref}). "
            "Please proceed with it as written.",
            *basis,
            CONFIRM,
        ]
    elif kind is LetterKind.ANSWER_REFUSED:
        lines = [
            "Thank you for your reply.",
            "",
            f"Regarding the request of {first} (ref {ref}): I ask that you at least stop "
            f"publishing and selling {their} information, or state the reason you cannot.",
            *basis,
        ]
    elif kind is LetterKind.FINAL_NOTICE:
        assert law is not None
        deadline = date_text(now + timedelta(days=FINAL_NOTICE_DAYS))
        lines = [
            refer,
            *page,
            "",
            f"I have not received a reply that settles it. The request rests on {law.name}.",
            f"If I do not receive a reply within {FINAL_NOTICE_DAYS} days of this letter "
            f"(by {deadline}), I may file a complaint with {law.regulator}.",
        ]
    else:  # RELISTED
        lines = [
            f"Regarding the request of {first} (ref {ref}): {their} information appears "
            "on your site.",
            *page,
            "",
            "Please remove it and stop selling or sharing it.",
            *basis,
            CONFIRM,
        ]
    if guardian:
        head = [
            f"I am the parent or guardian of {person.full_name}, a minor, and I am "
            "writing on their behalf.",
            "",
        ]
        signer = _guardian_signer(household)
    else:
        head, signer = [], person.full_name
    body = "\n".join(["Hello,", "", *head, *lines, "", signer])
    return RemovalAction(
        household_id=household.id,
        person_id=person.id,
        broker_id=broker.id,
        listing_key=facts.key,
        channel=channel,
        legal_basis=(
            LegalBasis.VOLUNTARY
            if law is None
            else (LegalBasis.CCPA if law.state == "CA" else LegalBasis.STATE_PRIVACY_LAW)
        ),
        to=to,
        subject=subject,
        body=body,
        letter=kind,
        listing_url=facts.listing_url,
        law_state=law.state if law else None,
    )
