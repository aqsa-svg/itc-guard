"""The supplier's numbering series: what it recovers, and what it refuses.

A series turns `3337` into an exact match for the core of `GT/CR/3337`. The
danger is obvious - half the businesses in India number their invoices from 1,
so a core is meaningless outside the supplier it was learned from. These tests
spend most of their length on the refusals.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from itc_guard.matching.engine import Agreement, MatchTier, reconcile
from itc_guard.matching.series import (
    MIN_DOCUMENTS,
    NumberSeries,
    learn_series,
    segments,
)
from itc_guard.models import CanonicalDoc, DocSection, DocType, TaxAmounts

ONE = "29AABCS1429B1ZQ"
TWO = "27AACCM9910H1ZD"
_ids = iter(range(1, 100_000))


def doc(
    side: str,
    number: str,
    *,
    gstin: str = ONE,
    name: str = "Sharma Traders Pvt Ltd",
    taxable: str = "10000.00",
    when: date = date(2026, 4, 10),
) -> CanonicalDoc:
    return CanonicalDoc(
        doc_id=f"{side}:{next(_ids)}",
        side=side,
        section=DocSection.B2B,
        doc_type=DocType.INVOICE,
        supplier_gstin=gstin,
        supplier_name=name,
        document_number=number,
        document_date=when,
        amounts=TaxAmounts(
            taxable_value=Decimal(taxable),
            cgst=Decimal("900.00"),
            sgst=Decimal("900.00"),
        ),
        return_period="042026",
        supplier_filing_period="042026",
    )


# -- learning -------------------------------------------------------------


def test_segments_split_a_number_into_its_runs():
    assert segments("GT/CR/3337") == ("GT/CR/", "3337")
    assert segments("R1/02306/21-22") == ("R", "1", "/", "02306", "/", "21", "-", "22")


@pytest.mark.parametrize(
    "numbers, prefix, suffix, cores",
    [
        (["GT/CR/3337", "GT/CR/3497"], "GT/CR/", "", {"3337", "3497"}),
        (["R1/02306/21-22", "R1/02368/21-22"], "R1/", "/21-22", {"2306", "2368"}),
        (["A0005678", "A0005871"], "A", "", {"5678", "5871"}),
        (["KMS/21-22/0784", "KMS/21-22/0820"], "KMS/21-22/", "", {"784", "820"}),
    ],
)
def test_a_series_is_learned_from_what_the_supplier_filed(
    numbers, prefix, suffix, cores
):
    learned = learn_series([doc("portal", n) for n in numbers])
    series = learned[ONE]
    assert series.prefix == prefix
    assert series.suffix == suffix
    assert set(series.cores) == cores


def test_a_bare_register_number_matches_the_core():
    learned = learn_series(
        [doc("portal", "GT/CR/3337"), doc("portal", "GT/CR/3497")]
    )
    assert learned[ONE].matches("3337") == ("3337", "GT/CR/3337")
    assert learned[ONE].matches("9999") is None


# -- the refusals ---------------------------------------------------------


def test_a_supplier_with_one_document_has_no_series():
    """One invoice shows no pattern. There is nothing to learn from it."""
    assert learn_series([doc("portal", "GT/CR/3337")]) == {}
    assert MIN_DOCUMENTS == 2


def test_a_single_document_supplier_produces_no_series_match():
    """The end-to-end refusal, not just the empty dictionary."""
    result = reconcile(
        books=[doc("books", "3337")],
        portal=[doc("portal", "GT/CR/3337")],
    )
    assert result.matches == ()


def test_numbers_with_no_affix_are_not_a_series():
    """Stripping nothing would let any number match any other."""
    assert learn_series([doc("portal", "3337"), doc("portal", "3497")]) == {}


def test_a_supplier_whose_numbers_vary_in_two_places_is_declined():
    """Which part is the invoice number? Unanswerable, so decline."""
    assert learn_series(
        [doc("portal", "INV/1/2021"), doc("portal", "INV/2/2022")]
    ) == {}


def test_numbers_built_differently_from_each_other_are_declined():
    assert learn_series(
        [doc("portal", "GT/CR/3337"), doc("portal", "77"), doc("portal", "X/9/A/1")]
    ) == {}


def test_a_repeated_number_is_not_a_series():
    assert learn_series(
        [doc("portal", "GT/CR/3337"), doc("portal", "GT/CR/3337")]
    ) == {}


# -- the failure the scoping exists to prevent ----------------------------


def test_a_bare_one_does_not_match_another_suppliers_a0000001():
    """The cross-supplier collision, stated as plainly as it can be."""
    result = reconcile(
        books=[doc("books", "1", gstin=TWO, name="Mehta Industries Limited")],
        portal=[
            doc("portal", "A0000001"),
            doc("portal", "A0000002", taxable="20000.00"),
        ],
    )
    assert result.matches == ()


def test_two_suppliers_with_the_same_core_do_not_cross_match():
    """Both number from 100. Neither may claim the other's invoices."""
    portal = [
        doc("portal", "AAA/100"),
        doc("portal", "AAA/101", taxable="20000.00"),
        doc("portal", "BBB/100", gstin=TWO, name="Mehta Industries Limited"),
        doc(
            "portal",
            "BBB/101",
            gstin=TWO,
            name="Mehta Industries Limited",
            taxable="20000.00",
        ),
    ]
    books = [
        doc("books", "100"),
        doc("books", "100", gstin=TWO, name="Mehta Industries Limited"),
    ]
    result = reconcile(books=books, portal=portal)

    assert len(result.matches) == 2
    for match in result.matches:
        assert match.books.supplier_gstin == match.portal.supplier_gstin
        assert match.tier is MatchTier.SUPPLIER_SERIES


