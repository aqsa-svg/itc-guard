"""Filing cadences and return forms relevant to supplier punctuality."""

from __future__ import annotations

from decimal import Decimal
from enum import Enum

#: Aggregate-turnover ceiling for QRMP eligibility: Rs 5 crore.
QRMP_TURNOVER_CEILING = Decimal("50000000")


class Cadence(str, Enum):
    """How often a supplier files GSTR-1."""

    MONTHLY = "monthly"
    QUARTERLY = "quarterly"  # QRMP
    UNKNOWN = "unknown"


class Form(str, Enum):
    """The outward-supply return a filing belongs to."""

    GSTR1_MONTHLY = "GSTR1_MONTHLY"
    GSTR1_QUARTERLY = "GSTR1_QUARTERLY"
    IFF = "IFF"

    @property
    def label(self) -> str:
        return {
            Form.GSTR1_MONTHLY: "GSTR-1 (monthly)",
            Form.GSTR1_QUARTERLY: "GSTR-1 (quarterly, QRMP)",
            Form.IFF: "IFF (Invoice Furnishing Facility)",
        }[self]

    @property
    def is_optional(self) -> bool:
        """IFF is optional; missing it is never a punctuality failure."""
        return self is Form.IFF
