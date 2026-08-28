"""Export a reconciliation as a workbook a CA can actually work from.

Three things shape it.

**Every row says where it came from.** A register figure carries the sheet rows
it was read from; a GSTR-2B figure carries the file and the JSON path inside
it. Somebody who disagrees with a number must be able to walk back to the
source without asking us.

**Nothing is dropped on the way out.** Register rows that were not data and
2B records the parser could not model get their own sheet. A workbook that
quietly holds fewer rows than the register would be worse than no workbook.

**Caveats travel with figures, not in a preamble.** The reverse-charge total
carries its condition in the cell beside it, because the sheet will be
filtered, sorted and pasted into an email, and a note at the top will not
survive that.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from ..analytics import build_profiles
from ..matching.engine import (
    ExceptionCategory,
    MatchTier,
    period_label,
    signed_tax,
)
from ..pipeline import PipelineResult
from .actions import rank_suppliers

HEADER_FILL = PatternFill("solid", fgColor="1F3864")
HEADER_FONT = Font(bold=True, color="FFFFFF")
TITLE_FONT = Font(bold=True, size=14)
WARN_FONT = Font(bold=True, color="9C0006")
MONEY = "#,##0.00"


class ExportRefused(RuntimeError):
    """Raised rather than write a workbook whose figures cannot be trusted."""


def write_workbook(result: PipelineResult, path: "str | Path") -> Path:
    """Write the whole reconciliation to ``path`` and return it.

    A failed conservation check refuses the export outright. A spreadsheet
    outlives the session that made it and carries no warning banner with it,
    so figures that are known to be wrong must not be written at all.
    """
    if result.failed_conservation:
        raise ExportRefused(
            "conservation failed, so no figure in this reconciliation can be "
            "trusted and no workbook will be written. "
            + "; ".join(result.failure.violations)
        )

    book = Workbook()
    book.remove(book.active)

    _summary_sheet(book, result)
    _actions_sheet(book, result)
    _revisions_sheet(book, result)
    _exceptions_sheet(book, result)
    _matches_sheet(book, result)
    _suppliers_sheet(book, result)
    _not_read_sheet(book, result)

    path = Path(path)
    book.save(path)
    return path


# -- sheet helpers --------------------------------------------------------


def _sheet(book: Workbook, title: str, headers: "list[str]") -> Worksheet:
    sheet = book.create_sheet(title[:31])
    sheet.append(headers)
    for cell in sheet[1]:
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}1"
    return sheet


def _widths(sheet: Worksheet, widths: "list[int]") -> None:
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width


def _money_column(sheet: Worksheet, columns: "list[int]") -> None:
    for row in sheet.iter_rows(min_row=2):
        for index in columns:
            row[index - 1].number_format = MONEY


def _provenance(doc) -> str:
    """Where this document came from, in the source's own coordinates."""
    prov = doc.provenance
    if prov is None:
        return ""
    if doc.side == "books":
        rows = ", ".join(str(r) for r in prov.source_row_numbers)
        return f"{prov.file_name}"
        # sheet rows are carried in their own column
    return f"{prov.file_name} :: {prov.json_path}"


def _source_rows(doc) -> str:
    prov = doc.provenance
    if prov is None or not prov.source_row_numbers:
        return ""
    return ", ".join(str(r) for r in prov.source_row_numbers)


# -- sheets ---------------------------------------------------------------


