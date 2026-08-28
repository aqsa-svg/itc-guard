"""An answer key for real data, proposed by machine and settled by a person.

The synthetic fixtures come with an answer key because we wrote both sides of
them. A real export and a real register come with nothing: the only way to know
which register row corresponds to which GSTR-2B document is for somebody who
understands the business to say so.

What can be automated is the *proposal*. Two documents from the same supplier,
for the same amount, dated within days of each other, are almost certainly the
same purchase - and that judgement uses nothing the matcher is being tested on.
**Document numbers are ignored entirely here.** They are the field the matcher
finds hardest and the one we are trying to measure, so letting them influence
the key would be marking our own homework.

A proposal is not a fact. Every pair carries a verdict of ``proposed`` until a
person changes it to ``confirmed`` or ``rejected``, and scoring says plainly
which it used.

The ceiling matters as much as the pairs. A GSTR-2B is organised by the date
the supplier *filed*; a purchase register by the date the goods were *bought*.
A January 2B carries invoices from the previous July that a January register
cannot possibly contain, so the two are partly disjoint populations by
construction. Measuring recall against every register row would charge the
matcher for pairs that do not exist.
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from ..models import CanonicalDoc
from ..normalize.identifiers import read_gstin
from ..provenance import CREDIT, SHORT_CREDIT

ZERO = Decimal("0.00")

#: How far apart two documents may be dated and still be proposed as one
#: purchase. Generous, because a proposal is reviewed by a person; being
#: narrow here would hide pairs rather than protect anything.
DATE_WINDOW_DAYS = 45

#: Rupee tolerance when comparing amounts, matching the matcher's own.
AMOUNT_TOLERANCE = Decimal("1.00")

#: How far apart two amounts may be and still be *proposed* as one purchase.
#: Wide on purpose. A register and a portal routinely disagree about an
#: invoice by a few rupees, and sometimes by a few hundred - that disagreement
#: is a finding the tool exists to surface, not evidence that the two records
#: are different invoices. Narrowing this to the matcher's own tolerance hid
#: sixteen pairs that a person can see at a glance are the same purchase.
#:
#: This band sets the denominator of every recall figure, so it is named and
#: reported rather than left implicit. See ``ceiling_range``.
PROPOSAL_AMOUNT_BAND = Decimal("0.25")

#: The alternative band: no relative allowance at all, so two records must
#: agree to within the matcher's own rupee tolerance to be proposed as one
#: purchase. Reported alongside the wide band as the conservative floor.
STRICT_AMOUNT_BAND = Decimal("0")

RELATIVE_BAND_LABEL = (
    "relative band: taxable values within Rs 1.00, or within 25% of the larger"
)
STRICT_BAND_LABEL = "strict band: taxable values within Rs 1.00"

#: Exception categories that tell the reader, in the headline, that the
#: document IS in the GSTR-2B. A register row in one of these whose near-miss
#: names the right document has reached the user as an actionable line even
#: though the matcher paired nothing. Held as strings so that scoring cannot
#: reach into the matcher and change how it behaves; a test checks each one is
#: a real ExceptionCategory value.
PRESENT_IN_2B_CATEGORIES = frozenset(
    {
        "in_2b_but_details_disagree",
        "revised_by_supplier",
        "matched_tax_mismatch",
    }
)

#: Categories whose headline asserts the supplier may not have filed. A
#: near-miss naming a document the supplier filed for that very period
#: contradicts these outright, and a row that manages both is a row whose
#: advice fights its own evidence. Everything outside both sets - "they filed,
#: but not this document" - is neither: it names no document, and it claims
#: nothing a near-miss can contradict.
DENIES_FILING_CATEGORIES = frozenset(
    {
        "not_yet_observable",
        "in_books_not_in_2b__supplier_not_filed",
    }
)


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value else None


def _parse_iso(value: str | None) -> date | None:
    return datetime.strptime(value, "%Y-%m-%d").date() if value else None


def _supplier(doc: CanonicalDoc) -> str:
    reading = read_gstin(doc.supplier_gstin)
    return reading.normalised or doc.supplier_gstin.strip().upper()


@dataclass
class ProposedPair:
    """One register document set against one GSTR-2B document."""

    supplier_gstin: str
    register_rows: tuple
    register_number: str
    register_date: date | None
    register_taxable: Decimal
    register_total_tax: Decimal
    portal_json_path: str
    portal_number: str
    portal_date: date | None
    portal_taxable: Decimal
    portal_total_tax: Decimal
    evidence: tuple
    #: Other portal documents that fitted this register row equally well.
    alternatives: int = 0
    verdict: str = "proposed"
    #: The one line the reviewer wrote to justify the verdict. A verdict with
    #: no reason is a verdict nobody can audit, so ingestion refuses one.
    reason: str = ""

    @property
    def amount_exact(self) -> bool:
        return self.register_taxable == self.portal_taxable

    @property
    def amount_delta(self) -> Decimal:
        return self.portal_taxable - self.register_taxable

    @property
    def amount_agrees(self) -> bool:
        """Within the rounding tolerance the matcher itself allows."""
        return abs(self.amount_delta) <= AMOUNT_TOLERANCE

    @property
    def within_strict_band(self) -> bool:
        """Would this pair have been proposed under the strict band too?

        The strict band admits nothing the wide band rejects, so the strictly
        proposed key is exactly the wide key filtered to these pairs. That
        equivalence is asserted in the tests rather than assumed, because it
        is what lets one stored key report two ceilings honestly.
        """
        return self.amount_agrees

    @property
    def date_exact(self) -> bool:
        return (
            self.register_date is not None
            and self.register_date == self.portal_date
        )

    @property
    def is_unambiguous(self) -> bool:
        """Nothing here needs a judgement call.

        Sub-rupee rounding does not make a pairing doubtful - the register and
        the portal round per line and per invoice differently, and a paise of
        drift is the norm. What makes a pairing doubtful is a date that does
        not agree, or another document that fitted equally well.
        """
        return self.amount_agrees and self.date_exact and self.alternatives == 0

    @property
    def days_apart(self) -> int | None:
        if not self.register_date or not self.portal_date:
            return None
        return abs((self.portal_date - self.register_date).days)

    def to_json(self) -> dict:
        return {
            "verdict": self.verdict,
            "supplier_gstin": self.supplier_gstin,
            "register_rows": list(self.register_rows),
            "register_number": self.register_number,
            "register_date": _iso(self.register_date),
            "register_taxable": str(self.register_taxable),
            "register_total_tax": str(self.register_total_tax),
            "portal_json_path": self.portal_json_path,
            "portal_number": self.portal_number,
            "portal_date": _iso(self.portal_date),
            "portal_taxable": str(self.portal_taxable),
            "portal_total_tax": str(self.portal_total_tax),
            "taxable_delta": str(self.amount_delta),
            "evidence": list(self.evidence),
            "alternatives": self.alternatives,
            "unambiguous": self.is_unambiguous,
            "within_strict_band": self.within_strict_band,
            "reason": self.reason,
        }

    @classmethod
    def from_json(cls, raw: dict) -> "ProposedPair":
        return cls(
            supplier_gstin=raw["supplier_gstin"],
            register_rows=tuple(raw["register_rows"]),
            register_number=raw["register_number"],
            register_date=_parse_iso(raw["register_date"]),
            register_taxable=Decimal(raw["register_taxable"]),
            register_total_tax=Decimal(raw["register_total_tax"]),
            portal_json_path=raw["portal_json_path"],
            portal_number=raw["portal_number"],
            portal_date=_parse_iso(raw["portal_date"]),
            portal_taxable=Decimal(raw["portal_taxable"]),
            portal_total_tax=Decimal(raw["portal_total_tax"]),
            evidence=tuple(raw["evidence"]),
            alternatives=raw.get("alternatives", 0),
            verdict=raw.get("verdict", "proposed"),
            reason=raw.get("reason", ""),
        )


@dataclass
class RealAnswerKey:
    """Proposed and confirmed pairs for a real export/register pair."""

    export_file: str = ""
    register_file: str = ""
    pairs: list = field(default_factory=list)
    shared_suppliers: tuple = ()
    register_only_suppliers: tuple = ()
    portal_only_suppliers: tuple = ()
    #: Register documents inside the shared suppliers with no candidate at all.
    register_without_candidate: tuple = ()
    #: Portal documents inside the shared suppliers with no candidate at all.
    portal_without_candidate: tuple = ()
    register_total: int = 0
    portal_total: int = 0

    # -- what the key can and cannot say ----------------------------------

    @property
    def confirmed(self) -> "list[ProposedPair]":
        return [p for p in self.pairs if p.verdict == "confirmed"]

    @property
    def rejected(self) -> "list[ProposedPair]":
        return [p for p in self.pairs if p.verdict == "rejected"]

    @property
    def proposed(self) -> "list[ProposedPair]":
        return [p for p in self.pairs if p.verdict == "proposed"]

    @property
    def is_reviewed(self) -> bool:
        return not self.proposed

    @property
    def scoreable(self) -> "list[ProposedPair]":
        """Pairs to score against: confirmed ones, or proposals if unreviewed.

        Scoring against proposals is legitimate as long as it says so, which
        ``basis`` does. Refusing outright would leave no measurement at all.
        """
        return self.confirmed if self.confirmed else self.proposed

    @property
    def basis(self) -> str:
        if self.is_reviewed:
            return (
                f"{len(self.confirmed)} pair(s) confirmed by hand, "
                f"{len(self.rejected)} rejected"
            )
        if self.confirmed:
            return (
                f"{len(self.confirmed)} confirmed pair(s); "
                f"{len(self.proposed)} proposal(s) still unreviewed and excluded"
            )
        return (
            f"{len(self.proposed)} PROPOSED pair(s), none reviewed by hand yet - "
            "these figures are provisional"
        )

    @property
    def ceiling(self) -> int:
        """Register documents with any GSTR-2B counterpart at all.

        The most a perfect matcher could find. Everything above this number is
        a register row whose invoice is not in the loaded export, and no
        matcher can pair what is not there.
        """
        return len(self.scoreable)

    @property
    def strict_scoreable(self) -> "list[ProposedPair]":
        """The same key under the strict band: amounts must agree to a rupee."""
        return [p for p in self.scoreable if p.within_strict_band]

    @property
    def strict_ceiling(self) -> int:
        return len(self.strict_scoreable)

    def ceiling_summary(self) -> str:
        found = self.ceiling
        return (
            f"{found} of {self.register_total} register document(s) have a "
            f"GSTR-2B counterpart ({found / self.register_total:.1%} if the "
            "register is the denominator). The rest are not matchable: their "
            "invoice is not in this export."
        )

    def ceiling_range(self) -> "tuple[str, ...]":
        """The ceiling, and how the band that sets it was chosen.

        While the key is unreviewed the band is the only thing standing behind
        every recall figure, and it was picked by the same people reporting the
        result - so both settings are given equal weight and a reader who
        distrusts the choice can use the conservative one.

        Once a person has been through the pairs one at a time, the band stops
        being the authority: it proposed, they decided. The confirmed figure
        leads from then on, and the strict number stays as a footnote so the
        earlier, more cautious reading is still on the record.
        """
        total = self.register_total or 1
        if self.is_reviewed:
            return (
                f"  ceiling  {self.ceiling} of {self.register_total} register "
                f"document(s)  ({self.ceiling / total:.1%})",
                f"           confirmed by hand, one pair at a time: "
                f"{len(self.confirmed)} accepted, {len(self.rejected)} rejected.",
                "",
                f"  Footnote: {self.strict_ceiling} of these agree to within "
                f"Rs 1.00 ({STRICT_BAND_LABEL}).",
                f"  The other {self.ceiling - self.strict_ceiling} were proposed "
                "on a wider band and then",
                "  confirmed by hand, which is a stronger warrant than the band "
                "was.",
            )
        return (
            f"  ceiling ({STRICT_BAND_LABEL})",
            f"      {self.strict_ceiling} of {self.register_total} register "
            f"document(s)  ({self.strict_ceiling / total:.1%})",
            f"  ceiling ({RELATIVE_BAND_LABEL})",
            f"      {self.ceiling} of {self.register_total} register "
            f"document(s)  ({self.ceiling / total:.1%})",
            "",
            "  The wide band is the honest ceiling. A register and a portal",
            "  routinely disagree about an invoice by a few rupees or a few",
            "  hundred, and that disagreement is the finding this tool exists",
            "  to surface - not evidence that the two records are different",
            "  invoices. The strict band would discard "
            f"{self.ceiling - self.strict_ceiling} pair(s) that a person",
            "  can see at a glance are the same purchase, and would flatter",
            "  every recall figure by shrinking its denominator.",
        )

    # -- persistence ------------------------------------------------------

    def to_json(self) -> dict:
        return {
            "_comment": [
                *CREDIT.split("\n"),
                "",
                "Answer key for the real export/register pair.",
                "Pairs were proposed on supplier, amount and date proximity",
                "ONLY. Document numbers were deliberately ignored, because",
                "that is the field the matcher is being measured on.",
                "Set each verdict to 'confirmed' or 'rejected' by hand.",
            ],
            "export": self.export_file,
            "register": self.register_file,
            "reviewed": self.is_reviewed,
            "proposal_band": RELATIVE_BAND_LABEL,
            "ceiling_relative_band": self.ceiling,
            "ceiling_strict_band": self.strict_ceiling,
            "register_documents": self.register_total,
            "portal_documents": self.portal_total,
            "shared_suppliers": list(self.shared_suppliers),
            "register_only_suppliers": list(self.register_only_suppliers),
            "portal_only_suppliers": list(self.portal_only_suppliers),
            "register_without_candidate": list(self.register_without_candidate),
            "portal_without_candidate": list(self.portal_without_candidate),
            "pairs": [p.to_json() for p in self.pairs],
        }

    def save(self, path: "str | Path") -> Path:
        path = Path(path)
        path.write_text(
            json.dumps(self.to_json(), indent=2) + "\n", encoding="utf-8"
        )
        return path

    @classmethod
    def load(cls, path: "str | Path") -> "RealAnswerKey":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(
            export_file=raw.get("export", ""),
            register_file=raw.get("register", ""),
            pairs=[ProposedPair.from_json(p) for p in raw.get("pairs", ())],
            shared_suppliers=tuple(raw.get("shared_suppliers", ())),
            register_only_suppliers=tuple(raw.get("register_only_suppliers", ())),
            portal_only_suppliers=tuple(raw.get("portal_only_suppliers", ())),
            register_without_candidate=tuple(
                raw.get("register_without_candidate", ())
            ),
            portal_without_candidate=tuple(raw.get("portal_without_candidate", ())),
            register_total=raw.get("register_documents", 0),
            portal_total=raw.get("portal_documents", 0),
        )


# -- proposing ------------------------------------------------------------


def _relative(delta: Decimal, scale: Decimal) -> Decimal:
    """How large a difference is against the amounts it sits between."""
    if scale == ZERO:
        return ZERO if delta == ZERO else Decimal("1")
    return abs(delta) / scale


def _evidence(
    books: CanonicalDoc,
    portal: CanonicalDoc,
    amount_band: Decimal = PROPOSAL_AMOUNT_BAND,
) -> "tuple[str, ...] | None":
    """Why these two might be the same purchase. Document numbers unused.

    Candidacy rests on supplier and date, which the matcher is not being
    measured on. Amounts only bound the search: two documents a quarter apart
    in value are not the same invoice, but two that differ by a few hundred
    rupees very well might be - and if they are, that difference is the
    finding.
    """
    taxable_gap = portal.amounts.taxable_value - books.amounts.taxable_value
    tax_gap = portal.amounts.total_tax - books.amounts.total_tax
    scale = max(
        abs(portal.amounts.taxable_value), abs(books.amounts.taxable_value)
    )
    relative = _relative(taxable_gap, scale)
    if abs(taxable_gap) > AMOUNT_TOLERANCE and relative > amount_band:
        return None

    notes: list[str] = []
    if taxable_gap == ZERO:
        notes.append("taxable value identical")
    elif abs(taxable_gap) <= AMOUNT_TOLERANCE:
        notes.append(f"taxable value within {abs(taxable_gap):,.2f}")
    else:
        notes.append(
            f"taxable value differs by {taxable_gap:+,.2f} ({relative:.1%}) - "
            "check this one"
        )

    if tax_gap == ZERO:
        notes.append("tax identical")
    elif abs(tax_gap) <= AMOUNT_TOLERANCE:
        notes.append(f"tax within {abs(tax_gap):,.2f}")
    else:
        notes.append(f"tax differs by {tax_gap:+,.2f}")

    if books.document_date and portal.document_date:
        gap = abs((portal.document_date - books.document_date).days)
        if gap > DATE_WINDOW_DAYS:
            return None
        notes.append("dates identical" if gap == 0 else f"{gap} day(s) apart")
    else:
        notes.append("a date is missing on one side")

    return tuple(notes)


def propose_pairs(
    books: "list[CanonicalDoc]",
    portal: "list[CanonicalDoc]",
    export_file: str = "",
    register_file: str = "",
    amount_band: Decimal = PROPOSAL_AMOUNT_BAND,
) -> RealAnswerKey:
    """Propose pairs on supplier, amount and date. Never on document number.

    ``amount_band`` is the knob that sets the ceiling, and so the denominator
    of every recall figure. Pass ``STRICT_AMOUNT_BAND`` to reproduce the
    conservative ceiling reported alongside it.
    """
    by_supplier_books: dict[str, list[CanonicalDoc]] = {}
    by_supplier_portal: dict[str, list[CanonicalDoc]] = {}
    for doc in books:
        by_supplier_books.setdefault(_supplier(doc), []).append(doc)
    for doc in portal:
        by_supplier_portal.setdefault(_supplier(doc), []).append(doc)

    shared = sorted(set(by_supplier_books) & set(by_supplier_portal))

    # Score every plausible pairing inside a shared supplier, then take them
    # greedily best-first so one document cannot be proposed twice.
    scored: list[tuple[tuple, CanonicalDoc, CanonicalDoc, tuple]] = []
    candidate_count: dict[str, int] = {}
    for gstin in shared:
        for book in by_supplier_books[gstin]:
            for candidate in by_supplier_portal[gstin]:
                evidence = _evidence(book, candidate, amount_band)
                if evidence is None:
                    continue
                candidate_count[book.doc_id] = candidate_count.get(book.doc_id, 0) + 1
                gap = (
                    abs((candidate.document_date - book.document_date).days)
                    if book.document_date and candidate.document_date
                    else DATE_WINDOW_DAYS
                )
                delta = abs(
                    candidate.amounts.taxable_value - book.amounts.taxable_value
                )
                rank = (
                    # Exact amounts first, then same-day, then by how far the
                    # amounts drifted - so the surest pairings claim their
                    # documents before the doubtful ones can.
                    0 if delta == ZERO else 1,
                    gap,
                    delta,
                )
                scored.append((rank, book, candidate, evidence))

    scored.sort(key=lambda item: (item[0], item[1].doc_id, item[2].doc_id))
    taken_books: set[str] = set()
    taken_portal: set[str] = set()
    pairs: list[ProposedPair] = []
    for _rank, book, candidate, evidence in scored:
        if book.doc_id in taken_books or candidate.doc_id in taken_portal:
            continue
        taken_books.add(book.doc_id)
        taken_portal.add(candidate.doc_id)
        pairs.append(
            ProposedPair(
                supplier_gstin=_supplier(book),
                register_rows=(
                    book.provenance.source_row_numbers if book.provenance else ()
                ),
                register_number=book.document_number,
                register_date=book.document_date,
                register_taxable=book.amounts.taxable_value,
                register_total_tax=book.amounts.total_tax,
                portal_json_path=(
                    candidate.provenance.json_path if candidate.provenance else ""
                ),
                portal_number=candidate.document_number,
                portal_date=candidate.document_date,
                portal_taxable=candidate.amounts.taxable_value,
                portal_total_tax=candidate.amounts.total_tax,
                evidence=evidence,
                alternatives=candidate_count.get(book.doc_id, 1) - 1,
            )
        )

    shared_set = set(shared)
    return RealAnswerKey(
        export_file=export_file,
        register_file=register_file,
        pairs=pairs,
        shared_suppliers=tuple(shared),
        register_only_suppliers=tuple(sorted(set(by_supplier_books) - shared_set)),
        portal_only_suppliers=tuple(sorted(set(by_supplier_portal) - shared_set)),
        register_without_candidate=tuple(
            sorted(
                f"{d.document_number} ({_supplier(d)})"
                for gstin in shared
                for d in by_supplier_books[gstin]
                if d.doc_id not in taken_books
            )
        ),
        portal_without_candidate=tuple(
            sorted(
                f"{d.document_number} ({_supplier(d)})"
                for gstin in shared
                for d in by_supplier_portal[gstin]
                if d.doc_id not in taken_portal
            )
        ),
        register_total=len(books),
        portal_total=len(portal),
    )


#: The columns of the review sheet, in order. ``verdict`` and ``reason`` are
#: the two a person fills in; everything else is there to be read.
REVIEW_COLUMNS = (
    "verdict",
    "reason",
    "needs_review",
    "supplier_gstin",
    "register_rows",
    "register_number",
    "register_date",
    "register_taxable",
    "portal_number",
    "portal_date",
    "portal_taxable",
    "taxable_delta",
    "days_apart",
    "alternatives",
    "evidence",
)

VERDICTS = ("proposed", "confirmed", "rejected")


def _row_key(rows) -> str:
    return " ".join(str(r) for r in rows)


def sheet_body(text: str) -> str:
    """A review sheet without its credit line, ready for a CSV reader.

    The sheet carries the source of the third-party data above its header, so
    that the attribution travels with the identifiers into whatever spreadsheet
    somebody opens it in. Anything a reviewer has commented out goes the same
    way. Everything that reads a sheet goes through here, so the writer and the
    reader cannot disagree about what counts as a comment.
    """
    return chr(10).join(
        line
        for line in text.splitlines()
        if not line.lstrip().startswith(("#", '"#'))
    )


def review_sheet(key: RealAnswerKey) -> str:
    """A CSV for a person to work through, unambiguous pairs marked as such.

    Verdicts and reasons already set are written back out, so regenerating
    the sheet after a partial review never discards somebody's work.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow([f"# {SHORT_CREDIT}"])
    writer.writerow(REVIEW_COLUMNS)
    for pair in sorted(
        key.pairs, key=lambda p: (p.is_unambiguous, p.supplier_gstin)
    ):
        writer.writerow(
            [
                pair.verdict,
                pair.reason,
                "no" if pair.is_unambiguous else "YES",
                pair.supplier_gstin,
                _row_key(pair.register_rows),
                pair.register_number,
                _iso(pair.register_date) or "",
                f"{pair.register_taxable:.2f}",
                pair.portal_number,
                _iso(pair.portal_date) or "",
                f"{pair.portal_taxable:.2f}",
                f"{pair.amount_delta:+.2f}",
                str(pair.days_apart if pair.days_apart is not None else ""),
                str(pair.alternatives),
                "; ".join(pair.evidence),
            ]
        )
    return buffer.getvalue()


