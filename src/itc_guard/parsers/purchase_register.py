"""Read a messy purchase register into canonical documents.

No column name is hardcoded. The reader scores every column on two independent
signals - what the header says, and what the values actually look like - then
proposes a mapping for the user to confirm. Content wins arguments: a column
headed "Party" full of valid GSTINs is a GSTIN column whatever it is called.

Nothing is dropped. Rows that cannot be read at all come back in ``skipped``
with a reason, and every canonical document records the register rows it was
built from, so any rupee figure can be traced back to the spreadsheet.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ..models.documents import (
    CanonicalDoc,
    Provenance,
    TaxAmounts,
    normalise_document_number,
)
from ..models.enums import DocSection, DocType, ItcEligibility
from ..normalize.dates import DateAmbiguity, parse_date_column
from ..normalize.identifiers import normalise_invoice_number, read_gstin

ZERO = Decimal("0.00")

#: Field roles the matcher needs, with header words that suggest each. Only a
#: hint: content evidence outranks any of these.
#: Header text worth taking as a hint. Content always outranks these - a hint
#: only breaks ties between columns whose values look equally plausible.
#:
#: The GST portal's own B2B download is included, because it is the format a
#: business is most likely to have to hand and it shares almost no vocabulary
#: with accounting-package exports: it says "Central Tax Paid", not "CGST".
#:
#: A bare "invoice" is deliberately NOT a hint for document_number. It matches
#: "Invoice Type" and "Invoice Value" as readily as "Invoice Number", and on a
#: real portal export it picked "Invoice Type" - a column holding the single
#: value "Regular" for every row.
HEADER_HINTS: dict[str, tuple[str, ...]] = {
    "supplier_gstin": (
        "gstin", "gst no", "gst number", "tin", "supplier gst",
        "gstin of supplier",
    ),
    "supplier_name": ("party", "supplier", "vendor", "name", "trade name"),
    "document_number": (
        "invoice no", "invoice number", "bill no", "bill number", "inv no",
        "doc no", "document number", "number",
    ),
    "document_date": ("invoice date", "bill date", "date", "dt", "bill dt"),
    "taxable_value": ("taxable", "taxable value", "basic", "assessable",
                      "net value"),
    "igst": ("igst", "integrated tax", "integrated tax paid"),
    "cgst": ("cgst", "central tax", "central tax paid"),
    # "State/UT Tax Paid" cleans to "state ut tax paid": the slash becomes a
    # space, so the hint has to as well.
    "sgst": ("sgst", "utgst", "state tax", "state ut tax", "ut tax"),
    "cess": ("cess", "cess paid"),
    "total": ("total", "gross", "invoice value", "amount"),
}

#: Header text that must never be read as one of our fields, whatever it looks
#: like. The portal's "Availed ITC ..." columns hold what was *claimed*, not
#: what was invoiced, and they are numeric so content scoring cannot tell them
#: apart from the tax columns on its own.
HEADER_VETO: dict[str, tuple[str, ...]] = {
    "igst": ("availed",),
    "cgst": ("availed",),
    "sgst": ("availed",),
    "cess": ("availed",),
    "taxable_value": ("availed",),
    "total": ("availed",),
    "supplier_name": ("place of supply", "pos"),
    "document_number": ("invoice type", "type", "rate"),
}

#: Below this, inference declines and leaves the field unmapped rather than
#: naming its least-bad guess. A wrong column does not raise - it produces a
#: plausible wrong number, which is worse than an empty one a person can fill.
CONFIDENCE_FLOOR = 0.45

REQUIRED_FIELDS = ("document_number", "taxable_value")

_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_HEADER_NOISE = re.compile(r"[^a-z0-9 ]")


def _clean_header(value: Any) -> str:
    return _HEADER_NOISE.sub(" ", str(value or "").strip().lower()).strip()


def parse_amount(raw: Any) -> "tuple[Decimal | None, str]":
    """Read an amount held as a number, or as text with commas and a symbol.

    Indian registers hold '1,18,000.00', 'Rs. 9,000.00' and 9000.0 in the same
    column. Parentheses mean negative, as accounting packages emit them.
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return ZERO, "blank, read as zero"
    if isinstance(raw, (int, float, Decimal)):
        return Decimal(str(raw)), "already numeric"

    text = str(raw).strip()
    negative = text.startswith("(") and text.endswith(")") or "-" in text[:2]

    # Find the number rather than stripping around it. Stripping leaves the
    # full stop in a "Rs." prefix behind, which turns 'Rs. 1,99,825.74' into
    # '.199825.74' and fails.
    found = _NUMBER.search(text)
    if not found:
        return None, f"no number found in {text!r}"
    try:
        value = Decimal(found.group(0).replace(",", ""))
    except InvalidOperation:
        return None, f"could not read {text!r} as an amount"
    return (-abs(value) if negative else value), f"read from text {text!r}"


