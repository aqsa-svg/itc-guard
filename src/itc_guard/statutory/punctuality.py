"""Punctuality scoring for supplier filings.

Two rules keep this module from producing confidently wrong output, and both
are enforced structurally rather than left to caller discipline.

**Lateness is only ever derived from an observed filing.** An absent period
produces no verdict at all. GSTR-2B only shows suppliers who invoiced us, so an
absence may mean the supplier did not file, or merely that they had no sales to
us that month. Since the two are indistinguishable, absence is never scored.

**A QRMP filer is never penalised for skipping IFF.** IFF is optional, so a
filing in month 1 or 2 of a quarter for a quarterly filer is recorded as
NOT_ASSESSED_IFF_OPTIONAL and excluded from the score. Only the quarter-end
GSTR-1 is a punctuality signal for a QRMP supplier.

Every verdict names the rule applied and the due date used.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from enum import Enum

from .cadence import (
    CadenceDetector,
    CadenceTimeline,
    CadenceVerdict,
    FilingObservation,
)
from .calendar import DueDateCalendar
from .forms import Cadence, Form
from .periods import ReturnPeriod


class PunctualityOutcome(str, Enum):
    ON_TIME = "on_time"
    LATE = "late"
    NOT_ASSESSED_IFF_OPTIONAL = "not_assessed_iff_optional"
    NOT_ASSESSED_UNKNOWN_CADENCE = "not_assessed_unknown_cadence"
    NOT_ASSESSED_NO_FILING_DATE = "not_assessed_no_filing_date"

    #: Past the monthly due date, but the supplier may be a QRMP filer for whom
    #: this month carried only the optional IFF and no deadline at all. Honest
    #: undecidable state; excluded from scoring, surfaced to the user as such.
    LATE_IF_MONTHLY = "late_if_monthly"

    @property
    def is_assessed(self) -> bool:
        return self in (PunctualityOutcome.ON_TIME, PunctualityOutcome.LATE)


@dataclass(frozen=True)
class PunctualityVerdict:
    """One supplier-period punctuality call, with its full reasoning."""

    supplier_gstin: str
    return_period: ReturnPeriod
    outcome: PunctualityOutcome
    explanation: str
    cadence: Cadence
    form: Form | None = None
    due_date: date | None = None
    filing_date: date | None = None
    days_beyond_due: int | None = None
    grace_days: int = 0
    days_late: int = 0
    due_date_rule: str = ""

    @property
    def counts_toward_score(self) -> bool:
        return self.outcome.is_assessed


@dataclass(frozen=True)
class SupplierPunctuality:
    """Aggregate punctuality for one supplier.

    The components are kept separate rather than collapsed into a single
    opaque number, so the reliability score can show its working.
    """

    supplier_gstin: str
    verdicts: tuple[PunctualityVerdict, ...]
    cadence_timeline: CadenceTimeline

    @property
    def assessed(self) -> tuple[PunctualityVerdict, ...]:
        return tuple(v for v in self.verdicts if v.counts_toward_score)

    @property
    def excluded(self) -> tuple[PunctualityVerdict, ...]:
        return tuple(v for v in self.verdicts if not v.counts_toward_score)

    @property
    def late_count(self) -> int:
        return sum(
            1 for v in self.assessed if v.outcome is PunctualityOutcome.LATE
        )

    @property
    def on_time_rate(self) -> float | None:
        """Share of assessed filings that were on time, or None if unscored."""
        assessed = self.assessed
        if not assessed:
            return None
        on_time = len(assessed) - self.late_count
        return on_time / len(assessed)

    @property
    def worst_delay_days(self) -> int:
        return max((v.days_late for v in self.assessed), default=0)

    @property
    def summary(self) -> str:
        assessed = self.assessed
        if not assessed:
            reasons = {v.outcome.value for v in self.excluded}
            return (
                f"punctuality not scored for {self.supplier_gstin}: no "
                f"assessable filings ({', '.join(sorted(reasons)) or 'none'})"
            )
        rate = self.on_time_rate or 0.0
        return (
            f"{len(assessed) - self.late_count}/{len(assessed)} filings on "
            f"time ({rate:.0%}); {len(self.excluded)} excluded from scoring; "
            f"worst delay {self.worst_delay_days} day(s)"
        )


class PunctualityAssessor:
    """Turns observed filings into punctuality verdicts."""

    def __init__(
        self,
        calendar: DueDateCalendar | None = None,
        detector: CadenceDetector | None = None,
    ) -> None:
        self.calendar = calendar or DueDateCalendar()
        self.detector = detector or CadenceDetector()

    def assess_supplier(
        self,
        observations: Iterable[FilingObservation],
        state_code: str | None = None,
    ) -> SupplierPunctuality:
        """Assess every *observed* filing for one supplier."""
        observed = list(observations)
        timeline = self.detector.detect(observed)

        seen: set[ReturnPeriod] = set()
        unique: list[FilingObservation] = []
        for obs in sorted(
            observed, key=lambda o: (o.return_period, o.filing_date or date.max)
        ):
            if obs.return_period in seen:
                continue
            seen.add(obs.return_period)
            unique.append(obs)

        gstin = unique[0].supplier_gstin if unique else ""
        code = state_code or (gstin[:2] if len(gstin) >= 2 else None)

        verdicts = tuple(
            self.assess_one(
                obs, timeline.for_period(obs.return_period), state_code=code
            )
            for obs in unique
        )
        return SupplierPunctuality(
            supplier_gstin=gstin,
            verdicts=verdicts,
            cadence_timeline=timeline,
        )

    def assess_one(
        self,
        observation: FilingObservation,
        cadence_verdict: CadenceVerdict,
        state_code: str | None = None,
    ) -> PunctualityVerdict:
        """Assess a single observed filing against its statutory due date."""
        period = observation.return_period
        cadence = cadence_verdict.cadence

        # Cadence unknown - scoring against either due date could be wrong by
        # ~60 days, so the filing is excluded and the reason recorded.
        if cadence is Cadence.UNKNOWN:
            return PunctualityVerdict(
                supplier_gstin=observation.supplier_gstin,
                return_period=period,
                outcome=PunctualityOutcome.NOT_ASSESSED_UNKNOWN_CADENCE,
                explanation=(
                    f"punctuality not assessed for {period.label}: "
                    f"{cadence_verdict.reason}"
                ),
                cadence=cadence,
            )

        resolution = self.calendar.resolve(
            period, cadence, state_code=state_code
        )

        # IFF is optional. A QRMP filer who files it late, or not at all, has
        # broken no deadline - never let this reach the score.
        if resolution.is_optional:
            return PunctualityVerdict(
                supplier_gstin=observation.supplier_gstin,
                return_period=period,
                outcome=PunctualityOutcome.NOT_ASSESSED_IFF_OPTIONAL,
                explanation=(
                    f"{period.label} is month {period.position_in_quarter} of "
                    f"{period.quarter_label} for a QRMP filer, covered by the "
                    "optional IFF; not a punctuality signal, so it is excluded "
                    "from scoring"
                ),
                cadence=cadence,
                form=resolution.form,
                due_date=resolution.due_date,
                filing_date=observation.filing_date,
                due_date_rule=resolution.rule,
            )

        if observation.filing_date is None:
            return PunctualityVerdict(
                supplier_gstin=observation.supplier_gstin,
                return_period=period,
                outcome=PunctualityOutcome.NOT_ASSESSED_NO_FILING_DATE,
                explanation=(
                    f"{resolution.explanation}, but the supplier filing date "
                    "(supfildt) is absent from the source data, so lateness "
                    "cannot be determined"
                ),
                cadence=cadence,
                form=resolution.form,
                due_date=resolution.due_date,
                due_date_rule=resolution.rule,
            )

        grace = cadence_verdict.grace_days
        beyond = (observation.filing_date - resolution.due_date).days
        days_late = max(0, beyond - grace)
        outcome = (
            PunctualityOutcome.LATE if days_late > 0
            else PunctualityOutcome.ON_TIME
        )

        filed = observation.filing_date.strftime("%d %b %Y")

        # Undecidable case: the cadence history is mixed, so this
        # non-quarter-end month is either a late monthly GSTR-1 or an optional
        # IFF with no deadline. Say so rather than picking the accusing reading.
        if (
            outcome is PunctualityOutcome.LATE
            and cadence_verdict.iff_ambiguous
            and not period.is_quarter_end
        ):
            return PunctualityVerdict(
                supplier_gstin=observation.supplier_gstin,
                return_period=period,
                outcome=PunctualityOutcome.LATE_IF_MONTHLY,
                explanation=(
                    f"{resolution.explanation}; filed {filed}, {days_late} "
                    "day(s) beyond that date. Whether any deadline was missed "
                    f"cannot be determined: {period.label} is month "
                    f"{period.position_in_quarter} of {period.quarter_label}, "
                    "so a QRMP filer would have had only the optional IFF "
                    "here. Excluded from the punctuality score"
                ),
                cadence=cadence,
                form=resolution.form,
                due_date=resolution.due_date,
                filing_date=observation.filing_date,
                days_beyond_due=beyond,
                grace_days=grace,
                days_late=0,
                due_date_rule=resolution.rule,
            )

        if outcome is PunctualityOutcome.LATE:
            tail = f"filed {filed}, {days_late} day(s) late"
            if grace:
                tail += f" after a {grace}-day cadence-ambiguity grace"
        elif beyond > 0:
            tail = (
                f"filed {filed}, {beyond} day(s) past the due date but within "
                f"the {grace}-day cadence-ambiguity grace, so treated as on time"
            )
        elif beyond == 0:
            tail = f"filed {filed}, on the due date"
        else:
            tail = f"filed {filed}, {-beyond} day(s) early"

        return PunctualityVerdict(
            supplier_gstin=observation.supplier_gstin,
            return_period=period,
            outcome=outcome,
            explanation=f"{resolution.explanation}; {tail}",
            cadence=cadence,
            form=resolution.form,
            due_date=resolution.due_date,
            filing_date=observation.filing_date,
            days_beyond_due=beyond,
            grace_days=grace,
            days_late=days_late,
            due_date_rule=resolution.rule,
        )
