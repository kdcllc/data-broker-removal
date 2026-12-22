"""The owner's web UI. Offline: FastAPI's TestClient, a tmp data dir, the fictional
example household and fabricated evidence lines."""

from __future__ import annotations

import ast
import json
import logging
import re
import shutil
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from dbr.cli import main  # noqa: E402
from dbr.config import Settings  # noqa: E402
from dbr.ledger import Ledger, Reservation, ThreadState  # noqa: E402
from dbr.models import Channel, LegalBasis, LetterKind, RemovalAction  # noqa: E402
from dbr.profiles import load_household  # noqa: E402
from dbr.web.app import create_app  # noqa: E402
from dbr.web.security import CSP  # noqa: E402
from dbr.web.settings import AuthMode, WebSettings, WebSettingsError  # noqa: E402
from dbr.web.status import PAGE_SIZE, build_status, read_evidence  # noqa: E402

from .conftest import EXAMPLE, FIXTURES, NAMES, ROOT, household_switch_on  # noqa: E402

HID = "example-family"
OWNER = "owner-object-id"
GUID = "0f1e2d3c-4b5a-4968-8776-a5b4c3d2e1f0"  # a fabricated object ID
SECRET = "s" * 40
K1, K2, K3 = "a1a1a1a1a1a1a1a1", "b2b2b2b2b2b2b2b2", "c3c3c3c3c3c3c3c3"


def _line(step: str, at: str, **fields) -> dict:
    return {"at": at, "household_id": HID, "step": step, **fields}


EVIDENCE = [
    _line("consent", "2026-12-01T10:00:00+00:00", person_id="child-1", status="skipped"),
    _line(
        "outbox",
        "2026-12-01T10:00:03+00:00",
        person_id="parent-1",
        broker_id="peoplefinder-example",
        listing_key=K1,
        status="sent",
        status_reason="message rec-1",
    ),
    _line(
        "outbox",
        "2026-12-01T10:00:03+00:00",
        person_id="parent-1",
        broker_id="records-example",
        listing_key=K2,
        status="held",
        status_reason="sending is off",
    ),
    _line(
        "outbox",
        "2026-12-01T10:00:04+00:00",
        person_id="parent-2",
        broker_id="records-example",
        listing_key=K3,
        status="sent",
        status_reason="message rec-2",
    ),
    _line(
        "inbox",
        "2026-12-02T08:00:00+00:00",
        broker_id="peoplefinder-example",
        message_key="m1",
        ref=K1[:10],
        kind="confirmed",
        link_status=None,
    ),
    _line(
        "inbox",
        "2026-12-02T08:00:01+00:00",
        broker_id="records-example",
        message_key="m2",
        ref=K3[:10],
        kind="needs_confirmation",
        link_status="held",
    ),
    _line(
        "inbox",
        "2026-12-03T08:00:00+00:00",
        broker_id="records-example",
        message_key="m2",
        ref=K3[:10],
        kind="needs_confirmation",
        link_status="opened",
    ),
    _line(
        "inbox",
        "2026-12-03T08:00:01+00:00",
        broker_id=None,
        message_key="m3",
        ref=None,
        kind="unrelated",
        link_status=None,
    ),
    # Another household's line is never shown.
    {
        "at": "2026-12-04T00:00:00+00:00",
        "household_id": "other-family",
        "step": "outbox",
        "person_id": "parent-1",
        "broker_id": "records-example",
        "listing_key": "d4" * 8,
        "status": "sent",
    },
]


@pytest.fixture
def data_dir(tmp_path):
    d = tmp_path / "data"
    (d / "evidence").mkdir(parents=True)
    shutil.copy(EXAMPLE, d / "household.yaml")
    with (d / "evidence" / f"{HID}.jsonl").open("w") as fh:
        for line in EVIDENCE:
            fh.write(json.dumps(line) + "\n")
        fh.write("not json\n")
    return d


def _settings(data_dir, sending=False) -> Settings:
    return Settings(
        data_dir=data_dir,
        household_file=data_dir / "household.yaml",
        sending_enabled=sending,
        azure_openai_endpoint=None,
        azure_openai_deployment=None,
    )


def _app(data_dir, web: WebSettings, **kw):
    return create_app(
        _settings(data_dir, **kw),
        web,
        catalog=FIXTURES / "search_catalog.yaml",
    )


ENTRA = WebSettings(auth=AuthMode.ENTRA, allowed_principal_ids=frozenset({OWNER}), secret=SECRET)
LOCAL = WebSettings(auth=AuthMode.LOCAL, secret=SECRET)
LOOPBACK = "http://127.0.0.1:8000"
ACA = {"CONTAINER_APP_NAME": "ca-test-web"}  # set by Azure Container Apps


@pytest.fixture
def client(data_dir):
    c = TestClient(_app(data_dir, ENTRA), base_url="https://testserver")
    c.headers["X-MS-CLIENT-PRINCIPAL-ID"] = OWNER
    return c


def _num_cells(html: str, row_name: str) -> list[int]:
    row = re.search(rf'<th scope="row">{re.escape(row_name)}</th>(.*?)</tr>', html, re.S)
    assert row, row_name
    return [int(x) for x in re.findall(r'<td class="num">(\d+)</td>', row.group(1))]


def _form_fields(html: str) -> dict[str, str]:
    return dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', html))


# --- the read model ----------------------------------------------------------------------


def test_status_counts_from_the_evidence_log(data_dir):
    lines, bad = read_evidence(data_dir / "evidence" / f"{HID}.jsonl", HID)
    assert bad == 1 and all(x["household_id"] == HID for x in lines)
    status = build_status(lines, bad)
    p1, p2 = status.people["parent-1"], status.people["parent-2"]
    assert (p1.requests_written, p1.sent, p1.confirmed, p1.waiting) == (2, 1, 1, 1)
    assert (p2.requests_written, p2.sent, p2.confirmed, p2.waiting) == (1, 1, 0, 1)
    assert status.cells[("parent-1", "peoplefinder-example")] == "confirmed"
    assert status.cells[("parent-1", "records-example")] == "held"
    assert ("parent-2", "peoplefinder-example") not in status.cells
    assert status.cells[("parent-2", "records-example")] == "needs_confirmation"
    # Each mail counted once, at its latest reading.
    records = status.inbox["records-example"]
    assert records.kinds == {"needs_confirmation": 1} and records.links == {"opened": 1}
    assert status.inbox[""].kinds == {"unrelated": 1}
    assert status.last_cycle_at == "2026-12-01T10:00:04+00:00"
    assert status.last_inbox_at == "2026-12-03T08:00:01+00:00"


def test_an_old_search_line_is_ignored_and_never_hides_a_request():
    lines = [
        _line("outbox", "1", person_id="p", broker_id="b", listing_key=K1, status="sent"),
        _line("search", "2", person_id="p", broker_id="b", status="found"),
    ]
    status = build_status(lines)
    assert status.cells[("p", "b")] == "sent"


def test_an_old_search_line_alone_still_gives_a_last_cycle_time():
    lines = [_line("search", "2026-11-01T00:00:00+00:00", person_id="p", broker_id="b")]
    assert build_status(lines).last_cycle_at == "2026-11-01T00:00:00+00:00"


def test_the_cycle_step_moves_the_last_cycle_time():
    lines = [_line("cycle", "2026-12-05T00:00:00+00:00", members=1, brokers=2)]
    assert build_status(lines).last_cycle_at == "2026-12-05T00:00:00+00:00"


