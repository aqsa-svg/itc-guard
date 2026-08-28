"""Reading a messy register: inference, coercion, roll-up, nothing dropped."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from itc_guard.parsers.purchase_register import (
    infer_schema,
    load_rows,
    parse_amount,
    read_register,
)
from tests.conftest import needs_real_fixture

REGISTER = (
    Path(__file__).resolve().parents[1]
    / "fixtures" / "registers" / "synthetic_purchase_register.xlsx"
)


@pytest.fixture(scope="module")
def result():
    return read_register(REGISTER)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("1,18,000.00", Decimal("118000.00")),
        ("Rs. 1,99,825.74", Decimal("199825.74")),
        ("Rs. 0.00", Decimal("0.00")),
        (9000.0, Decimal("9000.0")),
        ("(4,500.00)", Decimal("-4500.00")),
        ("-1,200.50", Decimal("-1200.50")),
        ("", Decimal("0.00")),
    ],
)
def test_amounts_are_read_in_every_form_a_register_holds_them(raw, expected):
    assert parse_amount(raw)[0] == expected


@pytest.mark.parametrize("raw", ["TOTAL", "n/a", "Prepared by"])
def test_text_that_is_not_an_amount_is_reported_not_coerced(raw):
    value, note = parse_amount(raw)
    assert value is None
    assert raw in note


def test_the_header_is_found_below_the_title_block():
    rows, _, _ = load_rows(REGISTER)
    mapping = infer_schema(rows)
    assert mapping.header_row == 3  # rows 1-3 are company, title, blank
    assert not mapping.missing_required


def test_no_column_name_is_hardcoded_content_decides():
    rows, _, _ = load_rows(REGISTER)
    mapping = infer_schema(rows)
    gstin = mapping.proposals["supplier_gstin"]
    assert gstin.header == "Sup. GSTIN No"  # not a name any hint lists verbatim
    assert any("well-formed GSTINs" in e for e in gstin.evidence)


def test_the_mapping_always_asks_for_confirmation():
    rows, _, _ = load_rows(REGISTER)
    assert infer_schema(rows).needs_confirmation is True


def test_a_renamed_column_is_still_found_by_its_contents():
    rows, _, _ = load_rows(REGISTER)
    rows[3][1] = "Col B"          # blank out the GSTIN header entirely
    mapping = infer_schema(rows)
    assert mapping.proposals["supplier_gstin"].column_index == 1


def test_every_row_becomes_a_document_or_a_reported_skip(result):
    assert result.conservation_holds()
    rows_used = sum(
        len(d.provenance.source_row_numbers) for d in result.documents
    )
    assert rows_used + len(result.skipped) == result.rows_seen


def test_footer_rows_are_skipped_with_a_reason(result):
    reasons = " ".join(s.detail for s in result.skipped)
    assert "footer" in reasons
    assert all(s.reason for s in result.skipped)


def test_line_items_roll_up_to_one_invoice_keeping_every_row_number(result):
    multi = [d for d in result.documents if len(d.provenance.source_row_numbers) > 1]
    assert multi, "no invoice was split across rows in the fixture"
    for doc in multi:
        assert len(set(doc.provenance.source_row_numbers)) == len(
            doc.provenance.source_row_numbers
        )


def test_every_document_traces_back_to_its_file_and_rows(result):
    for doc in result.documents:
        assert doc.provenance.source_row_numbers
        assert len(doc.provenance.file_sha256) == 64
        assert doc.provenance.file_name.endswith(".xlsx")


def test_the_column_resolves_its_own_ambiguous_dates(result):
    assert "can only be day-first" in result.date_evidence
    assert result.unresolved_dates == 0


def test_dates_resolved_from_column_evidence_are_marked_as_readings(result):
    resolved = [d for d in result.documents if d.date_ambiguous]
    assert resolved, "no ambiguity-derived dates in the fixture"
    for doc in resolved:
        assert doc.date_note


# -- distinctness, vocabulary, and declining ------------------------------


def test_a_column_with_one_value_cannot_be_a_document_number():
    """'Invoice Type' reads 'Regular' on every row. It identifies nothing.

    The header hint is as strong as the real column's, so only content can
    tell them apart - and the content signal is distinctness.
    """
    rows = [
        ["Invoice Number", "Invoice Type", "Taxable Value"],
        *[[f"{1000 + i}", "Regular", f"{100 + i}.00"] for i in range(20)],
    ]
    mapping = infer_schema(rows)
    assert mapping.proposals["document_number"].header == "Invoice Number"
    assert "distinct" in " ".join(mapping.proposals["document_number"].evidence)


def test_a_bare_invoice_header_no_longer_claims_the_number_column():
    """'Invoice Value' is not an invoice number, whatever the word suggests."""
    rows = [
        ["Invoice Value", "Bill No", "Taxable Value"],
        *[[f"{500 + i}.00", f"A-{i}", f"{100 + i}.00"] for i in range(20)],
    ]
    mapping = infer_schema(rows)
    assert mapping.proposals["document_number"].header == "Bill No"


@pytest.mark.parametrize(
    "header, field_name",
    [
        ("GSTIN of Supplier", "supplier_gstin"),
        ("Integrated Tax Paid", "igst"),
        ("Central Tax Paid", "cgst"),
        ("State/UT Tax Paid", "sgst"),
        ("Cess Paid", "cess"),
        ("Invoice Number", "document_number"),
        ("Taxable Value", "taxable_value"),
    ],
)
def test_the_gst_portals_own_vocabulary_is_understood(header, field_name):
    """The portal's B2B download is the format a business is likeliest to have."""
    from itc_guard.parsers.purchase_register import _header_score

    assert _header_score(header, field_name) >= 0.85, header