@dataclass
class IngestReport:
    """What a reviewed sheet changed, and what it could not be trusted to."""

    applied: list = field(default_factory=list)
    refused: list = field(default_factory=list)
    unchanged: list = field(default_factory=list)
    missing_from_sheet: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.refused

    @property
    def confirmed(self) -> int:
        return sum(1 for _, verdict, _ in self.applied if verdict == "confirmed")

    @property
    def rejected(self) -> int:
        return sum(1 for _, verdict, _ in self.applied if verdict == "rejected")


def ingest_review(key: RealAnswerKey, text: str) -> IngestReport:
    """Apply a reviewed sheet to the key, refusing anything it cannot trust.

    A verdict is only worth as much as the reason beside it, so a verdict of
    ``confirmed`` or ``rejected`` with an empty reason is refused rather than
    applied. So is a row whose amounts no longer line up with the pair it
    claims to be about, which is what a sheet edited out of alignment looks
    like. Nothing is applied silently and nothing is dropped silently: every
    row lands in exactly one bucket of the report.
    """
    report = IngestReport()
    by_rows = {_row_key(p.register_rows): p for p in key.pairs}
    seen: set[str] = set()

    reader = csv.DictReader(io.StringIO(sheet_body(text)))
    missing_columns = {"verdict", "register_rows"} - set(reader.fieldnames or ())
    if missing_columns:
        report.refused.append(
            (
                "the sheet as a whole",
                f"no {', '.join(sorted(missing_columns))} column - this does "
                "not look like a review sheet",
            )
        )
        return report

    for line, raw in enumerate(reader, start=2):
        rows = (raw.get("register_rows") or "").strip()
        where = f"line {line} (register rows {rows or 'blank'})"
        pair = by_rows.get(rows)
        if pair is None:
            report.refused.append(
                (where, "no pair in the key has these register rows")
            )
            continue
        seen.add(rows)

        verdict = (raw.get("verdict") or "").strip().lower()
        reason = (raw.get("reason") or "").strip()
        if verdict not in VERDICTS:
            report.refused.append(
                (where, f"verdict {verdict!r} is not one of {', '.join(VERDICTS)}")
            )
            continue

        stated = (raw.get("portal_number") or "").strip()
        if stated and stated != pair.portal_number:
            report.refused.append(
                (
                    where,
                    f"the sheet says the 2B document is {stated!r} but the key "
                    f"has {pair.portal_number!r} for these rows - the sheet "
                    "looks misaligned, so nothing on this line was applied",
                )
            )
            continue

        if verdict == "proposed":
            report.unchanged.append((where, "still unreviewed"))
            continue

        if not reason:
            report.refused.append(
                (
                    where,
                    f"marked {verdict} with no reason - a verdict nobody can "
                    "audit is not worth storing",
                )
            )
            continue

        if pair.verdict == verdict and pair.reason == reason:
            report.unchanged.append((where, f"already {verdict}"))
            continue

        pair.verdict = verdict
        pair.reason = reason
        report.applied.append((where, verdict, reason))

    report.missing_from_sheet = [
        _row_key(p.register_rows) for p in key.pairs if _row_key(p.register_rows) not in seen
    ]
    return report