def test_unverified_confirmed_does_not_count_as_confirmed():
    lines = [
        _line("outbox", "1", person_id="p", broker_id="b", listing_key=K1, status="sent"),
        _line(
            "inbox", "2", broker_id="b", message_key="m", ref=K1[:10], kind="unverified_confirmed"
        ),
    ]
    status = build_status(lines)
    assert status.people["p"].confirmed == 0 and status.people["p"].waiting == 1
    assert status.cells[("p", "b")] == "unverified_confirmed"


# --- pages ------------------------------------------------------------------------------------


def test_overview_shows_counts_and_that_sending_is_off(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Sending is off: nothing is sent" in r.text
    assert "cannot change it" in r.text
    assert _num_cells(r.text, "Avery Example") == [2, 1, 1, 1]
    assert _num_cells(r.text, "Jordan Example") == [1, 1, 0, 1]
    assert _num_cells(r.text, "Riley Example") == [0, 0, 0, 0]
    assert "none: skipped" in r.text  # Riley has no consent
    assert "2026-12-01 10:00 UTC" in r.text and "2026-12-03 08:00 UTC" in r.text
    assert "T10:00:04" not in r.text and "+00:00" not in r.text
    assert "1 evidence line(s) could not be read" in r.text


def test_overview_table_sits_in_the_scroll_wrapper_without_script(client):
    r = client.get("/")
    assert re.search(r'<div class="scroll">\s*<table>.*?</table>\s*</div>', r.text, re.S)
    assert "<script" not in r.text.lower()
    assert r.headers["content-security-policy"] == CSP


def test_overview_survives_a_time_too_large_to_show(data_dir):
    line = {"household_id": HID, "step": "cycle", "at": "9999-12-31T23:59:59-12:00"}
    with (data_dir / "evidence" / f"{HID}.jsonl").open("a") as fh:
        fh.write(json.dumps(line) + "\n")
    c = TestClient(_app(data_dir, ENTRA), base_url="https://testserver")
    c.headers["X-MS-CLIENT-PRINCIPAL-ID"] = OWNER
    r = c.get("/")
    assert r.status_code == 200 and "none yet" in r.text


def test_overview_says_when_sending_is_on(data_dir):
    c = TestClient(_app(data_dir, LOCAL, sending=True), base_url=LOOPBACK)
    # The Azure switch alone is not enough: the household's own switch is off.
    page = c.get("/").text
    assert "Sending is on" not in page
    assert "Sending: off (your switch off)" in page
    household_switch_on(data_dir, catalog=FIXTURES / "search_catalog.yaml")
    assert "Sending is on" in c.get("/").text


def test_family_lists_members_with_consent(client):
    r = client.get("/family")
    assert r.status_code == 200
    for name in ("Avery Example", "Jordan Example", "Riley Example"):
        assert name in r.text
    assert "self" in r.text and "agreed" in r.text and "none: skipped" in r.text


def test_brokers_table(client):
    r = client.get("/brokers")
    assert r.status_code == 200
    row = re.search(r'<th scope="row">PeopleFinder Example</th>(.*?)</tr>', r.text, re.S)
    assert row and "confirmed" in row.group(1)
    lookup = re.search(r'<th scope="row">Lookup Example</th>(.*?)</tr>', r.text, re.S)
    assert lookup and "no request yet" in lookup.group(1)
    for gone in ("Search flow", "not searched", "no flow", "Listing", "listings found"):
        assert gone not in r.text
    assert "skipped (no consent)" in r.text
    assert "needs confirmation" in r.text and "held" in r.text


def test_inbox_counts_per_broker(client):
    r = client.get("/inbox")
    assert r.status_code == 200
    assert "Records Example" in r.text and "Other senders" in r.text
    kinds = re.search(r"<caption>Replies by kind</caption>(.*?)</table>", r.text, re.S).group(1)
    assert sum(_num_cells(kinds, "Records Example")) == 1
    assert sum(_num_cells(kinds, "PeopleFinder Example")) == 1
    links = re.search(
        r"<caption>Confirmation links by status</caption>(.*?)</table>", r.text, re.S
    ).group(1)
    assert sum(_num_cells(links, "Records Example")) == 1


def test_history_newest_first_ids_only_and_paginated(client, data_dir):
    r = client.get("/history")
    assert r.status_code == 200
    first = r.text.index("2026-12-03T08:00:01")
    assert first < r.text.index("2026-12-01T10:00:00")
    assert "other-family" not in r.text and "d4d4" not in r.text
    assert "message rec-1" not in r.text  # status_reason is not a shown field
    path = data_dir / "evidence" / f"{HID}.jsonl"
    with path.open("a") as fh:
        for i in range(PAGE_SIZE + 5):
            fh.write(
                json.dumps(
                    _line(
                        "search",
                        f"2027-01-01T00:00:{i:02d}",
                        person_id="p",
                        broker_id="b",
                        status="none",
                    )
                )
                + "\n"
            )
    page1, page2 = client.get("/history").text, client.get("/history?page=2").text
    assert "Page 1 of 2" in page1 and "Page 2 of 2" in page2
    assert "2026-12-01T10:00:00" in page2 and "2026-12-01T10:00:00" not in page1
    assert client.get("/history?page=x").status_code == 400


def test_missing_household_file_is_explained(data_dir, client):
    (data_dir / "household.yaml").unlink()
    r = client.get("/")
    assert r.status_code == 200 and "household file was not found" in r.text


# --- sign-in -------------------------------------------------------------------------------


def test_entra_without_principal_header_is_refused(data_dir):
    c = TestClient(_app(data_dir, ENTRA), base_url="https://testserver")
    for path in ("/", "/family", "/static/dbr.css", "/nope"):
        r = c.get(path)
        assert r.status_code == 403 and "Not allowed" in r.text
        assert "Avery" not in r.text


def test_entra_unknown_principal_is_refused(data_dir):
    c = TestClient(_app(data_dir, ENTRA), base_url="https://testserver")
    r = c.get("/", headers={"X-MS-CLIENT-PRINCIPAL-ID": "someone-else"})
    assert r.status_code == 403


def test_entra_empty_allow_list_refuses_everyone(data_dir):
    web = WebSettings(auth=AuthMode.ENTRA, allowed_principal_ids=frozenset(), secret=SECRET)
    c = TestClient(_app(data_dir, web), base_url="https://testserver")
    assert c.get("/", headers={"X-MS-CLIENT-PRINCIPAL-ID": OWNER}).status_code == 403
    assert c.get("/", headers={"X-MS-CLIENT-PRINCIPAL-ID": ""}).status_code == 403


def test_entra_allowed_principal_gets_in_and_sees_display_name(data_dir):
    claims = {"claims": [{"typ": "name", "val": "Owner <b>Example</b>"}], "name_typ": "name"}
    import base64

    encoded = base64.b64encode(json.dumps(claims).encode()).decode()
    c = TestClient(_app(data_dir, ENTRA), base_url="https://testserver")
    r = c.get(
        "/", headers={"X-MS-CLIENT-PRINCIPAL-ID": OWNER.upper(), "X-MS-CLIENT-PRINCIPAL": encoded}
    )
    assert r.status_code == 200
    assert "Owner &lt;b&gt;Example&lt;/b&gt;" in r.text


def test_the_principal_blob_never_decides(data_dir):
    claims = {
        "claims": [
            {"typ": "http://schemas.microsoft.com/identity/claims/objectidentifier", "val": OWNER}
        ]
    }
    import base64

    encoded = base64.b64encode(json.dumps(claims).encode()).decode()
    c = TestClient(_app(data_dir, ENTRA), base_url="https://testserver")
    assert c.get("/", headers={"X-MS-CLIENT-PRINCIPAL": encoded}).status_code == 403


def test_local_mode_ignores_principal_headers(data_dir):
    c = TestClient(_app(data_dir, LOCAL), base_url=LOOPBACK)
    assert c.get("/").status_code == 200
    r = c.get("/", headers={"X-MS-CLIENT-PRINCIPAL-ID": "someone-else"})
    assert r.status_code == 200


def test_entra_needs_a_secret():
    with pytest.raises(WebSettingsError, match="DBR_WEB_SECRET"):
        WebSettings.from_env({"DBR_WEB_AUTH": "entra", **ACA})
    with pytest.raises(WebSettingsError):
        WebSettings.from_env({"DBR_WEB_SECRET": "short", **ACA})
    web = WebSettings.from_env(
        {
            "DBR_WEB_SECRET": SECRET,
            "DBR_WEB_ALLOWED_PRINCIPAL_IDS": f" {GUID.upper()} , ,b ",
            **ACA,
        }
    )
    assert web.auth is AuthMode.ENTRA and web.allowed_principal_ids == {GUID}
    assert SECRET not in repr(web) and OWNER not in repr(web)


def test_local_mode_gets_a_random_secret_and_only_loopback():
    a, b = WebSettings.from_env({}, local=True), WebSettings.from_env({}, local=True)
    assert a.auth is AuthMode.LOCAL and a.secret != b.secret and len(a.secret) >= 32
    for host in ("127.0.0.1", "::1", "[::1]", "localhost", "127.0.0.2"):
        a.check_host(host)
    for host in ("0.0.0.0", "::", "192.0.2.10", "example.test", ""):
        with pytest.raises(WebSettingsError):
            a.check_host(host)


def test_cli_web_local_refuses_a_non_loopback_host(capsys, monkeypatch):
    called = []
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: called.append(k))
    assert main(["web", "--local", "--host", "0.0.0.0"]) == 2
    assert "127.0.0.1" in capsys.readouterr().err and not called
    monkeypatch.setenv("DBR_WEB_AUTH", "local")
    assert main(["web", "--host", "0.0.0.0"]) == 2 and not called  # never 0.0.0.0


