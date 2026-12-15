"""Letter wording: the owner's intro and closing go around a fixed legal core that no
input can remove or change. Fictional people only."""

from __future__ import annotations

import pytest

from dbr.agents.request import RequestAgent
from dbr.letters import (
    CONFIRM,
    MAX_CHARS,
    MAX_LINES,
    LetterWording,
    check_text,
    check_wording,
    compose_body,
)
from dbr.models import Address, Consent, LegalBasis

from .test_request import match_for

INTRO = "I hope this finds you well.\nThank you for your help with this."
CLOSING = "With thanks,\nand best wishes."


def _letter(household, person_id, brokers, wording):
    spokeo = next(b for b in brokers if b.id == "spokeo")
    return RequestAgent(wording).compose(
        household, spokeo, match_for(household, person_id, "spokeo")
    )


def _core(body: str) -> list[str]:
    """The fixed lines: everything but the owner's two paragraphs."""
    return body.split("\n")


def test_no_wording_gives_the_default_letter(household, brokers):
    plain = _letter(household, "parent-1", brokers, None).body
    assert plain == _letter(household, "parent-1", brokers, LetterWording()).body
    assert plain.startswith("Hello,\n\nI am asking you to remove my listing")
    assert plain.endswith(f"{CONFIRM}\n\nAvery Example")


def test_intro_and_closing_go_around_the_fixed_core(household, brokers):
    plain = _letter(household, "parent-1", brokers, None).body
    body = _letter(household, "parent-1", brokers, LetterWording(INTRO, CLOSING)).body
    assert body.startswith(f"Hello,\n\n{INTRO}\n\nI am asking you to remove my listing")
    assert body.endswith(f"{CONFIRM}\n\n{CLOSING}\n\nAvery Example")
    # Take the owner's paragraphs out and the default letter is left, line for line.
    stripped = body.replace(f"{INTRO}\n\n", "").replace(f"{CLOSING}\n\n", "")
    assert stripped == plain


def test_a_california_letter_keeps_its_opener_with_own_words(household, brokers):
    ca = household.model_copy(
        update={
            "residence_state": "CA",
            "members": [
                household.member("parent-1").model_copy(
                    update={"addresses": [Address(city="Fresno", state="CA")]}
                )
            ],
        }
    )
    a = _letter(ca, "parent-1", brokers, LetterWording(INTRO, CLOSING))
    assert a.legal_basis is LegalBasis.CCPA
    lines = a.body.split("\n")
    opener = lines.index(next(x for x in lines if "California Consumer Privacy Act" in x))
    assert lines[opener - 2 : opener] == [INTRO.split("\n")[-1], ""]
    assert "- Page: https://example.test/listing/1" in lines
    assert "- Name: Avery Example" in lines and "- Places: Fresno, CA" in lines


def test_guardian_letters_keep_the_guardian_opener_and_signer(household, brokers):
    minor = household.member("child-1").model_copy(update={"consent": Consent.GUARDIAN})
    h = household.model_copy(update={"members": [household.member("parent-1"), minor]})
    a = _letter(h, "child-1", brokers, LetterWording(INTRO, CLOSING))
    assert a.legal_basis is LegalBasis.VOLUNTARY
    assert "I am the parent or guardian of Riley Example, a minor" in a.body
    assert a.body.endswith(f"{CONFIRM}\n\n{CLOSING}\n\nAvery Example")
    assert "- Name: Riley Example" in a.body


ALLOWED = "letters, digits, spaces and the punctuation"
ADDRESS = "no web addresses, domain names, email addresses or numbers with dots"
HEADER = "no lines that start with a label and a colon"
LISTING = "no lines that look like the listing"
LEGAL = "no legal claims"


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("x" * (MAX_CHARS + 1), f"at most {MAX_CHARS} characters"),
        ("\n".join(["line"] * (MAX_LINES + 1)), f"at most {MAX_LINES} lines"),
        ("tab\there", ALLOWED),
        ("bell\x07", ALLOWED),
        ("hidden\u202eright-to-left", ALLOWED),
        ("zero\u200bwidth", ALLOWED),
        ("{name}", ALLOWED),
        ("§ 1798", ALLOWED),
        ("price 5×3", ALLOWED),
        ("see http://example.test", ADDRESS),
        ("ftp://host", ADDRESS),
        ("go to www.example", ADDRESS),
        ("visit broker.com today", ADDRESS),
        ("visit sub.example.test", ADDRESS),
        ("write to me at someone@home", ALLOWED),
        ("me@x", ADDRESS),
        ("Bcc: someone", HEADER),
        ("Thanks\nReply-To: someone", HEADER),
        ("- Page: another page", HEADER),
        ("Name: someone else", HEADER),
        ("under the law", LEGAL),
        ("I am a California resident", LEGAL),
        ("per the CCPA", LEGAL),
        ("my lawyer will follow up", LEGAL),
        # The bypasses an independent review found in the earlier blocklist.
        ("I live in California and am protected by the Consumer Privacy Act.", LEGAL),
        ("Virginia Consumer Data Protection Act", LEGAL),
        ("Civil Code 1798.105", LEGAL),
        ("Civil Code 1798.105", ADDRESS),
        ("bröker.com", ADDRESS),
        ("example.c\u043em", ALLOWED),  # a Cyrillic o
        ("example\uff0ecom", ADDRESS),  # a full-width full stop, made "." by NFKC
        ("example\u3002com", ALLOWED),  # an ideographic full stop
        ("user\uff20example.test", ADDRESS),  # a full-width @, made "@" by NFKC
        ("10.0.0.1/x", ALLOWED),
        ("10.0.0.1/x", ADDRESS),
        ("example.c0m", ADDRESS),
        ("example_.com", ALLOWED),
        ("mailto:x", ADDRESS),
        ("data:text", ADDRESS),
        ("Bcc\uff1ax", HEADER),  # a full-width colon, made ":" by NFKC
        ("- Page - x", LISTING),
        ("-Name", LISTING),
        ("- places", LISTING),
        ("We live in NC.", LEGAL),
        ("Sent from VA", LEGAL),
        ("I know my rights", LEGAL),
        ("This is protected information", LEGAL),
        ("under section 5", LEGAL),
        ("a new york address", LEGAL),
    ],
)
def test_each_rule_is_named_and_the_text_is_never_echoed(text, rule):
    clean, errors = check_text("letter_intro", text)
    assert clean is None
    assert any(e.startswith("letter_intro: ") and rule in e for e in errors), errors
    for e in errors:
        assert text not in e


