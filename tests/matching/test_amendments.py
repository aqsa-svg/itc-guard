"""Amendment semantics: supersession, chains, signs and orphans.

Double-counting an amended invoice overstates ITC, which is the direction that
gets a business into trouble, so these are the tests that matter most.
"""

from __future__ import annotations

import random
from datetime import date
from decimal import Decimal

import pytest

from itc_guard.matching.amendments import effective_itc, resolve_amendments
from itc_guard.models import (
    AmendmentState,
    CanonicalDoc,
    DocSection,
    DocType,
    ItcEligibility,
    TaxAmounts,
)

GSTIN = "27AAKCD9988P1ZB"

_counter = iter(range(1, 10_000))


def doc(
    number: str,
    *,
    section: DocSection = DocSection.B2B,
    doc_type: DocType = DocType.INVOICE,
    taxable: str = "10000.00",
    tax: str = "1800.00",
    period: str = "042026",
    filed: date | None = None,
    doc_date: date = date(2026, 4, 10),
    amends: str | None = None,
    amends_date: date | None = None,
    gstin: str = GSTIN,
    itc_eligibility: ItcEligibility = ItcEligibility.ELIGIBLE,
    reverse_charge: bool = False,
) -> CanonicalDoc:
    return CanonicalDoc(
        doc_id=f"{period}:doc[{next(_counter)}]",
        side="portal",
        section=section,
        doc_type=doc_type,
        supplier_gstin=gstin,
        supplier_name="Deshmukh Auto Parts",
        document_number=number,
        document_date=doc_date,
        amounts=TaxAmounts(
            taxable_value=Decimal(taxable), cgst=Decimal(tax) / 2, sgst=Decimal(tax) / 2
        ),
        itc_eligibility=itc_eligibility,
        reverse_charge=reverse_charge,
        return_period=period,
        supplier_filing_date=filed,
        amends_number=amends,
        amends_date=amends_date,
    )


# -- an amendment replaces, it does not add -------------------------------


def test_an_amended_invoice_appears_once_at_its_amended_value():
    original = doc("INV/2026/50", taxable="10000.00", period="042026")
    revised = doc(
        "INV/2026/50",
        section=DocSection.B2BA,
        taxable="12500.00",
        period="062026",
        filed=date(2026, 7, 11),
        amends="INV/2026/50",
        amends_date=original.document_date,
    )

    result = resolve_amendments([original, revised])
    effective = result.effective

    assert len(effective) == 1, "the invoice must not be counted twice"
    assert effective[0].amounts.taxable_value == Decimal("12500.00")
    assert effective[0] is revised


def test_the_original_is_excluded_from_matching_but_stays_visible():
    original = doc("INV/2026/50")
    revised = doc(
        "INV/2026/50",
        section=DocSection.B2BA,
        period="062026",
        filed=date(2026, 7, 11),
        amends="INV/2026/50",
        amends_date=original.document_date,
    )

    result = resolve_amendments([original, revised])

    superseded = result.state_of(original.doc_id)
    assert superseded.state is AmendmentState.SUPERSEDED
    assert superseded.goes_to_matching is False
    assert "not counted twice" in superseded.explanation
    assert superseded in result.superseded  # still in the output, just flagged


def test_a_superseded_document_contributes_no_itc():
    original = doc("INV/2026/50", tax="1800.00")
    revised = doc(
        "INV/2026/50",
        section=DocSection.B2BA,
        tax="2000.00",
        period="062026",
        filed=date(2026, 7, 11),
        amends="INV/2026/50",
        amends_date=original.document_date,
    )

    result = resolve_amendments([original, revised])
    assert result.state_of(original.doc_id).eligible_itc == Decimal("0.00")
    assert effective_itc(result).eligible_itc == Decimal("2000.00")


# -- chains ---------------------------------------------------------------


def test_the_latest_amendment_by_filing_date_wins():
    original = doc("INV/2026/60", taxable="10000.00")
    first = doc(
        "INV/2026/60",
        section=DocSection.B2BA,
        taxable="11000.00",
        period="052026",
        filed=date(2026, 6, 11),
        amends="INV/2026/60",
        amends_date=original.document_date,
    )
    second = doc(
        "INV/2026/60",
        section=DocSection.B2BA,
        taxable="12000.00",
        period="092026",
        filed=date(2026, 10, 11),
        amends="INV/2026/60",
        amends_date=original.document_date,
    )

    # Deliberately supplied newest-first.
    result = resolve_amendments([second, original, first])

    assert len(result.effective) == 1
    assert result.effective[0].amounts.taxable_value == Decimal("12000.00")
    assert result.state_of(second.doc_id).state is AmendmentState.EFFECTIVE_AMENDMENT
    assert result.state_of(first.doc_id).state is AmendmentState.SUPERSEDED_AMENDMENT
    assert result.state_of(original.doc_id).state is AmendmentState.SUPERSEDED


