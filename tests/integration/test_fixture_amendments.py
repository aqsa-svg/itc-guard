"""Amendment semantics exercised over the generated fixtures, end to end.

Parses every period, deliberately out of order, resolves supersession across
the whole set, and checks the properties that protect the ITC figure.
"""

from __future__ import annotations

import json
import random
from decimal import Decimal
from pathlib import Path

import pytest

from itc_guard.matching.amendments import effective_itc, resolve_amendments
from itc_guard.models import AmendmentState, DocSection, DocType
from itc_guard.parsers.gstr2b import parse_file

ROOT = Path(__file__).resolve().parents[1] / "fixtures"
EXPORTS = ROOT / "gstr2b"


@pytest.fixture(scope="module")
def documents():
    paths = sorted(EXPORTS.glob("*.json"))
    assert paths, "run tools/generate_synthetic_gstr2b.py first"
    random.Random(11).shuffle(paths)  # load order must not matter
    return [doc for path in paths for doc in parse_file(path).documents]


@pytest.fixture(scope="module")
def truth():
    payload = json.loads(
        (ROOT / "synthetic_ground_truth.json").read_text(encoding="utf-8")
    )
    return payload["documents"]


@pytest.fixture(scope="module")
def resolved(documents):
    return resolve_amendments(documents)


def _tagged(truth, tag):
    return [entry for entry in truth if tag in entry["planted"]]


# -- the fixtures contain the shapes the resolver has to handle -----------


def test_the_fixtures_contain_every_amendment_shape(truth):
    for tag in (
        "amendment",
        "credit_note_amendment",
        "amended_twice",
        "cross_period_amendment",
        "orphan_amendment",
        "credit_note_against_invoice",
    ):
        assert _tagged(truth, tag), f"no fixture case for {tag}"


def test_cdnra_records_carry_the_original_note_reference():
    found = 0
    for path in sorted(EXPORTS.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        for block in payload["data"]["docdata"]["cdnra"]:
            for note in block["nt"]:
                found += 1
                assert note["ntnum"]
                assert note["ontnum"], "cdnra must name the note it amends"
                assert note["ontdt"]
    assert found > 0, "no cdnra records generated"


def test_credit_notes_are_issued_against_invoices_that_exist(truth):
    notes = _tagged(truth, "credit_note_against_invoice")
    assert notes

    numbers = {
        (entry["supplier_gstin"], entry["document_number"]) for entry in truth
    }
    for note in notes:
        assert note["relates_to_document"]
        assert (note["supplier_gstin"], note["relates_to_document"]) in numbers


def test_at_least_one_amendment_lands_in_a_later_period_than_its_original(
    resolved,
):
    cross_period = [
        chain
        for chain in resolved.chains
        if chain.original is not None
        and any(
            a.return_period != chain.original.return_period
            for a in chain.amendments
        )
    ]
    assert cross_period, "no cross-period supersession in the fixtures"


def test_a_credit_note_amendment_lands_in_a_later_period(resolved):
    note_chains = [
        chain
        for chain in resolved.chains
        if chain.effective.section is DocSection.CDNRA
        and chain.original is not None
    ]
    assert note_chains
    assert any(
        chain.effective.return_period != chain.original.return_period
        for chain in note_chains
    )


# -- the properties that protect the ITC figure ---------------------------


def test_an_amended_invoice_appears_exactly_once_at_its_amended_value(
    resolved, truth
):
    amended_twice = _tagged(truth, "amended_twice")
    assert amended_twice, "no doubly-amended document in the fixtures"
    target = amended_twice[0]

    surviving = [
        doc
        for doc in resolved.effective
        if doc.supplier_gstin == target["supplier_gstin"]
        and doc.document_number == target["document_number"]
    ]
    assert len(surviving) == 1, "the document survived more than once"

    amendments = [
        entry
        for entry in truth
        if entry["amends_document_number"] == target["document_number"]
        and entry["supplier_gstin"] == target["supplier_gstin"]
    ]
    latest = max(amendments, key=lambda e: e["supplier_filing_date"] or "")
    assert surviving[0].amounts.taxable_value == Decimal(
        str(latest["taxable_value"])
    )
    assert surviving[0].section.is_amendment


def test_no_original_that_was_amended_reaches_matching(resolved):
    for chain in resolved.chains:
        if chain.original is None:
            continue
        assert chain.original not in resolved.effective
        state = resolved.state_of(chain.original.doc_id).state
        if chain.is_resolved:
            assert state is AmendmentState.SUPERSEDED
        else:
            # An unorderable chain holds its original back rather than
            # superseding it with an amendment we could not choose.
            assert state.needs_user_resolution


def test_supersession_is_independent_of_the_order_periods_are_loaded(documents):
    baseline = None
    for seed in (1, 2, 3):
        shuffled = list(documents)
        random.Random(seed).shuffle(shuffled)
        result = resolve_amendments(shuffled)
        signature = sorted(
            (r.document.doc_id, r.state.value) for r in result.resolved
        )
        if baseline is None:
            baseline = signature
        assert signature == baseline
        assert result.conservation.holds


def test_conservation_holds_across_the_whole_fixture_set(resolved, documents):
    assert resolved.conservation.holds
    assert resolved.conservation.documents_in == len(documents)
    ids = [r.document.doc_id for r in resolved.resolved]
    assert len(ids) == len(set(ids))
    assert set(ids) == {d.doc_id for d in documents}


def test_credit_notes_reduce_the_fixture_wide_itc_total(resolved, documents):
    totals = effective_itc(resolved)
    assert totals.credit_note_reduction < 0, "credit notes must subtract"

    without_notes = resolve_amendments(
        [d for d in documents if d.doc_type is not DocType.CREDIT_NOTE]
    )
    assert (
        effective_itc(without_notes).eligible_itc > totals.eligible_itc
    ), "removing credit notes should raise the total, not lower it"


def test_the_orphan_amendment_is_a_visible_state(resolved, truth):
    assert _tagged(truth, "orphan_amendment")

    orphans = resolved.orphans
    assert orphans, "the orphan amendment vanished instead of surfacing"
    for orphan in orphans:
        assert orphan.state is AmendmentState.ORPHAN_AMENDMENT
        assert orphan.goes_to_matching is True
        assert orphan.explanation.strip()

    # Each orphan kind explains itself differently; see test_fixture_coverage
    # for the assertion that all three kinds are present.
    assert any(
        "not present in the loaded return periods" in o.explanation
        for o in orphans
    )

    for chain in resolved.orphan_chains:
        assert chain.original is None, "a phantom original was invented"


def test_every_resolved_document_carries_an_explanation(resolved):
    for entry in resolved.resolved:
        assert entry.explanation.strip(), entry.document.doc_id