# -- scoring against the key ----------------------------------------------


def _rows(doc) -> tuple:
    return tuple(doc.provenance.source_row_numbers if doc.provenance else ())


def _path(doc) -> str:
    return doc.provenance.json_path if doc.provenance else ""


@dataclass(frozen=True)
class Surfacing:
    """How one pair the key says exists reached the user, if it did."""

    pair: ProposedPair
    #: The exception category the register row was reported under, if any.
    category: str = ""
    #: The near-miss line that named the right GSTR-2B document, if any.
    named_by: str = ""

    @property
    def names_the_document(self) -> bool:
        return bool(self.named_by)

    @property
    def headline_says_it_is_in_the_2b(self) -> bool:
        return self.category in PRESENT_IN_2B_CATEGORIES

    @property
    def headline_denies_filing(self) -> bool:
        return self.category in DENIES_FILING_CATEGORIES

    @property
    def is_actionable(self) -> bool:
        """Reached the user as a line they can act on.

        Both halves are required. A near-miss that names the right document
        under a headline saying the supplier may not have filed yet is worse
        than useless: the detail is right and the advice contradicts it.
        """
        return self.names_the_document and self.headline_says_it_is_in_the_2b

    @property
    def contradicts_itself(self) -> bool:
        """The headline denies a filing the row's own evidence points at."""
        return self.names_the_document and self.headline_denies_filing