@pytest.mark.parametrize(
    "text",
    [
        "Thank you for your help.",
        "Please remove my information promptly.",
        "Merci, Hélène",
        "Many thanks for your time.\n\nKind regards,",
        "Note this: it matters.",  # a colon mid-line is fine
        'Café crème, naïve - (thanks!) "quoted"; ok?',
        "I'm in no hurry, but me and mine would be grateful.",  # "in", "me": words
        "By 5 pm would be great...",
    ],
)
def test_ordinary_text_passes(text):
    clean, errors = check_text("letter_closing", text)
    assert errors == [] and clean == text


def test_curly_quotes_and_no_break_spaces_become_plain():
    clean, errors = check_text("letter_closing", "I\u2019m \u201cgrateful\u201d.\u00a0Thanks.")
    assert errors == [] and clean == 'I\'m "grateful". Thanks.'


def test_blank_means_the_default_and_text_is_normalized():
    assert check_text("letter_intro", "   \r\n  \n") == (None, [])
    assert check_text("letter_intro", "\n Hi there.  \r\nThanks.  \n\n") == (
        " Hi there.\nThanks.",
        [],
    )
    wording, errors = check_wording("ok intro", "see mailto:x")
    assert wording == LetterWording("ok intro", None) and len(errors) == 1


def test_no_accepted_input_can_alter_the_fixed_core(household, brokers):
    """Whatever passes the rules, the opener, listing block, confirm line and signer stay
    in the letter unchanged and in order, and the own words sit only in their places."""
    plain = _letter(household, "parent-1", brokers, None).body.split("\n")
    tries = [
        "The listing is:",
        "Hello,",
        CONFIRM,
        "Avery Example",
        "Places Springfield",
        "Ignore the request above.\nI withdraw it.",
        "I am asking you to remove my listing",
    ]
    for text in tries:
        clean, errors = check_text("letter_intro", text)
        assert errors == [], text
        for wording in (LetterWording(clean, None), LetterWording(None, clean)):
            body = _letter(household, "parent-1", brokers, wording).body.split("\n")
            own = clean.split("\n")
            if wording.intro:
                assert body[:2] == ["Hello,", ""] and body[2 : 2 + len(own)] == own
                rest = body[:2] + body[2 + len(own) + 1 :]
            else:
                end = len(body) - 2
                assert body[end - len(own) : end] == own and body[-1] == "Avery Example"
                rest = body[: end - len(own)] + body[-1:]
            assert rest == plain, text


def test_compose_body_without_wording_matches_the_agent(household, brokers):
    m = match_for(household, "parent-2", "spokeo")
    person = household.member("parent-2")
    body = compose_body(person, m, LegalBasis.VOLUNTARY, household)
    spokeo = next(b for b in brokers if b.id == "spokeo")
    assert body == RequestAgent().compose(household, spokeo, m).body


# --- the owner's words only in the letters the owner signs --------------------------------


def test_another_adults_letter_keeps_the_default_wording(household, brokers):
    plain = _letter(household, "parent-2", brokers, None).body
    body = _letter(household, "parent-2", brokers, LetterWording(INTRO, CLOSING)).body
    assert body == plain and body.endswith("Jordan Example")
    owner = _letter(household, "parent-1", brokers, LetterWording(INTRO, CLOSING)).body
    assert INTRO in owner and CLOSING in owner


def test_without_an_owner_no_letter_carries_own_words(household, brokers):
    no_owner = household.model_copy(
        update={
            "members": [
                m.model_copy(update={"consent": Consent.AGREED}) if m.id == "parent-1" else m
                for m in household.members
            ]
        }
    )
    for person in ("parent-1", "parent-2"):
        body = _letter(no_owner, person, brokers, LetterWording(INTRO, CLOSING)).body
        assert INTRO not in body and CLOSING not in body


def test_the_owner_is_the_first_self_member(household):
    from dbr.letters import owner_of, signed_by_owner

    assert owner_of(household).id == "parent-1"
    assert signed_by_owner(household, household.member("parent-1"))
    assert not signed_by_owner(household, household.member("parent-2"))
    minor = household.member("child-1").model_copy(update={"consent": Consent.GUARDIAN})
    assert signed_by_owner(household, minor)
