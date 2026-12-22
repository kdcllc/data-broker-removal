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
)
from dbr.models import Address, Consent, LegalBasis

INTRO = "I hope this finds you well.\nThank you for your help with this."
CLOSING = "With thanks,\nand best wishes."


def _letter(household, person_id, brokers, wording):
    spokeo = next(b for b in brokers if b.id == "spokeo")
    return RequestAgent(wording).compose_direct(household, spokeo, person_id)


def _core(body: str) -> list[str]:
    """The fixed lines: everything but the owner's two paragraphs."""
    return body.split("\n")


def test_no_wording_gives_the_default_letter(household, brokers):
    plain = _letter(household, "parent-1", brokers, None).body
    assert plain == _letter(household, "parent-1", brokers, LetterWording()).body
    assert plain.startswith("Hello,\n\nI am asking you to delete any personal information")
    assert plain.endswith(f"{CONFIRM}\n\nAvery Example")


def test_intro_and_closing_go_around_the_fixed_core(household, brokers):
    plain = _letter(household, "parent-1", brokers, None).body
    body = _letter(household, "parent-1", brokers, LetterWording(INTRO, CLOSING)).body
    assert body.startswith(f"Hello,\n\n{INTRO}\n\nI am asking you to delete any personal")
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
    assert not any(x.startswith("- Page") for x in lines)  # no listing is named
    assert "- Name: Avery Example" in lines and "- Places: Fresno, CA" in lines


def test_guardian_letters_keep_the_guardian_opener_and_signer(household, brokers):
    minor = household.member("child-1").model_copy(update={"consent": Consent.GUARDIAN})
    h = household.model_copy(update={"members": [household.member("parent-1"), minor]})
    a = _letter(h, "child-1", brokers, LetterWording(INTRO, CLOSING))
    assert a.legal_basis is LegalBasis.VOLUNTARY
    assert "I am the parent or guardian of Riley Example, a minor" in a.body
    assert a.body.endswith(f"{CONFIRM}\n\n{CLOSING}\n\nAvery Example")
    assert "- Name: Riley Example" in a.body
    assert a.law_state is None and "remove their listing" not in a.body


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
        "I am asking you to delete any personal information",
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


# --- direct letters, follow-ups, openers (broker outreach) ------------------------------

import re  # noqa: E402
from datetime import UTC, datetime  # noqa: E402

from dbr.agents.inbox import classify_rules  # noqa: E402
from dbr.legal import STATE_LAWS  # noqa: E402
from dbr.letters import (  # noqa: E402
    FOLLOWUP_KINDS,
    ThreadFacts,
    compose_direct,
    compose_followup,
    followup_law,
)
from dbr.models import LetterKind, ReplyKind, direct_key  # noqa: E402

FIRST = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 16, 17, 0, tzinfo=UTC)


def _in(household, state, person_id="parent-1", consent=None):
    """The household living in ``state`` (person recorded there too)."""
    p = household.member(person_id)
    update = {"addresses": [Address(city="Somewhere", state=state)]}
    if consent:
        update["consent"] = consent
    return household.model_copy(
        update={"residence_state": state, "members": [p.model_copy(update=update)]}
    )


def _facts(person_id="parent-1", law_state=None, url=None):
    return ThreadFacts(person_id, "abcdef0123456789", FIRST, law_state, url)


def _spokeo(brokers):
    return next(b for b in brokers if b.id == "spokeo")


def _all_letters(household, brokers, person_id, law_state=None, url=None):
    spokeo = _spokeo(brokers)
    out = {LetterKind.DIRECT: compose_direct(household, spokeo, person_id)}
    person = household.member(person_id)
    for kind in FOLLOWUP_KINDS:
        if (
            kind is LetterKind.FINAL_NOTICE
            and followup_law(household, person, _facts(person_id, law_state)) is None
        ):
            continue
        out[kind] = compose_followup(
            kind, household, spokeo, _facts(person_id, law_state, url), NOW
        )
    return out


_BANNED = re.compile(r"\b(law|laws|act|right|rights|attorney|agency|regulator)\b", re.I)


def _minor(household):
    minor = household.member("child-1").model_copy(update={"consent": Consent.GUARDIAN})
    return household.model_copy(update={"members": [household.member("parent-1"), minor]})


@pytest.mark.parametrize("who", ["parent-1", "child-1"])
def test_no_law_wording_in_any_letter_for_nc_adult_or_minor(household, brokers, who):
    h = _minor(household)
    names = [n for law in STATE_LAWS.values() for n in (law.name, law.regulator)]
    for kind, action in _all_letters(h, brokers, who, None, "https://example.test/x/1").items():
        assert not _BANNED.search(action.body), kind
        assert not any(n.lower() in action.body.lower() for n in names), kind
        assert action.law_state is None and action.legal_basis is LegalBasis.VOLUNTARY


