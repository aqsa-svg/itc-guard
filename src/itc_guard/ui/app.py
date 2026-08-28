"""ITC Guard, as a business owner sees it.

Run with:  streamlit run app.py

The flow is deliberately three steps rather than one button.

**Load.** GSTR-2B exports and the purchase register. More 2B periods is
better, not worse: an invoice from a supplier who filed late surfaces in a
later month's 2B, and loading only one period turns every one of those into a
false "at risk".

**Confirm the mapping.** The reader infers which register column holds what,
from the content rather than the header, and shows its evidence. Nothing is
reconciled until a person has looked at that. Guessing a column wrong does not
produce an error, it produces a plausible wrong number, which is worse.

**Read the result.** Tiles first, then the exception categories, then the
supplier list. Every figure can be opened down to the register rows behind it.
"""

from __future__ import annotations

import sys
import tempfile
from decimal import Decimal
from pathlib import Path

import streamlit as st

if __package__ in (None, ""):  # running via `streamlit run app.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from itc_guard import pipeline  # noqa: E402
from itc_guard.analytics import build_profiles  # noqa: E402
from itc_guard.matching.engine import (  # noqa: E402
    ExceptionCategory,
    MatchTier,
    period_label,
    signed_tax,
)
from itc_guard.normalize.identifiers import (  # noqa: E402
    normalise_invoice_number,
    read_gstin,
)
from itc_guard.parsers.purchase_register import (  # noqa: E402
    HEADER_HINTS,
    REQUIRED_FIELDS,
    ColumnProposal,
    SchemaMapping,
    infer_schema,
    load_rows,
)
from itc_guard.report import render  # noqa: E402
from itc_guard.report.actions import rank_suppliers  # noqa: E402
from itc_guard.report.excel import ExportRefused, write_workbook  # noqa: E402

FIXTURES = Path(__file__).resolve().parents[3] / "tests" / "fixtures"
ZERO = Decimal("0.00")


def money(value: Decimal | float) -> str:
    return f"₹{Decimal(value):,.2f}"


def revision_identity(doc) -> "tuple[str, str, str]":
    """Supplier, document number and type, in a form both sides agree on."""
    reading = read_gstin(doc.supplier_gstin)
    return (
        reading.pan or reading.normalised or doc.supplier_gstin.upper(),
        normalise_invoice_number(doc.document_number).normalised,
        doc.doc_type.value,
    )


# -- input ----------------------------------------------------------------


def _stash(uploaded, suffix: str) -> Path:
    """Streamlit hands us bytes; the parsers want a path."""
    handle = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    handle.write(uploaded.getbuffer())
    handle.close()
    path = Path(handle.name)
    return path.rename(path.with_name(uploaded.name))


SYNTHETIC_SAMPLE = "Bundled sample - synthetic, 15 periods"
REAL_SAMPLE = "Bundled sample - a real export, one period"
OWN_FILES = "My own files"


def collect_inputs() -> "tuple[list[Path], Path | None, Path | None]":
    st.sidebar.header("1. Load your data")

    options = [OWN_FILES]
    if FIXTURES.exists():
        options = [SYNTHETIC_SAMPLE, REAL_SAMPLE, OWN_FILES]
    source = st.sidebar.radio(
        "Where the data comes from",
        options=options,
        help=(
            "Two samples ship with the tool. The synthetic one covers fifteen "
            "periods and every awkward case on purpose. The real one is a "
            "single genuine export, which is a much harder and more honest "
            "test."
        ),
    )

    if source == SYNTHETIC_SAMPLE:
        st.sidebar.caption(
            "Synthetic. No real business, GSTIN or invoice appears in it."
        )
        return (
            sorted((FIXTURES / "gstr2b").glob("*.json")),
            FIXTURES / "registers" / "synthetic_purchase_register.xlsx",
            FIXTURES / "synthetic_ims_actions.json",
        )

    if source == REAL_SAMPLE:
        st.sidebar.caption(
            "A genuine GSTR-2B and its purchase register, from a public "
            "repository. Third-party data - see tests/fixtures/real/README.md. "
            "One period only, which is why so much of it cannot be judged."
        )
        return (
            [FIXTURES / "real" / "2b.json"],
            FIXTURES / "real" / "b2b.csv",
            None,
        )

    exports = st.sidebar.file_uploader(
        "GSTR-2B exports (JSON)",
        type=["json"],
        accept_multiple_files=True,
        help=(
            "Load every period you have. A supplier who files late shows up "
            "in a later month's 2B, and with only one period loaded that "
            "looks like credit at risk when it is not."
        ),
    )
    register = st.sidebar.file_uploader(
        "Purchase register (Excel or CSV)", type=["xlsx", "xlsm", "csv"]
    )
    ims = st.sidebar.file_uploader(
        "IMS actions (JSON, optional)",
        type=["json"],
        help=(
            "Your own accept / reject / pending decisions. Without this, an "
            "invoice you rejected yourself cannot be told apart from one the "
            "supplier never filed."
        ),
    )

    export_paths = [_stash(f, ".json") for f in exports or []]
    register_path = _stash(register, Path(register.name).suffix) if register else None
    ims_path = _stash(ims, ".json") if ims else None
    return export_paths, register_path, ims_path


