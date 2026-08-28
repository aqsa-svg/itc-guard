"""Tiered matching between the purchase register and GSTR-2B.

Four tiers, tried in order, each seeing only what earlier tiers left unclaimed:

1. **Exact** - GSTIN, normalised document number, date and taxable value.
2. **Tolerant** - same GSTIN and number, amounts differing within a rounding
   tolerance.
3. **Fuzzy number** - same GSTIN, document numbers that survive normalisation
   to something similar enough.
4. **Supplier entity** - GSTIN missing or mistyped, so the supplier is resolved
   by name instead.

Matching is strictly one-to-one. Within a tier every candidate pair is scored,
sorted by confidence, and assigned greedily, so a second booking of the same
invoice cannot steal a match: it falls out as a duplicate.

Nothing is a black box. Every match carries structured evidence, and the
human-readable reason is generated *from* that evidence rather than written
alongside it, so the sentence and the score can never disagree.

Every unmatched document carries its near misses: the best candidate it was
compared against and why it was rejected. An unexplained gap is not actionable;
"closest was INV/2026/17, taxable value differs by 4,200" is.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import Enum

from rapidfuzz import fuzz

from ..models.documents import CanonicalDoc, TaxAmounts
from ..models.enums import DocType, ItcEligibility
from ..normalize.identifiers import (
    normalise_invoice_number,
    normalise_supplier_name,
    read_gstin,
)
from ..statutory import InvalidReturnPeriod, ReturnPeriod
from .observability import ObservationWindow
from .series import NumberSeries, learn_series, supplier_key

ZERO = Decimal("0.00")


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MatchConfig:
    """Every threshold the engine uses, in one place and all tunable."""

    #: Absolute rupee tolerance, applied per field, for Tier 2.
    rounding_tolerance: Decimal = Decimal("1.00")
    #: Beyond this, a difference is a real mismatch rather than rounding.
    mismatch_threshold: Decimal = Decimal("1.00")
    #: Days the document dates may differ by outside Tier 1.
    date_window_days: int = 7
    #: rapidfuzz score required to accept a fuzzy document-number match.
    number_similarity_threshold: float = 82.0
    #: rapidfuzz score required to accept a supplier by name alone.
    name_similarity_threshold: float = 87.0
    #: Ceiling on the name-resolved tier: never as good as a GSTIN.
    entity_confidence_ceiling: float = 0.80
    #: Floor for a series match, before the series' own strength lifts it.
    series_confidence_floor: float = 0.70


class MatchTier(str, Enum):
    EXACT = "tier1_exact"
    TOLERANT = "tier2_tolerant"
    FUZZY_NUMBER = "tier3_fuzzy_invoice_number"
    #: The supplier's own numbering series, learned from what they filed.
    #: Placed after fuzzy matching because it only helps where similarity
    #: fails, and before name resolution because it still requires an exact
    #: GSTIN - it is a stronger identity than a name.
    SUPPLIER_SERIES = "tier4_supplier_series"
    SUPPLIER_ENTITY = "tier5_supplier_entity"

    @property
    def rank(self) -> int:
        return list(MatchTier).index(self)

    @property
    def label(self) -> str:
        return {
            MatchTier.EXACT: "exact",
            MatchTier.TOLERANT: "tolerant (rounding)",
            MatchTier.FUZZY_NUMBER: "fuzzy document number",
            MatchTier.SUPPLIER_SERIES: "supplier's numbering series",
            MatchTier.SUPPLIER_ENTITY: "supplier resolved by name",
        }[self]

    @property
    def ceiling(self) -> float:
        return {
            MatchTier.EXACT: 1.00,
            MatchTier.TOLERANT: 0.95,
            MatchTier.FUZZY_NUMBER: 0.90,
            # Below fuzzy: the core matches exactly, but which part of the
            # number is the core was inferred rather than read.
            MatchTier.SUPPLIER_SERIES: 0.88,
            MatchTier.SUPPLIER_ENTITY: 0.80,
        }[self]


class ExceptionCategory(str, Enum):
    """Why a document did not end up in a clean match."""

    #: In GSTR-2B, absent from the books. Possible unclaimed credit.
    MISSING_IN_BOOKS = "in_2b_not_in_books"

    #: In the books, absent from 2B, and the supplier filed nothing covering
    #: the period. The nearest thing to evidence of non-filing we can get.
    MISSING_IN_2B_SUPPLIER_NOT_FILED = "in_books_not_in_2b__supplier_not_filed"

    #: In the books, absent from 2B, and our own IMS action removed it.
    MISSING_IN_2B_EXCLUDED_BY_IMS = "in_books_not_in_2b__excluded_by_ims"

    #: In the books, absent from 2B, and nothing distinguishes a supplier who
    #: omitted it from an invoice we filtered out ourselves. Never collapsed
    #: into non-filing: telling a compliant supplier's customer to chase them
    #: is the failure this category exists to prevent.
    MISSING_IN_2B_CANNOT_DISTINGUISH = "in_books_not_in_2b__cannot_distinguish"

    #: The supplier amended this invoice after issuing it, so GSTR-2B holds a
    #: figure the register never saw. Not a discrepancy between two claims -
    #: a thing that happened, which the business is entitled to be told.
    REVISED_BY_SUPPLIER = "revised_by_supplier"

    #: GSTR-2B carries this supplier and this document number, but some field
    #: disagrees, so no tier would pair them. The supplier has plainly filed;
    #: what is unresolved is which record is right.
    IN_2B_DETAILS_DISAGREE = "in_2b_but_details_disagree"

    #: Absent from every 2B loaded, but the 2B that would have carried it has
    #: not been generated yet, or was not loaded. Absence here is silence.
    NOT_YET_OBSERVABLE = "not_yet_observable"

    #: Matched, but the tax amounts differ beyond tolerance.
    TAX_MISMATCH = "matched_tax_mismatch"

    #: The same invoice booked more than once in the register.
    DUPLICATE_IN_BOOKS = "duplicate_in_books"

    #: Matched or present, but the credit is not claimable.
    INELIGIBLE_DECLARED = "ineligible_declared"
    ELIGIBILITY_UNKNOWN = "eligibility_unknown"
    REVERSE_CHARGE = "reverse_charge"

    #: Excluded upstream by amendment resolution and awaiting a decision.
    HELD_FOR_USER = "held_pending_user_decision"

    @property
    def is_itc_at_risk(self) -> bool:
        """Categories whose rupees belong in the headline at-risk figure."""
        return self in (
            ExceptionCategory.MISSING_IN_2B_SUPPLIER_NOT_FILED,
            ExceptionCategory.MISSING_IN_2B_CANNOT_DISTINGUISH,
            ExceptionCategory.TAX_MISMATCH,
            # Only the unsupported difference counts here, not the whole
            # invoice: GSTR-2B does carry the document.
            ExceptionCategory.IN_2B_DETAILS_DISAGREE,
            # At risk only where the revision cut the credit. A revision that
            # raised it puts nothing at risk; that row carries 0.00.
            ExceptionCategory.REVISED_BY_SUPPLIER,
        )

    @property
    def action(self) -> str:
        return {
            ExceptionCategory.MISSING_IN_BOOKS: (
                "Check whether this purchase was ever recorded. If it was not, "
                "the credit is sitting unclaimed"
            ),
            ExceptionCategory.MISSING_IN_2B_SUPPLIER_NOT_FILED: (
                "Chase the supplier to file. Your credit depends on it"
            ),
            ExceptionCategory.MISSING_IN_2B_EXCLUDED_BY_IMS: (
                "You rejected or held this in IMS. Nothing to chase; resolve "
                "the underlying dispute or accept it"
            ),
            ExceptionCategory.MISSING_IN_2B_CANNOT_DISTINGUISH: (
                "Cannot tell whether the supplier failed to file or your own "
                "IMS action removed it. Check IMS before contacting them"
            ),
            ExceptionCategory.REVISED_BY_SUPPLIER: (
                "Your supplier amended this invoice. Update your books to the "
                "revised figure; the credit follows the amendment, not the "
                "original"
            ),
            ExceptionCategory.IN_2B_DETAILS_DISAGREE: (
                "The supplier has filed this document number. Agree which "
                "figures are right; there is nothing to chase"
            ),
            ExceptionCategory.NOT_YET_OBSERVABLE: (
                "Too early to tell. The GSTR-2B that would carry this has not "
                "been generated or was not loaded. Do not chase yet"
            ),
            ExceptionCategory.TAX_MISMATCH: (
                "Agree the correct figure with the supplier and have them "
                "amend, or correct your own entry"
            ),
            ExceptionCategory.DUPLICATE_IN_BOOKS: (
                "The same invoice appears more than once in your register. "
                "Remove the duplicate before claiming"
            ),
            ExceptionCategory.INELIGIBLE_DECLARED: (
                "The portal marked this credit unavailable. Do not claim it"
            ),
            ExceptionCategory.ELIGIBILITY_UNKNOWN: (
                "The export did not state whether this credit is available. "
                "Verify on the portal before claiming"
            ),
            ExceptionCategory.REVERSE_CHARGE: (
                "Reverse charge. Claimable only once you have paid the tax "
                "yourself, which this reconciliation cannot see"
            ),
            ExceptionCategory.HELD_FOR_USER: (
                "Amendment order could not be established. Confirm which "
                "version is final"
            ),
        }[self]


# ---------------------------------------------------------------------------
# Evidence and results
# ---------------------------------------------------------------------------


class Agreement(str, Enum):
    EXACT = "exact"
    NORMALISED = "normalised"
    FUZZY = "fuzzy"
    WITHIN_TOLERANCE = "within_tolerance"
    DIFFERS = "differs"
    ABSENT = "absent"


@dataclass(frozen=True)
class MatchEvidence:
    """One field compared, and how it came out."""

    field: str
    books_value: str
    portal_value: str
    agreement: Agreement
    similarity: float | None = None
    delta: Decimal | None = None
    note: str = ""

    def describe(self) -> str:
        if self.agreement is Agreement.EXACT:
            return f"{self.field} identical"
        if self.agreement is Agreement.NORMALISED:
            return f"{self.field} identical after normalisation ({self.note})"
        if self.agreement is Agreement.FUZZY:
            return f"{self.field} {self.similarity:.0f}% similar"
        if self.agreement is Agreement.WITHIN_TOLERANCE:
            return f"{self.field} differs by {self.delta:+,.2f}, within tolerance"
        if self.agreement is Agreement.ABSENT:
            return f"{self.field} absent from the books ({self.note})"
        return f"{self.field} differs by {self.delta:+,.2f}"


@dataclass(frozen=True)
class Match:
    """One books document paired with one portal document."""

    books: CanonicalDoc
    portal: CanonicalDoc
    tier: MatchTier
    confidence: float
    evidence: tuple[MatchEvidence, ...]
    tax_delta: TaxAmounts
    has_tax_mismatch: bool
    cross_period: bool = False

    @property
    def reason(self) -> str:
        """Generated from the evidence, so the two can never disagree."""
        parts = [e.describe() for e in self.evidence]
        head = (
            f"Matched on {self.tier.label} at {self.confidence:.0%} confidence: "
            + "; ".join(parts)
        )
        if self.cross_period:
            head += (
                f". The supplier filed late, so this invoice surfaced in the "
                f"{self.portal.return_period} GSTR-2B rather than its own "
                "period - a correct match, not a discrepancy"
            )
        if self.has_tax_mismatch:
            head += (
                f". Tax differs by {self.tax_delta.total_tax:+,.2f}, beyond "
                "rounding"
            )
        return head


@dataclass(frozen=True)
class NearMiss:
    """The best candidate a document was compared against, and why it failed."""

    candidate: CanonicalDoc
    score: float
    blocked_by: str
    #: Which tier turned it down. The most permissive tier that still refused
    #: is the honest answer to "why did this not match" - an earlier, stricter
    #: tier's objection may already have been dealt with further down.
    tier: "MatchTier | None" = None

    def describe(self) -> str:
        when = (
            self.candidate.document_date.strftime("%d %b %Y")
            if self.candidate.document_date
            else "no date"
        )
        where = f" at {self.tier.label}" if self.tier else ""
        return (
            f"closest was {self.candidate.document_number} dated {when} from "
            f"{self.candidate.supplier_gstin} ({self.score:.0f}% similar), "
            f"turned down{where} - {self.blocked_by}"
        )


@dataclass(frozen=True)
class ExceptionRow:
    """A document that did not produce a clean match, and what to do about it."""

    document: CanonicalDoc
    category: ExceptionCategory
    itc_at_risk: Decimal
    explanation: str
    near_misses: tuple[NearMiss, ...] = ()
    match: Match | None = None

    @property
    def side(self) -> str:
        return self.document.side

    def describe(self) -> str:
        text = f"{self.document.describe()}: {self.explanation}"
        for miss in self.near_misses:
            text += f"\n      {miss.describe()}"
        return text


@dataclass
class ReconciliationResult:
    """Every input document on both sides, matched or explained."""

    matches: tuple[Match, ...]
    exceptions: tuple[ExceptionRow, ...]
    config: MatchConfig
    books_count: int = 0
    portal_count: int = 0
    #: Documents held back by amendment resolution: reported, not matched.
    held_count: int = 0

    @property
    def matched_books_ids(self) -> set[str]:
        return {m.books.doc_id for m in self.matches}

    @property
    def matched_portal_ids(self) -> set[str]:
        return {m.portal.doc_id for m in self.matches}

    @property
    def itc_at_risk(self) -> Decimal:
        return sum(
            (e.itc_at_risk for e in self.exceptions if e.category.is_itc_at_risk),
            ZERO,
        )

    def by_category(self) -> "dict[ExceptionCategory, list[ExceptionRow]]":
        grouped: dict[ExceptionCategory, list[ExceptionRow]] = defaultdict(list)
        for row in self.exceptions:
            grouped[row.category].append(row)
        return dict(grouped)

    @property
    def match_rate(self) -> float:
        if not self.books_count:
            return 0.0
        return len(self.matched_books_ids) / self.books_count

    def conservation(self) -> "tuple[bool, list[str]]":
        """Every input document appears exactly once in the output."""
        seen: dict[str, int] = defaultdict(int)
        for match in self.matches:
            seen[match.books.doc_id] += 1
            seen[match.portal.doc_id] += 1
        for row in self.exceptions:
            if row.match is None:
                seen[row.document.doc_id] += 1

        problems = [
            f"{doc_id} appears {count} times in the output"
            for doc_id, count in seen.items()
            if count > 1
        ]
        total = self.books_count + self.portal_count + self.held_count
        accounted = len(
            {m.books.doc_id for m in self.matches}
            | {m.portal.doc_id for m in self.matches}
            | {r.document.doc_id for r in self.exceptions}
        )
        if accounted != total:
            problems.append(
                f"{total} documents in, {accounted} accounted for in the output"
            )
        return not problems, problems


# ---------------------------------------------------------------------------
# Candidate generation
# ---------------------------------------------------------------------------


def _blocking_keys(doc: CanonicalDoc) -> "list[tuple[str, str]]":
    """Cheap keys that bring plausible pairs together without comparing all.

    A full cross product is quadratic and needless: two documents that share
    neither a GSTIN, nor a PAN, nor the leading characters of a normalised
    number, nor a supplier-name token are not the same invoice.
    """
    keys: list[tuple[str, str]] = []
    gstin = read_gstin(doc.supplier_gstin)
    if gstin.is_usable:
        keys.append(("gstin", gstin.normalised))
    if gstin.is_well_formed and gstin.pan:
        # Catches a mistyped state code or check digit.
        keys.append(("pan", gstin.pan))

    number = normalise_invoice_number(doc.document_number)
    if number.normalised:
        keys.append(("number", number.normalised))
        if len(number.normalised) >= 3:
            keys.append(("number_head", number.normalised[:3]))
        if number.digits:
            keys.append(("digits", number.digits))

    name = normalise_supplier_name(doc.supplier_name)
    if name.core:
        keys.append(("name_core", name.core[:6]))
    return keys


def _build_index(documents: "list[CanonicalDoc]") -> "dict[tuple[str, str], list[CanonicalDoc]]":
    index: dict[tuple[str, str], list[CanonicalDoc]] = defaultdict(list)
    for doc in documents:
        for key in _blocking_keys(doc):
            index[key].append(doc)
    return index


def _candidates(
    doc: CanonicalDoc, index: "dict[tuple[str, str], list[CanonicalDoc]]"
) -> "list[CanonicalDoc]":
    seen: dict[str, CanonicalDoc] = {}
    for key in _blocking_keys(doc):
        for candidate in index.get(key, ()):
            seen[candidate.doc_id] = candidate
    return list(seen.values())


# ---------------------------------------------------------------------------
# Tier scoring
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Score:
    accepted: bool
    confidence: float
    evidence: tuple[MatchEvidence, ...]
    rejected_because: str = ""
    raw_similarity: float = 0.0


def _amount_evidence(
    field: str, books: Decimal, portal: Decimal, config: MatchConfig
) -> MatchEvidence:
    delta = portal - books
    if delta == ZERO:
        agreement = Agreement.EXACT
    elif abs(delta) <= config.rounding_tolerance:
        agreement = Agreement.WITHIN_TOLERANCE
    else:
        agreement = Agreement.DIFFERS
    return MatchEvidence(
        field=field,
        books_value=f"{books:,.2f}",
        portal_value=f"{portal:,.2f}",
        agreement=agreement,
        delta=delta,
    )


def _date_evidence(
    books: CanonicalDoc,
    portal: CanonicalDoc,
    config: MatchConfig,
    *,
    transposition_allowed: bool = False,
) -> MatchEvidence:
    if books.document_date is None:
        return MatchEvidence(
            field="document date",
            books_value="unresolved",
            portal_value=(
                portal.document_date.strftime("%d %b %Y")
                if portal.document_date
                else "absent"
            ),
            agreement=Agreement.ABSENT,
            note=books.date_note or "could not be read from the register",
        )
    if portal.document_date is None:
        return MatchEvidence(
            field="document date",
            books_value=books.document_date.strftime("%d %b %Y"),
            portal_value="absent",
            agreement=Agreement.ABSENT,
            note="not present in the export",
        )
    # A register date the file could not settle may have been read the wrong
    # way round. If the two dates are each other's day/month transposition,
    # that is almost certainly what happened - and reporting it as a mismatch
    # would send the user chasing a supplier who filed correctly.
    #
    # Almost certainly, but not certainly, so the rule is gated: the caller
    # allows it only when supplier, document number and amount already agree
    # exactly, leaving the date as the sole remaining discrepancy. Two
    # invoices from one supplier for the same amount, dated 04-06 and 06-04,
    # are each other's transposition too, and they are different invoices.
    # Stacked on a fuzzy document number or a supplier resolved by name it
    # would be two guesses at once, and the pairing would rest on neither.
    if (
        transposition_allowed
        and books.date_ambiguous
        and books.document_date != portal.document_date
        and books.document_date.day == portal.document_date.month
        and books.document_date.month == portal.document_date.day
        and books.document_date.year == portal.document_date.year
    ):
        return MatchEvidence(
            field="document date",
            books_value=books.document_date.strftime("%d %b %Y"),
            portal_value=portal.document_date.strftime("%d %b %Y"),
            agreement=Agreement.NORMALISED,
            delta=Decimal(0),
            note=(
                "the register date was ambiguous between DD/MM and MM/DD; the "
                "portal date is the other reading of the same digits, so it "
                "was read the wrong way round"
            ),
        )

    gap = abs((portal.document_date - books.document_date).days)
    agreement = (
        Agreement.EXACT
        if gap == 0
        else (
            Agreement.WITHIN_TOLERANCE
            if gap <= config.date_window_days
            else Agreement.DIFFERS
        )
    )
    return MatchEvidence(
        field="document date",
        books_value=books.document_date.strftime("%d %b %Y"),
        portal_value=portal.document_date.strftime("%d %b %Y"),
        agreement=agreement,
        delta=Decimal(gap),
        note=f"{gap} day(s) apart" if gap else "",
    )


def _series_evidence(
    books: CanonicalDoc,
    portal: CanonicalDoc,
    series: "dict[str, NumberSeries] | None",
) -> "tuple[MatchEvidence | None, NumberSeries | None]":
    """Does the register's bare number match this supplier's series core?

    Scoped to the portal document's own supplier and no other. A core is
    meaningless outside the series it came from: half the businesses in India
    number their invoices from 1.
    """
    if not series:
        return None, None
    learned = series.get(supplier_key(portal))
    if learned is None:
        return None, None

    hit = learned.matches(books.document_number)
    if hit is None:
        return None, learned
    core, full = hit
    if full != portal.document_number.strip():
        # The core belongs to a different document of the same supplier.
        return None, learned

    return (
        MatchEvidence(
            field="document number",
            books_value=books.document_number,
            portal_value=portal.document_number,
            agreement=Agreement.NORMALISED,
            similarity=100.0,
            note=f"{learned.describe()}; core {core} matches",
        ),
        learned,
    )


def _gstin_evidence(books: CanonicalDoc, portal: CanonicalDoc) -> MatchEvidence:
    left, right = read_gstin(books.supplier_gstin), read_gstin(portal.supplier_gstin)
    if not left.normalised:
        return MatchEvidence(
            field="supplier GSTIN",
            books_value="(blank)",
            portal_value=right.normalised,
            agreement=Agreement.ABSENT,
            note="no GSTIN in the register",
        )
    if left.normalised == right.normalised:
        return MatchEvidence(
            field="supplier GSTIN",
            books_value=left.normalised,
            portal_value=right.normalised,
            agreement=Agreement.EXACT,
        )
    if left.pan and left.pan == right.pan:
        return MatchEvidence(
            field="supplier GSTIN",
            books_value=left.normalised,
            portal_value=right.normalised,
            agreement=Agreement.FUZZY,
            similarity=float(fuzz.ratio(left.normalised, right.normalised)),
            note=(
                "same PAN, GSTIN mistyped"
                if not left.checksum_valid
                else "same PAN, different registration"
            ),
        )
    return MatchEvidence(
        field="supplier GSTIN",
        books_value=left.normalised,
        portal_value=right.normalised,
        agreement=Agreement.DIFFERS,
        similarity=float(fuzz.ratio(left.normalised, right.normalised)),
    )


def _number_evidence(
    books: CanonicalDoc, portal: CanonicalDoc
) -> "tuple[MatchEvidence, float]":
    left = normalise_invoice_number(books.document_number)
    right = normalise_invoice_number(portal.document_number)

    if left.raw.upper() == right.raw.upper():
        return (
            MatchEvidence(
                field="document number",
                books_value=left.raw,
                portal_value=right.raw,
                agreement=Agreement.EXACT,
                similarity=100.0,
            ),
            100.0,
        )
    if left.normalised and left.normalised == right.normalised:
        steps = left.describe_steps()
        return (
            MatchEvidence(
                field="document number",
                books_value=left.raw,
                portal_value=right.raw,
                agreement=Agreement.NORMALISED,
                similarity=100.0,
                note=steps,
            ),
            100.0,
        )
    score = float(fuzz.ratio(left.normalised, right.normalised))
    return (
        MatchEvidence(
            field="document number",
            books_value=left.raw,
            portal_value=right.raw,
            agreement=Agreement.FUZZY if score else Agreement.DIFFERS,
            similarity=score,
        ),
        score,
    )


def _name_evidence(
    books: CanonicalDoc, portal: CanonicalDoc
) -> "tuple[MatchEvidence, float]":
    left = normalise_supplier_name(books.supplier_name)
    right = normalise_supplier_name(portal.supplier_name)
    if not left.core or not right.core:
        return (
            MatchEvidence(
                field="supplier name",
                books_value=left.raw or "(blank)",
                portal_value=right.raw or "(blank)",
                agreement=Agreement.ABSENT,
                note="no supplier name to compare",
            ),
            0.0,
        )
    if left.core == right.core:
        return (
            MatchEvidence(
                field="supplier name",
                books_value=left.raw,
                portal_value=right.raw,
                agreement=Agreement.NORMALISED,
                similarity=100.0,
                note=left.describe_steps(),
            ),
            100.0,
        )
    score = max(
        float(fuzz.token_sort_ratio(left.core, right.core)),
        float(fuzz.token_sort_ratio(left.normalised, right.normalised)),
    )
    return (
        MatchEvidence(
            field="supplier name",
            books_value=left.raw,
            portal_value=right.raw,
            agreement=Agreement.FUZZY,
            similarity=score,
        ),
        score,
    )


def _tax_delta(books: CanonicalDoc, portal: CanonicalDoc) -> TaxAmounts:
    b, p = books.amounts, portal.amounts
    return TaxAmounts(
        taxable_value=p.taxable_value - b.taxable_value,
        igst=p.igst - b.igst,
        cgst=p.cgst - b.cgst,
        sgst=p.sgst - b.sgst,
        cess=p.cess - b.cess,
    )


def _score_pair(
    books: CanonicalDoc,
    portal: CanonicalDoc,
    tier: MatchTier,
    config: MatchConfig,
    series: "dict[str, NumberSeries] | None" = None,
) -> _Score:
    """Score one candidate pair under one tier's rules."""
    if books.doc_type is not portal.doc_type:
        return _Score(False, 0.0, (), "different document type")

    gstin = _gstin_evidence(books, portal)
    number, number_score = _number_evidence(books, portal)
    taxable = _amount_evidence(
        "taxable value",
        books.amounts.taxable_value,
        portal.amounts.taxable_value,
        config,
    )
    # Only when everything else is identical is a day/month transposition the
    # likeliest explanation of the remaining difference. See _date_evidence.
    dates = _date_evidence(
        books,
        portal,
        config,
        transposition_allowed=(
            gstin.agreement is Agreement.EXACT
            and number.agreement is Agreement.EXACT
            and taxable.agreement is Agreement.EXACT
        ),
    )

    if tier is MatchTier.EXACT:
        if gstin.agreement is not Agreement.EXACT:
            return _Score(False, 0.0, (), "GSTIN not identical")
        if number.agreement is not Agreement.EXACT:
            return _Score(
                False,
                0.0,
                (),
                "document number differs as written; normalisation is Tier 3",
                number_score,
            )
        if dates.agreement is not Agreement.EXACT:
            return _Score(
                False,
                0.0,
                (),
                (
                    "register date was read the wrong way round; resolved at "
                    "Tier 2"
                    if dates.agreement is Agreement.NORMALISED
                    else "document date differs"
                ),
                number_score,
            )
        if taxable.agreement is not Agreement.EXACT:
            return _Score(
                False, 0.0, (), "taxable value differs", number_score
            )
        return _Score(True, 1.0, (gstin, number, dates, taxable))

    if tier is MatchTier.TOLERANT:
        if gstin.agreement is not Agreement.EXACT:
            return _Score(False, 0.0, (), "GSTIN not identical")
        if number.agreement is not Agreement.EXACT:
            return _Score(
                False,
                0.0,
                (),
                "document number differs as written; normalisation is Tier 3",
                number_score,
            )
        if taxable.agreement is Agreement.DIFFERS:
            return _Score(
                False,
                0.0,
                (),
                f"taxable value differs by {taxable.delta:+,.2f}, beyond the "
                f"{config.rounding_tolerance} tolerance",
                number_score,
            )
        if dates.agreement is Agreement.DIFFERS:
            return _Score(False, 0.0, (), "document date outside the window", number_score)
        drift = abs(taxable.delta or ZERO)
        confidence = tier.ceiling - float(drift) * 0.01
        return _Score(True, max(0.80, confidence), (gstin, number, dates, taxable))

    if tier is MatchTier.FUZZY_NUMBER:
        if gstin.agreement is not Agreement.EXACT:
            return _Score(False, 0.0, (), "GSTIN not identical", number_score)
        if number_score < config.number_similarity_threshold:
            return _Score(
                False,
                0.0,
                (),
                f"document number only {number_score:.0f}% similar, below the "
                f"{config.number_similarity_threshold:.0f}% threshold",
                number_score,
            )
        if taxable.agreement is Agreement.DIFFERS:
            return _Score(
                False,
                0.0,
                (),
                f"taxable value differs by {taxable.delta:+,.2f}",
                number_score,
            )
        if dates.agreement is Agreement.DIFFERS:
            return _Score(
                False, 0.0, (), "document date outside the window", number_score
            )
        confidence = min(tier.ceiling, number_score / 100.0)
        return _Score(True, confidence, (gstin, number, dates, taxable), "", number_score)

    if tier is MatchTier.SUPPLIER_SERIES:
        if gstin.agreement is not Agreement.EXACT:
            return _Score(False, 0.0, (), "", number_score)
        evidence, learned = _series_evidence(books, portal, series)
        # No series, or this pair is not a series pair: the tier does not
        # apply. Saying so as a "near miss" would replace the real reason the
        # documents did not match with a fact about our own tiering.
        if learned is None or evidence is None:
            return _Score(False, 0.0, (), "", number_score)
        # A core match alone proves nothing - '1' is the core of 'A0000001'.
        # The amount is what turns it into a pairing.
        if taxable.agreement is Agreement.DIFFERS:
            return _Score(
                False,
                0.0,
                (),
                f"series core matches but taxable value differs by "
                f"{taxable.delta:+,.2f}, so the pairing is not corroborated",
                number_score,
            )
        if dates.agreement is Agreement.DIFFERS:
            return _Score(
                False, 0.0, (), "document date outside the window", number_score
            )
        # Confidence rises with how well established the series is: two
        # documents sharing a prefix is a hint, six is a pattern.
        confidence = config.series_confidence_floor + (
            tier.ceiling - config.series_confidence_floor
        ) * learned.strength
        if taxable.agreement is not Agreement.EXACT:
            confidence -= 0.03
        return _Score(
            True,
            min(tier.ceiling, confidence),
            (gstin, evidence, dates, taxable),
            "",
            100.0,
        )

    # Last tier: the GSTIN is missing or wrong, so identity rests on the name.
    name, name_score = _name_evidence(books, portal)
    if gstin.agreement is Agreement.EXACT:
        # Name resolution is for when the GSTIN cannot identify the supplier.
        # Not applicable here, and not a reason this pair failed.
        return _Score(False, 0.0, (), "")
    if name_score < config.name_similarity_threshold:
        return _Score(
            False,
            0.0,
            (),
            f"supplier name only {name_score:.0f}% similar, below the "
            f"{config.name_similarity_threshold:.0f}% threshold",
            name_score,
        )
    if number_score < config.number_similarity_threshold:
        return _Score(
            False,
            0.0,
            (),
            f"supplier resolved by name but document number only "
            f"{number_score:.0f}% similar",
            number_score,
        )
    if taxable.agreement is Agreement.DIFFERS:
        return _Score(
            False,
            0.0,
            (),
            f"taxable value differs by {taxable.delta:+,.2f}",
            name_score,
        )
    if dates.agreement is Agreement.DIFFERS:
        # The supplier is being resolved by name alone. Letting the date go
        # unchecked as well would leave the pairing resting on a name and an
        # amount, which two invoices from one supplier can easily share.
        return _Score(
            False, 0.0, (), "document date outside the window", name_score
        )
    confidence = min(
        config.entity_confidence_ceiling,
        (name_score / 100.0) * (number_score / 100.0),
    )
    return _Score(
        True, confidence, (gstin, name, number, dates, taxable), "", name_score
    )


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def signed_tax(doc: CanonicalDoc) -> Decimal:
    """The tax as it moves ITC: a credit note takes credit away."""
    return doc.amounts.total_tax * doc.doc_type.itc_sign