def test_a_thread_begun_under_va_law_is_voluntary_after_a_move_to_nc(household, brokers):
    # The household is in NC now; the thread's first letter cited VA.
    for kind, action in _all_letters(household, brokers, "parent-1", "VA").items():
        assert not _BANNED.search(action.body), kind
        assert action.law_state is None
    with pytest.raises(ValueError):
        compose_followup(
            LetterKind.FINAL_NOTICE, household, _spokeo(brokers), _facts(law_state="VA"), NOW
        )


@pytest.mark.parametrize("state", sorted(STATE_LAWS))
def test_each_states_first_letter_names_its_act_and_the_final_notice_its_regulator(
    household, brokers, state
):
    law = STATE_LAWS[state]
    h = _in(household, state)
    spokeo = _spokeo(brokers)
    first = compose_direct(h, spokeo, "parent-1")
    assert law.name in first.body and first.law_state == state
    notice = compose_followup(LetterKind.FINAL_NOTICE, h, spokeo, _facts(law_state=state), NOW)
    assert law.name in notice.body and law.regulator in notice.body
    assert "14 days" in notice.body and "may file a complaint" in notice.body
    assert "30 December 2026" in notice.body
    if state != "CA":
        assert "resident of" in first.body


@pytest.mark.parametrize("state", ["NC", "VA", "CA"])
@pytest.mark.parametrize("url", [None, "https://example.test/x/1"])
def test_no_letter_kind_trips_the_inbox_rules(household, brokers, state, url):
    h = _in(household, state)
    law_state = state if state in STATE_LAWS else None
    letters = _all_letters(h, brokers, "parent-1", law_state, url)
    letters |= {
        f"minor-{k}": v for k, v in _all_letters(_minor(household), brokers, "child-1").items()
    }
    for kind, a in letters.items():
        assert classify_rules(a.subject, a.body) is ReplyKind.UNKNOWN, kind


def test_direct_letter_holds_only_name_and_places(household, brokers):
    a = compose_direct(household, _spokeo(brokers), "parent-1")
    p = household.member("parent-1")
    assert a.letter is LetterKind.DIRECT and a.listing_url is None
    assert a.listing_key == direct_key(household.id, "parent-1", "spokeo")
    assert "any record you hold that matches" in a.body
    assert "do not sell or share" in a.body
    assert "same name" in a.body and "nothing you hold matches" in a.body
    assert "- Places: Riverton, VA, Springfield, NC" in a.body.replace("; ", ", ")
    for secret in [*p.phones, *p.emails, *p.relatives, str(p.birth_year), "Avery Q"]:
        assert secret not in a.body
    assert not re.search(r"\d{5}|\bstreet\b|\bst\.", a.body, re.I)


def test_direct_letter_for_a_guardian_is_signed_by_the_owner_and_cites_no_law(household, brokers):
    h = _minor(household)
    a = compose_direct(h, _spokeo(brokers), "child-1")
    assert a.letter is LetterKind.DIRECT and a.listing_url is None
    assert a.listing_key == direct_key(h.id, "child-1", "spokeo")
    assert a.legal_basis is LegalBasis.VOLUNTARY and a.law_state is None
    assert "I am the parent or guardian of Riley Example, a minor" in a.body
    assert "delete any personal information you hold about them" in a.body
    assert "listing" not in a.body.lower() and "- Name: Riley Example" in a.body
    assert a.body.endswith(f"{CONFIRM}\n\nAvery Example")
    # in a state with a privacy law no law is cited for the minor either
    minor_va = _minor(household).model_copy(update={"residence_state": "VA"})
    child = minor_va.member("child-1")
    va = [a.model_copy(update={"state": "VA"}) for a in child.addresses]
    child = child.model_copy(update={"addresses": va})
    minor_va = minor_va.model_copy(update={"members": [minor_va.member("parent-1"), child]})
    a_va = compose_direct(minor_va, _spokeo(brokers), "child-1")
    assert a_va.legal_basis is LegalBasis.VOLUNTARY and a_va.law_state is None


def test_direct_letter_refuses_no_consent(household, brokers):
    with pytest.raises(ValueError):
        compose_direct(household, _spokeo(brokers), "child-1")  # consent none


def test_the_owners_words_go_in_the_owners_direct_letter_only(household, brokers):
    w = LetterWording(INTRO, CLOSING)
    own = compose_direct(household, _spokeo(brokers), "parent-1", w)
    other = compose_direct(household, _spokeo(brokers), "parent-2", w)
    assert INTRO in own.body and CLOSING in own.body
    assert INTRO not in other.body and other.body.endswith("Jordan Example")
    # the owner signs a minor's letter too, so the owner's words go in it
    minor = compose_direct(_minor(household), _spokeo(brokers), "child-1", w)
    assert INTRO in minor.body and CLOSING in minor.body