def test_cli_web_entra_without_secret_refuses_to_start(capsys, monkeypatch):
    monkeypatch.delenv("DBR_WEB_AUTH", raising=False)
    monkeypatch.delenv("DBR_WEB_SECRET", raising=False)
    monkeypatch.setenv("CONTAINER_APP_NAME", "ca-test-web")
    called = []
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: called.append(k))
    assert main(["web"]) == 2 and not called
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and "DBR_WEB_SECRET" in err[0]


def test_cli_web_local_starts_on_loopback_without_access_log(monkeypatch, tmp_path):
    monkeypatch.setenv("DBR_DATA_DIR", str(tmp_path))
    called = []
    monkeypatch.setattr("uvicorn.run", lambda app, **k: called.append(k))
    assert main(["web", "--local"]) == 0
    assert called[0]["host"] == "127.0.0.1" and called[0]["port"] == 8000
    assert called[0]["access_log"] is False


# --- CSRF and family edits -----------------------------------------------------------------


def _new_form(client) -> dict[str, str]:
    r = client.get("/family/new")
    assert r.status_code == 200
    return _form_fields(r.text)


NEW_MEMBER = {
    "id": "grandparent-1",
    "full_name": "Casey Example",
    "other_names": "Casey Q Example\n",
    "birth_year": "1950",
    "addresses": "Springfield, nc\r\nLakeside, VA",
    "phones": "555-0101",
    "emails": "casey@example.test",
    "relatives": "Avery Example",
    "consent": "agreed",
}


def test_post_without_or_with_a_bad_csrf_token_is_refused(client, data_dir):
    before = (data_dir / "household.yaml").read_text()
    fields = _new_form(client)
    assert client.post("/family/new", data=NEW_MEMBER).status_code == 403
    bad = {**NEW_MEMBER, "version": fields["version"], "csrf_token": "x" + fields["csrf_token"]}
    assert client.post("/family/new", data=bad).status_code == 403
    # A good token with no cookie, or another principal's cookie, fails too.
    fresh = TestClient(client.app, base_url="https://testserver")
    fresh.headers["X-MS-CLIENT-PRINCIPAL-ID"] = OWNER
    good = {**NEW_MEMBER, **fields}
    assert fresh.post("/family/new", data=good).status_code == 403
    assert (data_dir / "household.yaml").read_text() == before


def test_csrf_cookie_is_strict_httponly_and_secure(client):
    r = client.get("/family/new")
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("__Host-dbr_csrf=")
    for attr in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"):
        assert attr.lower() in cookie.lower()


def test_local_csrf_cookie_is_not_secure(data_dir):
    c = TestClient(_app(data_dir, LOCAL), base_url=LOOPBACK)
    cookie = c.get("/family/new").headers["set-cookie"]
    assert cookie.startswith("dbr_csrf=") and "secure" not in cookie.lower()
    assert "samesite=strict" in cookie.lower()


def test_add_edit_remove_round_trip(client, data_dir):
    path = data_dir / "household.yaml"
    original = path.read_text()
    r = client.post("/family/new", data={**NEW_MEMBER, **_new_form(client)}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/family?saved=1"
    household = load_household(path)
    casey = household.member("grandparent-1")
    assert casey.full_name == "Casey Example" and casey.birth_year == 1950
    assert [(a.city, a.state) for a in casey.addresses] == [
        ("Springfield", "NC"),
        ("Lakeside", "VA"),
    ]
    assert casey.other_names == ["Casey Q Example"] and str(casey.consent) == "agreed"
    backups = sorted((data_dir / "backups").glob("household-*.yaml"))
    assert len(backups) == 1 and backups[0].read_text() == original
    assert not list(data_dir.glob(".household-*")) and not list(data_dir.glob("*.tmp"))

    family = client.get("/family").text
    links = re.findall(r'href="/family/([0-9a-f]{20})/edit"', family)
    assert len(links) == 4
    edit = client.get(f"/family/{links[3]}/edit")
    assert edit.status_code == 200 and "Casey Example" in edit.text
    fields = _form_fields(edit.text)
    changed = {**NEW_MEMBER, "full_name": "Casey R Example", "consent": "none", **fields}
    changed["id"] = "sneaky-new-id"  # the id cannot be changed by editing
    r = client.post(f"/family/{links[3]}/edit", data=changed, follow_redirects=False)
    assert r.status_code == 303
    casey = load_household(path).member("grandparent-1")
    assert casey.full_name == "Casey R Example" and str(casey.consent) == "none"
    assert len(list((data_dir / "backups").glob("household-*.yaml"))) == 2

    confirm = client.get(f"/family/{links[3]}/remove")
    assert "Remove Casey R Example?" in confirm.text
    r = client.post(
        f"/family/{links[3]}/remove", data=_form_fields(confirm.text), follow_redirects=False
    )
    assert r.status_code == 303
    assert [m.id for m in load_household(path).members] == ["parent-1", "parent-2", "child-1"]


def test_edit_keeps_street_and_postal_code_for_the_same_city(client, data_dir):
    path = data_dir / "household.yaml"
    text = path.read_text().replace(
        "{city: Riverton, state: VA}",
        "{city: Riverton, state: VA, street: 1 Example Way, postal_code: '00000'}",
    )
    path.write_text(text)
    family = client.get("/family").text
    token = re.findall(r'href="/family/([0-9a-f]{20})/edit"', family)[0]
    edit = client.get(f"/family/{token}/edit").text
    assert "1 Example Way" not in edit
    form = {
        **_form_fields(edit),
        "full_name": "Avery Example",
        "consent": "self",
        "addresses": "Springfield, NC\nRiverton, VA",
    }
    assert client.post(f"/family/{token}/edit", data=form).status_code == 200
    riverton = load_household(path).member("parent-1").addresses[1]
    assert (riverton.street, riverton.postal_code) == ("1 Example Way", "00000")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"id": "Bad Id"}, "id:"),
        ({"id": "parent-1"}, "already has this id"),
        ({"birth_year": "nineteen"}, "birth_year:"),
        ({"birth_year": "1850"}, "birth_year:"),
        ({"addresses": "Nowhere"}, "addresses:"),
        ({"addresses": "Springfield, North Carolina"}, "addresses:"),
        ({"consent": "maybe"}, "consent:"),
        ({"phones": "\n".join(["555-0102"] * 21)}, "phones:"),
    ],
)
def test_invalid_input_rerenders_with_an_error_and_writes_nothing(
    client, data_dir, change, message
):
    path = data_dir / "household.yaml"
    before = path.read_text()
    r = client.post("/family/new", data={**NEW_MEMBER, **change, **_new_form(client)})
    assert r.status_code == 400 and "Nothing was saved" in r.text and message in r.text
    assert "Casey Example" in r.text  # the form comes back as typed
    assert path.read_text() == before and not (data_dir / "backups").exists()


