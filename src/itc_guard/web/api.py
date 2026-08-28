"""A local HTTP API over the reconciliation engine.

This process runs on the user's own machine and binds to loopback. Their
purchase register and GSTR-2B never leave it: files uploaded through the
browser are written to a temporary directory belonging to this process, read
by the same parsers the CLI uses, and deleted when the session is dropped.
Nothing is sent anywhere, and there is no account to make.

That is a deliberate constraint rather than a missing feature. A purchase
register is a business's complete buying history, and a tool that asks an
accountant to upload their client's ledger to a stranger's server has to earn
that trust with more than a privacy policy.

The API is a thin skin. Every figure it returns was computed by the engine, in
Decimal, by code that is tested elsewhere; this module's job is to carry those
figures out unaltered and to keep the confirm-the-mapping step in the way of
the reconcile step, exactly as the desktop flow does.
"""

from __future__ import annotations

import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .. import pipeline
from ..analytics import build_profiles
from ..matching.engine import ExceptionCategory, MatchTier
from ..parsers.purchase_register import (
    HEADER_HINTS,
    REQUIRED_FIELDS,
    ColumnProposal,
    SchemaMapping,
    infer_schema,
    load_rows,
)
from ..provenance import SHORT_CREDIT
from ..report import render
from ..report.actions import rank_suppliers
from ..report.excel import ExportRefused, write_workbook
from . import serialise

STATIC = Path(__file__).resolve().parent / "static"
FIXTURES = Path(__file__).resolve().parents[3] / "tests" / "fixtures"
ZERO = Decimal("0.00")

#: Every field the register reader can use, in the order the UI shows them.
ALL_FIELDS = tuple(HEADER_HINTS)


@dataclass
class Session:
    """One user's working set: their files, and what has been done to them."""

    id: str
    directory: Path
    export_paths: list = field(default_factory=list)
    register_path: "Path | None" = None
    ims_path: "Path | None" = None
    label: str = ""
    #: True when the files are bundled samples, so they are never deleted.
    bundled: bool = False
    result: object = None

    def discard(self) -> None:
        if not self.bundled and self.directory.exists():
            shutil.rmtree(self.directory, ignore_errors=True)


SESSIONS: "dict[str, Session]" = {}


def _session(session_id: str) -> Session:
    session = SESSIONS.get(session_id)
    if session is None:
        raise HTTPException(404, "no such session - reload and start again")
    return session


# -- samples ---------------------------------------------------------------


def _samples() -> "list[dict]":
    """Bundled data, described honestly about what it can and cannot show."""
    out: list[dict] = []
    synthetic = sorted((FIXTURES / "gstr2b").glob("*.json"))
    if synthetic:
        out.append(
            {
                "id": "synthetic",
                "name": "Synthetic sample",
                "detail": f"{len(synthetic)} periods, every awkward case on purpose",
                "caveat": (
                    "Fabricated. No real business, GSTIN or invoice appears in "
                    "it. Good for seeing what the tool does; proves nothing "
                    "about real exports, because we wrote both sides of it."
                ),
                "periods": len(synthetic),
            }
        )
    if (FIXTURES / "real" / "2b.json").exists():
        out.append(
            {
                "id": "real",
                "name": "Real export",
                "detail": "one period, a genuine portal filing",
                "caveat": (
                    "Third-party data, used read-only. " + SHORT_CREDIT + " One "
                    "period only, which is why so much of it cannot be judged: "
                    "a single filing shows no cadence."
                ),
                "periods": 1,
            }
        )
    return out


def _load_sample(session: Session, sample_id: str) -> None:
    if sample_id == "synthetic":
        session.export_paths = sorted((FIXTURES / "gstr2b").glob("*.json"))
        session.register_path = (
            FIXTURES / "registers" / "synthetic_purchase_register.xlsx"
        )
        ims = FIXTURES / "synthetic_ims_actions.json"
        session.ims_path = ims if ims.exists() else None
        session.label = "Synthetic sample"
    elif sample_id == "real":
        session.export_paths = [FIXTURES / "real" / "2b.json"]
        session.register_path = FIXTURES / "real" / "b2b.csv"
        session.label = "Real export"
    else:
        raise HTTPException(400, f"unknown sample {sample_id!r}")
    session.bundled = True


# -- request bodies --------------------------------------------------------


class SampleRequest(BaseModel):
    sample: str


class ReconcileRequest(BaseModel):
    #: field name -> column index. Absent means the user left it unmapped,
    #: which is a decision the reader must honour rather than fill in.
    columns: "dict[str, int]" = {}
    header_row: "int | None" = None
    dayfirst: "bool | None" = None


