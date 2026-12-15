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


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("x" * (MAX_CHARS + 1), f"at most {MAX_CHARS} characters"),
        ("\n".join(["line"] * (MAX_LINES + 1)), f"at most {MAX_LINES} lines"),
        ("tab\there", "printable text only"),
        ("bell\x07", "printable text only"),
        ("hidden‮right-to-left", "printable text only"),
        ("zero​width", "printable text only"),
        ("see http://example.test", "no web addresses or domain names"),
        ("see HTTPS now", "no web addresses or domain names"),
        ("go to www.example", "no web addresses or domain names"),
        ("ftp://host", "no web addresses or domain names"),
        ("visit broker.com today", "no web addresses or domain names"),
        ("visit sub.example.test", "no web addresses or domain names"),
        ("write to me at someone@home", "no email addresses"),
        ("me@x", "no email addresses"),
        ("Bcc: someone", "no lines that start with a label and a colon"),
        ("Thanks\nReply-To: someone", "no lines that start with a label and a colon"),
        ("- Page: another page", "no lines that start with a label and a colon"),
        ("Name: someone else", "no lines that start with a label and a colon"),
        ("{name}", "no curly braces"),
        ("under the law", "no legal claims"),
        ("I am a California resident", "no legal claims"),
        ("per the CCPA", "no legal claims"),
        ("my lawyer will follow up", "no legal claims"),
        ("§ 1798.105", "no legal claims"),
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
        "Thank you, e.g. by 5 p.m. would be great.",
        "Many thanks for your time.\n\nKind regards,",
        "Note this: it matters.",  # a colon mid-line is fine
        "Café crème, naïve, 日本語",
    ],
)
def test_ordinary_text_passes(text):
    clean, errors = check_text("letter_closing", text)
    assert errors == [] and clean == text


def test_blank_means_the_default_and_text_is_normalized():
    assert check_text("letter_intro", "   \r\n  \n") == (None, [])
    assert check_text("letter_intro", "\n Hi there.  \r\nThanks.  \n\n") == (
        " Hi there.\nThanks.",
        [],
    )
    wording, errors = check_wording("ok intro", "see http://x")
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
        "- Places Springfield",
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