def test_the_whole_chain_is_kept_for_audit():
    original = doc("INV/2026/60")
    first = doc(
        "INV/2026/60",
        section=DocSection.B2BA,
        period="052026",
        filed=date(2026, 6, 11),
        amends="INV/2026/60",
        amends_date=original.document_date,
    )
    second = doc(
        "INV/2026/60",
        section=DocSection.B2BA,
        period="092026",
        filed=date(2026, 10, 11),
        amends="INV/2026/60",
        amends_date=original.document_date,
    )

    result = resolve_amendments([original, first, second])
    chain = result.chains[0]

    assert chain.depth == 2
    assert chain.audit_trail == (original.doc_id, first.doc_id, second.doc_id)
    for entry in result.resolved:
        assert entry.chain == chain.audit_trail


# -- cross-period, order independent --------------------------------------


def test_cross_period_supersession_ignores_the_order_periods_were_loaded_in():
    original = doc("INV/2026/70", taxable="10000.00", period="042026")
    revised = doc(
        "INV/2026/70",
        section=DocSection.B2BA,
        taxable="13000.00",
        period="102026",
        filed=date(2026, 11, 11),
        amends="INV/2026/70",
        amends_date=original.document_date,
    )
    noise = [doc(f"INV/2026/{n}", period="072026") for n in range(80, 85)]

    baseline = None
    for seed in range(6):
        shuffled = [original, revised, *noise]
        random.Random(seed).shuffle(shuffled)
        result = resolve_amendments(shuffled)

        outcome = sorted(
            (r.document.doc_id, r.state.value) for r in result.resolved
        )
        if baseline is None:
            baseline = outcome
        assert outcome == baseline, "load order changed the result"

        assert result.state_of(original.doc_id).state is AmendmentState.SUPERSEDED
        assert (
            result.state_of(revised.doc_id).state
            is AmendmentState.EFFECTIVE_AMENDMENT
        )


def test_an_amendment_arriving_in_a_later_period_still_supersedes():
    original = doc("INV/2026/70", period="042026")
    revised = doc(
        "INV/2026/70",
        section=DocSection.B2BA,
        period="112026",  # seven periods later
        filed=date(2026, 12, 11),
        amends="INV/2026/70",
        amends_date=original.document_date,
    )

    result = resolve_amendments([original, revised])
    chain = result.chains[0]
    assert chain.original is original
    assert "original in 2B 042026" in chain.explanation
    assert "112026" in chain.explanation


# -- credit note signs ----------------------------------------------------


def test_the_sign_convention_lives_in_exactly_one_place():
    assert DocType.CREDIT_NOTE.itc_sign == -1
    assert DocType.INVOICE.itc_sign == 1
    assert DocType.DEBIT_NOTE.itc_sign == 1
    assert DocType.CREDIT_NOTE.reduces_itc is True
    assert DocType.INVOICE.reduces_itc is False


def test_a_credit_note_reduces_the_itc_total():
    invoice = doc("INV/2026/90", tax="1800.00")
    note = doc(
        "CN-2026-01",
        section=DocSection.CDNR,
        doc_type=DocType.CREDIT_NOTE,
        tax="600.00",
    )

    without_note = effective_itc(resolve_amendments([invoice])).eligible_itc
    with_note = effective_itc(resolve_amendments([invoice, note])).eligible_itc

    assert without_note == Decimal("1800.00")
    assert with_note == Decimal("1200.00")
    assert with_note < without_note, "a credit note must reduce ITC, not raise it"
    assert note.eligible_itc == Decimal("-600.00")
    assert note.signed_amounts.taxable_value < 0


def test_a_debit_note_increases_the_itc_total():
    invoice = doc("INV/2026/90", tax="1800.00")
    note = doc(
        "DN-2026-01",
        section=DocSection.CDNR,
        doc_type=DocType.DEBIT_NOTE,
        tax="400.00",
    )
    total = effective_itc(resolve_amendments([invoice, note])).eligible_itc
    assert total == Decimal("2200.00")


def test_an_amended_credit_note_keeps_its_negative_sign():
    note = doc(
        "CN-2026-02",
        section=DocSection.CDNR,
        doc_type=DocType.CREDIT_NOTE,
        tax="600.00",
    )
    revised = doc(
        "CN-2026-02",
        section=DocSection.CDNRA,
        doc_type=DocType.CREDIT_NOTE,
        tax="900.00",
        period="072026",
        filed=date(2026, 8, 11),
        amends="CN-2026-02",
        amends_date=note.document_date,
    )

    result = resolve_amendments([note, revised])
    assert len(result.effective) == 1
    assert effective_itc(result).eligible_itc == Decimal("-900.00")
    assert effective_itc(result).credit_note_reduction == Decimal("-900.00")