@dataclass(frozen=True)
class ColumnProposal:
    """One column proposed for one field, with the evidence behind it."""

    field: str
    column_index: int
    header: str
    confidence: float
    evidence: tuple[str, ...]

    def describe(self) -> str:
        return (
            f"{self.field} <- column {self.column_index + 1} "
            f"({self.header!r}) at {self.confidence:.0%}: "
            + "; ".join(self.evidence)
        )


@dataclass
class SchemaMapping:
    """The proposed column mapping, for the user to confirm before use."""

    header_row: int
    headers: tuple[str, ...]
    proposals: dict[str, ColumnProposal] = field(default_factory=dict)
    unmapped_columns: tuple[int, ...] = ()
    #: Fields inference refused to map, and what it looked at before refusing.
    #: An empty mapping a person can fill in beats a confident wrong one.
    declined: dict = field(default_factory=dict)

    @property
    def missing_required(self) -> tuple[str, ...]:
        return tuple(f for f in REQUIRED_FIELDS if f not in self.proposals)

    @property
    def needs_confirmation(self) -> bool:
        """Always true: the user confirms the mapping, never the reader alone."""
        return True

    @property
    def low_confidence(self) -> tuple[ColumnProposal, ...]:
        return tuple(p for p in self.proposals.values() if p.confidence < 0.6)

    def column_for(self, field_name: str) -> int | None:
        proposal = self.proposals.get(field_name)
        return proposal.column_index if proposal else None

    def describe(self) -> str:
        lines = [f"Header detected on row {self.header_row + 1}."]
        for name in HEADER_HINTS:
            proposal = self.proposals.get(name)
            if proposal:
                lines.append(f"  {proposal.describe()}")
            elif name in self.declined:
                lines.append(f"  {name} <- NOT MAPPED; {self.declined[name]}")
            else:
                lines.append(
                    f"  {name} <- not found; no column in this file resembles it"
                )
        if self.unmapped_columns:
            names = ", ".join(
                f"{i + 1} ({self.headers[i]!r})" for i in self.unmapped_columns
            )
            lines.append(f"  unused columns: {names}")
        return "\n".join(lines)


@dataclass(frozen=True)
class SkippedRow:
    row_number: int
    reason: str
    detail: str = ""


@dataclass
class RegisterReadResult:
    documents: tuple[CanonicalDoc, ...]
    mapping: SchemaMapping
    rows_seen: int
    rows_used: int
    skipped: tuple[SkippedRow, ...]
    date_evidence: str = ""
    unresolved_dates: int = 0
    file_name: str = ""

    def conservation_holds(self) -> bool:
        """Every data row became part of a document or a reported skip."""
        rows_in_documents = sum(
            len(d.provenance.source_row_numbers) for d in self.documents
        )
        return rows_in_documents + len(self.skipped) == self.rows_seen


# ---------------------------------------------------------------------------
# Schema inference
# ---------------------------------------------------------------------------


#: A value that is wholly a number, allowing a currency mark, thousands
#: separators, a decimal part and accounting parentheses.
_WHOLLY_NUMERIC = re.compile(
    r"^\s*\(?\s*(?:rs\.?|inr|₹)?\s*-?[\d,]+(?:\.\d+)?\s*\)?\s*$",
    re.IGNORECASE,
)

