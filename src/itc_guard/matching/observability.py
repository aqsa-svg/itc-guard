"""How far the loaded GSTR-2B data can actually see.

"Absent from GSTR-2B" only means "the supplier has not filed" if the 2B that
would have carried the invoice has been generated *and* loaded. Otherwise
absence is silence.

An invoice from June reaches a 2B only after the supplier's return for June is
due and the next generation run has taken place. For a monthly filer that is
quick. For a QRMP filer the return is not due until after the quarter ends, so
a June invoice from a quarterly filer need not appear in any 2B until the June
one - and an April invoice from that same filer will not appear before then
either, unless they chose to use the optional IFF.

So the last few periods of any reconciliation are partly blind, and the newest
invoices are exactly the ones a business is most anxious about. Reporting them
as unfiled would send someone to chase a supplier whose deadline has not
arrived. This module says when we are entitled to draw the conclusion, and the
statutory dates behind it all come from the calendar module.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..models import CanonicalDoc
from ..statutory import (
    Cadence,
    CadenceDetector,
    DueDateCalendar,
    FilingObservation,
    InvalidReturnPeriod,
    ReturnPeriod,
)


@dataclass(frozen=True)
class Verdict:
    """Whether absence from the loaded 2Bs is evidence of anything."""

    conclusive: bool
    cadence: Cadence
    earliest_2b: ReturnPeriod | None
    explanation: str


@dataclass
class ObservationWindow:
    """The 2B periods loaded, and each supplier's filing cadence within them."""

    horizon: ReturnPeriod | None = None
    earliest: ReturnPeriod | None = None
    cadences: dict = field(default_factory=dict)
    calendar: DueDateCalendar = field(default_factory=DueDateCalendar)

    @classmethod
    def from_portal(
        cls,
        portal: "list[CanonicalDoc]",
        calendar: DueDateCalendar | None = None,
    ) -> "ObservationWindow":
        """Derive the window from the exports themselves.

        The cadence is read from what each supplier actually did, never
        assumed. A supplier we have not seen file stays UNKNOWN, and the
        calendar then holds absence to the latest deadline they could be
        working to.
        """
        periods: list[ReturnPeriod] = []
        observations: dict[str, list[FilingObservation]] = {}
        for doc in portal:
            period = _period(doc.return_period)
            if period is not None:
                periods.append(period)
            filing = _period(doc.supplier_filing_period)
            if filing is None or doc.supplier_filing_date is None:
                continue
            observations.setdefault(doc.supplier_gstin.upper(), []).append(
                FilingObservation(
                    supplier_gstin=doc.supplier_gstin.upper(),
                    return_period=filing,
                    filing_date=doc.supplier_filing_date,
                )
            )

        detector = CadenceDetector()
        cadences = {
            gstin: detector.detect(seen) for gstin, seen in observations.items()
        }
        return cls(
            horizon=max(periods) if periods else None,
            earliest=min(periods) if periods else None,
            cadences=cadences,
            calendar=calendar or DueDateCalendar(),
        )

    def cadence_for(self, gstin: str, period: ReturnPeriod) -> Cadence:
        timeline = self.cadences.get(gstin.upper())
        if timeline is None:
            return Cadence.UNKNOWN
        # for_period always answers, with an explicit UNKNOWN when it has
        # nothing to go on.
        return timeline.for_period(period).cadence

    def assess(self, gstin: str, invoice_period: ReturnPeriod) -> Verdict:
        """Can absence from the loaded 2Bs be read as failure to file?"""
        if self.horizon is None:
            return Verdict(
                conclusive=False,
                cadence=Cadence.UNKNOWN,
                earliest_2b=None,
                explanation="no GSTR-2B was loaded, so nothing can be concluded",
            )

        cadence = self.cadence_for(gstin, invoice_period)
        earliest = self.calendar.latest_possible_first_2b(invoice_period, cadence)
        if earliest <= self.horizon:
            return Verdict(
                conclusive=True,
                cadence=cadence,
                earliest_2b=earliest,
                explanation=(
                    f"the {earliest.label} GSTR-2B would have carried it and "
                    "has been loaded"
                ),
            )

        if cadence is Cadence.UNKNOWN:
            basis = (
                "this supplier's filing cadence could not be established from "
                "the data, so the later quarterly deadline has to be assumed"
            )
        else:
            basis = f"this supplier files {cadence.value}"
        return Verdict(
            conclusive=False,
            cadence=cadence,
            earliest_2b=earliest,
            explanation=(
                f"{basis}, so an invoice from {invoice_period.label} need not "
                f"appear before the {earliest.label} GSTR-2B. The latest one "
                f"loaded is {self.horizon.label}, so its absence is not "
                "evidence of anything"
            ),
        )


def _period(raw: str | None) -> ReturnPeriod | None:
    if not raw:
        return None
    try:
        return ReturnPeriod.parse(raw)
    except InvalidReturnPeriod:
        return None