def period_label(raw: str | None) -> str:
    """MMYYYY as a person says it. Falls back to the raw value, never a guess."""
    if not raw:
        return "an unstated period"
    try:
        return ReturnPeriod.parse(raw).label
    except InvalidReturnPeriod:
        return raw


@dataclass(frozen=True)
class Revision:
    """A GSTR-2B document that replaces an earlier one from the same supplier.

    The business recorded an invoice; the supplier later amended it, and the
    2B now carries the revised figure. That is not two parties disagreeing, it
    is an event with a date and a document behind it - and it is the one thing
    in this report a business owner could not have worked out from their own
    spreadsheet. So it is stated as a finding, in the order it happened, with
    both figures and the return it arrived in.
    """

    effective: CanonicalDoc
    original: CanonicalDoc | None
    amendments: "tuple[CanonicalDoc, ...]" = ()

    @property
    def times_revised(self) -> int:
        return len(self.amendments) or 1

    @property
    def taxable_delta(self) -> Decimal:
        if self.original is None:
            return ZERO
        return (
            self.effective.amounts.taxable_value
            - self.original.amounts.taxable_value
        )

    @property
    def tax_delta(self) -> Decimal:
        if self.original is None:
            return ZERO
        return self.effective.amounts.total_tax - self.original.amounts.total_tax

    def narrate(self, books: CanonicalDoc | None = None) -> str:
        """The revision in plain words, from the recipient's point of view."""
        if self.original is None:
            return (
                f"GSTR-2B carries {self.effective.document_number} as an "
                "amendment, but the document it revises is not in any period "
                "loaded, so there is nothing to compare it against"
            )

        how_often = "twice" if self.times_revised == 2 else (
            f"{self.times_revised} times" if self.times_revised > 2 else ""
        )
        opening = (
            f"Your supplier revised this {self.effective.doc_type.noun}"
            + (f" {how_often}" if how_often else "")
            + f" from Rs {self.original.amounts.taxable_value:,.2f} to "
            f"Rs {self.effective.amounts.taxable_value:,.2f} in their "
            f"{period_label(self.effective.supplier_filing_period)} return."
        )

        arrival = (
            f" The revision reached your "
            f"{period_label(self.effective.return_period)} GSTR-2B as "
            f"{self.effective.document_number}"
            + (
                f" dated {self.effective.document_date:%d %b %Y}"
                if self.effective.document_date
                else ""
            )
            + "."
        )

        # Signed throughout: a bigger credit note takes *more* credit away, so
        # comparing raw tax totals would report the loss as a gain.
        credit = (
            f" The credit it carries moves from Rs "
            f"{signed_tax(self.original):,.2f} to Rs "
            f"{signed_tax(self.effective):,.2f}."
        )

        if books is None:
            return opening + arrival + credit

        # What this means for the figure the business actually holds.
        gap = signed_tax(self.effective) - signed_tax(books)
        if gap > ZERO:
            standing = (
                f" Your register still carries Rs "
                f"{signed_tax(books):,.2f}, so GSTR-2B now supports Rs "
                f"{gap:,.2f} more credit than you have recorded."
            )
        elif gap < ZERO:
            standing = (
                f" Your register still carries Rs {signed_tax(books):,.2f}, "
                f"which is Rs {abs(gap):,.2f} more credit than the revised "
                "document supports. Claim the revised figure."
            )
        else:
            standing = " Your register already matches the revised figure."
        return opening + arrival + credit + standing

    def trail(self) -> "tuple[str, ...]":
        """Every document in the chain, oldest first, for the audit trail."""
        documents = ([self.original] if self.original else []) + list(
            self.amendments
        )
        return tuple(
            f"{d.document_number} in the {period_label(d.return_period)} "
            f"GSTR-2B ({d.amounts.taxable_value:,.2f} taxable, "
            f"{d.amounts.total_tax:,.2f} tax)"
            for d in documents
        )