def _summary_sheet(book: Workbook, result: PipelineResult) -> None:
    sheet = book.create_sheet("Summary")
    _widths(sheet, [46, 20, 74])

    sheet.append(["ITC Guard - reconciliation summary"])
    sheet["A1"].font = TITLE_FONT
    sheet.append([])

    if any(e.is_synthetic for e in result.exports):
        sheet.append(["SYNTHETIC TEST DATA - not a real GST portal export"])
        sheet[f"A{sheet.max_row}"].font = WARN_FONT
        sheet.append([])

    def line(label: str, value=None, note: str = "") -> None:
        sheet.append([label, value, note])
        if isinstance(value, Decimal):
            sheet.cell(row=sheet.max_row, column=2).number_format = MONEY

    def heading(text: str) -> None:
        sheet.append([])
        sheet.append([text])
        sheet[f"A{sheet.max_row}"].font = Font(bold=True)

    heading("Sources")
    periods = ", ".join(sorted(e.return_period for e in result.exports))
    line(
        "GSTR-2B exports",
        len(result.exports),
        f"periods {periods}",
    )
    line(
        "GSTR-2B documents",
        sum(len(e.documents) for e in result.exports),
        "before amendment resolution",
    )
    if result.register:
        reg = result.register
        line("Register file", reg.file_name, reg.date_evidence)
        line("Register rows read", reg.rows_seen)
        line(
            "Register invoices after roll-up",
            len(reg.documents),
            "one row per invoice; contributing sheet rows kept on every row",
        )
        line("Register rows that were not data", len(reg.skipped), "listed in 'Not read'")

    if result.itc:
        heading("Input tax credit in GSTR-2B")
        totals = result.itc
        line("Eligible", totals.eligible_itc, "the headline figure")
        line(
            "Ineligible, declared by the portal",
            totals.ineligible_declared_itc,
            "excluded from the headline; do not claim",
        )
        line(
            "Eligibility unknown",
            totals.eligibility_unknown_itc,
            totals.UNKNOWN_ELIGIBILITY_CAVEAT,
        )
        line(
            "Reverse charge",
            totals.reverse_charge_itc,
            totals.REVERSE_CHARGE_CAVEAT,
        )
        line(
            "Held for your decision",
            totals.documents_held_for_user,
            "amendment order could not be established; excluded from every total",
        )

    if result.reconciliation:
        recon = result.reconciliation
        heading("Matching")
        line(
            "Register invoices matched",
            len(recon.matched_books_ids),
            f"of {recon.books_count} ({recon.match_rate:.1%})",
        )
        for tier in MatchTier:
            rows = [m for m in recon.matches if m.tier is tier]
            if rows:
                average = sum(m.confidence for m in rows) / len(rows)
                line(f"  {tier.label}", len(rows), f"average confidence {average:.0%}")
        cross = [m for m in recon.matches if m.cross_period]
        if cross:
            line(
                "  of which surfaced in a later 2B",
                len(cross),
                "the supplier filed late; correct matches, not discrepancies",
            )

        heading("Exceptions")
        for category, rows in sorted(
            recon.by_category().items(), key=lambda kv: kv[0].value
        ):
            total = sum((r.itc_at_risk for r in rows), Decimal("0.00"))
            line(
                f"  {category.value}",
                total,
                f"{len(rows)} document(s). {category.action}",
            )

        heading("Total ITC at risk")
        line(
            "At risk",
            recon.itc_at_risk,
            "unmatched register entries and tax mismatches on eligible credit "
            "only; ineligible, reverse-charge and held-back documents excluded",
        )

    if result.warnings:
        heading("Read these before relying on the figures")
        for warning in result.warnings:
            sheet.append(["", "", warning])

    if result.register:
        heading("Column mapping used - confirm before relying on this")
        for mapped in result.register.mapping.describe().splitlines():
            sheet.append(["", "", mapped])

    for row in sheet.iter_rows(min_col=3, max_col=3):
        row[0].alignment = Alignment(wrap_text=True, vertical="top")


def _actions_sheet(book: Workbook, result: PipelineResult) -> None:
    sheet = _sheet(
        book,
        "Do this next",
        [
            "Rank",
            "Supplier",
            "GSTIN(s)",
            "ITC at risk",
            "Documents",
            "Filing record",
            "Cadence",
            "Qualifier",
        ],
    )
    _widths(sheet, [6, 34, 40, 16, 11, 40, 12, 52])
    if result.reconciliation is None:
        return

    profiles = {
        p.identity: p
        for p in build_profiles(result.reconciliation, list(result.effective))
    }
    for rank, entry in enumerate(rank_suppliers(list(result.reconciliation.exceptions)), 1):
        profile = profiles.get(entry.identity)
        sheet.append(
            [
                rank,
                entry.name,
                entry.identifiers(),
                float(entry.amount),
                entry.document_count,
                profile.reliability if profile else "not scored",
                profile.cadence.value if profile else "unknown",
                entry.qualifier,
            ]
        )
    _money_column(sheet, [4])


def _revisions_sheet(book: Workbook, result: PipelineResult) -> None:
    """Invoices the supplier amended: the figure before, and the figure now."""
    sheet = _sheet(
        book,
        "Supplier revisions",
        [
            "Supplier",
            "Document",
            "Type",
            "Times revised",
            "Original taxable",
            "Revised taxable",
            "Original credit",
            "Revised credit",
            "Supplier's return",
            "Reached your 2B",
            "Amending document",
            "What happened",
            "Trail",
        ],
    )
    _widths(sheet, [30, 20, 13, 13, 17, 17, 16, 16, 17, 16, 20, 96, 76])

    for revision in result.revisions:
        effective, original = revision.effective, revision.original
        sheet.append(
            [
                effective.supplier_name,
                (original or effective).document_number,
                effective.doc_type.noun,
                revision.times_revised,
                float(original.amounts.taxable_value) if original else None,
                float(effective.amounts.taxable_value),
                float(signed_tax(original)) if original else None,
                float(signed_tax(effective)),
                period_label(effective.supplier_filing_period),
                period_label(effective.return_period),
                effective.document_number,
                revision.narrate(None),
                chr(10).join(revision.trail()),
            ]
        )
    _money_column(sheet, [5, 6, 7, 8])
    for line in sheet.iter_rows(min_row=2):
        for index in (11, 12):
            line[index].alignment = Alignment(wrap_text=True, vertical="top")