#: A date needs a separator or a spelled month. Without this "9.00" parses as
#: a date and an amount column can win the date field.
_DATE_SHAPED = re.compile(r"[-/]|[A-Za-z]{3}")


def _content_scores(values: "list[Any]") -> dict[str, float]:
    """What the column's values look like, independent of its header.

    Stricter than the reader itself. The reader is permissive on purpose - it
    has to get a figure out of 'Rs. 1,99,825.74' - but inference is choosing
    between columns, and a column of '22-Chhattisgarh' must not read as
    numeric simply because a number can be found inside it.
    """
    sample = [v for v in values if v not in (None, "")][:60]
    if not sample:
        return {}

    gstin_hits = sum(1 for v in sample if read_gstin(v).is_well_formed)
    numeric_hits = sum(
        1
        for v in sample
        if isinstance(v, (int, float)) or _WHOLLY_NUMERIC.match(str(v))
    )
    date_shaped = [v for v in sample if _DATE_SHAPED.search(str(v))]
    date_hits = (
        sum(
            1
            for parsed in parse_date_column(date_shaped).parsed
            if parsed.is_usable or parsed.needs_confirmation
        )
        if date_shaped
        else 0
    )
    alpha_hits = sum(
        1 for v in sample if isinstance(v, str) and re.search(r"[A-Za-z]{3}", v)
    )
    total = len(sample)
    return {
        "gstin": gstin_hits / total,
        "numeric": numeric_hits / total,
        "date": date_hits / total,
        "alpha": alpha_hits / total,
        # How near-unique the column is. An identifier is close to 1; a
        # category column like "Invoice Type" or "Place Of Supply" is close to
        # 0. This is what tells a document number from a document *type*
        # without relying on the header text at all.
        "distinct": len({str(v).strip() for v in sample}) / total,
    }


def _vetoed(header: str, field_name: str) -> str:
    """Header text that rules a column out for a field whatever it contains."""
    cleaned = _clean_header(header)
    for banned in HEADER_VETO.get(field_name, ()):
        if banned in cleaned:
            return banned
    return ""


def _header_score(header: str, field_name: str) -> float:
    cleaned = _clean_header(header)
    if not cleaned:
        return 0.0
    best = 0.0
    for hint in HEADER_HINTS[field_name]:
        if cleaned == hint:
            best = max(best, 1.0)
        elif cleaned.startswith(hint) or cleaned.endswith(hint):
            best = max(best, 0.85)
        elif hint in cleaned:
            best = max(best, 0.7)
    return best


