"""The published demo, and the one thing it must never do.

`tests/fixtures/real/` holds a genuine GSTR-2B belonging to third parties.
Keeping it on disk to test a parser against real field names is fair use of
public data. Serving it from a public URL, where anyone can read a supplier
list and what that business bought, is republishing somebody's ledger.

The build has a check that stands between those two. This file exists because
a check nobody has watched fail is not a check.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

from build_demo import GSTIN, _real_identifiers, find_third_party_data  # noqa: E402

REAL = ROOT / "tests" / "fixtures" / "real"
DEMO = ROOT / "dist" / "demo"


# -- the guard itself -----------------------------------------------------


def test_the_third_party_identifiers_are_actually_found():
    """If this returns nothing, every leak check below passes vacuously."""
    identifiers = _real_identifiers()
    assert len(identifiers) > 20, identifiers
    assert all(GSTIN.fullmatch(g) for g in identifiers)


def test_the_leak_check_catches_a_planted_identifier(tmp_path):
    """The check, watched failing, on data shaped like the real thing."""
    forbidden = _real_identifiers()
    planted = sorted(forbidden)[0]

    (tmp_path / "clean.json").write_text(
        json.dumps({"gstin": "29AABCS1429B1ZQ"}), encoding="utf-8"
    )
    (tmp_path / "leaked.json").write_text(
        json.dumps({"supplier": planted}), encoding="utf-8"
    )

    found = find_third_party_data(tmp_path, forbidden)
    assert "leaked.json" in found
    assert found["leaked.json"] == {planted}
    assert "clean.json" not in found


def test_the_leak_check_passes_a_directory_that_is_clean(tmp_path):
    (tmp_path / "fine.json").write_text('{"a": 1}', encoding="utf-8")
    assert find_third_party_data(tmp_path, _real_identifiers()) == {}


# -- the built demo -------------------------------------------------------


needs_build = pytest.mark.skipif(
    not DEMO.exists(), reason="run tools/build_demo.py first"
)


@needs_build
def test_the_built_demo_carries_no_third_party_data():
    """The assertion the whole build exists to make."""
    leaked = find_third_party_data(DEMO, _real_identifiers())
    assert leaked == {}, leaked


@needs_build
def test_the_demo_ships_only_fabricated_figures():
    """Every document in the shipped result traces to a synthetic export."""
    payload = json.loads((DEMO / "demo-result.json").read_text(encoding="utf-8"))
    files = {export["file"] for export in payload["exports"]}

    assert files
    assert all(name.startswith("synthetic_") for name in files), files
    assert all(export["synthetic"] for export in payload["exports"])


@needs_build
def test_the_demo_has_no_server_to_upload_to():
    """A static build must not carry anything that looks like an endpoint."""
    assert not (DEMO / "api").exists()
    for path in DEMO.iterdir():
        assert path.suffix in {
            ".html", ".css", ".js", ".json", ".txt", ".xlsx",
            ".mp4", ".webm", ".jpg",
        }, path


@needs_build
def test_the_build_output_carries_no_deploy_state():
    """`vercel deploy` writes its project link into whatever directory it runs in.

    Left there it would be uploaded with the next deployment and, worse,
    committed - and a build artifact that quietly accumulates state from the
    last deploy is no longer reproducible from source. The link belongs at the
    repository root.
    """
    strays = [p.name for p in DEMO.iterdir() if p.name.startswith(".")]
    assert strays == [], strays


@needs_build
def test_the_demo_result_is_the_shape_the_page_expects():
    payload = json.loads((DEMO / "demo-result.json").read_text(encoding="utf-8"))
    for key in ("reconciliation", "exception_rows", "matches", "actions", "itc"):
        assert key in payload, key
    assert payload["reconciliation"]["matched"] > 0
    assert len(payload["exception_rows"]) == payload["reconciliation"]["exceptions"]


@needs_build
def test_the_demo_mapping_is_the_shape_the_page_expects():
    mapping = json.loads((DEMO / "demo-mapping.json").read_text(encoding="utf-8"))
    assert mapping["preview"]
    assert mapping["mapping"]["headers"]
    assert mapping["mapping"]["proposals"]