def test_followup_subject_and_references(household, brokers):
    spokeo = _spokeo(brokers)
    first = _letter(household, "parent-1", brokers, None)
    f = _facts()
    rem = compose_followup(LetterKind.REMINDER, household, spokeo, f, NOW)
    assert rem.subject == "Re: Personal information deletion request (Spokeo) [ref abcdef0123]"
    assert first.subject.endswith("]") and rem.letter is LetterKind.REMINDER
    assert "2 December 2026" in rem.body and "ref abcdef0123" in rem.body
    assert "no confirmation" not in rem.body and "have not received a confirmation" in rem.body
    assert "- Page" not in rem.body
    with_url = compose_followup(
        LetterKind.REMINDER, household, spokeo, _facts(url="https://example.test/x/1"), NOW
    )
    assert "- Page: https://example.test/x/1" in with_url.body
    assert rem.to == "privacy@spokeo.example.test"


def test_followup_texts_by_kind(household, brokers):
    spokeo = _spokeo(brokers)

    def body(kind):
        return compose_followup(kind, household, spokeo, _facts(), NOW).body

    assert "decline to send identity documents" in body(LetterKind.ANSWER_ID)
    assert "by email" in body(LetterKind.ANSWER_FORM)
    assert "nothing further to add" in body(LetterKind.ANSWER_DETAILS)
    refused = body(LetterKind.ANSWER_REFUSED)
    assert "stop publishing and selling" in refused and "state the reason" in refused


def test_a_cited_reminder_gives_the_response_days_and_a_voluntary_one_none(household, brokers):
    h = _in(household, "VA")
    cited = compose_followup(LetterKind.REMINDER, h, _spokeo(brokers), _facts(law_state="VA"), NOW)
    assert "45 days" in cited.body and cited.law_state == "VA"
    plain = compose_followup(LetterKind.REMINDER, h, _spokeo(brokers), _facts(), NOW)
    assert "days" not in plain.body and plain.law_state is None


def test_final_notice_needs_a_law(household, brokers):
    with pytest.raises(ValueError):
        compose_followup(LetterKind.FINAL_NOTICE, household, _spokeo(brokers), _facts(), NOW)
    with pytest.raises(ValueError):
        compose_followup(
            LetterKind.FINAL_NOTICE, _minor(household), _spokeo(brokers), _facts("child-1"), NOW
        )


def test_followups_refuse_first_letter_kinds_and_no_consent(household, brokers):
    with pytest.raises(ValueError):
        compose_followup(LetterKind.LISTING, household, _spokeo(brokers), _facts(), NOW)
    with pytest.raises(ValueError):
        compose_followup(LetterKind.RELISTED, household, _spokeo(brokers), _facts(), NOW)  # legacy
    with pytest.raises(ValueError):
        compose_followup(LetterKind.REMINDER, household, _spokeo(brokers), _facts("child-1"), NOW)


def test_a_guardian_followup_is_written_by_the_guardian_and_cites_no_law(household, brokers):
    h = _minor(household)
    a = compose_followup(LetterKind.REMINDER, h, _spokeo(brokers), _facts("child-1", "NC"), NOW)
    assert "parent or guardian of Riley Example" in a.body and a.body.endswith("Avery Example")
    assert a.law_state is None
    assert "Riley" not in a.subject


def test_followups_add_no_detail_and_take_no_owner_words(household, brokers):
    p = household.member("parent-1")
    for kind, a in _all_letters(_in(household, "VA"), brokers, "parent-1", "VA").items():
        if kind is LetterKind.DIRECT:
            continue
        for secret in [
            *p.phones,
            *p.emails,
            *p.relatives,
            str(p.birth_year),
            "Somewhere",
            "Hello,\n\nI hope",
        ]:
            assert secret not in a.body, kind


def test_dates_are_written_in_utc(household, brokers):
    late = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
    a = compose_followup(
        LetterKind.REMINDER,
        household,
        _spokeo(brokers),
        ThreadFacts("parent-1", "k" * 16, late),
        NOW,
    )
    assert "On 31 December 2026" in a.body


def test_a_voluntary_direct_letter_names_no_listing(household, brokers):
    a = compose_direct(household, _spokeo(brokers), "parent-1")
    assert "listing" not in a.body.lower()
    assert "delete any personal information you hold about me" in a.body


def test_a_followup_without_a_channel_is_skipped(household, brokers):
    spokeo = _spokeo(brokers)
    assert (
        "by email."
        not in compose_followup(LetterKind.ANSWER_ID, household, spokeo, _facts(), NOW).body
    )
    bare = spokeo.model_copy(update={"privacy_email": None, "opt_out_url": None})
    a = compose_followup(LetterKind.REMINDER, household, bare, _facts(), NOW)
    assert a.status.value == "skipped" and a.body == "" and a.to is None