def infer_schema(
    rows: "list[list[Any]]",
    max_header_scan: int = 12,
    header_row: int | None = None,
) -> SchemaMapping:
    """Find the header row and propose a column for each field the matcher needs.

    Registers routinely open with a company name, a title and a blank line, so
    the header is found by trying each early row and keeping whichever produces
    the strongest overall mapping.

    Pass ``header_row`` to say which row it is instead of searching. A person
    looking at the sheet always beats the heuristic, and the layouts that
    defeat it - two header rows, a merged band above the real one - are common
    enough to be worth an override rather than a workaround.
    """
    best: tuple[float, SchemaMapping] | None = None

    candidates = (
        [header_row]
        if header_row is not None
        else range(min(max_header_scan, len(rows)))
    )
    for header_row in candidates:
        if not 0 <= header_row < len(rows):
            continue
        headers = [str(cell or "").strip() for cell in rows[header_row]]
        if sum(1 for h in headers if h) < 3:
            continue
        body = rows[header_row + 1:]
        if not body:
            continue

        columns = {
            index: [row[index] if index < len(row) else None for row in body]
            for index in range(len(headers))
        }
        content = {index: _content_scores(values) for index, values in columns.items()}

        proposals: dict[str, ColumnProposal] = {}
        claimed: set[int] = set()
        scored: list[tuple[float, str, int, tuple[str, ...]]] = []

        declined: dict[str, tuple[float, int, tuple[str, ...]]] = {}
        for field_name in HEADER_HINTS:
            for index, header in enumerate(headers):
                shape = content.get(index) or {}
                banned = _vetoed(header, field_name)
                if banned:
                    continue
                header_score = _header_score(header, field_name)
                bonus, notes = _content_bonus(field_name, shape)
                if header_score == 0.0 and bonus <= 0:
                    continue
                # Weighted evenly: content is the stronger evidence, and a
                # column of 100% well-formed GSTINs under a blank header must
                # be able to clear the floor on its own.
                total = min(1.0, header_score * 0.5 + bonus * 0.5)
                evidence = [f"header {header!r} scores {header_score:.2f}", *notes]
                scored.append((total, field_name, index, tuple(evidence)))

        scored.sort(key=lambda item: -item[0])
        for total, field_name, index, evidence in scored:
            if field_name in proposals or index in claimed:
                continue
            if total < CONFIDENCE_FLOOR:
                # Remember the best refusal so the confirm step can say what
                # was considered, then leave the field unmapped. Naming a
                # least-bad guess here is how "Place Of Supply" became the
                # supplier name on a register that has no supplier name.
                if field_name not in declined:
                    declined[field_name] = (total, index, evidence)
                continue
            proposals[field_name] = ColumnProposal(
                field=field_name,
                column_index=index,
                header=headers[index],
                confidence=total,
                evidence=evidence,
            )
            claimed.add(index)

        mapping = SchemaMapping(
            header_row=header_row,
            headers=tuple(headers),
            proposals=proposals,
            unmapped_columns=tuple(
                i for i in range(len(headers)) if i not in claimed and headers[i]
            ),
            declined={
                name: (
                    f"best candidate was column {index + 1} "
                    f"({headers[index]!r}) at {score:.0%}, below the "
                    f"{CONFIDENCE_FLOOR:.0%} floor: "
                    + "; ".join(evidence)
                )
                for name, (score, index, evidence) in declined.items()
                if name not in proposals
            },
        )
        quality = sum(p.confidence for p in proposals.values()) - 5 * len(
            mapping.missing_required
        )
        if best is None or quality > best[0]:
            best = (quality, mapping)

    if best is None:
        return SchemaMapping(header_row=0, headers=())
    return best[1]


