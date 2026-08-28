"""Document classifications shared by the parser, the resolver and the matcher."""

from __future__ import annotations

from enum import Enum


class DocSection(str, Enum):
    """The GSTR-2B section a document was read from."""

    B2B = "b2b"
    B2BA = "b2ba"
    CDNR = "cdnr"
    CDNRA = "cdnra"
    ISD = "isd"
    IMPG = "impg"
    IMPGSEZ = "impgsez"

    @property
    def is_amendment(self) -> bool:
        return self in (DocSection.B2BA, DocSection.CDNRA)

    @property
    def amends_section(self) -> "DocSection | None":
        """The section holding the documents this section amends."""
        return {
            DocSection.B2BA: DocSection.B2B,
            DocSection.CDNRA: DocSection.CDNR,
        }.get(self)

    @property
    def uses_note_shape(self) -> bool:
        """True where entries live under nt[] with ntnum/ntdt, not inv[]/inum."""
        return self in (DocSection.CDNR, DocSection.CDNRA)


class DocType(str, Enum):
    """What the document does to input tax credit.

    The sign convention lives here and nowhere else. A credit note reduces
    claimable ITC; a debit note increases it. Anything that needs a sign asks
    ``itc_sign`` rather than deciding for itself, so a flip cannot creep in.
    """

    INVOICE = "invoice"
    CREDIT_NOTE = "credit_note"
    DEBIT_NOTE = "debit_note"

    @property
    def itc_sign(self) -> int:
        return -1 if self is DocType.CREDIT_NOTE else 1

    @property
    def reduces_itc(self) -> bool:
        return self.itc_sign < 0

    @property
    def noun(self) -> str:
        """What to call it when writing to a person."""
        return {
            DocType.INVOICE: "invoice",
            DocType.CREDIT_NOTE: "credit note",
            DocType.DEBIT_NOTE: "debit note",
        }[self]

    @classmethod
    def from_note_type(cls, raw: str | None) -> "DocType":
        """Map the cdnr/cdnra ``typ`` field: C is credit, D is debit."""
        code = (raw or "").strip().upper()
        if code.startswith("C"):
            return cls.CREDIT_NOTE
        if code.startswith("D"):
            return cls.DEBIT_NOTE
        raise ValueError(
            f"unrecognised credit/debit note type {raw!r}; expected C or D"
        )


class ItcEligibility(str, Enum):
    """Whether the portal said this document's credit may be claimed.

    Three states, not two. Collapsing an absent itcavl into "ineligible" would
    mean that if a real export spells the field differently and every alias
    misses it, every document silently becomes ineligible and the headline
    figure falls to near zero with nothing on screen to say why. The guess has
    to stay visible.
    """

    #: itcavl = Y. Counts toward the headline.
    ELIGIBLE = "eligible"

    #: itcavl = N. The portal actively said no, usually with an rsn code.
    INELIGIBLE_DECLARED = "ineligible_declared"

    #: The field was not found in the export at all. Excluded from the
    #: headline exactly as ineligible is, but reported on its own line and
    #: never merged into ineligible_declared.
    UNKNOWN = "eligibility_unknown"

    @property
    def counts_toward_headline(self) -> bool:
        return self is ItcEligibility.ELIGIBLE

    @property
    def label(self) -> str:
        return {
            ItcEligibility.ELIGIBLE: "eligible",
            ItcEligibility.INELIGIBLE_DECLARED: "ineligible (declared by portal)",
            ItcEligibility.UNKNOWN: "eligibility unknown (field absent)",
        }[self]


class AmendmentState(str, Enum):
    """Where a document sits in an amendment chain."""

    #: Never amended. Goes to matching as-is.
    NOT_AMENDED = "not_amended"

    #: An original that a later amendment replaced. Excluded from matching,
    #: kept visible so the chain can be audited.
    SUPERSEDED = "superseded"

    #: An amendment that a still-later amendment replaced.
    SUPERSEDED_AMENDMENT = "superseded_amendment"

    #: The winning amendment. Carries the values matching should use.
    EFFECTIVE_AMENDMENT = "effective_amendment"

    #: An amendment whose original is not in the loaded periods. Real tax, real
    #: document, but we cannot see what it changed. Never dropped, and never
    #: turned into a phantom original.
    ORPHAN_AMENDMENT = "orphan_amendment"

    #: Two or more amendments in one chain share a filing date and period, so
    #: which one supersedes the other cannot be established. supfildt is a date,
    #: not a timestamp, and a supplier may amend the same document twice in one
    #: GSTR-1. Picking either would be arbitrary, so the whole chain is held
    #: back from matching and surfaced for the user to resolve.
    AMBIGUOUS_CHAIN_ORDER = "ambiguous_chain_order"

    #: A chain with more than one amendment where at least one carries no
    #: filing date. Ordering would have to invent one. Held back and surfaced,
    #: rather than sorted to the front or the back by default.
    AMENDMENT_FILING_DATE_MISSING = "amendment_filing_date_missing"

    @property
    def goes_to_matching(self) -> bool:
        return self in (
            AmendmentState.NOT_AMENDED,
            AmendmentState.EFFECTIVE_AMENDMENT,
            AmendmentState.ORPHAN_AMENDMENT,
        )

    @property
    def needs_user_resolution(self) -> bool:
        """States the user must settle before the figure can be trusted."""
        return self in (
            AmendmentState.AMBIGUOUS_CHAIN_ORDER,
            AmendmentState.AMENDMENT_FILING_DATE_MISSING,
        )
