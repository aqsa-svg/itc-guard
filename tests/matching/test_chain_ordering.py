"""When the data cannot say which amendment won, say so.

supfildt is a date, not a timestamp. A supplier may amend the same document
twice inside one GSTR-1 filing, leaving no record of the order. Picking one
would be deterministic but arbitrary, and an arbitrary answer presented as fact
is worse than an admitted gap.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from itc_guard.matching.amendments import effective_itc, resolve_amendments
from itc_guard.models import AmendmentState, DocSection

from .test_amendments import doc


def _chain(*, filed_a, filed_b, period_a="062026", period_b="062026"):
    original = doc("INV/2026/TIE", taxable="10000.00", period="042026")
    first = doc(
        "INV/2026/TIE",
        section=DocSection.B2BA,
        taxable="11000.00",
        period=period_a,
        filed=filed_a,
        amends="INV/2026/TIE",
        amends_date=original.document_date,
    )
    second = doc(
        "INV/2026/TIE",
        section=DocSection.B2BA,
        taxable="12000.00",
        period=period_b,
        filed=filed_b,
        amends="INV/2026/TIE",
        amends_date=original.document_date,
    )
    return original, first, second


# -- same filing date, same period: undecidable ---------------------------


def test_two_amendments_filed_the_same_day_are_not_silently_ordered():
    original, first, second = _chain(
        filed_a=date(2026, 7, 11), filed_b=date(2026, 7, 11)
    )
    result = resolve_amendments([original, first, second])

    for document in (original, first, second):
        entry = result.state_of(document.doc_id)
        assert entry.state is AmendmentState.AMBIGUOUS_CHAIN_ORDER
        assert entry.goes_to_matching is False

    assert result.effective == (), "an arbitrary winner was applied"


def test_the_ambiguous_chain_explains_why_it_could_not_be_ordered():
    original, first, second = _chain(
        filed_a=date(2026, 7, 11), filed_b=date(2026, 7, 11)
    )
    result = resolve_amendments([original, first, second])
    explanation = result.state_of(first.doc_id).explanation

    assert "share a filing date and return period" in explanation
    assert "date, not a timestamp" in explanation
    assert "confirm which amendment is final" in explanation
    assert "2026-07-11" in explanation


def test_an_ambiguous_chain_is_surfaced_for_the_user():
    original, first, second = _chain(
        filed_a=date(2026, 7, 11), filed_b=date(2026, 7, 11)
    )
    result = resolve_amendments([original, first, second])

    held = result.needing_user_resolution
    assert {entry.document.doc_id for entry in held} == {
        original.doc_id,
        first.doc_id,
        second.doc_id,
    }
    assert all(e.state.needs_user_resolution for e in held)

    chain = result.chains[0]
    assert chain.is_resolved is False
    assert chain.unresolvable is AmendmentState.AMBIGUOUS_CHAIN_ORDER


def test_an_ambiguous_chain_contributes_nothing_to_the_itc_figure():
    original, first, second = _chain(
        filed_a=date(2026, 7, 11), filed_b=date(2026, 7, 11)
    )
    result = resolve_amendments([original, first, second])
    totals = effective_itc(result)

    assert totals.eligible_itc == Decimal("0.00")
    assert totals.documents_counted == 0
    assert totals.documents_held_for_user == 3
    assert "Held pending your decision" in totals.describe()


def test_conservation_still_holds_when_a_chain_is_held_back():
    original, first, second = _chain(
        filed_a=date(2026, 7, 11), filed_b=date(2026, 7, 11)
    )
    others = [doc(f"INV/2026/{n}") for n in range(300, 304)]
    result = resolve_amendments([original, first, second, *others])

    assert result.conservation.holds, result.conservation.describe()
    assert result.conservation.documents_in == 7
    assert result.conservation.value_balances


# -- same date, different period: still real chronology -------------------


def test_the_same_filing_date_in_different_periods_is_still_ordered():
    """Return period is real chronology, not an arbitrary tiebreak."""
    original, first, second = _chain(
        filed_a=date(2026, 7, 11),
        filed_b=date(2026, 7, 11),
        period_a="052026",
        period_b="092026",
    )
    result = resolve_amendments([original, first, second])

    assert len(result.effective) == 1
    assert result.effective[0].amounts.taxable_value == Decimal("12000.00")
    assert (
        result.state_of(second.doc_id).state
        is AmendmentState.EFFECTIVE_AMENDMENT
    )


# -- missing filing date --------------------------------------------------


def test_a_chain_with_a_missing_filing_date_is_held_not_defaulted():
    original, first, second = _chain(
        filed_a=None, filed_b=date(2026, 7, 11)
    )
    result = resolve_amendments([original, first, second])

    entry = result.state_of(first.doc_id)
    assert entry.state is AmendmentState.AMENDMENT_FILING_DATE_MISSING
    assert entry.goes_to_matching is False
    assert "carry no supplier filing date" in entry.explanation
    assert "inventing a date" in entry.explanation
    assert result.effective == ()


def test_a_missing_date_does_not_sort_to_either_end():
    """Neither epoch-first nor last: the chain is simply not ordered."""
    original, first, second = _chain(filed_a=None, filed_b=None)
    result = resolve_amendments([original, first, second])

    states = {result.state_of(d.doc_id).state for d in (first, second)}
    assert states == {AmendmentState.AMENDMENT_FILING_DATE_MISSING}


def test_a_lone_amendment_needs_no_ordering_even_without_a_filing_date():
    """With one amendment there is no order to establish, so it still applies."""
    original = doc("INV/2026/SOLO", taxable="10000.00", period="042026")
    only = doc(
        "INV/2026/SOLO",
        section=DocSection.B2BA,
        taxable="14000.00",
        period="062026",
        filed=None,
        amends="INV/2026/SOLO",
        amends_date=original.document_date,
    )

    result = resolve_amendments([original, only])

    assert result.state_of(only.doc_id).state is AmendmentState.EFFECTIVE_AMENDMENT
    assert result.state_of(original.doc_id).state is AmendmentState.SUPERSEDED
    assert result.effective[0].amounts.taxable_value == Decimal("14000.00")


def test_an_unresolvable_chain_does_not_affect_other_chains():
    tied_original, tied_a, tied_b = _chain(
        filed_a=date(2026, 7, 11), filed_b=date(2026, 7, 11)
    )
    clean_original = doc("INV/2026/CLEAN", taxable="5000.00", period="042026")
    clean_amendment = doc(
        "INV/2026/CLEAN",
        section=DocSection.B2BA,
        taxable="6000.00",
        period="062026",
        filed=date(2026, 7, 11),
        amends="INV/2026/CLEAN",
        amends_date=clean_original.document_date,
    )

    result = resolve_amendments(
        [tied_original, tied_a, tied_b, clean_original, clean_amendment]
    )

    assert (
        result.state_of(clean_amendment.doc_id).state
        is AmendmentState.EFFECTIVE_AMENDMENT
    )
    assert result.state_of(clean_original.doc_id).state is AmendmentState.SUPERSEDED
    assert len(result.effective) == 1