def test_ineligible_and_reverse_charge_documents_contribute_nothing():
    eligible = doc("INV/2026/91", tax="1000.00")
    blocked = doc("INV/2026/92", tax="5000.00", itc_eligibility=ItcEligibility.INELIGIBLE_DECLARED)
    reverse = doc("INV/2026/93", tax="7000.00", reverse_charge=True)

    total = effective_itc(resolve_amendments([eligible, blocked, reverse]))
    assert total.eligible_itc == Decimal("1000.00")


# -- orphans --------------------------------------------------------------


def test_an_orphan_amendment_is_a_visible_state_not_an_exception():
    orphan = doc(
        "INV/2025/ORPHAN",
        section=DocSection.B2BA,
        period="062026",
        filed=date(2026, 7, 11),
        amends="INV/2025/ORPHAN",
        amends_date=date(2025, 11, 4),
    )

    result = resolve_amendments([orphan])  # must not raise

    entry = result.state_of(orphan.doc_id)
    assert entry.state is AmendmentState.ORPHAN_AMENDMENT
    assert entry.goes_to_matching is True, "its tax is real; it cannot be dropped"
    assert "not present in the loaded return periods" in entry.explanation
    assert result.orphans == (entry,)


def test_an_orphan_amendment_does_not_invent_a_phantom_original():
    orphan = doc(
        "INV/2025/ORPHAN",
        section=DocSection.B2BA,
        period="062026",
        filed=date(2026, 7, 11),
        amends="INV/2025/ORPHAN",
        amends_date=date(2025, 11, 4),
    )

    result = resolve_amendments([orphan])
    chain = result.orphan_chains[0]

    assert chain.original is None
    assert chain.is_orphan
    assert len(result.resolved) == 1, "no document was fabricated"
    assert result.conservation.holds


def test_an_amendment_with_no_original_reference_is_an_orphan_not_a_crash():
    broken = doc(
        "INV/2026/95",
        section=DocSection.B2BA,
        period="062026",
        filed=date(2026, 7, 11),
        amends=None,
    )

    result = resolve_amendments([broken])
    entry = result.state_of(broken.doc_id)
    assert entry.state is AmendmentState.ORPHAN_AMENDMENT
    assert "no reference to the document it amends" in entry.explanation


def test_an_unresolvable_original_reference_is_never_guessed():
    """Two originals share a number; the amendment's date matches neither.

    Superseding the wrong one would silently destroy a real document, so the
    resolver declines and reports an orphan instead.
    """
    first = doc("INV/2026/DUP", doc_date=date(2026, 4, 1), period="042026")
    second = doc("INV/2026/DUP", doc_date=date(2026, 5, 1), period="052026")
    amendment = doc(
        "INV/2026/DUP",
        section=DocSection.B2BA,
        period="082026",
        filed=date(2026, 9, 11),
        amends="INV/2026/DUP",
        amends_date=date(2026, 6, 30),  # matches neither
    )

    result = resolve_amendments([first, second, amendment])

    assert result.state_of(amendment.doc_id).state is AmendmentState.ORPHAN_AMENDMENT
    assert result.state_of(first.doc_id).state is AmendmentState.NOT_AMENDED
    assert result.state_of(second.doc_id).state is AmendmentState.NOT_AMENDED


def test_a_single_original_still_links_when_only_the_date_differs():
    original = doc("INV/2026/DT", doc_date=date(2026, 4, 1))
    amendment = doc(
        "INV/2026/DT",
        section=DocSection.B2BA,
        period="082026",
        filed=date(2026, 9, 11),
        amends="INV/2026/DT",
        amends_date=date(2026, 4, 2),  # off by a day
    )

    result = resolve_amendments([original, amendment])
    assert result.state_of(original.doc_id).state is AmendmentState.SUPERSEDED
    assert "document number alone" in result.state_of(amendment.doc_id).explanation


# -- conservation ---------------------------------------------------------


def test_every_document_in_appears_exactly_once_out():
    original = doc("INV/2026/60")
    amendments = [
        doc(
            "INV/2026/60",
            section=DocSection.B2BA,
            period=f"0{n}2026",
            filed=date(2026, n + 1, 11),
            amends="INV/2026/60",
            amends_date=original.document_date,
        )
        for n in (5, 6, 7)
    ]
    others = [doc(f"INV/2026/{n}") for n in range(200, 206)]
    everything = [original, *amendments, *others]

    result = resolve_amendments(everything)

    assert result.conservation.holds
    assert result.conservation.documents_in == len(everything)
    ids_in = {d.doc_id for d in everything}
    ids_out = [r.document.doc_id for r in result.resolved]
    assert sorted(ids_out) == sorted(ids_in)
    assert len(ids_out) == len(set(ids_out)), "a document was duplicated"


def test_resolving_an_empty_set_is_not_an_error():
    result = resolve_amendments([])
    assert result.resolved == ()
    assert result.conservation.holds


@pytest.mark.parametrize("state", list(AmendmentState))
def test_every_amendment_state_declares_whether_it_reaches_matching(state):
    assert isinstance(state.goes_to_matching, bool)