# -- the mapping the user must confirm ------------------------------------


def confirm_mapping(register_path: Path) -> "SchemaMapping | None":
    st.sidebar.header("2. Confirm the columns")
    rows, digest, _sheet = load_rows(register_path)
    inferred = infer_schema(rows)

    # Widget state is keyed to this particular file. Without the digest,
    # switching registers keeps the previous one's column positions and
    # silently applies them to a different sheet - which produces a mapping
    # that is wrong in a way nothing complains about.
    scope = digest[:12]

    header_row = st.sidebar.number_input(
        "Header row (as numbered in the sheet)",
        min_value=1,
        max_value=max(1, len(rows)),
        value=inferred.header_row + 1,
        key=f"header_row_{scope}",
        help="The row holding column titles, not the first row of data.",
    )
    if header_row - 1 != inferred.header_row:
        inferred = infer_schema(rows, header_row=int(header_row) - 1)

    headers = inferred.headers
    labels = ["(not in this register)"] + [
        f"{index + 1}. {name or '(blank)'}" for index, name in enumerate(headers)
    ]

    st.sidebar.caption(
        "Columns are inferred from what the values look like, not the header "
        "text. Change anything that is wrong."
    )
    proposals: dict[str, ColumnProposal] = {}
    for field_name in HEADER_HINTS:
        current = inferred.proposals.get(field_name)
        default = (current.column_index + 1) if current else 0
        declined = inferred.declined.get(field_name, "")
        chosen = st.sidebar.selectbox(
            field_name + (" *" if field_name in REQUIRED_FIELDS else ""),
            options=range(len(labels)),
            format_func=lambda i: labels[i],
            index=default,
            key=f"map_{scope}_{field_name}",
            help=(
                "; ".join(current.evidence) + f" ({current.confidence:.0%})"
                if current
                else declined
                or "no column in this register resembles this field"
            ),
        )
        if chosen == 0:
            continue
        index = chosen - 1
        proposals[field_name] = ColumnProposal(
            field=field_name,
            column_index=index,
            header=headers[index] if index < len(headers) else "",
            confidence=current.confidence if current and current.column_index == index
            else 1.0,
            evidence=(
                current.evidence
                if current and current.column_index == index
                else ("chosen by you",)
            ),
        )

    mapping = SchemaMapping(
        header_row=int(header_row) - 1,
        headers=headers,
        proposals=proposals,
        unmapped_columns=tuple(
            i
            for i in range(len(headers))
            if i not in {p.column_index for p in proposals.values()}
        ),
    )
    if mapping.missing_required:
        st.sidebar.error(
            "Cannot reconcile without "
            + ", ".join(mapping.missing_required)
        )
        return None

    dayfirst = st.sidebar.radio(
        "Date format in this register",
        key=f"dayfirst_{scope}",
        options=[None, True, False],
        format_func=lambda v: {
            None: "Work it out from the column",
            True: "Day first (31/01/2026)",
            False: "Month first (01/31/2026)",
        }[v],
        help=(
            "Dates like 07-05-2026 are genuinely ambiguous. The reader settles "
            "them from the column's own unambiguous rows where it can, and "
            "says so where it cannot."
        ),
    )
    st.session_state["dayfirst"] = dayfirst
    return mapping


# -- output ---------------------------------------------------------------


