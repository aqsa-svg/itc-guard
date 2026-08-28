"""The canonical document both sides of the reconciliation parse into.

A return period is deliberately *not* a container here. A document records
which 2B period it surfaced in, but documents live in one flat collection so
that supersession, which routinely reaches back across periods, is ordinary
lookup rather than a special case.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Literal

from .enums import AmendmentState, DocSection, DocType, ItcEligibility

ZERO = Decimal("0.00")

_WHITESPACE = re.compile(r"\s+")


def normalise_document_number(raw: str | None) -> str:
    """Light normalisation for identity *within* one supplier's own filings.

    Supersession links a supplier's amendment to a document that same supplier
    filed earlier, so only clerical variation needs absorbing: case and
    whitespace. Aggressive normalisation belongs in Tier 3, where two different
    parties describe the same invoice.
    """
    if raw is None:
        return ""
    return _WHITESPACE.sub("", str(raw)).upper()


@dataclass(frozen=True)
class TaxAmounts:
    """Tax on a document. Decimal throughout; float would drift the totals."""

    taxable_value: Decimal = ZERO
    igst: Decimal = ZERO
    cgst: Decimal = ZERO
    sgst: Decimal = ZERO
    cess: Decimal = ZERO

    @property
    def total_tax(self) -> Decimal:
        return self.igst + self.cgst + self.sgst + self.cess

    @property
    def document_value(self) -> Decimal:
        return self.taxable_value + self.total_tax

    def scaled(self, sign: int) -> "TaxAmounts":
        return TaxAmounts(
            taxable_value=self.taxable_value * sign,
            igst=self.igst * sign,
            cgst=self.cgst * sign,
            sgst=self.sgst * sign,
            cess=self.cess * sign,
        )

    def __add__(self, other: "TaxAmounts") -> "TaxAmounts":
        return TaxAmounts(
            taxable_value=self.taxable_value + other.taxable_value,
            igst=self.igst + other.igst,
            cgst=self.cgst + other.cgst,
            sgst=self.sgst + other.sgst,
            cess=self.cess + other.cess,
        )

    @classmethod
    def sum(cls, items: "list[TaxAmounts]") -> "TaxAmounts":
        total = cls()
        for item in items:
            total = total + item
        return total


@dataclass(frozen=True)
class Provenance:
    """Where a document came from, precisely enough to audit a rupee figure."""

    file_name: str
    file_sha256: str
    #: e.g. "data.docdata.b2ba[2].inv[0]" - the exact node in the export.
    json_path: str = ""
    #: The 2B this was read from, which is not necessarily the document period.
    return_period: str = ""
    #: Original spreadsheet rows, for the books side. A list, because an
    #: invoice-level document may roll up several register lines.
    source_row_numbers: tuple[int, ...] = ()
    sheet_name: str | None = None
    #: Which field name actually supplied each value, where the export could
    #: plausibly use more than one. Recorded so a schema surprise is visible
    #: rather than silently absorbed.
    field_aliases: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DocumentKey:
    """Identity used to link an amendment to what it amends."""

    supplier_gstin: str
    document_number: str
    doc_type: DocType
    document_date: date | None = None

    def without_date(self) -> "DocumentKey":
        return DocumentKey(
            supplier_gstin=self.supplier_gstin,
            document_number=self.document_number,
            doc_type=self.doc_type,
            document_date=None,
        )

    def __str__(self) -> str:
        stamp = self.document_date.isoformat() if self.document_date else "no-date"
        return f"{self.supplier_gstin}|{self.document_number}|{self.doc_type.value}|{stamp}"


@dataclass(frozen=True)
class CanonicalDoc:
    """One invoice, credit note, debit note or amendment, from either side."""

    doc_id: str
    side: Literal["portal", "books"]
    section: DocSection
    doc_type: DocType

    supplier_gstin: str
    supplier_name: str = ""

    document_number: str = ""
    document_date: date | None = None
    #: Set when the source date could not be resolved between DD/MM and MM/DD.
    date_ambiguous: bool = False
    date_note: str = ""

    amounts: TaxAmounts = field(default_factory=TaxAmounts)

    # -- ITC eligibility -------------------------------------------------
    # Eligibility is a separate axis from direction. DocType.itc_sign says
    # which way a document moves the total; these say whether it may be
    # counted at all. GSTR-2B splits its own statement into "ITC Available"
    # and "ITC Not Available" for exactly this reason: blocked credits under
    # s.17(5), place-of-supply mismatches, time-barred invoices.
    #
    # Neither field is derived from the other. A document can be ineligible
    # with no reason given, and a reason present never implies ineligibility.
    itc_eligibility: ItcEligibility = ItcEligibility.ELIGIBLE
    #: The portal's rsn code, carried through verbatim. Never inferred.
    #
    # TODO(time-barred-itc): one rsn value means the claim window has closed.
    # That credit is not "at risk" - it is already lost, and the user action is
    # different: there is nobody to chase, only a write-off to record and a
    # process to fix. Folding it into "at risk" tells the user to chase a
    # supplier who can no longer help them. Needs its own state, and its own
    # line in the report, before the analytics layer ships.
    ineligibility_reason: str | None = None
    #: Where itc_eligible came from, so a defaulted value is never mistaken
    #: for a statement the portal actually made.
    eligibility_basis: str = ""
    reverse_charge: bool = False

    #: The 2B period this surfaced in. Not the same as the document's own date.
    return_period: str = ""
    supplier_filing_period: str | None = None
    supplier_filing_date: date | None = None

    #: Identity of the document this one amends, for b2ba and cdnra records.
    amends_number: str | None = None
    amends_date: date | None = None

    provenance: Provenance | None = None

    # -- identity --------------------------------------------------------

    @property
    def key(self) -> DocumentKey:
        return DocumentKey(
            supplier_gstin=self.supplier_gstin,
            document_number=normalise_document_number(self.document_number),
            doc_type=self.doc_type,
            document_date=self.document_date,
        )

    @property
    def amends_key(self) -> DocumentKey | None:
        """Identity of the amended document, or None if this is not an amendment."""
        if not self.section.is_amendment or self.amends_number is None:
            return None
        return DocumentKey(
            supplier_gstin=self.supplier_gstin,
            document_number=normalise_document_number(self.amends_number),
            doc_type=self.doc_type,
            document_date=self.amends_date,
        )

    # -- ITC arithmetic --------------------------------------------------

    @property
    def itc_sign(self) -> int:
        """Delegates to DocType so the convention is defined in exactly one place."""
        return self.doc_type.itc_sign

    @property
    def signed_amounts(self) -> TaxAmounts:
        """Amounts with the credit/debit sign applied."""
        return self.amounts.scaled(self.itc_sign)

    @property
    def itc_eligible(self) -> bool:
        """True only for a positive statement of eligibility from the portal.

        Deliberately not a three-way collapse: UNKNOWN reads False here, but
        callers reporting figures must use the buckets below rather than this,
        so an unknown is never presented as a declared refusal.
        """
        return self.itc_eligibility is ItcEligibility.ELIGIBLE

    @property
    def counts_toward_headline(self) -> bool:
        """Whether this document belongs in the eligible-ITC headline.

        Reverse charge is a further axis: the recipient pays that tax
        themselves, so it is neither eligible supplier credit nor a blocked
        one, and it gets its own bucket.
        """
        return self.itc_eligibility.counts_toward_headline and not self.reverse_charge

    @property
    def signed_total_tax(self) -> Decimal:
        """Total tax with direction applied, ignoring eligibility entirely."""
        return self.amounts.total_tax * self.itc_sign

    @property
    def eligible_itc(self) -> Decimal:
        """Signed ITC on the *eligible* basis. Zero for anything else.

        This is the only figure the headline may use. A credit note
        contributes a negative amount, reducing the total.
        """
        return self.signed_total_tax if self.counts_toward_headline else ZERO

    def _bucket(self, state: ItcEligibility) -> Decimal:
        if self.reverse_charge or self.itc_eligibility is not state:
            return ZERO
        return self.signed_total_tax

    @property
    def ineligible_declared_itc(self) -> Decimal:
        """Signed tax the portal actively marked unavailable."""
        return self._bucket(ItcEligibility.INELIGIBLE_DECLARED)

    @property
    def eligibility_unknown_itc(self) -> Decimal:
        """Signed tax whose eligibility the export never stated.

        Never added to ineligible_declared_itc. The two mean different things
        and call for different action: one is a refusal, the other is a gap.
        """
        return self._bucket(ItcEligibility.UNKNOWN)

    @property
    def reverse_charge_itc(self) -> Decimal:
        """Signed tax on reverse-charge documents. Its own caveated bucket."""
        return self.signed_total_tax if self.reverse_charge else ZERO

    def describe(self) -> str:
        stamp = (
            self.document_date.strftime("%d %b %Y")
            if self.document_date
            else "date unresolved"
        )
        return (
            f"{self.doc_type.value.replace('_', ' ')} {self.document_number} "
            f"dated {stamp} from {self.supplier_gstin} "
            f"({self.section.value} in 2B {self.return_period})"
        )


@dataclass(frozen=True)
class ResolvedDoc:
    """A document paired with its amendment state after supersession."""

    document: CanonicalDoc
    state: AmendmentState
    explanation: str
    #: Amendment chain this belongs to, newest last. Empty when never amended.
    chain: tuple[str, ...] = ()

    @property
    def goes_to_matching(self) -> bool:
        return self.state.goes_to_matching

    @property
    def eligible_itc(self) -> Decimal:
        """Zero unless this document is the one matching will actually use."""
        return self.document.eligible_itc if self.goes_to_matching else ZERO
