import pytest

from dbr.catalog import load_catalog
from dbr.search import load_flows, load_skipped

FLOW = """
  - broker_id: alpha
    url_template: https://alpha.test/s?q={full}
    selectors: {card: .c, name: .n}
"""
SKIP = """
  - broker_id: beta
    reason: captcha
    checked: 2026-06-01
    note: CAPTCHA on results
"""


def write(tmp_path, flows="[]", skipped=None):
    text = f"flows: {flows}\n"
    if skipped is not None:
        text += f"skipped: {skipped}\n"
    p = tmp_path / "f.yaml"
    p.write_text(text)
    return p


def test_skipped_entries_load(tmp_path):
    p = write(tmp_path, skipped="\n" + SKIP)
    got = load_skipped(p)
    assert got["beta"].reason == "captcha"
    assert got["beta"].note == "CAPTCHA on results"


def test_bundled_file_is_empty():
    assert load_flows() == {}
    assert load_skipped() == {}


def test_file_without_skipped_key_still_loads(tmp_path):
    p = write(tmp_path)
    assert load_flows(p) == {}
    assert load_skipped(p) == {}


def test_duplicate_skipped_raises(tmp_path):
    with pytest.raises(ValueError, match="duplicate"):
        load_skipped(write(tmp_path, skipped="\n" + SKIP + SKIP))


def test_unknown_catalog_id_raises(tmp_path):
    p = write(tmp_path, skipped="\n" + SKIP)
    with pytest.raises(ValueError, match="not in the catalog"):
        load_skipped(p, load_catalog())


def test_both_flowed_and_skipped_raises(tmp_path):
    skip = SKIP.replace("beta", "alpha")
    with pytest.raises(ValueError, match="both"):
        load_flows(write(tmp_path, flows="\n" + FLOW, skipped="\n" + skip))


def test_bad_reason_and_multiline_note_raise(tmp_path):
    with pytest.raises(ValueError):
        load_skipped(write(tmp_path, skipped="\n" + SKIP.replace("captcha", "nope")))
    bad = SKIP.replace("CAPTCHA on results", '"a\\nb"')
    with pytest.raises(ValueError):
        load_skipped(write(tmp_path, skipped="\n" + bad))