def show_tiles(result) -> None:
    recon = result.reconciliation
    totals = result.itc
    columns = st.columns(4)
    columns[0].metric(
        "Eligible ITC in GSTR-2B",
        money(totals.eligible_itc),
        help="The headline. Ineligible, unknown and reverse-charge are separate.",
    )
    columns[1].metric(
        "ITC at risk",
        money(recon.itc_at_risk) if recon else "-",
        help=(
            "Unmatched register entries and tax mismatches on eligible credit. "
            "Excludes ineligible, reverse-charge and held-back documents."
        ),
    )
    columns[2].metric(
        "Register invoices matched",
        f"{len(recon.matched_books_ids)} / {recon.books_count}" if recon else "-",
        f"{recon.match_rate:.0%}" if recon else None,
    )
    columns[3].metric(
        "Held for your decision",
        totals.documents_held_for_user,
        help="Amendment order could not be established; excluded from every total.",
    )

    caveats = []
    if totals.reverse_charge_itc:
        caveats.append(
            f"**Reverse charge {money(totals.reverse_charge_itc)}** - "
            + totals.REVERSE_CHARGE_CAVEAT
        )
    if totals.eligibility_unknown_itc:
        caveats.append(
            f"**Eligibility unknown {money(totals.eligibility_unknown_itc)}** - "
            + totals.UNKNOWN_ELIGIBILITY_CAVEAT
        )
    if totals.ineligible_declared_itc:
        caveats.append(
            f"**Ineligible, declared by the portal "
            f"{money(totals.ineligible_declared_itc)}** - excluded from the "
            "headline. Do not claim it."
        )
    for caveat in caveats:
        st.caption(caveat)


def show_actions(result) -> None:
    recon = result.reconciliation
    ranked = rank_suppliers(list(recon.exceptions))
    profiles = {
        p.identity: p for p in build_profiles(recon, list(result.effective))
    }
    if not ranked:
        st.success("Nothing at risk. Every register entry is accounted for.")
        return

    st.caption(
        f"{money(recon.itc_at_risk)} at risk across {len(ranked)} supplier(s), "
        "biggest first."
    )
    for rank, entry in enumerate(ranked, start=1):
        profile = profiles.get(entry.identity)
        header = (
            f"{rank}. {entry.name} — {money(entry.amount)} across "
            f"{entry.document_count} document(s)"
        )
        with st.expander(header, expanded=rank == 1):
            left, right = st.columns([2, 3])
            left.markdown(f"**GSTIN** {entry.identifiers()}")
            if profile:
                left.markdown(f"**Files** {profile.cadence.value}")
                left.markdown(f"**Filing record** {profile.reliability}")
                left.caption(profile.filing_summary)
            if entry.qualifier:
                right.warning(entry.qualifier)
            right.markdown(
                "**What to do** — "
                + "; ".join(sorted({c.action for c in entry.categories}))
            )
            st.dataframe(
                [
                    {
                        "Document": row.document.document_number,
                        "Date": row.document.document_date,
                        "ITC at risk": float(row.itc_at_risk),
                        "Category": row.category.value,
                        "Register rows": ", ".join(
                            str(r)
                            for r in (
                                row.document.provenance.source_row_numbers
                                if row.document.provenance
                                else ()
                            )
                        ),
                        "Why": row.explanation,
                    }
                    for row in sorted(entry.rows, key=lambda r: -r.itc_at_risk)
                ],
                width="stretch",
                hide_index=True,
            )


def show_revisions(result) -> None:
    """What the suppliers changed, told as an event rather than a mismatch."""
    revisions = result.revisions
    if not revisions:
        st.info(
            "No supplier amended an invoice in the periods you loaded. Any "
            "that had been would be listed here with the figure before and "
            "the figure now."
        )
        return

    rows = [
        row
        for row in result.reconciliation.exceptions
        if row.category is ExceptionCategory.REVISED_BY_SUPPLIER
    ]
    by_identity = {revision_identity(r.effective): r for r in revisions}
    st.caption(
        f"{len(revisions)} document(s) were amended by the supplier after you "
        "recorded them. GSTR-2B carries the revised figure; your register "
        "will still hold the original."
    )

    for row in rows or []:
        revision = by_identity.get(revision_identity(row.document))
        effective = revision.effective if revision else None
        title = (
            f"{row.document.supplier_name or row.document.supplier_gstin} — "
            f"{row.document.document_number}"
        )
        if row.itc_at_risk:
            title += f"  ·  {money(row.itc_at_risk)} at risk"
        with st.expander(title, expanded=len(rows) == 1):
            st.markdown(f"**{row.explanation}**")
            if effective is None or revision.original is None:
                continue
            before, after = revision.original, effective
            columns = st.columns(3)
            columns[0].metric(
                "Taxable value",
                money(after.amounts.taxable_value),
                f"{after.amounts.taxable_value - before.amounts.taxable_value:+,.2f}",
            )
            columns[1].metric(
                "Credit it carries",
                money(signed_tax(after)),
                f"{signed_tax(after) - signed_tax(before):+,.2f}",
            )
            columns[2].metric(
                "Times revised", revision.times_revised
            )
            st.markdown(
                f"**Amending document** {after.document_number} · "
                f"**supplier's return** "
                f"{period_label(after.supplier_filing_period)} · "
                f"**reached your** {period_label(after.return_period)} GSTR-2B"
            )
            st.markdown("**Trail**")
            for step in revision.trail():
                st.markdown(f"- {step}")
            st.caption(
                "Register rows behind your figure: "
                + (
                    ", ".join(
                        str(r) for r in row.document.provenance.source_row_numbers
                    )
                    if row.document.provenance
                    else "unknown"
                )
            )