@dataclass(frozen=True)
class ImsAction:
    """One recipient IMS action, used to explain a book invoice absent from 2B."""

    supplier_gstin: str
    document_number: str
    document_date: date | None
    action: str
    remarks: str = ""

    @property
    def removes_from_2b(self) -> bool:
        return self.action.upper() in ("REJECTED", "PENDING")


def _ims_lookup(actions: "list[ImsAction]") -> "dict[tuple[str, str], ImsAction]":
    table: dict[tuple[str, str], ImsAction] = {}
    for action in actions:
        key = (
            action.supplier_gstin.upper(),
            normalise_invoice_number(action.document_number).normalised,
        )
        table[key] = action
    return table


def reconcile(
    books: "list[CanonicalDoc]",
    portal: "list[CanonicalDoc]",
    config: MatchConfig | None = None,
    ims_actions: "list[ImsAction] | None" = None,
    held_documents: "list[CanonicalDoc] | None" = None,
    window: "ObservationWindow | None" = None,
    revisions: "list[Revision] | None" = None,
) -> ReconciliationResult:
    """Match the register against GSTR-2B and explain everything left over.

    ``portal`` should be the *effective* documents from amendment resolution,
    never the raw parse, or superseded originals will be matched twice.
    ``held_documents`` are those the resolver declined to order; they are
    reported rather than silently dropped. ``window`` says how far the loaded
    exports can see, so absence is only read as non-filing where it can be;
    it is derived from ``portal`` when not supplied. ``revisions`` names the
    portal documents that replaced an earlier one, so an amended invoice can
    be reported as the supplier's revision rather than as a disagreement.
    """
    config = config or MatchConfig()
    index = _build_index(portal)
    # Learned from the portal side only: the 2B is what the supplier actually
    # filed, and so is the authority on how they number their own invoices.
    series = learn_series(list(portal))

    unmatched_books = list(books)
    claimed_portal: set[str] = set()
    matches: list[Match] = []
    near_misses: dict[str, list[NearMiss]] = defaultdict(list)

    for tier in MatchTier:
        scored: list[tuple[float, CanonicalDoc, CanonicalDoc, _Score]] = []
        for book in unmatched_books:
            best_rejection: NearMiss | None = None
            for candidate in _candidates(book, index):
                if candidate.doc_id in claimed_portal:
                    continue
                result = _score_pair(book, candidate, tier, config, series)
                if result.accepted:
                    scored.append((result.confidence, book, candidate, result))
                elif result.rejected_because and (
                    best_rejection is None
                    or result.raw_similarity > best_rejection.score
                ):
                    best_rejection = NearMiss(
                        candidate=candidate,
                        score=result.raw_similarity,
                        blocked_by=result.rejected_because,
                        tier=tier,
                    )
            if best_rejection is not None:
                near_misses[book.doc_id].append(best_rejection)

        # Greedy one-to-one: highest confidence first, so a duplicate booking
        # cannot take a match away from the entry that fits better.
        scored.sort(key=lambda item: (-item[0], item[1].doc_id))
        taken_books: set[str] = set()
        for confidence, book, candidate, result in scored:
            if book.doc_id in taken_books or candidate.doc_id in claimed_portal:
                continue
            taken_books.add(book.doc_id)
            claimed_portal.add(candidate.doc_id)

            delta = _tax_delta(book, candidate)
            mismatch = any(
                abs(value) > config.mismatch_threshold
                for value in (delta.igst, delta.cgst, delta.sgst, delta.cess)
            )
            matches.append(
                Match(
                    books=book,
                    portal=candidate,
                    tier=tier,
                    confidence=confidence,
                    evidence=result.evidence,
                    tax_delta=delta,
                    has_tax_mismatch=mismatch,
                    cross_period=_is_cross_period(candidate),
                )
            )
        unmatched_books = [
            b for b in unmatched_books if b.doc_id not in taken_books
        ]

    exceptions = _classify(
        matches=matches,
        all_books=books,
        unmatched_books=unmatched_books,
        portal=portal,
        claimed_portal=claimed_portal,
        near_misses=near_misses,
        ims=_ims_lookup(ims_actions or []),
        held=held_documents or [],
        config=config,
        window=window or ObservationWindow.from_portal(portal),
        revisions={r.effective.doc_id: r for r in (revisions or [])},
        series=series,
    )

    return ReconciliationResult(
        matches=tuple(matches),
        exceptions=tuple(exceptions),
        config=config,
        books_count=len(books),
        portal_count=len(portal),
        held_count=len(held_documents or []),
    )


