"""Host rules shared by the inbox, confirmation links and the search code."""

import pytest

from dbr.hosts import HOST_RE, host_allowed

DOMAIN = "peoplefinder.example.test"


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://peoplefinder.example.test/a", True),
        ("https://www.peoplefinder.example.test/a", True),
        ("https://PeopleFinder.Example.Test/a", True),
        ("http://peoplefinder.example.test/a", False),
        ("https://peoplefinder.example.test.elsewhere.test/a", False),
        ("https://evilpeoplefinder.example.test/a", False),
        ("https://user@peoplefinder.example.test/a", False),
        ("javascript:alert(1)", False),
        ("", False),
        ("https://evil.test\\.peoplefinder.example.test/x", False),
        ("https://evil.test\\\\peoplefinder.example.test/x", False),
        ("https://peoplefinder.example.test\t/x", False),
        ("https://peoplefinder.example.test:8443/x", True),
        ("https://peoplefinder.example.test:99999/x", False),
    ],
)
def test_host_allowed(url, ok):
    assert host_allowed(url, DOMAIN) is ok


@pytest.mark.parametrize(
    ("host", "ok"),
    [
        ("example.test", True),
        ("a-b.example.test", True),
        ("-bad.test", False),
        ("bad-.test", False),
        ("evil\\.test", False),
        ("a b.test", False),
        ("a%2eb.test", False),
        ("", False),
    ],
)
def test_host_re(host, ok):
    assert bool(HOST_RE.match(host)) is ok