def show_exceptions(result) -> None:
    recon = result.reconciliation
    grouped = recon.by_category()
    order = sorted(
        grouped.items(),
        key=lambda kv: (
            not kv[0].is_itc_at_risk,
            -sum((r.itc_at_risk for r in kv[1]), ZERO),
        ),
    )
    for category, rows in order:
        total = sum((r.itc_at_risk for r in rows), ZERO)
        flag = "⚠️ " if category.is_itc_at_risk else ""
        with st.expander(
            f"{flag}{category.value} — {len(rows)} document(s), {money(total)}"
        ):
            st.markdown(f"**What to do** — {category.action}")
            if category is ExceptionCategory.REVERSE_CHARGE:
                st.warning(
                    "Reverse-charge credit is claimable only once you have "
                    "paid the tax yourself. GSTR-2B does not record that "
                    "payment, so this tool cannot tell you whether you have."
                )
            st.dataframe(
                [
                    {
                        "Side": row.document.side,
                        "Supplier": row.document.supplier_name,
                        "GSTIN": row.document.supplier_gstin,
                        "Document": row.document.document_number,
                        "Date": row.document.document_date,
                        "Taxable": float(row.document.amounts.taxable_value),
                        "Tax": float(row.document.amounts.total_tax),
                        "ITC at risk": float(row.itc_at_risk),
                        "Register rows": ", ".join(
                            str(r)
                            for r in (
                                row.document.provenance.source_row_numbers
                                if row.document.provenance
                                else ()
                            )
                        ),
                        "Explanation": row.explanation,
                        "Closest candidate": (
                            row.near_misses[0].describe() if row.near_misses else ""
                        ),
                    }
                    for row in rows
                ],
                width="stretch",
                hide_index=True,
            )


def show_matches(result) -> None:
    recon = result.reconciliation
    tiers = st.multiselect(
        "Tiers",
        options=list(MatchTier),
        default=list(MatchTier),
        format_func=lambda t: t.label,
    )
    rows = [m for m in recon.matches if m.tier in tiers]
    st.caption(
        f"{len(rows)} pairing(s). Every one carries the evidence it was made "
        "on; the reason text is generated from that evidence, so the two "
        "cannot disagree."
    )
    st.dataframe(
        [
            {
                "Tier": m.tier.label,
                "Confidence": m.confidence,
                "Supplier": m.portal.supplier_name,
                "Register doc": m.books.document_number,
                "2B doc": m.portal.document_number,
                "Register date": m.books.document_date,
                "2B date": m.portal.document_date,
                "Taxable (register)": float(m.books.amounts.taxable_value),
                "Taxable (2B)": float(m.portal.amounts.taxable_value),
                "Tax difference": float(m.tax_delta.total_tax),
                "2B period": m.portal.return_period,
                "Late filing": "yes" if m.cross_period else "",
                "Why": m.reason,
            }
            for m in rows
        ],
        width="stretch",
        hide_index=True,
        column_config={"Confidence": st.column_config.ProgressColumn(
            "Confidence", min_value=0.0, max_value=1.0, format="%.0f%%"
        )},
    )