def _content_bonus(field_name: str, shape: dict[str, float]) -> "tuple[float, list[str]]":
    if not shape:
        return 0.0, []
    notes: list[str] = []
    if field_name == "supplier_gstin":
        score = shape.get("gstin", 0.0)
        if score > 0.3:
            notes.append(f"{score:.0%} of values are well-formed GSTINs")
        return score, notes
    if field_name == "document_date":
        score = shape.get("date", 0.0) * (1 - shape.get("gstin", 0.0))
        if score > 0.5:
            notes.append(f"{shape['date']:.0%} of values parse as dates")
        return score, notes
    if field_name in ("taxable_value", "igst", "cgst", "sgst", "cess", "total"):
        score = shape.get("numeric", 0.0) * (1 - shape.get("date", 0.0) * 0.5)
        if score > 0.7:
            notes.append(f"{shape['numeric']:.0%} of values read as amounts")
        return score, notes
    if field_name == "supplier_name":
        # Free text, but varied free text. A column reading "Regular" on every
        # row is prose by this measure and a supplier name by no other.
        distinct = shape.get("distinct", 0.0)
        variety = min(1.0, distinct * 4)
        score = shape.get("alpha", 0.0) * (1 - shape.get("gstin", 0.0)) * variety
        if score > 0.5:
            notes.append(f"mostly free text, {distinct:.0%} of values distinct")
        elif variety < 0.5:
            notes.append(
                f"only {distinct:.0%} of values are distinct, so this reads as "
                "a category rather than a name"
            )
        return score, notes
    if field_name == "document_number":
        distinct = shape.get("distinct", 0.0)
        score = distinct * (1 - shape.get("date", 0.0)) * (1 - shape.get("gstin", 0.0))
        if distinct >= 0.9:
            notes.append(f"{distinct:.0%} of values are distinct")
        elif distinct < 0.5:
            notes.append(
                f"only {distinct:.0%} of values are distinct, so this column "
                "does not identify anything"
            )
        return score, notes
    return 0.0, notes


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def load_rows(path: "str | Path") -> "tuple[list[list[Any]], str, str]":
    """Read a spreadsheet or CSV into raw rows, with no interpretation."""
    path = Path(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    if path.suffix.lower() in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook

        book = load_workbook(path, data_only=True)
        sheet = book.active
        rows = [list(row) for row in sheet.iter_rows(values_only=True)]
        return rows, digest, sheet.title

    import csv

    with path.open(newline="", encoding="utf-8-sig") as handle:
        rows = [list(row) for row in csv.reader(handle)]
    return rows, digest, path.stem


def _is_junk_row(values: "list[Any]", mapping: SchemaMapping) -> str:
    """Trailing totals and sign-off lines look like data but are not."""
    populated = [v for v in values if v not in (None, "")]
    if not populated:
        return "blank row"
    text = " ".join(str(v).lower() for v in populated)
    if len(populated) <= 2 and any(
        marker in text
        for marker in (
            "total", "prepared by", "checked by", "signature", "grand",
            "carried forward", "b/f", "c/f", "***",
        )
    ):
        return f"looks like a footer, not a purchase: {text[:60]!r}"

    number_col = mapping.column_for("document_number")
    taxable_col = mapping.column_for("taxable_value")
    has_number = (
        number_col is not None
        and number_col < len(values)
        and str(values[number_col] or "").strip()
    )
    has_amount = False
    if taxable_col is not None and taxable_col < len(values):
        amount, _ = parse_amount(values[taxable_col])
        has_amount = amount is not None and amount != ZERO
    if not has_number and not has_amount:
        return "neither a document number nor an amount"
    return ""


def read_register(
    path: "str | Path",
    mapping: SchemaMapping | None = None,
    dayfirst: bool | None = None,
    recipient_state: str = "",
) -> RegisterReadResult:
    """Read a register into invoice-level canonical documents.

    Register lines are rolled up to one document per (supplier, document
    number), because GSTR-2B is invoice-level. The rollup is idempotent, so a
    register that is already invoice-level passes through unchanged, and every
    contributing row number is carried forward for traceability.
    """
    rows, digest, sheet_name = load_rows(path)
    mapping = mapping or infer_schema(rows)
    path = Path(path)

    body = rows[mapping.header_row + 1:]
    first_data_row = mapping.header_row + 2  # 1-based, as a user sees it

    date_col = mapping.column_for("document_date")
    date_reading = None
    if date_col is not None:
        raw_dates = [
            row[date_col] if date_col < len(row) else None for row in body
        ]
        date_reading = parse_date_column(raw_dates, dayfirst=dayfirst)

    skipped: list[SkippedRow] = []
    staged: list[dict] = []

    for offset, values in enumerate(body):
        row_number = first_data_row + offset
        junk = _is_junk_row(values, mapping)
        if junk:
            skipped.append(SkippedRow(row_number, "not a data row", junk))
            continue

        def cell(field_name: str) -> Any:
            index = mapping.column_for(field_name)
            if index is None or index >= len(values):
                return None
            return values[index]

        number = str(cell("document_number") or "").strip()
        if not number:
            skipped.append(
                SkippedRow(row_number, "no document number", "cannot be matched")
            )
            continue

        amounts: dict[str, Decimal] = {}
        unreadable: list[str] = []
        for field_name in ("taxable_value", "igst", "cgst", "sgst", "cess"):
            value, note = parse_amount(cell(field_name))
            if value is None:
                unreadable.append(f"{field_name}: {note}")
                amounts[field_name] = ZERO
            else:
                amounts[field_name] = value
        if unreadable and amounts["taxable_value"] == ZERO:
            skipped.append(
                SkippedRow(row_number, "amounts unreadable", "; ".join(unreadable))
            )
            continue

        parsed_date = (
            date_reading.parsed[offset] if date_reading is not None else None
        )
        staged.append(
            {
                "row": row_number,
                "gstin": str(cell("supplier_gstin") or "").strip(),
                "name": str(cell("supplier_name") or "").strip(),
                "number": number,
                "date": parsed_date,
                "amounts": amounts,
                # A negative line is how a register records a credit note.
                "sign": -1 if amounts["taxable_value"] < ZERO else 1,
            }
        )

    documents = _rollup(
        staged, digest, path.name, sheet_name, recipient_state
    )
    return RegisterReadResult(
        documents=documents,
        mapping=mapping,
        rows_seen=len(body),
        rows_used=len(staged),
        skipped=tuple(skipped),
        date_evidence=date_reading.evidence if date_reading else "no date column",
        unresolved_dates=(
            len(date_reading.unresolved) if date_reading else 0
        ),
        file_name=path.name,
    )


def _rollup(
    staged: "list[dict]",
    digest: str,
    file_name: str,
    sheet_name: str,
    recipient_state: str,
) -> "tuple[CanonicalDoc, ...]":
    """One document per (supplier, normalised number, sign).

    Sign is part of the key so a credit note booked as negative lines never
    nets against the invoice it relates to; they are separate documents with
    separate fates in the reconciliation.
    """
    groups: dict[tuple[str, str, int], list[dict]] = {}
    for item in staged:
        key = (
            read_gstin(item["gstin"]).normalised,
            normalise_invoice_number(item["number"]).normalised
            or normalise_document_number(item["number"]),
            item["sign"],
        )
        groups.setdefault(key, []).append(item)

    documents: list[CanonicalDoc] = []
    for (gstin, _number, sign), items in groups.items():
        first = items[0]
        totals = {
            name: sum((i["amounts"][name] for i in items), ZERO)
            for name in ("taxable_value", "igst", "cgst", "sgst", "cess")
        }
        rows = tuple(sorted(i["row"] for i in items))

        parsed = next((i["date"] for i in items if i["date"] is not None), None)
        document_date = parsed.value if parsed else None
        # Ambiguity-derived covers more than the unresolved case: a date the
        # column convention resolved is still a reading, not a fact, and the
        # matcher needs to know it may be a day/month transposition.
        ambiguous = bool(
            parsed
            and parsed.ambiguity
            in (
                DateAmbiguity.AMBIGUOUS_DAY_MONTH,
                DateAmbiguity.RESOLVED_BY_COLUMN,
                DateAmbiguity.RESOLVED_BY_USER,
            )
        )

        doc_type = DocType.CREDIT_NOTE if sign < 0 else DocType.INVOICE
        documents.append(
            CanonicalDoc(
                doc_id=f"books:{file_name}:{rows[0]}",
                side="books",
                section=(
                    DocSection.CDNR if sign < 0 else DocSection.B2B
                ),
                doc_type=doc_type,
                supplier_gstin=gstin,
                supplier_name=first["name"],
                document_number=first["number"],
                document_date=document_date,
                date_ambiguous=ambiguous,
                date_note=parsed.explanation if parsed else "no date column",
                amounts=TaxAmounts(
                    taxable_value=abs(totals["taxable_value"]),
                    igst=abs(totals["igst"]),
                    cgst=abs(totals["cgst"]),
                    sgst=abs(totals["sgst"]),
                    cess=abs(totals["cess"]),
                ),
                # The register never states eligibility; only the portal does.
                itc_eligibility=ItcEligibility.ELIGIBLE,
                eligibility_basis=(
                    "books-side document; the register does not record ITC "
                    "availability, so it is treated as intended-to-claim"
                ),
                provenance=Provenance(
                    file_name=file_name,
                    file_sha256=digest,
                    sheet_name=sheet_name,
                    source_row_numbers=rows,
                ),
            )
        )
    return tuple(documents)