def _is_cross_period(portal: CanonicalDoc) -> bool:
    if not portal.document_date or not portal.return_period:
        return False
    own = f"{portal.document_date.month:02d}{portal.document_date.year}"
    return own != portal.return_period


def _supplier_filed_covering(
    portal: "list[CanonicalDoc]", gstin: str, period: str
) -> bool:
    """Did this supplier file anything covering that period?

    The only evidence GSTR-2B offers about non-filing. If they appear with
    other documents for the period, they filed, and the absence of this one
    means something else.
    """
    target = gstin.upper()
    for doc in portal:
        if doc.supplier_gstin.upper() != target:
            continue
        if doc.supplier_filing_period == period:
            return True
    return False


def _supplier_identities(doc: CanonicalDoc) -> "tuple[str, ...]":
    """Every handle by which a document's supplier can be recognised.

    PAN as well as GSTIN, so a register entry with one mistyped character
    still finds the supplier's own filings.
    """
    reading = read_gstin(doc.supplier_gstin)
    handles = [h for h in (reading.normalised, reading.pan) if h]
    return tuple(dict.fromkeys(handles))


def _best_twin(
    book: CanonicalDoc,
    portal_by_number: "dict[tuple[str, str], list[CanonicalDoc]]",
) -> CanonicalDoc | None:
    """A 2B document from the same supplier bearing the same number.

    Chosen by the smallest tax difference, since that is the figure the user
    will be asked to reconcile. Document type must agree: a credit note and an
    invoice sharing a number are two different things.
    """
    number = normalise_invoice_number(book.document_number).normalised
    if not number:
        return None
    candidates = [
        doc
        for identity in _supplier_identities(book)
        for doc in portal_by_number.get((identity, number), ())
        if doc.doc_type is book.doc_type
    ]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda doc: (
            abs(doc.amounts.total_tax - book.amounts.total_tax),
            doc.doc_id,
        ),
    )


