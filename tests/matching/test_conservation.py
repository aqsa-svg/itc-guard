"""Conservation of documents and of value, checked on every reconciliation.

Counting documents in and out would not catch a superseded document leaking
into the effective set, or a value drifting during resolution. So the gross
figure is summed straight off the input, without consulting the resolver's
output, and compared against the partition the resolver produced.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from itc_guard.matching.amendments import (
    ConservationError,
    resolve_amendments,
)
from itc_guard.models import AmendmentState, DocSection, ResolvedDoc

from .test_amendments import doc


def _amended_set():
    original = doc("INV/2026/C1", tax="1000.00", period="042026")
    amendment = doc(
        "INV/2026/C1",
        section=DocSection.B2BA,
        tax="1500.00",
        period="062026",
        filed=date(2026, 7, 11),
        amends="INV/2026/C1",
        amends_date=original.document_date,
    )
    plain = [doc(f"INV/2026/C{n}", tax="200.00") for n in range(2, 6)]
    return [original, amendment, *plain]


# -- it runs unprompted ---------------------------------------------------


def test_conservation_is_computed_on_every_call_not_only_in_tests():
    result = resolve_amendments(_amended_set())
    report = result.conservation

    assert report.documents_in == 6
    assert report.documents_out == 6
    assert report.gross_signed_tax > 0
    assert report.holds
    assert "conservation holds" in report.describe()


def test_the_report_shows_the_arithmetic_it_checked():
    described = resolve_amendments(_amended_set()).conservation.describe()
    assert "gross signed tax" in described
    assert "= effective" in described
    assert "+ excluded" in described


# -- value, computed independently ---------------------------------------


def test_gross_value_equals_effective_plus_excluded():
    documents = _amended_set()
    report = resolve_amendments(documents).conservation

    independent = sum(
        (d.signed_total_tax for d in documents), Decimal("0.00")
    )
    assert report.gross_signed_tax == independent
    assert (
        report.effective_signed_tax + report.excluded_signed_tax == independent
    )
    assert report.value_balances


def test_the_superseded_original_is_the_value_that_moved_to_excluded():
    documents = _amended_set()
    original = documents[0]
    report = resolve_amendments(documents).conservation

    assert report.excluded_signed_tax == original.signed_total_tax
    assert report.effective_signed_tax == (
        report.gross_signed_tax - original.signed_total_tax
    )


def test_superseded_documents_contribute_exactly_zero_as_computed():
    """Asserts the computed contribution, not merely the state flag."""
    documents = _amended_set()
    result = resolve_amendments(documents)

    assert result.conservation.superseded_contribution == Decimal("0.00")

    effective_ids = {d.doc_id for d in result.effective}
    superseded = [
        entry
        for entry in result.resolved
        if entry.state is AmendmentState.SUPERSEDED
    ]
    assert superseded
    for entry in superseded:
        assert entry.document.doc_id not in effective_ids
        assert entry.eligible_itc == Decimal("0.00")

    recomputed = sum(
        (
            entry.document.signed_total_tax
            for entry in result.resolved
            if entry.document.doc_id in effective_ids
        ),
        Decimal("0.00"),
    )
    assert recomputed == result.conservation.effective_signed_tax


def test_credit_notes_are_conserved_with_their_sign():
    invoice = doc("INV/2026/C9", tax="1000.00")
    note = doc(
        "CN-2026-9",
        section=DocSection.CDNR,
        doc_type=__import__(
            "itc_guard.models", fromlist=["DocType"]
        ).DocType.CREDIT_NOTE,
        tax="400.00",
    )
    report = resolve_amendments([invoice, note]).conservation

    assert report.gross_signed_tax == Decimal("600.00")
    assert report.value_balances


# -- violations are loud --------------------------------------------------


def test_a_duplicated_document_raises_rather_than_reporting_wrong_rupees():
    document = doc("INV/2026/DUPE", tax="1000.00")

    with pytest.raises(ConservationError, match="more than once"):
        resolve_amendments([document, document])


def test_a_violation_can_be_inspected_without_raising():
    document = doc("INV/2026/DUPE", tax="1000.00")
    result = resolve_amendments([document, document], strict=False)

    report = result.conservation
    assert not report.holds
    assert report.duplicate_doc_ids == (document.doc_id,)
    assert any("more than once" in v for v in report.violations)
    assert "VIOLATED" in report.describe()


def test_the_violation_text_names_what_broke():
    document = doc("INV/2026/DUPE", tax="1000.00")
    described = resolve_amendments(
        [document, document], strict=False
    ).conservation.describe()
    assert "VIOLATED" in described
    assert document.doc_id in described


def test_a_leaked_exclusion_is_detected_by_value_not_by_flag(monkeypatch):
    """Simulate a resolver bug: a document marked excluded but still effective."""
    from itc_guard.matching import amendments as module

    documents = _amended_set()
    real_check = module._check_conservation

    def leaky(docs, resolved):
        # Force the superseded original to also appear as effective.
        tampered = list(resolved) + [
            ResolvedDoc(
                document=docs[0],
                state=AmendmentState.NOT_AMENDED,
                explanation="injected duplicate",
            )
        ]
        return real_check(docs, tuple(tampered))

    monkeypatch.setattr(module, "_check_conservation", leaky)

    with pytest.raises(ConservationError) as excinfo:
        module.resolve_amendments(documents)

    message = str(excinfo.value)
    assert "value not conserved" in message or "document count changed" in message


# -- states are all accounted for ----------------------------------------


def test_the_report_tallies_every_state_present():
    result = resolve_amendments(_amended_set())
    tally = result.conservation.states

    assert sum(tally.values()) == result.conservation.documents_out
    assert tally[AmendmentState.SUPERSEDED.value] == 1
    assert tally[AmendmentState.EFFECTIVE_AMENDMENT.value] == 1
    assert tally[AmendmentState.NOT_AMENDED.value] == 4
