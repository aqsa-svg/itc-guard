"""Return-period arithmetic for GST filings.

A GST return period is expressed as ``MMYYYY`` (e.g. ``"072026"`` = July 2026),
matching the ``supprd`` and ``rtnprd`` fields of a GSTR-2B export.

Quarters follow the Indian financial year: Apr-Jun, Jul-Sep, Oct-Dec, Jan-Mar.
Note that the Jan-Mar quarter ends in March of the *same* calendar year but is
the fourth quarter of the financial year that began the previous April.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: Months that terminate a QRMP quarter.
QUARTER_END_MONTHS = frozenset({3, 6, 9, 12})

_PERIOD_RE = re.compile(r"^(0[1-9]|1[0-2])(\d{4})$")

_QUARTER_LABEL = {3: "Jan-Mar", 6: "Apr-Jun", 9: "Jul-Sep", 12: "Oct-Dec"}

_MONTH_ABBR = {
    1: "Jan", 2: "Feb", 3: "Mar", 4: "Apr", 5: "May", 6: "Jun",
    7: "Jul", 8: "Aug", 9: "Sep", 10: "Oct", 11: "Nov", 12: "Dec",
}


class InvalidReturnPeriod(ValueError):
    """Raised when a period string is not a well-formed MMYYYY value."""


@dataclass(frozen=True, order=True)
class ReturnPeriod:
    """A GST return period. Ordered chronologically."""

    year: int
    month: int

    def __post_init__(self) -> None:
        if not 1 <= self.month <= 12:
            raise InvalidReturnPeriod(f"month out of range: {self.month}")
        if not 2000 <= self.year <= 2100:
            raise InvalidReturnPeriod(f"year out of range: {self.year}")

    # -- construction ----------------------------------------------------

    @classmethod
    def parse(cls, raw: str) -> "ReturnPeriod":
        """Parse an MMYYYY string as found in ``supprd`` / ``rtnprd``."""
        if raw is None:
            raise InvalidReturnPeriod("period is None")
        text = str(raw).strip()
        match = _PERIOD_RE.match(text)
        if not match:
            raise InvalidReturnPeriod(
                f"expected MMYYYY (e.g. '072026'), got {raw!r}"
            )
        return cls(year=int(match.group(2)), month=int(match.group(1)))

    # -- serialisation ---------------------------------------------------

    def __str__(self) -> str:
        return f"{self.month:02d}{self.year}"

    @property
    def label(self) -> str:
        """Human-readable form, e.g. ``'Jul 2026'``."""
        return f"{_MONTH_ABBR[self.month]} {self.year}"

    # -- month arithmetic ------------------------------------------------

    def next_month(self) -> "ReturnPeriod":
        if self.month == 12:
            return ReturnPeriod(year=self.year + 1, month=1)
        return ReturnPeriod(year=self.year, month=self.month + 1)

    def previous_month(self) -> "ReturnPeriod":
        if self.month == 1:
            return ReturnPeriod(year=self.year - 1, month=12)
        return ReturnPeriod(year=self.year, month=self.month - 1)

    # -- quarter helpers -------------------------------------------------

    @property
    def is_quarter_end(self) -> bool:
        return self.month in QUARTER_END_MONTHS

    @property
    def quarter_end(self) -> "ReturnPeriod":
        """The period of the quarter-end month for this period's quarter.

        Jan/Feb/Mar -> Mar, Apr/May/Jun -> Jun, and so on, always in the same
        calendar year.
        """
        end_month = ((self.month - 1) // 3 + 1) * 3
        return ReturnPeriod(year=self.year, month=end_month)

    @property
    def position_in_quarter(self) -> int:
        """1, 2 or 3. IFF is available only for positions 1 and 2."""
        return ((self.month - 1) % 3) + 1

    @property
    def quarter_label(self) -> str:
        """e.g. ``'Jul-Sep 2026'``."""
        end = self.quarter_end
        return f"{_QUARTER_LABEL[end.month]} {end.year}"

    # -- financial year --------------------------------------------------

    @property
    def financial_year_start(self) -> int:
        """Calendar year in which this period's financial year began (April)."""
        return self.year if self.month >= 4 else self.year - 1

    @property
    def financial_year(self) -> str:
        """e.g. ``'2026-27'``."""
        start = self.financial_year_start
        return f"{start}-{(start + 1) % 100:02d}"