def test_an_error_message_never_echoes_the_value(client):
    r = client.post("/family/new", data={**NEW_MEMBER, "consent": "zzunique", **_new_form(client)})
    errors = re.search(r'<div class="errors".*?</div>', r.text, re.S).group(0)
    assert "zzunique" not in errors


def test_a_stale_form_is_refused(client, data_dir):
    path = data_dir / "household.yaml"
    fields = _new_form(client)
    path.write_text(path.read_text() + "\n# edited elsewhere\n")
    before = path.read_text()
    r = client.post("/family/new", data={**NEW_MEMBER, **fields})
    assert r.status_code == 409 and "changed since" in r.text
    assert path.read_text() == before


def test_person_urls_are_opaque(client):
    html = client.get("/family").text
    hrefs = re.findall(r'href="([^"]+)"', html)
    assert any(h.startswith("/family/") and h.endswith("/edit") for h in hrefs)
    for h in hrefs:
        for word in ("parent", "child", "avery", "jordan", "riley", "example"):
            assert word not in h.lower(), h
    assert client.get("/family/parent-1/edit").status_code == 404


def test_member_names_are_escaped(client, data_dir):
    fields = _new_form(client)
    evil = {**NEW_MEMBER, "id": "evil-1", "full_name": "<script>alert(1)</script>", **fields}
    assert client.post("/family/new", data=evil, follow_redirects=False).status_code == 303
    for path in ("/", "/family", "/brokers"):
        text = client.get(path).text
        assert "<script>" not in text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text


# --- headers, logs and what the UI can never do -----------------------------------------------


@pytest.mark.parametrize(
    "path", ["/", "/family", "/family/new", "/brokers", "/inbox", "/history", "/nope"]
)
def test_security_headers_on_every_response(client, path):
    r = client.get(path)
    assert r.headers["content-security-policy"] == CSP
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "same-origin"
    assert r.headers["cache-control"] == "no-store"
    assert "<script" not in r.text and "style=" not in r.text


def test_security_headers_on_refusals_too(data_dir):
    r = TestClient(_app(data_dir, ENTRA), base_url="https://testserver").get("/")
    assert r.status_code == 403 and r.headers["content-security-policy"] == CSP
    assert r.headers["cache-control"] == "no-store"


def test_static_css_is_served_and_scriptless(client):
    r = client.get("/static/dbr.css")
    assert r.status_code == 200 and "text/css" in r.headers["content-type"]
    static = ROOT / "src" / "dbr" / "web" / "static"
    assert [p.name for p in static.iterdir()] == ["dbr.css"]  # no JavaScript, no fonts
    assert "url(" not in r.text and "@import" not in r.text


def test_no_personal_fields_in_logs(client, data_dir, caplog):
    caplog.set_level(logging.DEBUG)
    for path in ("/", "/family", "/brokers", "/inbox", "/history", "/family/new"):
        client.get(path)
    client.post("/family/new", data={**NEW_MEMBER, **_new_form(client)})
    client.post(
        "/family/new", data={**NEW_MEMBER, "id": "x2", "consent": "bad", **_new_form(client)}
    )
    text = caplog.text
    for value in [*NAMES, "Casey", "555-0101", "casey@example.test", "Lakeside"]:
        assert value not in text


