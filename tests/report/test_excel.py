"""The workbook: traceable, complete, and refused when the figures are wrong."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import load_workbook

from itc_guard import pipeline
from itc_guard.matching.amendments import ConservationReport
from itc_guard.report.excel import ExportRefused, write_workbook

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


@pytest.fixture(scope="module")
def result():
    return pipeline.run(
        export_paths=sorted((FIXTURES / "gstr2b").glob("*.json")),
        register_path=FIXTURES / "registers" / "synthetic_purchase_register.xlsx",
        ims_path=FIXTURES / "synthetic_ims_actions.json",
    )


@pytest.fixture(scope="module")
def book(result, tmp_path_factory):
    path = tmp_path_factory.mktemp("excel") / "reconciliation.xlsx"
    write_workbook(result, path)
    return load_workbook(path)


def rows_of(sheet) -> "list[dict]":
    header = [c.value for c in sheet[1]]
    return [
        dict(zip(header, values))
        for values in sheet.iter_rows(min_row=2, values_only=True)
    ]


# -- refusing to export figures that are known to be wrong ----------------


def test_a_failed_conservation_refuses_the_export(tmp_path):
    """A spreadsheet outlives the session and carries no warning with it."""
    broken = pipeline.PipelineResult(
        ok=False,
        failure=ConservationReport(
            documents_in=214,
            documents_out=215,
            states={},
            gross_signed_tax=Decimal("1"),
            effective_signed_tax=Decimal("1"),
            excluded_signed_tax=Decimal("0"),
            superseded_contribution=Decimal("0"),
            duplicate_doc_ids=(),
            violations=("document count changed: 214 in, 215 out",),
        ),
    )
    target = tmp_path / "should-not-exist.xlsx"
    with pytest.raises(ExportRefused, match="214 in, 215 out"):
        write_workbook(broken, target)
    assert not target.exists()


# -- completeness ---------------------------------------------------------


def test_the_workbook_has_a_sheet_for_each_thing_a_reader_needs(book):
    assert book.sheetnames == [
        "Summary",
        "Do this next",
        "Supplier revisions",
        "Exceptions",
        "Matches",
        "Suppliers",
        "Not read",
    ]


def test_every_exception_and_every_match_is_written(book, result):
    recon = result.reconciliation
    assert len(rows_of(book["Exceptions"])) == len(recon.exceptions)
    assert len(rows_of(book["Matches"])) == len(recon.matches)


def test_nothing_the_parsers_skipped_disappears_from_the_workbook(book, result):
    expected = (
        len(result.register.skipped)
        + sum(len(e.skipped) for e in result.exports)
        + len(result.supersession.needing_user_resolution)
    )
    assert len(rows_of(book["Not read"])) == expected


# -- traceability ---------------------------------------------------------


def test_every_matched_row_names_the_register_rows_behind_it(book):
    for row in rows_of(book["Matches"]):
        assert row["Register rows"], row
        assert row["2B source"].endswith(("]", ")")) or "::" in row["2B source"]


def test_every_books_exception_names_its_register_rows(book):
    for row in rows_of(book["Exceptions"]):
        if row["Side"] == "books":
            assert row["Register rows"], row


def test_every_pairing_carries_the_reason_it_was_made(book):
    for row in rows_of(book["Matches"]):
        assert row["Why these were paired"]
        assert "Matched on" in row["Why these were paired"]


# -- caveats travel with the figures --------------------------------------


def test_the_reverse_charge_total_carries_its_condition_beside_it(book):
    summary = [
        [cell for cell in values]
        for values in book["Summary"].iter_rows(values_only=True)
    ]
    line = next(r for r in summary if r[0] == "Reverse charge")
    assert line[1] is not None
    assert "paid the tax" in str(line[2])


def test_the_at_risk_total_says_what_it_excludes(book):
    summary = [list(v) for v in book["Summary"].iter_rows(values_only=True)]
    line = next(r for r in summary if r[0] == "At risk")
    assert "ineligible, reverse-charge and held-back documents excluded" in str(
        line[2]
    )


def test_synthetic_data_is_marked_as_such(book):
    values = [
        str(v[0]) for v in book["Summary"].iter_rows(values_only=True) if v[0]
    ]
    assert any("SYNTHETIC TEST DATA" in v for v in values)


def test_the_column_mapping_is_written_for_the_reader_to_check(book):
    text = "\n".join(
        str(cell)
        for row in book["Summary"].iter_rows(values_only=True)
        for cell in row
        if cell
    )
    assert "Column mapping used - confirm before relying on this" in text
    assert "supplier_gstin <- column" in text


# -- the action list ------------------------------------------------------


def test_the_action_list_is_ranked_and_carries_the_filing_record(book):
    rows = rows_of(book["Do this next"])
    amounts = [r["ITC at risk"] for r in rows]
    assert amounts == sorted(amounts, reverse=True)
    assert all(r["Filing record"] for r in rows)
    assert all(r["Cadence"] for r in rows)


def test_no_supplier_appears_twice_in_the_workbook(book):
    names = [r["Supplier"].upper().replace(" ", "") for r in rows_of(book["Suppliers"])]
    assert len(names) == len(set(names)), names


def test_an_unscored_supplier_shows_no_on_time_rate(book):
    for row in rows_of(book["Suppliers"]):
        # Never 0%, which would read as "never on time" rather than "unknown".
        assert row["On-time rate"] != 0 or row["Filing record"] != "not scored"


# -- what the supplier changed --------------------------------------------


def test_every_revision_gets_a_row_with_both_figures(book, result):
    rows = rows_of(book["Supplier revisions"])
    assert len(rows) == len(result.revisions)
    for row in rows:
        assert row["Original taxable"] is not None
        assert row["Revised taxable"] is not None
        assert row["Original taxable"] != row["Revised taxable"]


def test_a_revision_row_names_the_document_and_the_period_it_arrived_in(book):
    for row in rows_of(book["Supplier revisions"]):
        assert row["Amending document"]
        assert row["Supplier's return"]
        assert row["Reached your 2B"]
        # A period label a person can read, not MMYYYY.
        assert not row["Reached your 2B"].isdigit()


def test_a_revision_row_reads_as_a_finding_not_a_discrepancy(book):
    for row in rows_of(book["Supplier revisions"]):
        assert row["What happened"].startswith("Your supplier revised this")
        assert row["Type"] in ("invoice", "credit note", "debit note")
        assert row["Type"] in row["What happened"]


def test_the_trail_lists_every_document_in_the_chain(book):
    for row in rows_of(book["Supplier revisions"]):
        steps = row["Trail"].splitlines()
        assert len(steps) == row["Times revised"] + 1, row
