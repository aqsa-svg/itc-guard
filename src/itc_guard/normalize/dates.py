"""Date parsing that refuses to guess between DD/MM and MM/DD.

python-dateutil will happily resolve "04-06-2026" using whatever ``dayfirst``
default is in force, and be wrong half the time. A wrong date silently breaks
Tier 1 matching, which keys on invoice date, so a guess here costs real rupees
and leaves no trace.

This module never lets that happen. A numeric date whose first two components
are both 12 or less is reported as AMBIGUOUS with *both* readings attached and
no value, so the caller must either resolve it from column-level evidence or
put it in front of the user.

dateutil is used only where the answer is already unambiguous, and even then
the string is parsed both ways and the two readings compared.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum

from dateutil import parser as dateutil_parser

#: Two-digit years at or above this map to 19xx, below it to 20xx.
_CENTURY_PIVOT = 70

_ISO = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
_NUMERIC = re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2}|\d{4})$")
_HAS_LETTERS = re.compile(r"[A-Za-z]")


class DateAmbiguity(str, Enum):
    UNAMBIGUOUS = "unambiguous"
    AMBIGUOUS_DAY_MONTH = "ambiguous_day_month"
    RESOLVED_BY_COLUMN = "resolved_by_column"
    RESOLVED_BY_USER = "resolved_by_user"
    UNPARSEABLE = "unparseable"


@dataclass(frozen=True)
class ParsedDate:
    """One parsed date, carrying how certain the reading is."""

    raw: str
    value: date | None
    ambiguity: DateAmbiguity
    explanation: str
    candidates: tuple[date, ...] = ()
    format_used: str | None = None

    @property
    def needs_confirmation(self) -> bool:
        return self.ambiguity is DateAmbiguity.AMBIGUOUS_DAY_MONTH

    @property
    def is_usable(self) -> bool:
        return self.value is not None


def _expand_year(year: int) -> tuple[int, str]:
    if year >= 100:
        return year, ""
    century = 1900 if year >= _CENTURY_PIVOT else 2000
    return century + year, (
        f"; two-digit year {year:02d} read as {century + year} "
        f"(pivot {_CENTURY_PIVOT})"
    )


def _safe(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_date(raw: object, dayfirst: bool | None = None) -> ParsedDate:
    """Parse one date value without ever guessing day/month order.

    ``dayfirst`` resolves the ambiguous case when the caller genuinely knows
    the convention, for example after the user has confirmed a column.
    """
    # Excel and pandas hand back real datetimes; those carry no ambiguity.
    if isinstance(raw, datetime):
        return ParsedDate(
            raw=raw.isoformat(),
            value=raw.date(),
            ambiguity=DateAmbiguity.UNAMBIGUOUS,
            explanation="already a datetime; no text parsing needed",
            format_used="datetime",
        )
    if isinstance(raw, date):
        return ParsedDate(
            raw=raw.isoformat(),
            value=raw,
            ambiguity=DateAmbiguity.UNAMBIGUOUS,
            explanation="already a date; no text parsing needed",
            format_used="date",
        )

    text = "" if raw is None else str(raw).strip()
    if not text:
        return ParsedDate(
            raw=text,
            value=None,
            ambiguity=DateAmbiguity.UNPARSEABLE,
            explanation="empty value; no date present",
        )

    # ISO ordering is unambiguous by construction.
    iso = _ISO.match(text)
    if iso:
        year, month, day = (int(g) for g in iso.groups())
        value = _safe(year, month, day)
        if value:
            return ParsedDate(
                raw=text,
                value=value,
                ambiguity=DateAmbiguity.UNAMBIGUOUS,
                explanation="year-first ordering; day and month cannot swap",
                format_used="YYYY-MM-DD",
            )

    # A month name settles the ordering, so dateutil is safe here - and we
    # still parse both ways and require the readings to agree.
    if _HAS_LETTERS.search(text):
        return _via_dateutil(text)

    numeric = _NUMERIC.match(text)
    if numeric:
        first, second, year_raw = (int(g) for g in numeric.groups())
        year, year_note = _expand_year(year_raw)

        day_first_reading = _safe(year, second, first)
        month_first_reading = _safe(year, first, second)

        if first > 12 and day_first_reading:
            return ParsedDate(
                raw=text,
                value=day_first_reading,
                ambiguity=DateAmbiguity.UNAMBIGUOUS,
                explanation=(
                    f"first component {first} exceeds 12, so it can only be "
                    "the day" + year_note
                ),
                format_used="DD-MM-YYYY",
            )
        if second > 12 and month_first_reading:
            return ParsedDate(
                raw=text,
                value=month_first_reading,
                ambiguity=DateAmbiguity.UNAMBIGUOUS,
                explanation=(
                    f"second component {second} exceeds 12, so it can only be "
                    "the day" + year_note
                ),
                format_used="MM-DD-YYYY",
            )

        readings = tuple(
            r for r in (day_first_reading, month_first_reading) if r is not None
        )
        if not readings:
            return ParsedDate(
                raw=text,
                value=None,
                ambiguity=DateAmbiguity.UNPARSEABLE,
                explanation=f"no valid calendar date for {text!r}",
            )
        if len(readings) == 1 or readings[0] == readings[1]:
            return ParsedDate(
                raw=text,
                value=readings[0],
                ambiguity=DateAmbiguity.UNAMBIGUOUS,
                explanation=(
                    "only one component ordering yields a valid date" + year_note
                ),
                format_used="DD-MM-YYYY",
            )

        if dayfirst is not None:
            chosen = day_first_reading if dayfirst else month_first_reading
            order = "day-first" if dayfirst else "month-first"
            return ParsedDate(
                raw=text,
                value=chosen,
                ambiguity=DateAmbiguity.RESOLVED_BY_USER,
                explanation=(
                    f"{text!r} is ambiguous; read as {order} on the supplied "
                    "convention" + year_note
                ),
                candidates=readings,
                format_used="DD-MM-YYYY" if dayfirst else "MM-DD-YYYY",
            )

        return ParsedDate(
            raw=text,
            value=None,
            ambiguity=DateAmbiguity.AMBIGUOUS_DAY_MONTH,
            explanation=(
                f"{text!r} reads as either "
                f"{day_first_reading:%d %b %Y} (day first) or "
                f"{month_first_reading:%d %b %Y} (month first); both components "
                "are 12 or less, so the file itself cannot settle it"
                + year_note
            ),
            candidates=readings,
        )

    return _via_dateutil(text)


def _via_dateutil(text: str) -> ParsedDate:
    """Use dateutil only where both orderings agree, and verify that they do."""
    try:
        as_day_first = dateutil_parser.parse(text, dayfirst=True).date()
        as_month_first = dateutil_parser.parse(text, dayfirst=False).date()
    except (ValueError, OverflowError, TypeError):
        return ParsedDate(
            raw=text,
            value=None,
            ambiguity=DateAmbiguity.UNPARSEABLE,
            explanation=f"not recognisable as a date: {text!r}",
        )

    if as_day_first == as_month_first:
        return ParsedDate(
            raw=text,
            value=as_day_first,
            ambiguity=DateAmbiguity.UNAMBIGUOUS,
            explanation=(
                "both day-first and month-first readings agree, so the "
                "ordering does not matter"
            ),
            format_used="dateutil",
        )

    return ParsedDate(
        raw=text,
        value=None,
        ambiguity=DateAmbiguity.AMBIGUOUS_DAY_MONTH,
        explanation=(
            f"{text!r} reads as {as_day_first:%d %b %Y} (day first) or "
            f"{as_month_first:%d %b %Y} (month first); left unresolved"
        ),
        candidates=(as_day_first, as_month_first),
    )


@dataclass(frozen=True)
class ColumnDateReading:
    """The result of parsing a whole date column together."""

    parsed: tuple[ParsedDate, ...]
    inferred_dayfirst: bool | None
    evidence: str
    conflicting: bool = False

    @property
    def unresolved(self) -> tuple[ParsedDate, ...]:
        return tuple(p for p in self.parsed if p.needs_confirmation)

    @property
    def needs_user_confirmation(self) -> bool:
        return bool(self.unresolved)


def parse_date_column(
    values: Iterable[object], dayfirst: bool | None = None
) -> ColumnDateReading:
    """Parse a column of dates, using its own unambiguous rows as evidence.

    A register whose column contains "25/07/2026" somewhere proves that column
    is day-first, which resolves "04/06/2026" elsewhere in it. That is
    inference from the data, not a library default, and every row resolved this
    way says so. Where the column contains contradictory evidence, or none, the
    ambiguous rows stay unresolved for the user to confirm.
    """
    raw_values: Sequence[object] = list(values)
    first_pass = [parse_date(value) for value in raw_values]

    if dayfirst is not None:
        resolved = [
            parse_date(raw, dayfirst=dayfirst) if p.needs_confirmation else p
            for raw, p in zip(raw_values, first_pass)
        ]
        order = "day-first" if dayfirst else "month-first"
        return ColumnDateReading(
            parsed=tuple(resolved),
            inferred_dayfirst=dayfirst,
            evidence=f"caller supplied the {order} convention for this column",
        )

    proves_dayfirst = sum(1 for p in first_pass if p.format_used == "DD-MM-YYYY")
    proves_monthfirst = sum(1 for p in first_pass if p.format_used == "MM-DD-YYYY")

    if proves_dayfirst and proves_monthfirst:
        return ColumnDateReading(
            parsed=tuple(first_pass),
            inferred_dayfirst=None,
            conflicting=True,
            evidence=(
                f"column contains {proves_dayfirst} row(s) that can only be "
                f"day-first and {proves_monthfirst} that can only be "
                "month-first; the column is internally inconsistent, so no "
                "convention is applied"
            ),
        )

    if not proves_dayfirst and not proves_monthfirst:
        return ColumnDateReading(
            parsed=tuple(first_pass),
            inferred_dayfirst=None,
            evidence=(
                "no row in this column has a component above 12, so the file "
                "offers no evidence of day/month order"
            ),
        )

    inferred = bool(proves_dayfirst)
    order = "day-first" if inferred else "month-first"
    count = proves_dayfirst or proves_monthfirst
    evidence = (
        f"{count} row(s) in this column have a component above 12, which can "
        f"only be {order}; applied to the ambiguous rows"
    )

    resolved: list[ParsedDate] = []
    for raw, parsed in zip(raw_values, first_pass):
        if not parsed.needs_confirmation:
            resolved.append(parsed)
            continue
        promoted = parse_date(raw, dayfirst=inferred)
        resolved.append(
            ParsedDate(
                raw=promoted.raw,
                value=promoted.value,
                ambiguity=DateAmbiguity.RESOLVED_BY_COLUMN,
                explanation=f"{parsed.explanation}. Resolved: {evidence}",
                candidates=promoted.candidates,
                format_used=promoted.format_used,
            )
        )

    return ColumnDateReading(
        parsed=tuple(resolved), inferred_dayfirst=inferred, evidence=evidence
    )