def create_app() -> FastAPI:
    app = FastAPI(
        title="ITC Guard",
        description="Local reconciliation. Nothing leaves this machine.",
        docs_url="/api/docs",
    )

    @app.get("/api/health")
    def health() -> dict:
        return {"ok": True, "samples": _samples()}

    # -- starting a session ------------------------------------------------

    @app.post("/api/session/sample")
    def start_from_sample(body: SampleRequest) -> dict:
        session = Session(
            id=uuid.uuid4().hex,
            directory=Path(tempfile.mkdtemp(prefix="itcguard-")),
        )
        _load_sample(session, body.sample)
        SESSIONS[session.id] = session
        return _describe(session)

    @app.post("/api/session/upload")
    async def start_from_upload(
        exports: "list[UploadFile]",
        register_file: "UploadFile | None" = None,
        ims_file: "UploadFile | None" = None,
    ) -> dict:
        directory = Path(tempfile.mkdtemp(prefix="itcguard-"))
        session = Session(id=uuid.uuid4().hex, directory=directory)

        for upload in exports:
            session.export_paths.append(await _save(upload, directory))
        if register_file is not None:
            session.register_path = await _save(register_file, directory)
        if ims_file is not None:
            session.ims_path = await _save(ims_file, directory)

        if not session.export_paths:
            session.discard()
            raise HTTPException(400, "at least one GSTR-2B export is required")

        session.label = "Your files"
        SESSIONS[session.id] = session
        return _describe(session)

    @app.delete("/api/session/{session_id}")
    def drop(session_id: str) -> dict:
        session = SESSIONS.pop(session_id, None)
        if session is not None:
            session.discard()
        return {"dropped": True}

    # -- the mapping step, which cannot be skipped -------------------------

    @app.get("/api/session/{session_id}/mapping")
    def read_mapping(session_id: str) -> dict:
        session = _session(session_id)
        if session.register_path is None:
            raise HTTPException(400, "no purchase register in this session")
        rows, digest, sheet = load_rows(session.register_path)
        schema = infer_schema(rows)
        preview = [
            [("" if cell is None else str(cell)) for cell in row[:24]]
            for row in rows[: schema.header_row + 8]
        ]
        return {
            "file": session.register_path.name,
            "digest": digest,
            "sheet": sheet,
            "rows": len(rows),
            "preview": preview,
            "mapping": serialise.mapping(schema, REQUIRED_FIELDS, ALL_FIELDS),
        }

    # -- reconciling -------------------------------------------------------

    @app.post("/api/session/{session_id}/reconcile")
    def run_reconcile(session_id: str, body: ReconcileRequest) -> JSONResponse:
        session = _session(session_id)
        mapping = None
        if session.register_path is not None and body.columns:
            mapping = _confirmed_mapping(
                session.register_path, body.columns, body.header_row
            )
        result = pipeline.run(
            export_paths=session.export_paths,
            register_path=session.register_path,
            ims_path=session.ims_path,
            mapping=mapping,
            dayfirst=body.dayfirst,
        )
        session.result = result
        return JSONResponse(_result_payload(session, result))

    # -- downloads, written by the same code the CLI uses ------------------

    @app.get("/api/session/{session_id}/workbook")
    def workbook(session_id: str):
        session = _session(session_id)
        if session.result is None:
            raise HTTPException(400, "nothing reconciled yet")
        target = session.directory / "itc-guard.xlsx"
        try:
            write_workbook(session.result, target)
        except ExportRefused as refusal:
            # A conservation failure means the figures are wrong. A spreadsheet
            # outlives the session that made it and carries no warning with it,
            # so it is not written at all.
            raise HTTPException(409, str(refusal)) from refusal
        return FileResponse(
            target,
            filename="itc-guard.xlsx",
            media_type=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.sheet"
            ),
        )

    @app.get("/api/session/{session_id}/report")
    def text_report(session_id: str) -> dict:
        session = _session(session_id)
        if session.result is None:
            raise HTTPException(400, "nothing reconciled yet")
        return {"text": render(session.result)}

    @app.middleware("http")
    async def no_stale_assets(request, call_next):
        """Serve the page that is on disk, not the one the browser remembers.

        This is a local application the user restarts after every change; a
        cached script from a previous version produces symptoms that look like
        server bugs and are not. Correctness beats a few kilobytes.
        """
        response = await call_next(request)
        if not request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store, must-revalidate"
        return response

    app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
    return app


# -- helpers ---------------------------------------------------------------


async def _save(upload: UploadFile, directory: Path) -> Path:
    """Write an upload to this session's directory, keeping its own name.

    The name is stripped to its final component: a browser should not be able
    to choose where on this machine a file lands.
    """
    name = Path(upload.filename or "upload").name
    target = directory / name
    target.write_bytes(await upload.read())
    return target