#: How many digits a register's bare number must carry before it can be read
#: as the tail of a supplier's longer one. A bare "1" is the tail of half the
#: invoice numbers ever written, which is the trap `partial_ratio` falls into.
MIN_WITNESS_CORE = 4


def _reads_as_the_same_number(book_number: str, filed_number: str) -> bool:
    """Is the supplier's number the register's, carrying their own affix?

    A register clerk writes ``1940``; the supplier files ``SS-21-1940``. The
    series tier already handles this where a supplier filed enough documents
    to learn their numbering from. This is the same reading for a supplier who
    filed one, where there is no series to learn.

    Deliberately *not* a similarity score and not a substring search. The test
    is anchored at the end, floored at four digits and confined to digits, so
    a bare number cannot find itself in the middle of every number a supplier
    ever wrote.
    """
    core = normalise_invoice_number(book_number).normalised
    filed = normalise_invoice_number(filed_number).normalised
    if len(core) < MIN_WITNESS_CORE or not core.isdigit():
        return False
    if core == filed:
        return False
    return filed.endswith(core)


def _witnessed_in_2b(
    book: CanonicalDoc,
    misses: "Sequence[NearMiss]",
    portal: "list[CanonicalDoc]",
    claimed_portal: "set[str]",
    period: str,
) -> CanonicalDoc | None:
    """A 2B document the matcher compared this row against and turned down.

    The twin lookup above finds a document sharing the register's number. A
    supplier who writes ``STR/2122/02487`` where the register says ``02487``
    has still filed the invoice, and the matcher has already held the two side
    by side in order to refuse them. Throwing that away and reporting "too
    early to tell" would send somebody to chase a supplier who filed on time -
    the one thing this tool exists not to do.

    Every restriction here is load-bearing:

    * the same supplier, document type and *filing period*, because a
      near-miss from another period proves the supplier files, not that they
      filed this;
    * a number that reads as the register's own with the supplier's affix in
      front, because two numbers from one series with different cores are
      evidence of two different invoices, not of one written two ways;
    * exactly one such document **in the whole export**, because if two of a
      supplier's filings end with the same digits there is no way to say which
      this is. Counted over the export rather than over the near-misses: the
      matcher keeps only its best rejection per tier, so a second candidate
      would never appear there and the ambiguity would go unnoticed;
    * the matcher must actually have compared the two, so this can only ever
      narrow what the tiers already looked at;
    * nothing already claimed by another register row, since reporting a
      difference against it would count the same rupees twice.

    Where these do not hold the row still does not become "not yet
    observable" - it falls through to the filing evidence below, which says
    the supplier filed without claiming to know which document this is.
    """
    if not period:
        return None
    identities = set(_supplier_identities(book))

    def eligible(doc: CanonicalDoc) -> bool:
        return (
            doc.doc_type is book.doc_type
            and doc.supplier_filing_period == period
            and bool(identities & set(_supplier_identities(doc)))
            and _reads_as_the_same_number(
                book.document_number, doc.document_number
            )
        )

    readings = [doc for doc in portal if eligible(doc)]
    if len(readings) != 1:
        return None

    witness = readings[0]
    if witness.doc_id in claimed_portal:
        return None
    if not any(miss.candidate.doc_id == witness.doc_id for miss in misses):
        return None
    return witness