@dataclass(frozen=True)
class RealScore:
    """The matcher's pairings judged against the real key."""

    basis: str
    true_matches: tuple = ()
    false_matches: tuple = ()
    unjudged: tuple = ()
    missed: tuple = ()
    ceiling: int = 0
    strict_ceiling: int = 0
    true_within_strict: int = 0
    register_total: int = 0
    by_tier: dict = field(default_factory=dict)
    #: One entry per pair the key says exists that the matcher did not pair.
    surfacings: tuple = ()

    @property
    def judged(self) -> int:
        return len(self.true_matches) + len(self.false_matches)

    @property
    def precision(self) -> float | None:
        return len(self.true_matches) / self.judged if self.judged else None

    @property
    def recall_against_ceiling(self) -> float | None:
        """Of the pairs that exist, how many were paired. The honest figure."""
        if not self.ceiling:
            return None
        return len(self.true_matches) / self.ceiling

    @property
    def recall_against_strict_ceiling(self) -> float | None:
        """The same, against the conservative ceiling and its own numerator."""
        if not self.strict_ceiling:
            return None
        return self.true_within_strict / self.strict_ceiling

    @property
    def coverage_of_register(self) -> float | None:
        """Of every register row, how many were paired. Bounded by the ceiling."""
        if not self.register_total:
            return None
        return len(self.true_matches) / self.register_total

    # -- surfaced, which is not recall ------------------------------------

    @property
    def surfaced_unpaired(self) -> tuple:
        """Unpaired, but reported under a headline that names the document."""
        return tuple(s for s in self.surfacings if s.is_actionable)

    @property
    def named_under_wrong_headline(self) -> tuple:
        """The right document named, under a headline denying it was filed.

        Never counted as surfaced. These are the rows where the report
        contradicts itself, and they are the worst thing it can produce: the
        detail is right and the advice on top of it says chase a supplier who
        filed on time.
        """
        return tuple(s for s in self.surfacings if s.contradicts_itself)

    @property
    def named_without_a_claim(self) -> tuple:
        """Named in a near-miss, under a headline that claims no document.

        "The supplier filed for this period, and this invoice is not in what
        they filed" is a true and useful thing to say where the evidence will
        not support naming a document. It is not surfaced - the headline
        points the reader at no particular 2B row - but it is not a
        contradiction either, and counting it as one would punish the tool for
        being careful.

        These four buckets partition every missed pair exactly.
        """
        return tuple(
            s
            for s in self.surfacings
            if s.names_the_document
            and not s.is_actionable
            and not s.contradicts_itself
        )

    @property
    def silent(self) -> tuple:
        """Pairs the key says exist that the report never mentions at all."""
        return tuple(s for s in self.surfacings if not s.names_the_document)

    @property
    def surfaced(self) -> int:
        """Paired, or reported as an actionable line naming the document.

        Deliberately *not* merged with recall. Recall measures pairing;
        this measures whether the row reached the user at all. A row whose
        amounts disagree is never paired and is often the most valuable line
        in the report - somebody has to decide which figure is right.
        """
        return len(self.true_matches) + len(self.surfaced_unpaired)

    @property
    def surfaced_rate(self) -> float | None:
        if not self.ceiling:
            return None
        return self.surfaced / self.ceiling


