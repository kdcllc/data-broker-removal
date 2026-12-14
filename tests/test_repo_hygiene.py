"""This repo is public. Guard against personal data landing in it."""

import re
import subprocess

import pytest

from .conftest import ROOT

ALLOWED_YAML_WITH_PEOPLE = {"examples/household.example.yaml"}


def tracked_files() -> list[str]:
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    out = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    return [line for line in out.splitlines() if line]


def test_no_household_files_tracked_except_the_example():
    for f in tracked_files():
        if re.search(r"household[^/]*\.ya?ml$", f):
            assert f in ALLOWED_YAML_WITH_PEOPLE, f


def test_example_household_uses_only_reserved_test_values():
    text = (ROOT / "examples" / "household.example.yaml").read_text()
    for email in re.findall(r"[\w.+-]+@([\w.-]+)", text):
        assert email.endswith(".test"), email
    for phone in re.findall(r"\b\d{3}-\d{4}\b", text):
        assert phone.startswith("555-01"), phone  # reserved fictional range


def test_fixtures_use_only_reserved_test_domains():
    for f in (ROOT / "tests" / "fixtures").rglob("*"):
        if not f.is_file():
            continue
        text = f.read_text()
        for domain in re.findall(r"[\w.+-]+@([\w.-]+)", text):
            assert domain.endswith(".test"), (f.name, domain)
        for host in re.findall(r"https?://([\w.-]+)", text):
            assert host.endswith(".test"), (f.name, host)