def test_unexpected_errors_show_a_plain_page_and_log_the_type_only(data_dir, caplog, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("Avery Example lives at Springfield")

    monkeypatch.setattr("dbr.web.app.build_status", boom)
    c = TestClient(_app(data_dir, LOCAL), base_url=LOOPBACK, raise_server_exceptions=False)
    caplog.set_level(logging.DEBUG)
    r = c.get("/brokers")
    assert r.status_code == 500 and "Avery" not in r.text
    assert "RuntimeError" in caplog.text and "Avery" not in caplog.text
    assert r.headers["content-security-policy"] == CSP


# The Run page: the schedule form and the two buttons that only write a request into the
# settings file (tested in test_web_run.py: a time, nothing typed; no job is started).
# The household's key of the send gate: on after the previews, off at any time. They
# write the settings file only; nothing is sent from the web UI.
SENDING_ROUTES = {
    ("/sending", "GET"),
    ("/sending/on", "POST"),
    ("/sending/off", "POST"),
}
# The household's key of listing search, and the read-only history of sightings.
SIGHTINGS_ROUTES = {
    ("/sightings", "GET"),
    ("/sightings/on", "POST"),
    ("/sightings/off", "POST"),
}
RUN_ROUTES = {
    ("/run", "GET"),
    ("/run/schedule", "POST"),
    ("/run/cycle", "POST"),
    ("/run/inbox", "POST"),
}

EXPECTED_ROUTES = {
    ("/", "GET"),
    ("/family", "GET"),
    ("/family/new", "GET"),
    ("/family/new", "POST"),
    ("/family/{token}/edit", "GET"),
    ("/family/{token}/edit", "POST"),
    ("/family/{token}/remove", "GET"),
    ("/family/{token}/remove", "POST"),
    ("/brokers", "GET"),
    ("/inbox", "GET"),
    ("/history", "GET"),
    ("/settings/household", "GET"),
    ("/settings/household", "POST"),
    ("/settings/mailbox", "GET"),
    ("/settings/mailbox", "POST"),
    ("/settings/mailbox/outlook/connect", "POST"),
    ("/settings/mailbox/outlook/finish", "POST"),
    ("/settings/mailbox/outlook/cancel", "POST"),
    ("/settings/mailbox/outlook/disconnect", "POST"),
    ("/settings/brokers", "GET"),
    ("/settings/brokers", "POST"),
    ("/settings/letters", "GET"),
    ("/settings/letters", "POST"),
    *RUN_ROUTES,
    *SENDING_ROUTES,
    *SIGHTINGS_ROUTES,
}


def test_the_ui_has_no_route_that_sends_searches_or_changes_the_gate(data_dir):
    app = _app(data_dir, LOCAL).app
    routes = set()
    for route in app.routes:
        if getattr(route, "methods", None) is None:
            assert route.path == "/static"  # the stylesheet mount
            continue
        for method in route.methods - {"HEAD"}:
            routes.add((route.path, method))
    assert routes == EXPECTED_ROUTES
    for path, method in routes:
        for word in ("send", "search", "scan", "gate", "run", "open", "link", "approve"):
            assert (
                word not in path or (path, method) in RUN_ROUTES | SENDING_ROUTES | SIGHTINGS_ROUTES
            )


FORBIDDEN_IMPORTS = (
    "dbr.outbox",
    "dbr.mail",
    "dbr.workflow",
    "dbr.agents",
    "dbr.llm",
    "dbr.search",
    "dbr.cli",
    "smtplib",
    "imaplib",
    "urllib.request",
    "httpx",
    "playwright",
    "socket",
    "dbr.jobs",  # the web UI starts no job: it only writes a request
    "azure.mgmt",
)


# The only mail code the UI may use: the mail vault (settings in, never a message), the
# connection check (log in and leave) and Microsoft sign-in (tokens, no mail code). All
# three are held to that below.
ALLOWED_MAIL_IMPORTS = {"dbr.mail.vault", "dbr.mail.check", "dbr.mail.oauth"}


def _imports(tree: ast.AST) -> list[str]:
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
    return names


def test_the_ui_code_cannot_send_search_or_open_links():
    used = set()
    for f in (ROOT / "src" / "dbr" / "web").glob("*.py"):
        for name in _imports(ast.parse(f.read_text())):
            if name in ALLOWED_MAIL_IMPORTS:
                used.add(name)
                continue
            assert not name.startswith(FORBIDDEN_IMPORTS), (f.name, name)
        assert "DBR_SENDING_ENABLED" not in f.read_text() or f.name == "__init__.py"
    assert used == ALLOWED_MAIL_IMPORTS


# Calls that would send, read or change mail. The check module only logs in and leaves.
MAIL_ACTIONS = {
    "send_message",
    "sendmail",
    "mail",
    "rcpt",
    "data",
    "fetch",
    "uid",
    "search",
    "store",
    "expunge",
    "append",
    "copy",
    "move",
    "noop",
}


def test_the_connection_check_only_logs_in_and_the_vault_holds_no_mail_code():
    check = ast.parse((ROOT / "src" / "dbr" / "mail" / "check.py").read_text())
    for node in ast.walk(check):
        if isinstance(node, ast.Attribute):
            assert node.attr not in MAIL_ACTIONS, node.attr
    assert set(_imports(check)) <= {
        "__future__",
        "asyncio",
        "concurrent.futures",
        "dataclasses",
        "threading",
        "dbr.mail.imap",
        "dbr.mail.oauth",
        "dbr.mail.smtp",
        "dbr.mail.vault",
    }
    vault = ast.parse((ROOT / "src" / "dbr" / "mail" / "vault.py").read_text())
    for name in _imports(vault):
        if name == "dbr.mail.oauth":
            continue  # the sign-in's record and constants; held to no mail code below
        assert not name.startswith(("smtplib", "imaplib", "socket", "dbr.mail.", "urllib")), name
    oauth = ast.parse((ROOT / "src" / "dbr" / "mail" / "oauth.py").read_text())
    for name in _imports(oauth):
        assert not name.startswith(("smtplib", "imaplib", "socket", "urllib", "http")), name
    for node in ast.walk(oauth):
        if isinstance(node, ast.Attribute):
            assert node.attr not in MAIL_ACTIONS, node.attr


def test_sending_setting_is_read_only_in_the_ui(client, data_dir):
    for path in ("/", "/family"):
        html = client.get(path).text
        for form in re.findall(r"<form.*?</form>", html, re.S):
            assert "sending" not in form.lower()


def test_save_household_is_atomic_private_and_keeps_bounded_backups(tmp_path):
    from dbr.profiles import MAX_BACKUPS, save_household

    household = load_household(EXAMPLE)
    path, backups = tmp_path / "household.yaml", tmp_path / "data" / "backups"
    assert save_household(path, household, backups) is None  # nothing to back up yet
    for _ in range(MAX_BACKUPS + 5):
        assert save_household(path, household, backups) is not None
    assert len(list(backups.glob("household-*.yaml"))) == MAX_BACKUPS
    assert load_household(path) == household
    assert path.stat().st_mode & 0o777 == 0o600
    assert not list(tmp_path.glob(".household-*")) and not list(backups.glob(".backup-*"))


# --- review fixes: last member, rebinding, binding, CSRF bytes, scopes, body cap -------


def _tokens(client) -> list[str]:
    return re.findall(r'href="/family/([0-9a-f]{20})/edit"', client.get("/family").text)


def test_every_write_leaves_a_loadable_file_and_the_last_member_stays(client, data_dir):
    path = data_dir / "household.yaml"
    r = client.post("/family/new", data={**NEW_MEMBER, **_new_form(client)})
    assert r.status_code == 200 and len(load_household(path).members) == 4
    token = _tokens(client)[3]
    edit = _form_fields(client.get(f"/family/{token}/edit").text)
    r = client.post(f"/family/{token}/edit", data={**NEW_MEMBER, **edit, "relatives": ""})
    assert r.status_code == 200 and load_household(path).member("grandparent-1")
    while len(load_household(path).members) > 1:
        token = _tokens(client)[0]
        page = client.get(f"/family/{token}/remove")
        r = client.post(f"/family/{token}/remove", data=_form_fields(page.text))
        assert r.status_code == 200
        assert load_household(path).members  # loads again after every write
    last = _tokens(client)[0]
    page = client.get(f"/family/{last}/remove")
    assert "at least one member" in page.text and 'class="danger"' not in page.text
    before = path.read_text()
    fields = _new_form(client)  # the remove page has no form now: post one anyway
    r = client.post(f"/family/{last}/remove", data=fields)
    assert r.status_code == 400
    assert "a household needs at least one member; add another first" in r.text.lower()
    assert path.read_text() == before and len(load_household(path).members) == 1


def test_dump_never_drops_required_keys():
    import yaml

    from dbr.models import Household
    from dbr.profiles import dump_household

    empty = Household.model_construct(id="h", residence_state="NC", members=[])
    assert yaml.safe_load(dump_household(empty))["members"] == []


def test_save_refuses_a_household_without_members(tmp_path):
    from dbr.models import Household
    from dbr.profiles import ProfileError, save_household

    empty = Household.model_construct(id="h", residence_state="NC", members=[])
    with pytest.raises(ProfileError):
        save_household(tmp_path / "household.yaml", empty, tmp_path / "backups")
    assert not (tmp_path / "household.yaml").exists()


ATTACKER = "http://attacker.test:8000"


def test_local_mode_refuses_a_foreign_host(data_dir):
    path = data_dir / "household.yaml"
    before = path.read_text()
    c = TestClient(_app(data_dir, LOCAL), base_url=ATTACKER)
    for p in ("/", "/family", "/static/dbr.css"):
        r = c.get(p)
        assert r.status_code == 400 and "Avery" not in r.text
        assert r.headers["content-security-policy"] == CSP
    r = c.post("/family/new", data=NEW_MEMBER)
    assert r.status_code == 400 and path.read_text() == before


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.1:9", "localhost:8000", "[::1]:8000"])
def test_local_mode_accepts_loopback_hosts(data_dir, host):
    c = TestClient(_app(data_dir, LOCAL), base_url=LOOPBACK)
    assert c.get("/", headers={"host": host}).status_code == 200


@pytest.mark.parametrize("host", ["127.0.0.2", "localhost.attacker.test", "", "[::2]:80"])
def test_local_mode_refuses_other_hosts(data_dir, host):
    c = TestClient(_app(data_dir, LOCAL), base_url=LOOPBACK)
    assert c.get("/", headers={"host": host}).status_code == 400


def _local_post(c, extra: dict[str, str]):
    fields = _form_fields(c.get("/family/new").text)
    return c.post("/family/new", data={**NEW_MEMBER, **fields}, headers=extra)


@pytest.mark.parametrize(
    "headers",
    [
        {"origin": "http://attacker.test:8000"},
        {"origin": "http://127.0.0.1:9999"},
        {"origin": "https://127.0.0.1:8000"},
        {"origin": "null"},
        {"sec-fetch-site": "cross-site"},
    ],
)
def test_local_mode_refuses_cross_site_posts(data_dir, headers):
    path = data_dir / "household.yaml"
    before = path.read_text()
    c = TestClient(_app(data_dir, LOCAL), base_url=LOOPBACK)
    assert _local_post(c, headers).status_code == 403
    assert path.read_text() == before


def test_local_mode_accepts_same_origin_posts(data_dir):
    c = TestClient(_app(data_dir, LOCAL), base_url=LOOPBACK)
    same = {"origin": LOOPBACK, "sec-fetch-site": "same-origin"}
    r = _local_post(c, same)
    assert r.status_code == 200 and "Casey Example" in r.text


@pytest.mark.parametrize(
    "headers",
    [
        {"origin": "https://attacker.test"},
        {"origin": "http://testserver"},
        {"origin": "null"},
        {"sec-fetch-site": "cross-site"},
    ],
)
def test_entra_mode_refuses_cross_site_posts(client, data_dir, headers):
    path = data_dir / "household.yaml"
    before = path.read_text()
    fields = _new_form(client)
    r = client.post("/family/new", data={**NEW_MEMBER, **fields}, headers=headers)
    assert r.status_code == 403 and path.read_text() == before


def test_entra_mode_accepts_same_origin_posts(client):
    fields = _new_form(client)
    same = {"origin": "https://testserver", "sec-fetch-site": "same-origin"}
    r = client.post("/family/new", data={**NEW_MEMBER, **fields}, headers=same)
    assert r.status_code == 200 and "Casey Example" in r.text


def test_cli_web_binds_loopback_by_default(monkeypatch, tmp_path):
    monkeypatch.setenv("DBR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DBR_WEB_SECRET", SECRET)
    monkeypatch.setenv("CONTAINER_APP_NAME", "ca-test-web")
    monkeypatch.delenv("DBR_WEB_AUTH", raising=False)
    called = []
    monkeypatch.setattr("uvicorn.run", lambda app, **k: called.append(k))
    assert main(["web"]) == 0
    assert called[0]["host"] == "127.0.0.1"
    assert main(["web", "--host", "0.0.0.0"]) == 0  # what the container app passes
    assert called[1]["host"] == "0.0.0.0"


def test_cli_web_entra_outside_container_apps_refuses_to_start(capsys, monkeypatch):
    monkeypatch.delenv("DBR_WEB_AUTH", raising=False)
    monkeypatch.delenv("CONTAINER_APP_NAME", raising=False)
    monkeypatch.setenv("DBR_WEB_SECRET", SECRET)
    called = []
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: called.append(k))
    assert main(["web"]) == 2 and not called
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and "CONTAINER_APP_NAME" in err[0] and "--local" in err[0]


