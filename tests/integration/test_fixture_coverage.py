"""Guards the fixture set against drift.

Every assertion elsewhere in this suite is only as strong as the scenarios the
fixtures actually contain. A generator change that quietly stopped emitting
cross-period amendments would leave those tests passing while testing nothing.

So each required scenario is counted here, and a count of zero fails loudly
with the name of what went missing.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

from itc_guard.matching.amendments import resolve_amendments
from itc_guard.models import AmendmentState, DocSection
from itc_guard.parsers.gstr2b import parse_file

ROOT = Path(__file__).resolve().parents[1] / "fixtures"
EXPORTS = ROOT / "gstr2b"


@pytest.fixture(scope="module")
def truth() -> list[dict]:
    payload = json.loads(
        (ROOT / "synthetic_ground_truth.json").read_text(encoding="utf-8")
    )
    return payload["documents"]


@pytest.fixture(scope="module")
def resolved():
    paths = sorted(EXPORTS.glob("*.json"))
    assert paths, "run tools/generate_synthetic_gstr2b.py first"
    return resolve_amendments(
        [doc for path in paths for doc in parse_file(path).documents]
    )


def _count(truth: list[dict], tag: str) -> int:
    return sum(1 for entry in truth if tag in entry["planted"])


# -- amendment scenarios --------------------------------------------------


def test_the_fixtures_contain_a_cross_period_b2ba(resolved):
    crossing = [
        chain
        for chain in resolved.chains
        if chain.original is not None
        and chain.effective.section is DocSection.B2BA
        and chain.effective.return_period != chain.original.return_period
    ]
    assert crossing, "no cross-period b2ba in the fixtures"


def test_the_fixtures_contain_a_cross_period_cdnra(resolved):
    crossing = [
        chain
        for chain in resolved.chains
        if chain.original is not None
        and chain.effective.section is DocSection.CDNRA
        and chain.effective.return_period != chain.original.return_period
    ]
    assert crossing, "no cross-period cdnra in the fixtures"


def test_the_fixtures_contain_a_document_amended_twice(resolved, truth):
    assert _count(truth, "amended_twice") >= 1
    deep = [c for c in resolved.chains if c.depth >= 2 and not c.is_orphan]
    assert deep, "no chain with two or more amendments reached the resolver"


# -- all three orphan kinds ----------------------------------------------


@pytest.mark.parametrize(
    "tag,description",
    [
        ("orphan_original_outside_window", "original predates the loaded periods"),
        ("orphan_missing_reference", "amendment names no original at all"),
        (
            "orphan_unresolvable_reference",
            "original number matches several documents, date matches none",
        ),
    ],
)
def test_the_fixtures_contain_each_orphan_kind(truth, tag, description):
    assert _count(truth, tag) >= 1, f"no fixture case for: {description}"


def test_all_three_orphan_kinds_reach_the_resolver_as_orphans(resolved):
    orphans = resolved.orphans
    assert len(orphans) >= 3, f"only {len(orphans)} orphan(s) resolved"

    explanations = " || ".join(o.explanation for o in orphans)
    assert "not present in the loaded return periods" in explanations
    assert "carries no reference to the document it amends" in explanations
    assert "more than one loaded document carries that number" in explanations

    for orphan in orphans:
        assert orphan.state is AmendmentState.ORPHAN_AMENDMENT
        assert orphan.goes_to_matching is True


def test_an_unresolvable_orphan_leaves_its_candidate_originals_alone(resolved):
    """Declining to supersede must not damage the documents it could not pick."""
    ambiguous = [
        o
        for o in resolved.orphans
        if "more than one loaded document" in o.explanation
    ]
    assert ambiguous

    numbers = {o.document.document_number for o in ambiguous}
    candidates = [
        r
        for r in resolved.resolved
        if r.document.document_number in numbers
        and not r.document.section.is_amendment
    ]
    assert len(candidates) >= 2
    for candidate in candidates:
        assert candidate.state is AmendmentState.NOT_AMENDED
        assert candidate.goes_to_matching is True


# -- eligibility ----------------------------------------------------------


def test_the_fixtures_contain_ineligible_documents_with_a_reason(resolved):
    ineligible = [
        doc
        for doc in resolved.effective
        if not doc.itc_eligible and not doc.reverse_charge
    ]
    assert ineligible, "no ITC-ineligible documents in the fixtures"

    with_reason = [doc for doc in ineligible if doc.ineligibility_reason]
    assert with_reason, "no ineligible document carries a populated rsn"

    reasons = Counter(doc.ineligibility_reason for doc in with_reason)
    assert reasons, reasons


def test_the_fixtures_contain_reverse_charge_documents(resolved):
    assert [doc for doc in resolved.effective if doc.reverse_charge]


def test_every_parsed_document_records_where_its_eligibility_came_from(resolved):
    for doc in resolved.effective:
        assert doc.eligibility_basis.strip(), doc.doc_id
        assert doc.eligibility_basis.startswith("itcavl")


# -- conservation runs on the fixtures too --------------------------------


def test_conservation_holds_over_the_whole_fixture_set(resolved):
    report = resolved.conservation
    assert report.holds, report.describe()
    assert report.documents_balance
    assert report.value_balances
    assert report.superseded_contribution == 0