def _confirmed_mapping(
    register: Path, columns: "dict[str, int]", header_row: "int | None"
) -> SchemaMapping:
    """Build the mapping the user confirmed, not the one inference proposed."""
    rows, _digest, _sheet = load_rows(register)
    inferred = infer_schema(rows, header_row=header_row)
    chosen = {
        name: index
        for name, index in columns.items()
        if index is not None and 0 <= index < len(inferred.headers)
    }
    return SchemaMapping(
        header_row=inferred.header_row,
        headers=inferred.headers,
        proposals={
            name: ColumnProposal(
                field=name,
                column_index=index,
                header=inferred.headers[index],
                confidence=1.0,
                evidence=("confirmed in the browser by the person running this",),
            )
            for name, index in chosen.items()
        },
        unmapped_columns=tuple(
            i for i in range(len(inferred.headers)) if i not in set(chosen.values())
        ),
    )


def _describe(session: Session) -> dict:
    return {
        "session": session.id,
        "label": session.label,
        "exports": [p.name for p in session.export_paths],
        "register": session.register_path.name if session.register_path else None,
        "ims": session.ims_path.name if session.ims_path else None,
        "has_register": session.register_path is not None,
    }


def _result_payload(session: Session, result) -> dict:
    """Everything the browser needs, with the failure paths kept distinct."""
    payload: dict = {
        "ok": result.ok,
        "label": session.label,
        "warnings": list(result.warnings),
        "itc": serialise.itc_totals(result.itc),
        "exports": [
            {
                "file": export.file_name,
                "period": export.return_period,
                "documents": len(export.documents),
                "skipped": len(export.skipped),
                "synthetic": export.is_synthetic,
                "conservation": export.conservation_holds(),
            }
            for export in result.exports
        ],
    }

    if result.failed_conservation:
        # Figures are known wrong. Say what broke instead of showing numbers.
        payload["failure"] = {
            "summary": "Conservation failed - no figures are shown",
            "detail": result.failure.describe()
            if hasattr(result.failure, "describe")
            else str(result.failure),
        }
        return payload

    if result.register is not None:
        register = result.register
        payload["register"] = {
            "file": register.file_name
            or (session.register_path.name if session.register_path else ""),
            "rows_seen": register.rows_seen,
            "rows_used": register.rows_used,
            "documents": len(register.documents),
            # Every row that did not become a document is named here. A row
            # that appears in neither list is the failure this reports.
            "skipped": [
                {"row": row.row_number, "why": row.reason, "detail": row.detail}
                for row in register.skipped
            ],
            "conservation": register.conservation_holds(),
            "date_evidence": register.date_evidence,
            "unresolved_dates": register.unresolved_dates,
            "mapping": serialise.mapping(
                register.mapping, REQUIRED_FIELDS, ALL_FIELDS
            ),
        }

    payload["revisions"] = [serialise.revision(r) for r in result.revisions]

    recon = result.reconciliation
    if recon is None:
        return payload

    exceptions = list(recon.exceptions)
    profiles = build_profiles(recon, list(result.effective))
    by_identity = {p.identity: p for p in profiles}
    ranked = rank_suppliers(exceptions)

    at_risk = sum(
        (row.itc_at_risk for row in exceptions if row.category.is_itc_at_risk),
        ZERO,
    )
    categories: dict = {}
    for row in exceptions:
        entry = categories.setdefault(
            row.category.value,
            {
                "category": row.category.value,
                "at_risk": ZERO,
                "documents": 0,
                "is_at_risk": row.category.is_itc_at_risk,
            },
        )
        entry["documents"] += 1
        entry["at_risk"] += row.itc_at_risk

    payload["reconciliation"] = {
        "matched": len(recon.matches),
        "books_count": recon.books_count,
        "portal_count": recon.portal_count,
        "held_count": recon.held_count,
        "exceptions": len(exceptions),
        "at_risk": serialise.money(at_risk),
        "categories": sorted(
            (
                {**entry, "at_risk": serialise.money(entry["at_risk"])}
                for entry in categories.values()
            ),
            key=lambda e: (not e["is_at_risk"], -e["documents"]),
        ),
        "tiers": [
            {
                "tier": tier.value,
                "label": tier.label,
                "count": len([m for m in recon.matches if m.tier is tier]),
            }
            for tier in MatchTier
            if any(m.tier is tier for m in recon.matches)
        ],
    }
    payload["matches"] = [serialise.match(m) for m in recon.matches]
    payload["exception_rows"] = [serialise.exception_row(r) for r in exceptions]
    payload["actions"] = [
        serialise.supplier_action(entry, by_identity.get(entry.identity))
        for entry in ranked
    ]
    payload["suppliers"] = [serialise.supplier_profile(p) for p in profiles]
    payload["category_labels"] = {
        c.value: c.value.replace("_", " ") for c in ExceptionCategory
    }
    return payload


app = create_app()
