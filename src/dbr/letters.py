"""Removal letters: the fixed core, and the owner's own intro and closing around it.

Letters come from fixed templates, not from a model, so they can never promise, claim or
cite something untrue. The request agent (``dbr.agents.request``) and the web UI's
previews both compose them here, so a preview is the letter a cycle writes.

The letter's legal core is not editable and is never built from the owner's words: the
opener that says what the request rests on (from ``dbr.legal``), the
listing block (page, name, places), the fixed "Please confirm by reply once it is
done." and the signer all come from code. The owner's intro goes after "Hello," and
before the opener; the closing after the fixed sentence and before the signer.

The rules keep the words to a short, plain note that cannot pass for part of the letter's
core or reach anyone: no web addresses or domain names (a letter points at the listing
only, from the listing block), no email addresses (replies go to the household's alias
mailbox, set by the mail headers), no lines that look like a mail header or a
``Label: value`` line of the listing block, no template braces, no control characters,
and no legal claims (``CLAUDE.md``: never cite a law the person lacks or claim a
residency they do not have; the fixed opener already says what the request rests on).
A rule that fails is named, never the text: it may hold personal details.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from dbr.legal import legal_basis
from dbr.models import (
    ActionStatus,
    Broker,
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

_URL = re.compile(r"https?|www\.|://", re.IGNORECASE)
# A bare domain: a label, a dot and a two-or-more-letter ending ("example.test",
# "broker.com"). "e.g." and "a.m." pass: their ending is one letter.
_DOMAIN = re.compile(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\b", re.IGNORECASE)
# A line that looks like a mail header ("Bcc: ...") or a listing line ("- Page: ...").
_HEADER = re.compile(r"^\s*(?:[-*]\s*)?[A-Za-z][A-Za-z-]*:(?:\s|$)")
# Words that would make the owner's text a legal claim. Whole words, any case.
_LEGAL = re.compile(
    r"\b(?:laws?|legal|legally|statutes?|statutory|regulations?|ccpa|cpra|gdpr|"
    r"residents?|residency|attorneys?|lawyers?|courts?|lawsuits?|sue|litigation)\b|§",
    re.IGNORECASE,
)

FIELDS = {"letter_intro": "intro", "letter_closing": "closing"}


@dataclass(frozen=True)
class LetterWording:
    """The owner's intro and closing; None means none (the default letter)."""

    intro: str | None = None
    closing: str | None = None


def normalize(text: str | None) -> str:
    """Line ends made ``\\n``, trailing spaces and blank lines at either end removed."""
    lines = [line.rstrip() for line in (text or "").replace("\r\n", "\n").split("\n")]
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
    if not all(line.isprintable() for line in lines):
        # Also refuses tabs, carriage returns left alone and invisible format characters
        # (bidi controls, zero-width joiners) that could hide text.
        errors.append(f"{field}: printable text only, no control or invisible characters")
    if _URL.search(clean) or _DOMAIN.search(clean):
        errors.append(f"{field}: no web addresses or domain names")
    if "@" in clean:
        errors.append(f"{field}: no email addresses")
    if any(_HEADER.match(line) for line in lines):
        errors.append(f"{field}: no lines that start with a label and a colon (like a mail header)")
    if "{" in clean or "}" in clean:
        errors.append(f"{field}: no curly braces")
    if _LEGAL.search(clean):
        errors.append(
            f"{field}: no legal claims (laws, residency, lawyers or courts); the fixed "
            "opener already says what the request rests on"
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


def compose_body(
    person: PersonProfile,
    match: MatchResult,
    basis: LegalBasis,
    household: Household,
    wording: LetterWording | None = None,
) -> str:
    """The letter. ``wording`` adds the owner's intro and closing, already checked by
    ``dbr.letters``; they are separate paragraphs, so the fixed lines stay whole."""
    places = ", ".join(sorted({f"{a.city}, {a.state}" for a in person.addresses})) or "n/a"
    if person.consent is Consent.GUARDIAN:
        opener = _GUARDIAN_OPENER.format(name=person.full_name)
        signer = _guardian_signer(household)
    else:
        opener, signer = _OPENERS[basis], person.full_name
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


def subject_for(broker: Broker, listing_key: str) -> str:
    # The ref token ties a broker's reply to this request without any name.
    return f"Personal information deletion request ({broker.name}) [ref {listing_key[:10]}]"


def basis_for(household: Household, person: PersonProfile) -> LegalBasis:
    if person.consent is Consent.GUARDIAN:
        # A minor's request goes from the guardian; no law is cited on their behalf.
        return LegalBasis.VOLUNTARY
    return legal_basis(household.residence_state, person)


def _guardian_signer(household: Household) -> str:
    """The household member acting as owner signs for a minor."""
    for m in household.members:
        if m.consent is Consent.SELF:
            return m.full_name
    return "Parent or guardian"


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