def test_a_series_learned_for_one_supplier_is_never_used_for_another():
    learned = learn_series(
        [doc("portal", "GT/CR/3337"), doc("portal", "GT/CR/3497")]
    )
    assert set(learned) == {ONE}
    assert TWO not in learned


# -- corroboration --------------------------------------------------------


def test_a_core_match_without_amount_agreement_is_refused():
    """'1' is the core of 'A0000001'. The amount is what makes it a pairing."""
    result = reconcile(
        books=[doc("books", "3337", taxable="99999.00")],
        portal=[doc("portal", "GT/CR/3337"), doc("portal", "GT/CR/3497")],
    )
    assert result.matches == ()
    row = next(e for e in result.exceptions if e.side == "books")
    assert any("not corroborated" in m.blocked_by for m in row.near_misses)


def test_a_rounding_difference_still_corroborates():
    result = reconcile(
        books=[doc("books", "3337", taxable="10000.00")],
        portal=[
            doc("portal", "GT/CR/3337", taxable="10001.00"),
            doc("portal", "GT/CR/3497", taxable="20000.00"),
        ],
    )
    assert len(result.matches) == 1
    assert result.matches[0].tier is MatchTier.SUPPLIER_SERIES


# -- confidence and reason ------------------------------------------------


def test_confidence_reflects_how_established_the_series_is():
    def confidence_for(count: int) -> float:
        portal = [
            doc("portal", f"GT/CR/{3337 + i}", taxable=f"{10000 + i}.00")
            for i in range(count)
        ]
        result = reconcile(books=[doc("books", "3337")], portal=portal)
        assert len(result.matches) == 1
        return result.matches[0].confidence

    two, three, six = confidence_for(2), confidence_for(3), confidence_for(6)
    assert two < three < six
    assert six <= MatchTier.SUPPLIER_SERIES.ceiling
    assert two >= 0.70


def test_a_series_match_never_outranks_a_fuzzy_one():
    assert (
        MatchTier.SUPPLIER_SERIES.ceiling < MatchTier.FUZZY_NUMBER.ceiling
    ), "the core was inferred, not read"


def test_the_reason_states_the_learned_prefix_and_the_core():
    portal = [
        doc("portal", f"GT/CR/{3337 + i}", taxable=f"{10000 + i}.00")
        for i in range(6)
    ]
    result = reconcile(books=[doc("books", "3337")], portal=portal)
    reason = result.matches[0].reason
    assert "supplier's series prefix 'GT/CR/' learned from 6 documents" in reason
    assert "core 3337 matches" in reason

    evidence = {e.field: e for e in result.matches[0].evidence}
    assert evidence["document number"].agreement is Agreement.NORMALISED
    assert evidence["supplier GSTIN"].agreement is Agreement.EXACT


def test_a_tier_that_does_not_apply_is_not_offered_as_the_reason():
    """'This supplier has no series' is a fact about us, not about the pair."""
    result = reconcile(
        books=[doc("books", "INV/1", taxable="10000.00")],
        portal=[doc("portal", "INV/1", taxable="80000.00")],
    )
    row = next(e for e in result.exceptions if e.side == "books")
    for miss in row.near_misses:
        assert "no established numbering series" not in miss.blocked_by
        assert "handled by an earlier tier" not in miss.blocked_by
