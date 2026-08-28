"""The supplier action list: one supplier, one row, the whole amount."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from itc_guard import pipeline
from itc_guard.matching.engine import ExceptionCategory, ExceptionRow
from itc_guard.models import CanonicalDoc, DocSection, DocType, TaxAmounts
from itc_guard.report import render
from itc_guard.report.actions import rank_suppliers

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"

NOVA = "06AAGCN7788K1ZP"


def row(
    *,
    gstin: str,
    name: str,
    tax: str,
    category: ExceptionCategory = (
        ExceptionCategory.MISSING_IN_2B_SUPPLIER_NOT_FILED
    ),
) -> ExceptionRow:
    return ExceptionRow(
        document=CanonicalDoc(
            doc_id=f"books:{gstin}:{name}:{tax}",
            side="books",
            section=DocSection.B2B,
            doc_type=DocType.INVOICE,
            supplier_gstin=gstin,
            supplier_name=name,
            document_number="INV/1",
            document_date=date(2026, 4, 10),
            amounts=TaxAmounts(taxable_value=Decimal("1000"), igst=Decimal(tax)),
        ),
        category=category,
        itc_at_risk=Decimal(tax),
        explanation="",
    )


# -- the split that reordered the list ------------------------------------


def test_a_blank_gstin_row_rejoins_the_supplier_it_names():
    """The bug: one supplier ranked twice, each holding half the money."""
    ranked = rank_suppliers(
        [
            row(gstin=NOVA, name="Nova Components LLP", tax="60000"),
            row(gstin="", name="NOVA COMPONENTS L.L.P.", tax="40000"),
        ]
    )
    assert len(ranked) == 1
    assert ranked[0].amount == Decimal("100000")
    assert ranked[0].document_count == 2
    assert ranked[0].gstins == {NOVA}


def test_a_mistyped_gstin_rejoins_on_pan_without_needing_the_name():
    ranked = rank_suppliers(
        [
            row(gstin=NOVA, name="Nova Components LLP", tax="60000"),
            row(gstin=NOVA[:-1] + "X", name="Something Else Entirely", tax="40000"),
        ]
    )
    assert len(ranked) == 1
    assert ranked[0].amount == Decimal("100000")
    assert "not valid" in ranked[0].identifiers()


def test_merging_is_declined_when_one_name_covers_two_businesses():
    """Attributing one business's credit to another is worse than two rows."""
    other = "27AAKCD9988P1ZB"
    ranked = rank_suppliers(
        [
            row(gstin=NOVA, name="Nova Components", tax="60000"),
            row(gstin=other, name="Nova Components", tax="50000"),
            row(gstin="", name="Nova Components", tax="40000"),
        ]
    )
    unmerged = [g for g in ranked if g.merge_declined]
    assert len(ranked) == 3
    assert len(unmerged) == 1
    assert "2 different PANs" in unmerged[0].merge_declined
    assert unmerged[0].qualifier == unmerged[0].merge_declined


def test_two_registrations_of_one_pan_are_one_supplier_to_chase():
    ranked = rank_suppliers(
        [
            row(gstin="29AAGCN7788K1ZH", name="Nova Components LLP", tax="10000"),
            row(gstin=NOVA, name="Nova Components LLP", tax="10000"),
        ]
    )
    assert len(ranked) == 1
    assert len(ranked[0].gstins) == 2


def test_the_list_is_ranked_by_rupees():
    ranked = rank_suppliers(
        [
            row(gstin=NOVA, name="Nova", tax="100"),
            row(gstin="27AAKCD9988P1ZB", name="Deshmukh", tax="900"),
        ]
    )
    assert [g.amount for g in ranked] == [Decimal("900"), Decimal("100")]


def test_only_at_risk_categories_are_ranked():
    ranked = rank_suppliers(
        [
            row(
                gstin=NOVA,
                name="Nova",
                tax="500",
                category=ExceptionCategory.REVERSE_CHARGE,
            )
        ]
    )
    assert ranked == []


def test_a_supplier_that_may_be_our_own_ims_rejection_is_flagged():
    ranked = rank_suppliers(
        [
            row(
                gstin=NOVA,
                name="Nova",
                tax="500",
                category=ExceptionCategory.MISSING_IN_2B_CANNOT_DISTINGUISH,
            )
        ]
    )
    assert not ranked[0].is_certain
    assert "check IMS first" in ranked[0].qualifier


# -- against the real fixtures --------------------------------------------


@pytest.fixture(scope="module")
def result():
    return pipeline.run(
        export_paths=sorted((FIXTURES / "gstr2b").glob("*.json")),
        register_path=FIXTURES / "registers" / "synthetic_purchase_register.xlsx",
        ims_path=FIXTURES / "synthetic_ims_actions.json",
    )


def test_nova_appears_exactly_once_with_the_combined_total(result):
    ranked = rank_suppliers(list(result.reconciliation.exceptions))
    nova = [g for g in ranked if "NOVA" in g.name.upper()]
    assert len(nova) == 1, [g.name for g in nova]

    at_risk = [
        r
        for r in result.reconciliation.exceptions
        if r.category.is_itc_at_risk
        and "NOVA" in r.document.supplier_name.upper()
    ]
    assert nova[0].amount == sum(r.itc_at_risk for r in at_risk)
    assert nova[0].document_count == len(at_risk)


def test_no_supplier_is_listed_twice(result):
    ranked = rank_suppliers(list(result.reconciliation.exceptions))
    names = [g.name.upper().replace(" ", "") for g in ranked]
    assert len(names) == len(set(names)), names


def test_the_rendered_list_names_each_supplier_once(result):
    text = render(result)
    section = text[text.index("DO THIS NEXT"):]
    assert section.upper().count("NOVA") == 1