def _exceptions_sheet(book: Workbook, result: PipelineResult) -> None:
    sheet = _sheet(
        book,
        "Exceptions",
        [
            "Category",
            "At risk?",
            "Side",
            "Supplier",
            "Supplier GSTIN",
            "Document",
            "Date",
            "Taxable value",
            "Total tax",
            "ITC at risk",
            "What this means",
            "What to do",
            "Register rows",
            "Source",
            "Closest candidate",
        ],
    )
    _widths(sheet, [34, 9, 8, 28, 20, 20, 12, 15, 14, 14, 74, 52, 14, 46, 74])
    if result.reconciliation is None:
        return

    for row in result.reconciliation.exceptions:
        doc = row.document
        sheet.append(
            [
                row.category.value,
                "yes" if row.category.is_itc_at_risk else "no",
                doc.side,
                doc.supplier_name,
                doc.supplier_gstin,
                doc.document_number,
                doc.document_date,
                float(doc.amounts.taxable_value),
                float(doc.amounts.total_tax),
                float(row.itc_at_risk),
                row.explanation,
                row.category.action,
                _source_rows(doc),
                _provenance(doc),
                row.near_misses[0].describe() if row.near_misses else "",
            ]
        )
    _money_column(sheet, [8, 9, 10])
    for line in sheet.iter_rows(min_row=2):
        line[6].number_format = "dd-mm-yyyy"
        for index in (10, 11, 14):
            line[index].alignment = Alignment(wrap_text=True, vertical="top")


def _matches_sheet(book: Workbook, result: PipelineResult) -> None:
    sheet = _sheet(
        book,
        "Matches",
        [
            "Tier",
            "Confidence",
            "Supplier",
            "Register document",
            "Register date",
            "Register taxable",
            "Register tax",
            "2B document",
            "2B date",
            "2B taxable",
            "2B tax",
            "Tax difference",
            "2B period",
            "Cross-period",
            "Why these were paired",
            "Register rows",
            "2B source",
        ],
    )
    _widths(sheet, [24, 11, 28, 22, 13, 15, 14, 22, 12, 15, 14, 14, 10, 12, 96, 14, 46])
    if result.reconciliation is None:
        return

    for match in result.reconciliation.matches:
        books, portal = match.books, match.portal
        sheet.append(
            [
                match.tier.label,
                match.confidence,
                portal.supplier_name or books.supplier_name,
                books.document_number,
                books.document_date,
                float(books.amounts.taxable_value),
                float(books.amounts.total_tax),
                portal.document_number,
                portal.document_date,
                float(portal.amounts.taxable_value),
                float(portal.amounts.total_tax),
                float(match.tax_delta.total_tax),
                portal.return_period,
                "yes" if match.cross_period else "",
                match.reason,
                _source_rows(books),
                _provenance(portal),
            ]
        )
    _money_column(sheet, [6, 7, 10, 11, 12])
    for line in sheet.iter_rows(min_row=2):
        line[1].number_format = "0%"
        line[4].number_format = "dd-mm-yyyy"
        line[8].number_format = "dd-mm-yyyy"
        line[14].alignment = Alignment(wrap_text=True, vertical="top")


def _suppliers_sheet(book: Workbook, result: PipelineResult) -> None:
    sheet = _sheet(
        book,
        "Suppliers",
        [
            "Supplier",
            "GSTIN(s)",
            "Documents",
            "Matched",
            "Match rate",
            "ITC at risk",
            "Filing cadence",
            "On-time rate",
            "Filing record",
        ],
    )
    _widths(sheet, [32, 40, 11, 10, 11, 16, 14, 12, 86])
    if result.reconciliation is None:
        return

    for profile in build_profiles(result.reconciliation, list(result.effective)):
        sheet.append(
            [
                profile.name,
                profile.identifiers(),
                profile.document_count,
                profile.matched_count,
                profile.match_rate,
                float(profile.itc_at_risk),
                profile.cadence.value,
                # Left blank rather than zeroed: an unscored supplier has no
                # rate, and 0% would read as "never on time".
                profile.on_time_rate if profile.is_scored else "not scored",
                profile.filing_summary,
            ]
        )
    _money_column(sheet, [6])
    for line in sheet.iter_rows(min_row=2):
        line[4].number_format = "0%"
        if isinstance(line[7].value, float):
            line[7].number_format = "0%"
        line[8].alignment = Alignment(wrap_text=True, vertical="top")


def _not_read_sheet(book: Workbook, result: PipelineResult) -> None:
    """Everything the parsers did not turn into a document, so nothing vanishes."""
    sheet = _sheet(
        book, "Not read", ["Source", "Where", "Reason", "Detail"]
    )
    _widths(sheet, [34, 40, 30, 86])

    if result.register:
        for skipped in result.register.skipped:
            sheet.append(
                [
                    result.register.file_name,
                    f"sheet row {skipped.row_number}",
                    skipped.reason,
                    skipped.detail,
                ]
            )
    for export in result.exports:
        for skipped in export.skipped:
            sheet.append(
                [export.file_name, skipped.json_path, skipped.reason, skipped.detail]
            )
    if result.supersession:
        for entry in result.supersession.needing_user_resolution:
            sheet.append(
                [
                    "amendment resolution",
                    entry.document.document_number,
                    "held for your decision",
                    entry.explanation,
                ]
            )
    for line in sheet.iter_rows(min_row=2):
        line[3].alignment = Alignment(wrap_text=True, vertical="top")