def test_entra_settings_need_container_apps():
    with pytest.raises(WebSettingsError, match="CONTAINER_APP_NAME"):
        WebSettings.from_env({"DBR_WEB_SECRET": SECRET})
    assert WebSettings.from_env({"DBR_WEB_SECRET": SECRET, **ACA}).auth is AuthMode.ENTRA
    assert WebSettings.from_env({}, local=True).auth is AuthMode.LOCAL  # not needed locally


def test_csrf_check_with_non_ascii_values_refuses_without_error():
    from dbr.web.security import Csrf

    csrf = Csrf(ENTRA)
    token, cookie = csrf.new_cookie(OWNER)
    assert csrf.check(cookie, OWNER, token)
    assert not csrf.check(cookie, OWNER, token + "é")
    assert not csrf.check("é." + cookie.split(".")[1], OWNER, token)
    assert not csrf.check(token + ".é", OWNER, token)
    assert csrf.token_from_cookie("ä.ö", OWNER) is None


def test_non_ascii_csrf_cookie_or_token_is_403(client, data_dir):
    fields = _new_form(client)
    name = "__Host-dbr_csrf"
    raw = f"{name}=éé.é".encode("latin-1")
    fresh = TestClient(client.app, base_url="https://testserver")
    fresh.headers["X-MS-CLIENT-PRINCIPAL-ID"] = OWNER
    r = fresh.post("/family/new", data={**NEW_MEMBER, **fields}, headers={"cookie": raw})
    assert r.status_code == 403
    r = client.post("/family/new", data={**NEW_MEMBER, **fields, "csrf_token": "été"})
    assert r.status_code == 403


async def _run_scope(app, scope_type: str) -> list[dict]:
    sent: list[dict] = []
    called: list[str] = []

    async def inner(scope, receive, send):
        called.append(scope["type"])

    guard = type(app)(inner, LOCAL)

    async def receive():
        return {"type": f"{scope_type}.connect"}

    async def send(message):
        sent.append(message)

    await guard({"type": scope_type, "headers": [(b"host", b"127.0.0.1")]}, receive, send)
    return [called, sent]


async def test_guard_passes_lifespan_and_refuses_websockets(data_dir):
    app = _app(data_dir, LOCAL)
    called, sent = await _run_scope(app, "lifespan")
    assert called == ["lifespan"] and sent == []
    called, sent = await _run_scope(app, "websocket")
    assert called == [] and sent and sent[0]["type"] == "websocket.close"
    called, sent = await _run_scope(app, "something-else")
    assert called == []


def test_websocket_is_refused_by_the_app(data_dir):
    from starlette.websockets import WebSocketDisconnect

    c = TestClient(_app(data_dir, LOCAL), base_url=LOOPBACK)
    with pytest.raises(WebSocketDisconnect), c.websocket_connect("/ws"):
        pass