def _revision_at_risk(book: CanonicalDoc, revision: Revision) -> Decimal:
    """How much of the register's claim the revised document does not support.

    Directional, unlike a plain disagreement. Where the supplier has amended,
    GSTR-2B is the authority - so a revision that *raised* the value puts
    nothing at risk, it leaves credit unclaimed. Only the shortfall counts.
    """
    shortfall = signed_tax(book) - signed_tax(revision.effective)
    return shortfall if shortfall > ZERO else ZERO


def _details_disagree_row(
    book: CanonicalDoc,
    twin: CanonicalDoc,
    misses: "tuple[NearMiss, ...]",
    config: MatchConfig,
) -> ExceptionRow:
    """The supplier filed this number; say precisely what does not agree."""
    differences: list[str] = []
    if twin.document_date != book.document_date:
        differences.append(
            f"GSTR-2B dates it {twin.document_date:%d %b %Y}, your register "
            f"{book.document_date:%d %b %Y}"
            if book.document_date and twin.document_date
            else "the dates cannot be compared"
        )
    taxable_delta = twin.amounts.taxable_value - book.amounts.taxable_value
    if abs(taxable_delta) > config.rounding_tolerance:
        differences.append(
            f"taxable value differs by {taxable_delta:+,.2f} "
            f"(2B {twin.amounts.taxable_value:,.2f}, "
            f"register {book.amounts.taxable_value:,.2f})"
        )
    tax_delta = twin.amounts.total_tax - book.amounts.total_tax
    if abs(tax_delta) > config.rounding_tolerance:
        differences.append(
            f"tax differs by {tax_delta:+,.2f} "
            f"(2B {twin.amounts.total_tax:,.2f}, "
            f"register {book.amounts.total_tax:,.2f})"
        )
    if not differences:
        differences.append("the pairing was declined on the evidence above")

    if twin.document_number.strip() != book.document_number.strip():
        differences.insert(
            0,
            f"the supplier files it as {twin.document_number!r} where your "
            f"register has {book.document_number!r}",
        )
    return ExceptionRow(
        document=book,
        category=ExceptionCategory.IN_2B_DETAILS_DISAGREE,
        # Only the part of the claim GSTR-2B does not support is at risk. The
        # rest of the credit is there.
        itc_at_risk=abs(tax_delta),
        explanation=(
            f"the {twin.return_period} GSTR-2B carries "
            f"{twin.document_number} from this supplier, so they have filed "
            "it. " + "; ".join(differences)
            + ". Agree which record is right - there is nobody to chase"
        ),
        near_misses=misses,
    )


