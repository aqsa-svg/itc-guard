"""Statutory filing logic: return periods, due dates, cadence, punctuality.

No statutory date may be computed outside this package. Import
``DueDateCalendar`` rather than hardcoding the 11th or the 13th anywhere else.
"""

from .cadence import (
    AMBIGUITY_GRACE_DAYS,
    DETECTION_WINDOW_QUARTERS,
    MIN_QUARTERS_FOR_COMMITMENT,
    CadenceConfidence,
    CadenceDetector,
    CadenceTimeline,
    CadenceVerdict,
    FilingObservation,
)
from .calendar import (
    GSTR2B_GENERATION_DAY,
    STATUTORY_DUE_DAY,
    CadenceRequired,
    DueDateCalendar,
    DueDateOverride,
    DueDateResolution,
    FormPeriodMismatch,
    first_2b_period,
    generation_date,
)
from .forms import QRMP_TURNOVER_CEILING, Cadence, Form
from .periods import (
    QUARTER_END_MONTHS,
    InvalidReturnPeriod,
    ReturnPeriod,
)
from .punctuality import (
    PunctualityAssessor,
    PunctualityOutcome,
    PunctualityVerdict,
    SupplierPunctuality,
)

__all__ = [
    "AMBIGUITY_GRACE_DAYS",
    "DETECTION_WINDOW_QUARTERS",
    "GSTR2B_GENERATION_DAY",
    "MIN_QUARTERS_FOR_COMMITMENT",
    "QRMP_TURNOVER_CEILING",
    "QUARTER_END_MONTHS",
    "STATUTORY_DUE_DAY",
    "Cadence",
    "CadenceConfidence",
    "CadenceDetector",
    "CadenceRequired",
    "CadenceTimeline",
    "CadenceVerdict",
    "DueDateCalendar",
    "DueDateOverride",
    "DueDateResolution",
    "FilingObservation",
    "Form",
    "FormPeriodMismatch",
    "InvalidReturnPeriod",
    "PunctualityAssessor",
    "PunctualityOutcome",
    "PunctualityVerdict",
    "ReturnPeriod",
    "SupplierPunctuality",
    "first_2b_period",
    "generation_date",
]