def test_form_body_cap_applies_to_chunked_bodies(client, data_dir):
    from dbr.web.app import MAX_FORM_BYTES

    path = data_dir / "household.yaml"
    before = path.read_text()
    fields = _new_form(client)
    prefix = "&".join(f"{k}={v}" for k, v in fields.items()).encode()

    def chunks():
        yield prefix + b"&full_name="
        for _ in range(MAX_FORM_BYTES // 1024 + 2):
            yield b"a" * 1024

    r = client.post(
        "/family/new",
        content=chunks(),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code == 413 and path.read_text() == before
    big = {**NEW_MEMBER, **fields, "relatives": "a" * (MAX_FORM_BYTES + 1)}
    assert client.post("/family/new", data=big).status_code == 413


def test_backups_are_private_and_pruned_by_age_and_count(tmp_path):
    import os
    from datetime import UTC, datetime, timedelta

    from dbr.profiles import MAX_BACKUP_AGE, MAX_BACKUPS, save_household

    household = load_household(EXAMPLE)
    path, backups = tmp_path / "household.yaml", tmp_path / "data" / "backups"
    save_household(path, household, backups)
    now = datetime(2026, 12, 14, tzinfo=UTC)
    backups.mkdir(parents=True)
    old = now - MAX_BACKUP_AGE - timedelta(days=1)
    recent = now - MAX_BACKUP_AGE + timedelta(days=1)
    for stamp in (old, recent):
        f = backups / f"household-{stamp.strftime('%Y%m%dT%H%M%S%fZ')}.yaml"
        f.write_text("old")
        os.utime(f, (stamp.timestamp(), stamp.timestamp()))
    other = backups / "notes.txt"
    other.write_text("kept")
    save_household(path, household, backups, now=now)
    names = sorted(p.name for p in backups.glob("household-*.yaml"))
    assert len(names) == 2 and old.strftime("%Y%m%d") not in "".join(names)
    assert recent.strftime("%Y%m%dT%H%M%S") in names[0]
    assert other.exists()
    assert backups.stat().st_mode & 0o777 == 0o700
    for i in range(MAX_BACKUPS + 3):
        save_household(path, household, backups, now=now + timedelta(seconds=i + 1))
    assert len(list(backups.glob("household-*.yaml"))) == MAX_BACKUPS


def test_backups_dir_is_created_private(tmp_path):
    from dbr.profiles import save_household

    household = load_household(EXAMPLE)
    path, backups = tmp_path / "household.yaml", tmp_path / "data" / "backups"
    save_household(path, household, backups)
    save_household(path, household, backups)
    assert backups.stat().st_mode & 0o777 == 0o700


def test_remove_page_says_how_long_backups_are_kept(client):
    token = _tokens(client)[0]
    assert "up to 30 days" in client.get(f"/family/{token}/remove").text


@pytest.mark.parametrize("line", ["Springfield, ZZ", "Springfield, XX", "Lakeside, QQ"])
def test_unknown_state_codes_are_refused(client, data_dir, line):
    path = data_dir / "household.yaml"
    before = path.read_text()
    r = client.post("/family/new", data={**NEW_MEMBER, "addresses": line, **_new_form(client)})
    assert r.status_code == 400 and "addresses:" in r.text and "ZZ" not in r.text.split("<form")[0]
    assert path.read_text() == before


@pytest.mark.parametrize("line", ["Washington, DC", "San Juan, PR", "Hagatna, gu", "Austin, TX"])
def test_states_dc_and_territories_are_accepted(client, data_dir, line):
    r = client.post("/family/new", data={**NEW_MEMBER, "addresses": line, **_new_form(client)})
    assert r.status_code == 200 and "Casey Example" in r.text


def test_edit_form_explains_what_happens_to_streets(client):
    token = _tokens(client)[0]
    text = client.get(f"/family/{token}/edit").text
    assert "street or postal code" in text and "same city" in text


# --- review follow-ups ---------------------------------------------------------------------


@pytest.mark.parametrize("value", ["none", "none,", "None", "nobody, owner-object-id", ""])
def test_a_placeholder_allow_list_matches_no_one(data_dir, value):
    env = {"DBR_WEB_SECRET": SECRET, "DBR_WEB_ALLOWED_PRINCIPAL_IDS": value, **ACA}
    web = WebSettings.from_env(env)
    assert web.allowed_principal_ids == frozenset()
    c = TestClient(_app(data_dir, web), base_url="https://testserver")
    for who in ("none", "None", "nobody", OWNER, GUID, ""):
        assert c.get("/", headers={"X-MS-CLIENT-PRINCIPAL-ID": who}).status_code == 403


def test_only_guid_entries_of_the_allow_list_count(data_dir):
    env = {"DBR_WEB_SECRET": SECRET, "DBR_WEB_ALLOWED_PRINCIPAL_IDS": f"none,{GUID}", **ACA}
    web = WebSettings.from_env(env)
    assert web.allowed_principal_ids == {GUID}
    c = TestClient(_app(data_dir, web), base_url="https://testserver")
    assert c.get("/", headers={"X-MS-CLIENT-PRINCIPAL-ID": GUID.upper()}).status_code == 200
    assert c.get("/", headers={"X-MS-CLIENT-PRINCIPAL-ID": "none"}).status_code == 403


async def _asgi(app, method: str, path: str, headers: list[tuple[bytes, bytes]], body=b""):
    sent: list[dict] = []
    events = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return events.pop(0) if events else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 443),
    }
    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"]


@pytest.mark.parametrize("length", ["²".encode("latin-1"), b"\xb9", b"12a", b"-1"])
async def test_a_non_ascii_digit_content_length_is_refused_not_an_error(data_dir, length):
    path = data_dir / "household.yaml"
    before = path.read_text()
    app = _app(data_dir, ENTRA)
    headers = [
        (b"host", b"testserver"),
        (b"x-ms-client-principal-id", OWNER.encode()),
        (b"content-type", b"application/x-www-form-urlencoded"),
        (b"content-length", length),
    ]
    status = await _asgi(app, "POST", "/family/new", headers, b"full_name=x")
    assert status in (400, 413)
    assert path.read_text() == before


@pytest.mark.parametrize("host", ["localhost:²", "127.0.0.1:\u00b9", "[::1]:\u00b3"])
async def test_local_mode_refuses_a_non_ascii_digit_port(data_dir, host):
    app = _app(data_dir, LOCAL)
    status = await _asgi(app, "GET", "/", [(b"host", host.encode("latin-1"))])
    assert status == 400


@pytest.mark.parametrize("name", ["", "   ", "\t \u00a0 "])
def test_a_blank_full_name_is_refused_and_nothing_is_written(client, data_dir, name):
    path = data_dir / "household.yaml"
    before = path.read_text()
    r = client.post("/family/new", data={**NEW_MEMBER, "full_name": name, **_new_form(client)})
    assert r.status_code == 400 and "full_name:" in r.text
    assert path.read_text() == before and not (data_dir / "backups").exists()
    token = _tokens(client)[0]
    edit = _form_fields(client.get(f"/family/{token}/edit").text)
    r = client.post(f"/family/{token}/edit", data={**NEW_MEMBER, **edit, "full_name": name})
    assert r.status_code == 400 and "full_name:" in r.text
    assert path.read_text() == before


def test_apply_member_refuses_a_blank_name_directly():
    from dbr.web.family import MemberForm, apply_member

    household = load_household(EXAMPLE)
    form = MemberForm(id="x-1", full_name="  ", consent="agreed")
    updated, errors = apply_member(household, form)
    assert updated is None and any(e.startswith("full_name:") for e in errors)


# --- the request ledger on the pages ---------------------------------------------------

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
LEDGER_STATES = [
    ("queued", "queued"),
    ("waiting", "waiting for reply"),
    ("reminder", "reminder sent"),
    ("final", "final notice sent"),
    ("confirmed", "confirmed"),
    ("no-record", "no record"),
    ("no-answer", "no answer"),
    ("refused", "refused"),
    ("unresolved", "unresolved"),
    ("uncertain", "not certain it was sent"),
]


def _ledger_data(tmp_path, brokers: list[str]):
    d = tmp_path / "data"
    d.mkdir()
    shutil.copy(EXAMPLE, d / "household.yaml")
    catalog = d / "catalog.yaml"
    catalog.write_text(
        "brokers:\n"
        + "".join(
            f"  - {{id: {b}, name: Broker {b}, domain: {b}.test, kind: people_search,"
            f" privacy_email: privacy@{b}.test}}\n"
            for b in brokers
        )
    )
    return d, catalog


def _act(key: str, broker: str, letter=LetterKind.DIRECT, person="parent-1") -> RemovalAction:
    return RemovalAction(
        household_id=HID,
        person_id=person,
        broker_id=broker,
        listing_key=key,
        channel=Channel.EMAIL,
        legal_basis=LegalBasis.VOLUNTARY,
        to=f"privacy@{broker}.test",
        subject="s",
        body="b",
        letter=letter,
        listing_url="https://listing.test/1",
    )


def _send(led: Ledger, key: str, broker: str, letter=LetterKind.DIRECT, outcome="sent", at=T0):
    if letter in (LetterKind.LISTING, LetterKind.DIRECT):
        led.queue(letter, "parent-1", broker, key, "https://listing.test/1", T0)
    res = led.reserve(_act(key, broker, letter), at)
    assert isinstance(res, Reservation)
    led.finish(res, outcome, at)


