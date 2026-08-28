"""Render a reconciliation for a person to read.

Two rules shape everything here.

Every rupee figure names its basis and carries its caveats. A reverse-charge
total without the note that RCM credit needs the recipient's own tax payment
first is a number that invites a wrong claim.

A conservation failure renders as a diagnostic, never as a traceback. If the
figures cannot be trusted, the report says so, shows what broke, and does not
print a headline that would be believed.
"""

from __future__ import annotations

from decimal import Decimal

from ..matching.engine import ExceptionCategory, MatchTier, ReconciliationResult
from ..normalize.identifiers import normalise_invoice_number, read_gstin
from ..pipeline import PipelineResult
from .actions import rank_suppliers

RULE = "=" * 78
THIN = "-" * 78


def _money(value: Decimal) -> str:
    return f"{value:>16,.2f}"


def render(result: PipelineResult, detail: int = 3) -> str:
    """Render the whole reconciliation. ``detail`` caps rows shown per category."""
    if result.failed_conservation:
        return _render_failure(result)

    out: list[str] = [RULE, "ITC GUARD - RECONCILIATION REPORT", RULE, ""]

    if result.warnings:
        out.append("BEFORE YOU READ THE FIGURES")
        for warning in result.warnings:
            out.append(f"  ! {warning}")
        out.append("")

    out += _render_sources(result)
    out += _render_itc(result)
    out += _render_revisions(result)
    out += _render_matching(result, detail)
    out += _render_actions(result)
    return "\n".join(out)


def _render_failure(result: PipelineResult) -> str:
    report = result.failure
    lines = [
        RULE,
        "RECONCILIATION HALTED - FIGURES WOULD BE WRONG",
        RULE,
        "",
        "A conservation check failed. Documents or rupees were lost, "
        "duplicated or",
        "leaked during amendment resolution, so no total on this data can be "
        "trusted.",
        "No headline figure is shown, because a wrong one would be believed.",
        "",
        "WHAT BROKE",
    ]
    for violation in report.violations:
        lines.append(f"  - {violation}")
    lines += [
        "",
        "DIAGNOSTIC",
        f"  documents in            {report.documents_in}",
        f"  documents out           {report.documents_out}",
        f"  gross signed tax        {report.gross_signed_tax:,.2f}",
        f"  effective signed tax    {report.effective_signed_tax:,.2f}",
        f"  excluded signed tax     {report.excluded_signed_tax:,.2f}",
        f"  superseded contribution {report.superseded_contribution:,.2f}"
        "   (must be 0.00)",
    ]
    if report.duplicate_doc_ids:
        lines.append("  duplicated documents:")
        for doc_id in report.duplicate_doc_ids[:10]:
            lines.append(f"    {doc_id}")
    lines += [
        "",
        "  States seen: "
        + ", ".join(f"{k}={v}" for k, v in sorted(report.states.items())),
        "",
        "This is a bug in ITC Guard, not in your data. Send this block with "
        "the files",
        "that produced it.",
        RULE,
    ]
    return "\n".join(lines)


def _render_sources(result: PipelineResult) -> "list[str]":
    out = ["SOURCES", THIN]
    periods = ", ".join(sorted(e.return_period for e in result.exports))
    documents = sum(len(e.documents) for e in result.exports)
    out.append(
        f"  GSTR-2B     {len(result.exports)} export(s), {documents} document(s), "
        f"periods {periods}"
    )
    if any(e.is_synthetic for e in result.exports):
        out.append(
            "              ! SYNTHETIC TEST DATA - not a real GST portal export"
        )
    if result.register:
        reg = result.register
        out.append(
            f"  Register    {reg.file_name}: {reg.rows_seen} row(s) read, "
            f"{len(reg.documents)} invoice(s) after roll-up, "
            f"{len(reg.skipped)} row(s) not data"
        )
        out.append(f"              dates: {reg.date_evidence}")
        out.append("")
        out.append("  Column mapping used (confirm before relying on this):")
        for line in reg.mapping.describe().splitlines():
            out.append(f"    {line}")
    out.append("")
    return out


def _render_itc(result: PipelineResult) -> "list[str]":
    out = ["INPUT TAX CREDIT IN GSTR-2B", THIN]
    out += [f"  {line}" for line in result.itc.lines()]
    out.append("")

    supersession = result.supersession
    if supersession:
        chains = [c for c in supersession.chains if c.is_resolved]
        if chains:
            out.append(
                f"  {len(chains)} amendment chain(s) applied; the originals "
                "are excluded so nothing is counted twice."
            )
        if supersession.orphans:
            out.append(
                f"  {len(supersession.orphans)} orphan amendment(s): kept, "
                "but the document they revise is not in the loaded periods."
            )
        held = supersession.needing_user_resolution
        if held:
            out.append(
                f"  {len(held)} document(s) held back - their amendment order "
                "could not be established:"
            )
            for entry in held[:3]:
                out.append(
                    f"    {entry.document.document_number}: "
                    f"{entry.explanation[:150]}"
                )
        out.append("")
    return out


def _revision_identity(doc) -> "tuple[str, str, str]":
    """Supplier, document number and type, in a form both sides agree on."""
    reading = read_gstin(doc.supplier_gstin)
    return (
        reading.pan or reading.normalised or doc.supplier_gstin.upper(),
        normalise_invoice_number(doc.document_number).normalised,
        doc.doc_type.value,
    )