def score_against(result, key: "RealAnswerKey") -> RealScore:
    """Judge a reconciliation against the confirmed (or proposed) pairs."""
    expected: dict[tuple, str] = {}
    strict_rows: set[tuple] = set()
    for pair in key.scoreable:
        expected[tuple(pair.register_rows)] = pair.portal_json_path
        if pair.within_strict_band:
            strict_rows.add(tuple(pair.register_rows))

    true_matches, false_matches, unjudged = [], [], []
    by_tier: dict[str, dict] = {}
    found_rows: set[tuple] = set()

    for match in result.matches:
        rows = _rows(match.books)
        path = _path(match.portal)
        tier = match.tier.value
        counts = by_tier.setdefault(tier, {"true": 0, "false": 0, "unjudged": 0})

        if rows not in expected:
            unjudged.append((match, "the key has no pair for these register rows"))
            counts["unjudged"] += 1
        elif expected[rows] == path:
            true_matches.append(match)
            found_rows.add(rows)
            counts["true"] += 1
        else:
            false_matches.append(
                (
                    match,
                    f"paired with {match.portal.document_number!r}; the key says "
                    f"these rows are {expected[rows]}",
                )
            )
            counts["false"] += 1

    missed = tuple(
        pair for pair in key.scoreable if tuple(pair.register_rows) not in found_rows
    )

    # Whether each missed pair reached the user anyway, and under what
    # headline. Read from the exceptions the report is actually built from,
    # so this cannot claim a line the reader would not see.
    exception_by_rows = {
        _rows(exc.document): exc
        for exc in result.exceptions
        if exc.document.side == "books"
    }
    surfacings = []
    for pair in missed:
        exc = exception_by_rows.get(tuple(pair.register_rows))
        named_by = ""
        if exc is not None:
            for miss in exc.near_misses:
                if _path(miss.candidate) == pair.portal_json_path:
                    named_by = miss.blocked_by
                    break
        surfacings.append(
            Surfacing(
                pair=pair,
                category=exc.category.value if exc is not None else "",
                named_by=named_by,
            )
        )

    return RealScore(
        basis=key.basis,
        true_matches=tuple(true_matches),
        false_matches=tuple(false_matches),
        unjudged=tuple(unjudged),
        missed=missed,
        ceiling=key.ceiling,
        strict_ceiling=key.strict_ceiling,
        true_within_strict=sum(
            1 for m in true_matches if _rows(m.books) in strict_rows
        ),
        register_total=key.register_total,
        by_tier=by_tier,
        surfacings=tuple(surfacings),
    )