def _site(d, catalog) -> TestClient:
    app = create_app(_settings(d), ENTRA, catalog=catalog)
    c = TestClient(app, base_url="https://testserver")
    c.headers["X-MS-CLIENT-PRINCIPAL-ID"] = OWNER
    return c


def _cell(html: str, broker: str) -> str:
    row = re.search(rf'<th scope="row">Broker {broker}.*?</tr>', html, re.S)
    assert row, broker
    return re.findall(r'<span class="st st-(\w+)">([^<]*)</span>', row.group(0))[0][1]


def test_each_ledger_state_renders_in_the_brokers_cell(tmp_path):
    names = [n for n, _ in LEDGER_STATES]
    d, catalog = _ledger_data(tmp_path, names)
    led = Ledger(d, HID)
    keys = {n: f"{i:016x}" for i, n in enumerate(names, start=1)}
    led.queue(LetterKind.DIRECT, "parent-1", "queued", keys["queued"], None, T0)
    for n in names[1:]:
        _send(led, keys[n], n, outcome="uncertain" if n == "uncertain" else "sent")
    later = T0 + timedelta(days=1)
    _send(led, keys["reminder"], "reminder", LetterKind.REMINDER, at=later)
    _send(led, keys["final"], "final", LetterKind.FINAL_NOTICE, at=later)
    for n, state in (
        ("confirmed", ThreadState.CONFIRMED),
        ("no-record", ThreadState.NO_RECORD),
        ("no-answer", ThreadState.NO_ANSWER),
        ("refused", ThreadState.REFUSED),
        ("unresolved", ThreadState.UNRESOLVED),
    ):
        assert led.close(keys[n], state, T0)
    page = _site(d, catalog).get("/brokers").text
    for broker, label in LEDGER_STATES:
        assert _cell(page, broker) == label, broker


def test_a_corrupt_ledger_is_a_notice_not_an_error_page(tmp_path):
    d, catalog = _ledger_data(tmp_path, ["acme"])
    (d / "requests").mkdir()
    (d / "requests" / f"{HID}.json").write_text("{not json")
    c = _site(d, catalog)
    for path in ("/", "/brokers"):
        r = c.get(path)
        assert r.status_code == 200, path
        assert "request ledger could not be read" in r.text
        assert "{not json" not in r.text
    assert (d / "requests" / f"{HID}.json").read_text() == "{not json"


def test_the_pages_never_write_the_ledger(tmp_path):
    d, catalog = _ledger_data(tmp_path, ["acme"])
    c = _site(d, catalog)
    for path in ("/", "/brokers", "/run", "/sending", "/history"):
        assert c.get(path).status_code == 200
    assert not (d / "requests").exists()
    _send(Ledger(d, HID), "a" * 16, "acme")
    before = (d / "requests" / f"{HID}.json").read_bytes()
    for path in ("/", "/brokers", "/run", "/sending", "/history"):
        c.get(path)
    assert (d / "requests" / f"{HID}.json").read_bytes() == before


def test_overview_counts_come_from_the_ledger_where_it_has_the_thread(tmp_path):
    d, catalog = _ledger_data(tmp_path, ["acme"])
    led = Ledger(d, HID)
    led.queue(LetterKind.DIRECT, "parent-1", "acme", "1" * 16, None, T0)
    _send(led, "2" * 16, "acme")
    _send(led, "3" * 16, "acme")
    assert led.close("3" * 16, ThreadState.CONFIRMED, T0)
    page = _site(d, catalog).get("/").text
    # requests written, sent, confirmed removed, waiting: queued and sent wait, confirmed is done.
    assert _num_cells(page, "Avery Example") == [3, 2, 1, 2]


def test_follow_ups_held_failed_or_duplicate_never_change_a_sent_request():
    lines = [
        _line(
            "search",
            "2026-12-01T10:00:00+00:00",
            person_id="parent-1",
            broker_id="acme",
            status="found",
        ),
        _line(
            "outbox",
            "2026-12-01T10:00:01+00:00",
            person_id="parent-1",
            broker_id="acme",
            listing_key=K1,
            status="sent",
            status_reason="m",
            letter="listing",
        ),
        _line(
            "outbox_reserved",
            "2026-12-02T10:00:01+00:00",
            person_id="parent-1",
            broker_id="acme",
            listing_key=K1,
            letter="reminder",
        ),
        _line(
            "outbox",
            "2026-12-02T10:00:02+00:00",
            person_id="parent-1",
            broker_id="acme",
            listing_key=K1,
            status="held",
            status_reason="sending is off",
            letter="reminder",
        ),
        _line(
            "outbox",
            "2026-12-03T10:00:02+00:00",
            person_id="parent-1",
            broker_id="acme",
            listing_key=K1,
            status="failed",
            status_reason="x",
            letter="final_notice",
        ),
        _line(
            "outbox_duplicate",
            "2026-12-04T10:00:02+00:00",
            person_id="parent-1",
            broker_id="acme",
            listing_key=K1,
            letter="listing",
        ),
        _line(
            "outbox",
            "2026-12-05T10:00:02+00:00",
            person_id="parent-1",
            broker_id="acme",
            listing_key=K1,
            status="held",
            status_reason="sending is off",
            letter="listing",
        ),
    ]
    status = build_status(lines)
    assert status.cells[("parent-1", "acme")] == "sent"
    assert status.people["parent-1"].sent == 1 and status.people["parent-1"].waiting == 1


def test_history_shows_the_new_steps_and_the_letter_kind(tmp_path):
    d, catalog = _ledger_data(tmp_path, ["acme"])
    (d / "evidence").mkdir()
    with (d / "evidence" / f"{HID}.jsonl").open("w") as fh:
        for step in ("outbox_reserved", "outbox_duplicate"):
            fh.write(
                json.dumps(
                    _line(
                        step,
                        "2026-12-01T10:00:00+00:00",
                        person_id="parent-1",
                        broker_id="acme",
                        listing_key=K1,
                        letter="direct",
                        law_state=None,
                        response_days=30,
                        name="Secret Name",
                        to="x@y.test",
                    )
                )
                + "\n"
            )
    page = _site(d, catalog).get("/history").text
    assert "outbox_reserved" in page and "outbox_duplicate" in page
    assert "letter <code>direct</code>" in page and "response_days <code>30</code>" in page
    assert "Secret Name" not in page and "x@y.test" not in page


NO_BROWSER = ("playwright", "selenium", "pyppeteer", "webbrowser", "dbr.search")


def test_the_inbox_and_mail_code_import_no_browser_or_search_module():
    files = [ROOT / "src/dbr/agents/inbox.py", *sorted((ROOT / "src/dbr/mail").glob("*.py"))]
    assert len(files) > 2
    for path in files:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            else:
                continue
            for name in names:
                bad = any(name == b or name.startswith(b + ".") for b in NO_BROWSER)
                assert not bad, (path.name, name)


def test_the_referrer_policy_lets_the_site_post_to_itself(client):
    """Under "no-referrer" a browser sends "Origin: null" and no Referer on a form post
    (Fetch: the Origin of a non-GET request with that policy is serialized as null), so
    built-in sign-in's cross-site check and the app's own origin check refuse every
    save. "same-origin" sends the site's own origin to itself and nothing elsewhere."""
    page = client.get("/settings/household")
    assert page.headers["referrer-policy"] == "same-origin"
    assert '<meta name="referrer" content="same-origin">' in page.text
    assert "no-referrer" not in page.text