def _classify(
    matches: "list[Match]",
    all_books: "list[CanonicalDoc]",
    unmatched_books: "list[CanonicalDoc]",
    portal: "list[CanonicalDoc]",
    claimed_portal: "set[str]",
    near_misses: "dict[str, list[NearMiss]]",
    ims: "dict[tuple[str, str], ImsAction]",
    held: "list[CanonicalDoc]",
    config: MatchConfig,
    window: ObservationWindow,
    revisions: "dict[str, Revision]",
    series: "dict[str, NumberSeries]",
) -> "list[ExceptionRow]":
    rows: list[ExceptionRow] = []

    # Matched against a document the supplier had already amended. The
    # pairing is right and nothing is at risk; the business is simply owed
    # the news that the figure changed.
    for match in matches:
        revision = revisions.get(match.portal.doc_id)
        if revision is None:
            continue
        rows.append(
            ExceptionRow(
                document=match.books,
                category=ExceptionCategory.REVISED_BY_SUPPLIER,
                itc_at_risk=_revision_at_risk(match.books, revision),
                explanation=revision.narrate(match.books),
                match=match,
            )
        )

    # Matched, but the tax does not agree.
    for match in matches:
        if match.has_tax_mismatch:
            rows.append(
                ExceptionRow(
                    document=match.books,
                    category=ExceptionCategory.TAX_MISMATCH,
                    itc_at_risk=abs(match.tax_delta.total_tax),
                    explanation=match.reason,
                    match=match,
                )
            )

    # GSTR-2B by supplier and document number. An unmatched books row that
    # finds a hit here has not been left out of anyone's return: the supplier
    # filed it and something else disagrees.
    portal_by_number: dict[tuple[str, str], list[CanonicalDoc]] = defaultdict(list)
    for doc in portal:
        keys = {normalise_invoice_number(doc.document_number).normalised}
        # Also under the supplier's own series core, so a register holding the
        # bare number still finds the document. Without this a row whose
        # amount disagrees is reported as "too early to tell" when we can
        # prove the supplier filed that very invoice.
        learned = series.get(supplier_key(doc))
        if learned is not None:
            core = learned.core_of(doc.document_number)
            if core:
                keys.add(core)
        for identity in _supplier_identities(doc):
            for key in keys:
                if key:
                    portal_by_number[(identity, key)].append(doc)

    # Books entries with no counterpart. The three-way IMS split lives here.
    booked_keys: dict[tuple[str, str], int] = defaultdict(int)
    for book in all_books:
        key = (
            book.supplier_gstin.upper(),
            normalise_invoice_number(book.document_number).normalised,
        )
        booked_keys[key] += 1

    for book in unmatched_books:
        key = (
            book.supplier_gstin.upper(),
            normalise_invoice_number(book.document_number).normalised,
        )
        # Equal-scoring objections are ranked by the tier that raised them,
        # latest first: Tier 1 refusing on a reformatted number is not why the
        # document went unmatched if Tier 3 then refused it on the date.
        misses = tuple(
            sorted(
                near_misses.get(book.doc_id, []),
                key=lambda m: (-m.score, -(m.tier.rank if m.tier else -1)),
            )[:2]
        )

        if booked_keys[key] > 1:
            rows.append(
                ExceptionRow(
                    document=book,
                    category=ExceptionCategory.DUPLICATE_IN_BOOKS,
                    itc_at_risk=ZERO,
                    explanation=(
                        f"{booked_keys[key]} entries in the register share "
                        f"supplier {book.supplier_gstin} and document number "
                        f"{book.document_number}, and GSTR-2B has fewer. Only "
                        "one can be a real purchase, so this one is not counted "
                        "as at risk until the duplicate is removed"
                    ),
                    near_misses=misses,
                )
            )
            continue

        action = ims.get(key)
        if action is not None and action.removes_from_2b:
            rows.append(
                ExceptionRow(
                    document=book,
                    category=ExceptionCategory.MISSING_IN_2B_EXCLUDED_BY_IMS,
                    itc_at_risk=ZERO,
                    explanation=(
                        f"absent from GSTR-2B because you marked it "
                        f"{action.action} in IMS"
                        + (f" ({action.remarks})" if action.remarks else "")
                        + ". The supplier may well have filed it; this is your "
                        "own action, so there is nobody to chase"
                    ),
                    near_misses=misses,
                )
            )
            continue

        period = (
            f"{book.document_date.month:02d}{book.document_date.year}"
            if book.document_date
            else ""
        )

        # Does GSTR-2B carry this supplier's document number at all? If it
        # does, the supplier filed, and saying otherwise would send the user
        # to chase someone who did their part.
        twin = _best_twin(book, portal_by_number)
        if twin is None:
            # Nothing shares the number - but the matcher may still have
            # compared this row against a real filing and turned it down.
            # Consulting that evidence here is what keeps the observability
            # branch below unreachable for a document we can point at.
            twin = _witnessed_in_2b(
                book,
                near_misses.get(book.doc_id, ()),
                portal,
                claimed_portal,
                period,
            )
        if twin is not None:
            revision = revisions.get(twin.doc_id)
            if revision is not None:
                # The register holds the invoice as issued; the 2B holds it as
                # amended. Saying "details disagree" here would describe a
                # dispute where what actually happened is a revision.
                rows.append(
                    ExceptionRow(
                        document=book,
                        category=ExceptionCategory.REVISED_BY_SUPPLIER,
                        itc_at_risk=_revision_at_risk(book, revision),
                        explanation=revision.narrate(book),
                        near_misses=misses,
                    )
                )
                continue
            rows.append(_details_disagree_row(book, twin, misses, config))
            continue

        filed = (
            _supplier_filed_covering(portal, book.supplier_gstin, period)
            if period
            else False
        )

        # Absence only means non-filing once the 2B that would have carried it
        # exists and has been loaded. The window answers that from cadence and
        # deadlines - an inference. Holding the supplier's own filing for the
        # period is not an inference, so it wins: there is nothing left to
        # wait for, and saying "too early to tell" over the top of a filing we
        # are holding would be false.
        if period and not filed:
            reach = window.assess(book.supplier_gstin, ReturnPeriod.parse(period))
            if not reach.conclusive:
                rows.append(
                    ExceptionRow(
                        document=book,
                        category=ExceptionCategory.NOT_YET_OBSERVABLE,
                        itc_at_risk=ZERO,
                        explanation=(
                            "absent from every GSTR-2B loaded, but "
                            f"{reach.explanation}"
                        ),
                        near_misses=misses,
                    )
                )
                continue

        if not filed:
            rows.append(
                ExceptionRow(
                    document=book,
                    category=(
                        ExceptionCategory.MISSING_IN_2B_SUPPLIER_NOT_FILED
                    ),
                    itc_at_risk=abs(book.amounts.total_tax),
                    explanation=(
                        "absent from GSTR-2B, and this supplier filed nothing "
                        f"covering {book.document_date:%b %Y}. On the evidence "
                        "available they have not filed, which puts the credit "
                        "at risk"
                        if book.document_date
                        else "absent from GSTR-2B, and the document date could "
                        "not be read, so the filing period cannot be checked"
                    ),
                    near_misses=misses,
                )
            )
        else:
            rows.append(
                ExceptionRow(
                    document=book,
                    category=(
                        ExceptionCategory.MISSING_IN_2B_CANNOT_DISTINGUISH
                    ),
                    itc_at_risk=abs(book.amounts.total_tax),
                    explanation=(
                        f"absent from GSTR-2B although the supplier did file "
                        f"for {book.document_date:%b %Y}. That happens either "
                        "because they left this invoice out, or because your "
                        "own IMS action removed it, and GSTR-2B alone cannot "
                        "tell the two apart. Check IMS before contacting them"
                    ),
                    near_misses=misses,
                )
            )

    # Portal documents nobody claimed.
    for doc in portal:
        if doc.doc_id in claimed_portal:
            continue
        if doc.reverse_charge:
            category = ExceptionCategory.REVERSE_CHARGE
            risk = ZERO
            detail = (
                "reverse charge: you pay this tax yourself, and GSTR-2B does "
                "not record that payment, so it is not credit you can claim on "
                "the strength of this reconciliation"
            )
        elif doc.itc_eligibility is ItcEligibility.INELIGIBLE_DECLARED:
            category = ExceptionCategory.INELIGIBLE_DECLARED
            risk = ZERO
            detail = (
                "the portal marked this credit unavailable"
                + (
                    f" (reason {doc.ineligibility_reason})"
                    if doc.ineligibility_reason
                    else ", without stating a reason"
                )
                + ", so it is not at risk - it was never claimable"
            )
        elif doc.itc_eligibility is ItcEligibility.UNKNOWN:
            category = ExceptionCategory.ELIGIBILITY_UNKNOWN
            risk = ZERO
            detail = (
                "in GSTR-2B but not in the books, and the export did not say "
                f"whether the credit is available ({doc.eligibility_basis})"
            )
        else:
            category = ExceptionCategory.MISSING_IN_BOOKS
            risk = ZERO
            detail = (
                "in GSTR-2B but not in your register. Either the purchase was "
                "never recorded, in which case the credit is going unclaimed, "
                "or it was recorded so differently that no tier could pair them"
            )
        rows.append(
            ExceptionRow(
                document=doc,
                category=category,
                itc_at_risk=risk,
                explanation=detail,
            )
        )

    for doc in held:
        rows.append(
            ExceptionRow(
                document=doc,
                category=ExceptionCategory.HELD_FOR_USER,
                itc_at_risk=ZERO,
                explanation=(
                    "excluded before matching because its amendment chain "
                    "could not be ordered. Not counted in any figure until you "
                    "confirm which version is final"
                ),
            )
        )
    return rows