def show_suppliers(result) -> None:
    profiles = build_profiles(result.reconciliation, list(result.effective))
    st.dataframe(
        [
            {
                "Supplier": p.name,
                "GSTIN(s)": p.identifiers(),
                "Documents": p.document_count,
                "Matched": p.matched_count,
                "Match rate": p.match_rate,
                "ITC at risk": float(p.itc_at_risk),
                "Cadence": p.cadence.value,
                "Periods filed in": p.filings_observed,
                "Filing record": p.reliability,
                "Detail": p.filing_summary,
            }
            for p in profiles
        ],
        width="stretch",
        hide_index=True,
        column_config={
            "Match rate": st.column_config.NumberColumn(format="percent"),
        },
    )
    st.caption(
        "Punctuality is measured only over filings that were actually "
        "observed. A period the supplier filed nothing for produces no verdict "
        "at all, because absence is not a late filing - what it costs you is "
        "in the at-risk column instead."
    )


def show_sources(result) -> None:
    st.subheader("Where these figures came from")
    periods = ", ".join(sorted(e.return_period for e in result.exports))
    st.markdown(
        f"- **GSTR-2B** {len(result.exports)} export(s), "
        f"{sum(len(e.documents) for e in result.exports)} document(s), "
        f"periods {periods}"
    )
    if any(e.is_synthetic for e in result.exports):
        st.warning("This is synthetic test data, not a real GST portal export.")
    if result.register:
        reg = result.register
        st.markdown(
            f"- **Register** `{reg.file_name}`: {reg.rows_seen} row(s) read, "
            f"{len(reg.documents)} invoice(s) after roll-up, "
            f"{len(reg.skipped)} row(s) not data"
        )
        st.markdown(f"- **Dates** {reg.date_evidence}")
        st.code(reg.mapping.describe())
        if reg.skipped:
            with st.expander(f"{len(reg.skipped)} register row(s) not read"):
                st.dataframe(
                    [
                        {"Sheet row": s.row_number, "Reason": s.reason,
                         "Detail": s.detail}
                        for s in reg.skipped
                    ],
                    width="stretch",
                    hide_index=True,
                )
    with st.expander("The full text report"):
        st.code(render(result), language=None)


def offer_download(result) -> None:
    try:
        target = Path(tempfile.gettempdir()) / "itc_guard_reconciliation.xlsx"
        write_workbook(result, target)
    except ExportRefused as refused:
        st.error(str(refused))
        return
    st.sidebar.download_button(
        "Download the workbook",
        data=target.read_bytes(),
        file_name="itc_guard_reconciliation.xlsx",
        mime=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        ),
        help=(
            "Summary, action list, every exception, every pairing, and every "
            "row that was not read - each traceable to its source."
        ),
    )


# -- page -----------------------------------------------------------------


def main() -> None:
    st.set_page_config(page_title="ITC Guard", page_icon="🧾", layout="wide")
    st.title("ITC Guard")
    st.caption(
        "Your purchase register against GSTR-2B: what is matched, what is at "
        "risk, and what cannot be told either way."
    )

    export_paths, register_path, ims_path = collect_inputs()
    if not export_paths:
        st.info("Load at least one GSTR-2B export to begin.")
        return

    mapping = confirm_mapping(register_path) if register_path else None
    if register_path is not None and mapping is None:
        return

    result = pipeline.run(
        export_paths=export_paths,
        register_path=register_path,
        ims_path=ims_path,
        mapping=mapping,
        dayfirst=st.session_state.get("dayfirst"),
    )

    if result.failed_conservation:
        st.error("Reconciliation halted — the figures would be wrong.")
        st.code(render(result), language=None)
        return

    if result.warnings:
        with st.expander(
            f"⚠️ Read this first — {len(result.warnings)} thing(s) about your data",
            expanded=True,
        ):
            for warning in result.warnings:
                st.markdown(f"- {warning}")

    show_tiles(result)

    if result.reconciliation is None:
        st.info("No purchase register loaded, so nothing was matched.")
        show_sources(result)
        return

    offer_download(result)

    tabs = st.tabs(
        [
            "Do this next",
            "What suppliers changed",
            "Exceptions",
            "Matches",
            "Suppliers",
            "Sources",
        ]
    )
    with tabs[0]:
        show_actions(result)
    with tabs[1]:
        show_revisions(result)
    with tabs[2]:
        show_exceptions(result)
    with tabs[3]:
        show_matches(result)
    with tabs[4]:
        show_suppliers(result)
    with tabs[5]:
        show_sources(result)


if __name__ == "__main__":
    main()