def _render_revisions(result: PipelineResult) -> "list[str]":
    """What the suppliers changed, in full and in its own right.

    This is the one thing in the report a business owner could not have
    reached from their own spreadsheet, so it is not compressed into an
    exception line and never truncated.
    """
    revisions = result.revisions
    if not revisions:
        return []

    # The classifier already narrated each revision against the register row
    # it belongs to, so that sentence is used rather than rebuilt. The trail
    # is matched back by document identity, and omitted rather than guessed
    # at if no revision answers to it.
    by_identity = {_revision_identity(r.effective): r for r in revisions}
    rows = (
        [
            row
            for row in result.reconciliation.exceptions
            if row.category is ExceptionCategory.REVISED_BY_SUPPLIER
        ]
        if result.reconciliation
        else []
    )

    out = [
        "WHAT YOUR SUPPLIERS CHANGED",
        THIN,
        f"  {len(revisions)} document(s) were amended by the supplier after "
        "you recorded them.",
        "  GSTR-2B carries the revised figure; your register will still hold "
        "the original.",
        "",
    ]

    if not rows:
        # No register loaded, so there is no book position to compare against.
        for revision in revisions:
            out += _revision_block(
                revision.effective.supplier_name,
                revision.effective.document_number,
                revision.narrate(None),
                revision,
            )
        return out

    for row in rows:
        revision = by_identity.get(_revision_identity(row.document))
        out += _revision_block(
            row.document.supplier_name or row.document.supplier_gstin,
            row.document.document_number,
            row.explanation,
            revision,
        )
    return out


def _revision_block(
    supplier: str, number: str, sentence: str, revision
) -> "list[str]":
    out = [f"  {supplier} - {number}"]
    for line in _wrap(sentence, 72):
        out.append(f"      {line}")
    if revision is not None:
        out.append("      Trail:")
        for step in revision.trail():
            out.append(f"        {step}")
    out.append("")
    return out


def _wrap(text: str, width: int) -> "list[str]":
    words, lines, current = text.split(), [], ""
    for word in words:
        if current and len(current) + 1 + len(word) > width:
            lines.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    if current:
        lines.append(current)
    return lines


def _render_matching(result: PipelineResult, detail: int) -> "list[str]":
    recon = result.reconciliation
    if recon is None:
        return ["No purchase register supplied, so no matching was run.", ""]

    out = ["MATCHING", THIN]
    out.append(
        f"  {len(recon.matched_books_ids)} of {recon.books_count} register "
        f"invoice(s) matched ({recon.match_rate:.0%})"
    )
    for tier in MatchTier:
        rows = [m for m in recon.matches if m.tier is tier]
        if rows:
            average = sum(m.confidence for m in rows) / len(rows)
            out.append(
                f"    {tier.label:<28} {len(rows):>4}  average confidence "
                f"{average:.0%}"
            )
    cross = [m for m in recon.matches if m.cross_period]
    if cross:
        out.append(
            f"    of which {len(cross)} surfaced in a later period because the "
            "supplier filed late - correct matches, not discrepancies"
        )
    out.append("")

    out.append("  Worked examples, so you can see how a pairing was reached:")
    for tier in MatchTier:
        example = next((m for m in recon.matches if m.tier is tier), None)
        if example is None:
            continue
        out.append(
            f"    {example.books.document_number} -> "
            f"{example.portal.document_number}"
        )
        out.append(f"      {example.reason}")
    out.append("")

    out.append("EXCEPTIONS")
    out.append(THIN)
    grouped = recon.by_category()
    for category in ExceptionCategory:
        rows = grouped.get(category)
        if not rows:
            continue
        total = sum((r.itc_at_risk for r in rows), Decimal("0.00"))
        flag = "AT RISK" if category.is_itc_at_risk else "       "
        out.append(
            f"  [{flag}] {category.value:<44} {len(rows):>4} doc(s) "
            f"{_money(total)}"
        )
        out.append(f"           {category.action}")
        if category is ExceptionCategory.REVERSE_CHARGE:
            out.append(
                "           ! RCM credit is claimable only after you have paid "
                "the tax yourself, which GSTR-2B does not record."
            )
        for row in rows[:detail]:
            out.append(f"           - {row.document.describe()}")
            out.append(f"             {row.explanation[:170]}")
            for miss in row.near_misses[:1]:
                out.append(f"             {miss.describe()[:170]}")
        if len(rows) > detail:
            out.append(f"           ... and {len(rows) - detail} more")
        out.append("")
    return out


def _render_actions(result: PipelineResult) -> "list[str]":
    recon = result.reconciliation
    if recon is None:
        return []

    ranked = rank_suppliers(list(recon.exceptions))
    out = [
        "DO THIS NEXT",
        THIN,
        f"  Total ITC at risk: {recon.itc_at_risk:,.2f}",
        "  Counting only unmatched book entries and tax mismatches on eligible",
        "  credit. Ineligible, reverse-charge and held-back documents are "
        "excluded.",
        "",
    ]
    if not ranked:
        out.append("  Nothing at risk. Every register entry is accounted for.")
        out.append(RULE)
        return out

    for position, entry in enumerate(ranked[:8], start=1):
        qualifier = f"  ({entry.qualifier})" if entry.qualifier else ""
        out.append(
            f"  {position}. {entry.name[:36]:<36} {entry.amount:>14,.2f}  "
            f"{entry.document_count} invoice(s){qualifier}"
        )
        out.append(f"      {entry.identifiers()}")
    if len(ranked) > 8:
        remainder = sum((e.amount for e in ranked[8:]), Decimal("0.00"))
        out.append(
            f"  ... and {len(ranked) - 8} more supplier(s) holding "
            f"{remainder:,.2f}"
        )
    out.append("")
    out.append(RULE)
    return out
