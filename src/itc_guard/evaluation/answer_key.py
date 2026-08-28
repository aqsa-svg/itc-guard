"""The fixture answer key, loaded and indexed so the matcher can be scored.

The key records one entry per generated document. Two things make it joinable
to a reconciliation result.

**Register rows.** Every booked entry carries ``register_excel_rows``: the
1-based sheet rows the invoice was written to. The parser reports the same
coordinates in ``Provenance.source_row_numbers``, so a books document can be
traced back to the entry that produced it without either side guessing the
other's offset.

**Identity.** A document is identified by supplier GSTIN, document number and
document date. An amendment shares all three with the invoice it revises, so
the original and its amendments collapse onto one identity - which is exactly
right for scoring a match. A books row for an amended invoice is correctly
paired whether the matcher reached the original or the amendment that
superseded it; what would be wrong is pairing it with some *other* supplier's
document, or with a different invoice that happens to share a number. Date is
part of the identity precisely so the planted duplicate-number cases stay
distinguishable.

Nothing here interprets the matcher. It only says what the fixtures contain.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from ..models import CanonicalDoc
from ..normalize.identifiers import read_gstin

#: supplier GSTIN, document number, ISO document date.
Identity = tuple[str, str, str]

#: Categories where the answer key says the document never reaches matching,
#: because amendment resolution holds it back for the user to decide.
HELD_CATEGORIES = frozenset(
    {
        "anomaly__ambiguous_chain_order",
        "anomaly__amendment_filing_date_missing",
    }
)

#: Categories where the answer key says the invoice is genuinely absent from
#: every loaded GSTR-2B. An unmatched books row here is a correct finding, not
#: a matcher failure.
ABSENT_FROM_2B_CATEGORIES = frozenset(
    {
        "in_books_not_in_2b__supplier_not_filed",
        "in_books_not_in_2b__excluded_by_ims_rejected",
        "in_books_not_in_2b__excluded_by_ims_pending",
        "in_books_not_in_2b__cannot_distinguish",
    }
)

#: How the key's categories map onto the engine's. The key distinguishes the
#: two IMS exclusions; the engine reports one category for both, because from
#: the reconciliation's point of view the advice is the same.
EXPECTED_ENGINE_CATEGORY = {
    "in_books_not_in_2b__supplier_not_filed": "in_books_not_in_2b__supplier_not_filed",
    "in_books_not_in_2b__excluded_by_ims_rejected": "in_books_not_in_2b__excluded_by_ims",
    "in_books_not_in_2b__excluded_by_ims_pending": "in_books_not_in_2b__excluded_by_ims",
    "in_books_not_in_2b__cannot_distinguish": "in_books_not_in_2b__cannot_distinguish",
    "matched_tax_mismatch": "matched_tax_mismatch",
    "in_2b_not_in_books": "in_2b_not_in_books",
}


def _parse_ddmmyyyy(text: str | None) -> date | None:
    if not text:
        return None
    return datetime.strptime(text, "%d-%m-%Y").date()


def _identity(gstin: str, number: str, when: date | None) -> Identity:
    reading = read_gstin(gstin)
    # The normalised form, not the PAN: two GSTINs of one PAN are different
    # registrations and their invoices must never be treated as the same
    # document. A GSTIN that fails its check digit still identifies itself.
    return (
        reading.normalised or gstin.strip().upper(),
        number.strip(),
        when.isoformat() if when else "no-date",
    )


@dataclass(frozen=True)
class TruthEntry:
    """One generated document, as the answer key describes it."""

    document_key: str
    supplier_gstin: str
    supplier_name: str
    document_number: str
    document_date: date | None
    kind: str
    sign: int
    taxable_value: Decimal
    total_tax: Decimal
    expected_category: str
    expected_tier: str
    register_rows: tuple[int, ...]
    surfaced_in: str | None
    planted: tuple[str, ...]

    @property
    def identity(self) -> Identity:
        return _identity(
            self.supplier_gstin, self.document_number, self.document_date
        )

    @property
    def is_amendment(self) -> bool:
        return self.kind.endswith("amendment")

    @property
    def is_booked(self) -> bool:
        return bool(self.register_rows)

    @property
    def is_held(self) -> bool:
        return self.expected_category in HELD_CATEGORIES

    @property
    def is_absent_from_2b(self) -> bool:
        return self.expected_category in ABSENT_FROM_2B_CATEGORIES

    def describe(self) -> str:
        when = self.document_date.strftime("%d %b %Y") if self.document_date else "?"
        return (
            f"{self.document_number} dated {when} from {self.supplier_gstin} "
            f"({self.supplier_name})"
        )

    @classmethod
    def from_json(cls, raw: dict) -> "TruthEntry":
        return cls(
            document_key=raw["document_key"],
            supplier_gstin=raw["supplier_gstin"],
            supplier_name=raw["supplier_trade_name"],
            document_number=raw["document_number"],
            document_date=_parse_ddmmyyyy(raw["document_date"]),
            kind=raw["kind"],
            sign=raw["sign"],
            taxable_value=Decimal(str(raw["taxable_value"])),
            total_tax=Decimal(str(raw["total_tax"])),
            expected_category=raw["expected_category"],
            expected_tier=raw["expected_match_tier"],
            register_rows=tuple(raw.get("register_excel_rows", ())),
            surfaced_in=raw["surfaced_in_2b_period"],
            planted=tuple(raw["planted"]),
        )


class AnswerKeyError(RuntimeError):
    """The key cannot be joined to the data it is supposed to explain."""


@dataclass(frozen=True)
class AnswerKey:
    """Every generated document, indexed by register row and by identity."""

    entries: tuple[TruthEntry, ...]
    periods: tuple[str, ...]
    file_name: str

    @classmethod
    def load(cls, path: str | Path) -> "AnswerKey":
        path = Path(path)
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not raw.get("_synthetic"):
            raise AnswerKeyError(
                f"{path.name} is not marked synthetic. The answer key only "
                "exists for generated fixtures; there is no key for real data."
            )
        entries = tuple(TruthEntry.from_json(d) for d in raw["documents"])
        if not any(e.register_rows for e in entries):
            raise AnswerKeyError(
                f"{path.name} carries no register_excel_rows, so it cannot be "
                "joined to a parsed register. Regenerate the fixtures with "
                "tools/generate_synthetic_gstr2b.py."
            )
        return cls(
            entries=entries,
            periods=tuple(raw["periods"]),
            file_name=path.name,
        )

    # -- indexes ----------------------------------------------------------

    @property
    def by_row(self) -> "dict[int, TruthEntry]":
        index: dict[int, TruthEntry] = {}
        for entry in self.entries:
            for row in entry.register_rows:
                index[row] = entry
        return index

    @property
    def by_identity(self) -> "dict[Identity, list[TruthEntry]]":
        index: dict[Identity, list[TruthEntry]] = {}
        for entry in self.entries:
            index.setdefault(entry.identity, []).append(entry)
        return index

    def entries_for(self, doc: CanonicalDoc) -> "tuple[TruthEntry, ...]":
        """The key entries a books document was built from, via its rows."""
        index = self.by_row
        found: list[TruthEntry] = []
        for row in doc.provenance.source_row_numbers:
            entry = index.get(row)
            if entry is not None and entry not in found:
                found.append(entry)
        return tuple(found)

    def identity_of(self, doc: CanonicalDoc) -> Identity:
        """The identity a portal document claims, in the key's own terms."""
        return _identity(doc.supplier_gstin, doc.document_number, doc.document_date)

    # -- what the key says should happen ----------------------------------

    @property
    def expected_pairs(self) -> "tuple[TruthEntry, ...]":
        """Booked documents that a loaded GSTR-2B also contains.

        A pair is expected when the invoice is in the register *and* some
        document of the same identity surfaced in a period we loaded - the
        original, or the amendment that superseded it. Documents the key says
        are absent from every 2B are not pairs, and neither are the ones
        amendment resolution deliberately holds back.
        """
        surfaced: set[Identity] = {
            e.identity
            for e in self.entries
            if e.surfaced_in is not None and e.surfaced_in in self.periods
        }
        return tuple(
            e
            for e in self.entries
            if e.is_booked and not e.is_held and e.identity in surfaced
        )

    def summary(self) -> str:
        booked = sum(1 for e in self.entries if e.is_booked)
        return (
            f"{self.file_name}: {len(self.entries)} document(s), {booked} booked "
            f"across {len(self.periods)} period(s); "
            f"{len(self.expected_pairs)} pair(s) the matcher should find"
        )
