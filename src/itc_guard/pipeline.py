"""End-to-end reconciliation, wired together with the failure modes handled.

The pipeline is deliberately the only place that knows the order of operations:
parse the exports, resolve amendments across every loaded period, read the
register, then match. Amendment resolution has to come before matching, or
superseded originals get matched alongside their replacements and the ITC
figure is overstated.

``ConservationError`` is caught here rather than allowed to escape. A
conservation failure means the rupee figures are wrong, and the diagnostic is
the useful part - a business owner should see what broke, not a traceback.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .matching.amendments import (
    ConservationError,
    ConservationReport,
    ItcTotals,
    SupersessionResult,
    effective_itc,
    resolve_amendments,
)
from .matching.engine import (
    ImsAction,
    MatchConfig,
    ReconciliationResult,
    Revision,
    reconcile,
)
from .models.documents import CanonicalDoc
from .parsers.gstr2b import ParseResult, parse_file
from .parsers.purchase_register import (
    RegisterReadResult,
    SchemaMapping,
    read_register,
)


@dataclass
class PipelineResult:
    """Everything a report needs, including the reasons it might be incomplete."""

    ok: bool
    exports: tuple[ParseResult, ...] = ()
    register: RegisterReadResult | None = None
    supersession: SupersessionResult | None = None
    itc: ItcTotals | None = None
    reconciliation: ReconciliationResult | None = None
    #: Set when conservation failed. The report renders this instead of figures.
    failure: ConservationReport | None = None
    warnings: tuple[str, ...] = ()
    notes: list[str] = field(default_factory=list)

    @property
    def failed_conservation(self) -> bool:
        return self.failure is not None

    @property
    def effective(self) -> "tuple[CanonicalDoc, ...]":
        """The GSTR-2B documents matching actually ran against.

        Post-supersession, so an amended invoice appears once, on its revised
        figures, and the original it replaced is not here.
        """
        return tuple(self.supersession.effective) if self.supersession else ()

    @property
    def revisions(self) -> "tuple[Revision, ...]":
        """Invoices the supplier amended, with the figure they replaced."""
        if self.supersession is None:
            return ()
        return tuple(_revisions(self.supersession))


def _revisions(supersession: SupersessionResult) -> "list[Revision]":
    """Turn resolved amendment chains into something the matcher can narrate.

    Only chains that were actually applied and whose original we hold. An
    orphan amendment has nothing to compare against, and a chain the resolver
    declined to order is held back from matching entirely.
    """
    return [
        Revision(
            effective=chain.effective,
            original=chain.original,
            amendments=chain.amendments,
        )
        for chain in supersession.chains
        if chain.is_resolved and chain.original is not None and chain.amendments
    ]


def load_ims_actions(path: "str | Path | None") -> "list[ImsAction]":
    """Read the recipient's IMS actions, if a file was supplied."""
    if path is None:
        return []
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    out: list[ImsAction] = []
    for entry in payload.get("actions", []):
        raw_date = entry.get("doc_dt")
        parsed = None
        if raw_date:
            from datetime import datetime

            for fmt in ("%d-%m-%Y", "%Y-%m-%d"):
                try:
                    parsed = datetime.strptime(str(raw_date), fmt).date()
                    break
                except ValueError:
                    continue
        out.append(
            ImsAction(
                supplier_gstin=str(entry.get("ctin", "")),
                document_number=str(entry.get("doc_num", "")),
                document_date=parsed,
                action=str(entry.get("action", "")),
                remarks=str(entry.get("remarks", "")),
            )
        )
    return out


def run(
    export_paths: "list[str | Path]",
    register_path: "str | Path | None" = None,
    ims_path: "str | Path | None" = None,
    config: MatchConfig | None = None,
    mapping: SchemaMapping | None = None,
    dayfirst: bool | None = None,
) -> PipelineResult:
    """Run the whole reconciliation, returning a result that is always usable.

    A conservation failure produces a result with ``ok`` false and the failing
    report attached, never an exception escaping to the caller.
    """
    warnings: list[str] = []
    exports = tuple(parse_file(path) for path in export_paths)

    for export in exports:
        if not export.conservation_holds():
            warnings.append(
                f"{export.file_name}: records seen and records accounted for "
                "disagree; some entries may be missing from the reconciliation"
            )
        if export.skipped:
            warnings.append(
                f"{export.file_name}: {len(export.skipped)} record(s) not "
                "modelled or unreadable, listed in the detail below"
            )

    portal_documents: list[CanonicalDoc] = [
        doc for export in exports for doc in export.documents
    ]

    # Amendments resolve across every period at once, before matching.
    try:
        supersession = resolve_amendments(portal_documents)
    except ConservationError as failure:
        return PipelineResult(
            ok=False,
            exports=exports,
            failure=failure.report,
            warnings=tuple(warnings),
        )

    totals = effective_itc(supersession)
    if totals.eligibility_is_suspect:
        warnings.append(
            f"{totals.eligibility_unknown_documents} document(s) carry no "
            "ITC-availability field. Check the export's field names before "
            "trusting the headline figure"
        )

    register = None
    reconciliation = None
    if register_path is not None:
        register = read_register(register_path, mapping=mapping, dayfirst=dayfirst)
        if register.mapping.missing_required:
            warnings.append(
                "register column mapping is incomplete: "
                f"{', '.join(register.mapping.missing_required)} not found"
            )
        if register.unresolved_dates:
            warnings.append(
                f"{register.unresolved_dates} register date(s) are ambiguous "
                "between DD/MM and MM/DD and could not be resolved from the "
                "column. Confirm the format before relying on exact matches"
            )
        if not register.conservation_holds():
            warnings.append(
                "register rows read and rows accounted for disagree"
            )

        held = [
            entry.document
            for entry in supersession.needing_user_resolution
        ]
        reconciliation = reconcile(
            books=list(register.documents),
            portal=list(supersession.effective),
            config=config,
            ims_actions=load_ims_actions(ims_path),
            held_documents=held,
            revisions=_revisions(supersession),
        )
        holds, problems = reconciliation.conservation()
        if not holds:
            warnings.extend(problems)

    return PipelineResult(
        ok=True,
        exports=exports,
        register=register,
        supersession=supersession,
        itc=totals,
        reconciliation=reconciliation,
        warnings=tuple(warnings),
    )
