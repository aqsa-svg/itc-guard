"""One row per supplier: the money, the matching, and the filing record.

The reconciliation says what is at risk. The statutory module says whether the
supplier is habitually late. Neither is much use alone. A supplier holding
three lakh of unmatched credit who has filed on time every month is a
bookkeeping problem; the same amount behind a supplier who has been late four
quarters running is a commercial one, and the conversation is different.

Two rules the rest of the codebase already lives by apply here.

The punctuality score is never invented. A supplier whose cadence cannot be
established has no score, and that is shown as "not scored" with the reason,
never as a middling number that looks like a measurement.

Only *observed* filings are assessed. A period in which a supplier filed
nothing produces no verdict at all - absence is not a late filing, and
counting it as one would rank an unseen supplier below a genuinely bad one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from ..matching.engine import ExceptionCategory, ReconciliationResult
from ..models import CanonicalDoc
from ..normalize.identifiers import normalise_supplier_name, read_gstin
from .identity import fold_name_groups, supplier_identity
from ..statutory import (
    Cadence,
    FilingObservation,
    InvalidReturnPeriod,
    PunctualityAssessor,
    ReturnPeriod,
    SupplierPunctuality,
)

ZERO = Decimal("0.00")


@dataclass
class SupplierProfile:
    """Everything known about one supplier, from both halves of the tool."""

    identity: str
    name: str
    gstins: set = field(default_factory=set)
    invalid_gstins: set = field(default_factory=set)

    matched_count: int = 0
    matched_tax: Decimal = ZERO
    exception_count: int = 0
    itc_at_risk: Decimal = ZERO
    categories: dict = field(default_factory=dict)

    punctuality: SupplierPunctuality | None = None
    cadence: Cadence = Cadence.UNKNOWN

    name_cores: set = field(default_factory=set)
    #: Set when a name matched more than one PAN, so the fold was declined.
    merge_declined: str = ""

    def absorb(self, other: "SupplierProfile") -> None:
        self.gstins |= other.gstins
        self.invalid_gstins |= other.invalid_gstins
        self.name_cores |= other.name_cores
        self.matched_count += other.matched_count
        self.matched_tax += other.matched_tax
        self.exception_count += other.exception_count
        self.itc_at_risk += other.itc_at_risk
        for category, count in other.categories.items():
            self.categories[category] = self.categories.get(category, 0) + count
        # The filing record belongs to a GSTIN, and the rows being absorbed had
        # none usable. Whatever this group already knows stands.

    @property
    def document_count(self) -> int:
        return self.matched_count + self.exception_count

    @property
    def match_rate(self) -> float | None:
        if not self.document_count:
            return None
        return self.matched_count / self.document_count

    @property
    def on_time_rate(self) -> float | None:
        return self.punctuality.on_time_rate if self.punctuality else None

    @property
    def is_scored(self) -> bool:
        return self.on_time_rate is not None

    @property
    def filing_summary(self) -> str:
        """What the filing record says, or plainly that it says nothing."""
        if self.punctuality is None:
            return (
                "no filings observed for this supplier in the loaded exports, "
                "so their punctuality is unknown"
            )
        return self.punctuality.summary

    @property
    def filings_observed(self) -> int:
        """Distinct periods this supplier was seen to file for."""
        return len(self.punctuality.verdicts) if self.punctuality else 0

    @property
    def reliability(self) -> str:
        """A short label, only where the evidence supports one.

        It describes punctuality *of the filings we can see*, and says so. A
        supplier who filed twice, both on time, is not thereby reliable - and
        a bare "files on time" beside a large at-risk figure would read as a
        clean bill of health the data does not support. Whether they filed at
        all for the other periods is the at-risk column's story, not this one.
        """
        rate = self.on_time_rate
        if rate is None:
            return "not scored"
        assessed = len(self.punctuality.assessed)
        late = self.punctuality.late_count
        if rate >= 0.95:
            return f"on time in all {assessed} filing(s) seen"
        if rate >= 0.75:
            return f"late in {late} of {assessed} filing(s) seen"
        return f"often late - {late} of {assessed} filing(s) seen"

    def identifiers(self) -> str:
        parts = sorted(self.gstins) + [
            f"{g} (not valid)" for g in sorted(self.invalid_gstins)
        ]
        return ", ".join(parts) or "no valid GSTIN in the register"


def build_profiles(
    result: ReconciliationResult,
    portal: "list[CanonicalDoc]",
    assessor: PunctualityAssessor | None = None,
) -> "list[SupplierProfile]":
    """One profile per supplier, ranked by credit at risk.

    Grouping follows the action list: PAN first, so a mistyped check digit and
    a second registration of the same business stay together.
    """
    profiles: dict[str, SupplierProfile] = {}
    keyed_by_pan: set[str] = set()

    def profile_for(doc: CanonicalDoc) -> SupplierProfile:
        identity, is_pan = supplier_identity(doc)
        entry = profiles.get(identity)
        if entry is None:
            entry = SupplierProfile(
                identity=identity, name=doc.supplier_name or identity
            )
            profiles[identity] = entry
            if is_pan:
                keyed_by_pan.add(identity)
        core = normalise_supplier_name(doc.supplier_name).core
        if core:
            entry.name_cores.add(core)
        reading = read_gstin(doc.supplier_gstin)
        if reading.is_usable:
            entry.gstins.add(reading.normalised)
            if doc.supplier_name:
                entry.name = doc.supplier_name
        elif doc.supplier_gstin:
            entry.invalid_gstins.add(reading.normalised or doc.supplier_gstin)
        return entry

    for match in result.matches:
        # Identify by the portal side: it carries the GSTIN the portal holds,
        # which is the one the filing record is keyed on.
        entry = profile_for(match.portal)
        entry.matched_count += 1
        entry.matched_tax += match.portal.amounts.total_tax

    for row in result.exceptions:
        if row.match is not None and row.category is not (
            ExceptionCategory.TAX_MISMATCH
        ):
            continue
        entry = profile_for(row.document)
        if row.match is None:
            entry.exception_count += 1
        entry.itc_at_risk += row.itc_at_risk if row.category.is_itc_at_risk else ZERO
        entry.categories[row.category] = entry.categories.get(row.category, 0) + 1

    # Fold before assessing: the filing record is keyed on the supplier, and
    # a group that is about to be absorbed must not be assessed separately.
    fold_name_groups(profiles, keyed_by_pan)
    _attach_filing_record(profiles, portal, assessor or PunctualityAssessor())

    return sorted(
        profiles.values(), key=lambda p: (-p.itc_at_risk, -p.document_count, p.name)
    )


def _attach_filing_record(
    profiles: "dict[str, SupplierProfile]",
    portal: "list[CanonicalDoc]",
    assessor: PunctualityAssessor,
) -> None:
    """Assess each supplier's observed filings, and only those."""
    observations: dict[str, dict] = {}
    for doc in portal:
        if doc.supplier_filing_date is None or not doc.supplier_filing_period:
            continue
        try:
            period = ReturnPeriod.parse(doc.supplier_filing_period)
        except InvalidReturnPeriod:
            continue
        identity, _ = supplier_identity(doc)
        # One filing per supplier-period: a supplier block repeats supprd and
        # supfildt across every invoice it carries.
        observations.setdefault(identity, {})[period] = FilingObservation(
            supplier_gstin=doc.supplier_gstin.upper(),
            return_period=period,
            filing_date=doc.supplier_filing_date,
        )

    for identity, seen in observations.items():
        entry = profiles.get(identity)
        if entry is None:
            continue
        entry.punctuality = assessor.assess_supplier(list(seen.values()))
        latest = max(seen)
        entry.cadence = entry.punctuality.cadence_timeline.for_period(latest).cadence