def test_the_availed_itc_columns_never_stand_in_for_the_tax_columns():
    """They hold what was claimed, not what was invoiced, and look identical."""
    rows = [
        ["Central Tax Paid", "Availed ITC Central Tax", "Invoice Number",
         "Taxable Value"],
        *[[f"{9 + i}.00", f"{9 + i}.00", f"INV{i}", f"{100 + i}.00"]
          for i in range(20)],
    ]
    mapping = infer_schema(rows)
    assert mapping.proposals["cgst"].header == "Central Tax Paid"
    claimed = {p.column_index for p in mapping.proposals.values()}
    assert 1 not in claimed, "the Availed ITC column must stay unmapped"


def test_a_field_with_no_column_is_declined_rather_than_guessed():
    """The register has no supplier name. Naming one would invent data."""
    rows = [
        ["GSTIN of Supplier", "Invoice Number", "Place Of Supply",
         "Taxable Value"],
        *[["29AABCS1429B1ZQ", f"INV{i}", "22-Chhattisgarh", f"{100 + i}.00"]
          for i in range(20)],
    ]
    mapping = infer_schema(rows)
    assert "supplier_name" not in mapping.proposals
    assert "supplier_name" not in {p.field for p in mapping.proposals.values()}


@needs_real_fixture
def test_declining_is_visible_in_the_mapping_a_user_confirms():
    """The real register, where a weak candidate existed and lost."""
    real = Path(__file__).resolve().parents[1] / "fixtures" / "real" / "b2b.csv"
    rows, _digest, _sheet = load_rows(real)
    mapping = infer_schema(rows)
    assert "supplier_name" in mapping.declined
    assert "below the" in mapping.declined["supplier_name"]
    assert "supplier_name <- NOT MAPPED" in mapping.describe()


def test_overwhelming_content_carries_a_column_with_no_header_at_all():
    """A column of well-formed GSTINs is a GSTIN column whatever it is called."""
    rows = [
        ["Col A", "Col B", "Col C"],
        *[["22ABRPN7104Q1Z5", f"INV{i}", f"{100 + i}.00"] for i in range(20)],
    ]
    mapping = infer_schema(rows)
    assert mapping.proposals["supplier_gstin"].column_index == 0


@needs_real_fixture
def test_the_real_portal_register_maps_completely_without_hints():
    """Ten of ten, including declining the field that has no column."""
    real = Path(__file__).resolve().parents[1] / "fixtures" / "real" / "b2b.csv"
    rows, _digest, _sheet = load_rows(real)
    mapping = infer_schema(rows)
    expected = {
        "supplier_gstin": "GSTIN of Supplier",
        "document_number": "Invoice Number",
        "document_date": "Invoice date",
        "taxable_value": "Taxable Value",
        "igst": "Integrated Tax Paid",
        "cgst": "Central Tax Paid",
        "sgst": "State/UT Tax Paid",
        "cess": "Cess Paid",
        "total": "Invoice Value",
    }
    for field_name, header in expected.items():
        assert mapping.proposals[field_name].header == header, field_name
    assert "supplier_name" not in mapping.proposals
    assert not mapping.missing_required
