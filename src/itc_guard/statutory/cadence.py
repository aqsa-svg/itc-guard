"""Cadence detection: is a supplier a monthly GSTR-1 filer or a QRMP filer?

Cadence is read from the per-supplier filing metadata that GSTR-2B carries
(``ctin``, ``supprd``, ``supfildt``) rather than inferred statistically from
invoice volume.

Two facts constrain how confident this can honestly be.

1. **IFF makes a QRMP filer look monthly.** A QRMP supplier who uses the
   Invoice Furnishing Facility in months 1 and 2 of a quarter produces
   ``supprd`` values for those months, exactly as a monthly filer does. From
   GSTR-2B alone the two are indistinguishable. The saving grace is that the
   two hypotheses differ by only two days of due date (11th vs 13th), so a
   MONTHLY verdict is issued at MEDIUM confidence with a two-day grace applied
   before any filing is called late. That makes the misclassification harmless
   rather than defamatory.

2. **Absence is not evidence of non-filing.** GSTR-2B shows only suppliers who
   invoiced *us*. A monthly filer who simply had no sales to us in August is
   missing from August, identical to a QRMP filer who skipped IFF. Gaps are
   therefore never used as a QRMP signal, and lateness is never inferred from
   an absent period - only from an observed filing.

Cadence is a property of ``(supplier, period)``, not of the supplier globally,
so detection runs over a trailing window of quarters and a supplier who switches
cadence mid-year gets different verdicts before and after the switch.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from enum import Enum

from .forms import Cadence
from .periods import ReturnPeriod

#: Quarters of history required before committing to a cadence.
MIN_QUARTERS_FOR_COMMITMENT = 2

#: Trailing window used so a mid-year cadence switch is picked up.
DETECTION_WINDOW_QUARTERS = 4

#: Days of slack applied when MONTHLY cannot be distinguished from QRMP+IFF.
#: The monthly due date is the 11th and the QRMP/IFF date the 13th, so two days
#: of grace guarantees we never call a QRMP filer late for filing on the 13th.
AMBIGUITY_GRACE_DAYS = 2


class CadenceConfidence(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    NONE = "none"


@dataclass(frozen=True)
class FilingObservation:
    """One supplier filing, as read from a GSTR-2B supplier block.

    ``filing_date`` is ``supfildt`` and may be absent; the observation still
    counts as evidence of cadence, it just cannot be scored for punctuality.
    """

    supplier_gstin: str
    return_period: ReturnPeriod
    filing_date: date | None = None
    supplier_name: str = ""
    source: str = ""


@dataclass(frozen=True)
class CadenceVerdict:
    """A cadence call, always accompanied by the reasoning behind it."""

    cadence: Cadence
    confidence: CadenceConfidence
    reason: str
    periods_observed: int
    quarters_observed: int
    grace_days: int = 0
    evidence: tuple[str, ...] = ()
    iff_ambiguous: bool = False
    """True when a non-quarter-end filing might be an optional IFF.

    Set on a mixed history, where quarter-end-only quarters sit alongside
    quarters containing other months. That shape is produced both by a QRMP
    filer who has started using IFF and by a supplier who has switched to
    monthly, and GSTR-2B cannot separate the two. Punctuality routes late
    non-quarter-end filings to an explicit undecidable outcome rather than
    calling a possibly-compliant supplier late.
    """

    @property
    def is_committed(self) -> bool:
        return self.cadence is not Cadence.UNKNOWN


@dataclass(frozen=True)
class CadenceTimeline:
    """Per-period cadence verdicts for one supplier."""

    supplier_gstin: str
    verdicts: dict[str, CadenceVerdict] = field(default_factory=dict)

    def for_period(self, period: ReturnPeriod | str) -> CadenceVerdict:
        """The verdict covering ``period``.

        An unobserved period yields an explicit UNKNOWN verdict carrying the
        reason, never a bare ``None``.
        """
        key = str(period)
        hit = self.verdicts.get(key)
        if hit is not None:
            return hit
        return CadenceVerdict(
            cadence=Cadence.UNKNOWN,
            confidence=CadenceConfidence.NONE,
            reason=(
                f"no filing observed for {key} from this supplier, so no "
                "cadence can be established for that period"
            ),
            periods_observed=len(self.verdicts),
            quarters_observed=0,
        )

    @property
    def cadences_seen(self) -> set[Cadence]:
        return {v.cadence for v in self.verdicts.values()}

    @property
    def switched(self) -> bool:
        """True when the supplier changed cadence across the observed window."""
        committed = {
            v.cadence for v in self.verdicts.values() if v.is_committed
        }
        return len(committed) > 1


def _quarter_index(period: ReturnPeriod) -> int:
    """Monotonic index over quarters, so windows are simple arithmetic."""
    end = period.quarter_end
    return end.year * 4 + (end.month // 3 - 1)


class CadenceDetector:
    """Derives filing cadence from observed ``supprd`` / ``supfildt`` values."""

    def __init__(
        self,
        window_quarters: int = DETECTION_WINDOW_QUARTERS,
        min_quarters: int = MIN_QUARTERS_FOR_COMMITMENT,
        grace_days: int = AMBIGUITY_GRACE_DAYS,
    ) -> None:
        self.window_quarters = window_quarters
        self.min_quarters = min_quarters
        self.grace_days = grace_days

    # -- public API ------------------------------------------------------

    def detect(
        self, observations: Iterable[FilingObservation]
    ) -> CadenceTimeline:
        """Build a per-period cadence timeline for a single supplier."""
        deduped = self._dedupe(observations)
        if not deduped:
            return CadenceTimeline(supplier_gstin="", verdicts={})

        gstin = next(iter(deduped.values())).supplier_gstin
        periods = sorted(deduped)

        verdicts: dict[str, CadenceVerdict] = {}
        for period in periods:
            window = self._window(periods, period)
            verdicts[str(period)] = self._classify(window)
        return CadenceTimeline(supplier_gstin=gstin, verdicts=verdicts)

    # -- internals -------------------------------------------------------

    @staticmethod
    def _dedupe(
        observations: Iterable[FilingObservation],
    ) -> dict[ReturnPeriod, FilingObservation]:
        """One filing per (supplier, period).

        A supplier block yields many invoices sharing one ``supprd``/
        ``supfildt``; they represent a single filing. Where filing dates
        disagree the earliest is kept, which is the lenient direction.
        """
        best: dict[ReturnPeriod, FilingObservation] = {}
        for obs in observations:
            existing = best.get(obs.return_period)
            if existing is None:
                best[obs.return_period] = obs
                continue
            if existing.filing_date is None:
                best[obs.return_period] = obs
            elif (
                obs.filing_date is not None
                and obs.filing_date < existing.filing_date
            ):
                best[obs.return_period] = obs
        return best

    def _window(
        self, periods: list[ReturnPeriod], anchor: ReturnPeriod
    ) -> list[ReturnPeriod]:
        """Periods in the trailing window of quarters ending at ``anchor``."""
        end = _quarter_index(anchor)
        start = end - (self.window_quarters - 1)
        return [p for p in periods if start <= _quarter_index(p) <= end]

    def _classify(self, window: list[ReturnPeriod]) -> CadenceVerdict:
        quarter_labels = sorted({p.quarter_label for p in window})
        non_quarter_end = [p for p in window if not p.is_quarter_end]
        evidence = tuple(p.label for p in sorted(window))

        # Group the window by quarter and record each quarter's shape. A
        # quarter showing only its quarter-end month is QRMP evidence; one
        # showing any other month is monthly-or-IFF evidence.
        by_quarter: dict[int, list[ReturnPeriod]] = {}
        for period in window:
            by_quarter.setdefault(_quarter_index(period), []).append(period)

        quarters = set(by_quarter)
        quarter_end_only = [
            idx
            for idx, periods in by_quarter.items()
            if all(p.is_quarter_end for p in periods)
        ]
        mixed_history = bool(quarter_end_only) and len(quarter_end_only) < len(
            quarters
        )

        # Cold start: too little history to commit to anything.
        if len(quarters) < self.min_quarters:
            return CadenceVerdict(
                cadence=Cadence.UNKNOWN,
                confidence=CadenceConfidence.NONE,
                reason=(
                    f"insufficient history: {len(window)} period(s) observed "
                    f"across {len(quarters)} quarter(s) "
                    f"({', '.join(quarter_labels)}); at least "
                    f"{self.min_quarters} quarters are needed before "
                    "committing to a cadence"
                ),
                periods_observed=len(window),
                quarters_observed=len(quarters),
                evidence=evidence,
            )

        # Every observed filing lands on a quarter-end month. A monthly filer
        # who only ever invoiced us in Mar/Jun/Sep/Dec across several quarters
        # is possible but unlikely, so this is the one high-confidence call.
        if not non_quarter_end:
            return CadenceVerdict(
                cadence=Cadence.QUARTERLY,
                confidence=CadenceConfidence.HIGH,
                reason=(
                    f"all {len(window)} observed filings fall in quarter-end "
                    f"months (Mar/Jun/Sep/Dec) across {len(quarters)} quarters "
                    f"({', '.join(quarter_labels)}), consistent with QRMP "
                    "quarterly GSTR-1"
                ),
                periods_observed=len(window),
                quarters_observed=len(quarters),
                evidence=evidence,
            )

        months = ", ".join(p.label for p in sorted(non_quarter_end))

        # Mixed history: some quarters show only their quarter-end month,
        # others show additional months. A QRMP filer who has taken up IFF and
        # a supplier who has switched to monthly produce the same shape, and
        # supprd cannot separate them. Lean MONTHLY, but flag the ambiguity so
        # a late non-quarter-end filing is reported as undecidable rather than
        # as a missed deadline the supplier may never have had.
        if mixed_history:
            return CadenceVerdict(
                cadence=Cadence.MONTHLY,
                confidence=CadenceConfidence.LOW,
                reason=(
                    f"mixed history across {len(quarters)} quarters: "
                    f"{len(quarter_end_only)} quarter(s) show only the "
                    f"quarter-end month while others include {months}. That is "
                    "produced both by a QRMP filer taking up the optional IFF "
                    "and by a supplier switching to monthly GSTR-1, and "
                    "GSTR-2B cannot distinguish them; treated as monthly, with "
                    "late non-quarter-end filings reported as undecidable"
                ),
                periods_observed=len(window),
                quarters_observed=len(quarters),
                grace_days=self.grace_days,
                evidence=evidence,
                iff_ambiguous=True,
            )

        # Every quarter contains non-quarter-end filings. Either a monthly
        # filer, or a QRMP filer using IFF in every month - which is monthly
        # behaviour in all but name. Commit to MONTHLY, with a grace so the
        # two-day difference in due date can never make an on-time filer late.
        return CadenceVerdict(
            cadence=Cadence.MONTHLY,
            confidence=CadenceConfidence.MEDIUM,
            reason=(
                f"filings observed in non-quarter-end months ({months}) in "
                f"every one of {len(quarters)} observed quarters, consistent "
                "with monthly GSTR-1; a QRMP filer using IFF in all of those "
                "months would be identical from GSTR-2B alone, so a "
                f"{self.grace_days}-day grace is applied before any filing is "
                "called late"
            ),
            periods_observed=len(window),
            quarters_observed=len(quarters),
            grace_days=self.grace_days,
            evidence=evidence,
        )
