"""Date parsing must never silently pick between DD/MM and MM/DD."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from itc_guard.normalize.dates import (
    DateAmbiguity,
    parse_date,
    parse_date_column,
)


# -- the case that must never be guessed ----------------------------------


def test_a_genuinely_ambiguous_date_yields_no_value():
    parsed = parse_date("04-06-2026")

    assert parsed.ambiguity is DateAmbiguity.AMBIGUOUS_DAY_MONTH
    assert parsed.value is None, "a guess here silently breaks Tier 1 matching"
    assert parsed.needs_confirmation is True
    assert set(parsed.candidates) == {date(2026, 6, 4), date(2026, 4, 6)}
    assert "04 Jun 2026" in parsed.explanation
    assert "06 Apr 2026" in parsed.explanation


@pytest.mark.parametrize("raw", ["04-06-2026", "04/06/2026", "1/2/2026", "12.11.2026"])
def test_all_separator_styles_are_treated_alike(raw):
    assert parse_date(raw).needs_confirmation is True


# -- cases the data itself settles ----------------------------------------


def test_a_component_above_twelve_settles_the_order():
    parsed = parse_date("25/07/2026")
    assert parsed.ambiguity is DateAmbiguity.UNAMBIGUOUS
    assert parsed.value == date(2026, 7, 25)
    assert "exceeds 12" in parsed.explanation


def test_a_month_first_date_is_read_as_such_when_only_that_works():
    parsed = parse_date("07-25-2026")
    assert parsed.value == date(2026, 7, 25)
    assert parsed.format_used == "MM-DD-YYYY"


def test_iso_ordering_is_never_ambiguous():
    parsed = parse_date("2026-08-03")
    assert parsed.ambiguity is DateAmbiguity.UNAMBIGUOUS
    assert parsed.value == date(2026, 8, 3)


def test_a_month_name_settles_the_order():
    parsed = parse_date("05-Jul-2026")
    assert parsed.ambiguity is DateAmbiguity.UNAMBIGUOUS
    assert parsed.value == date(2026, 7, 5)


def test_the_same_day_and_month_needs_no_decision():
    parsed = parse_date("06-06-2026")
    assert parsed.ambiguity is DateAmbiguity.UNAMBIGUOUS
    assert parsed.value == date(2026, 6, 6)


def test_real_datetimes_pass_straight_through():
    assert parse_date(datetime(2026, 7, 5, 9, 30)).value == date(2026, 7, 5)
    assert parse_date(date(2026, 7, 5)).value == date(2026, 7, 5)


@pytest.mark.parametrize("raw", ["", None, "n/a", "TOTAL", "  "])
def test_junk_is_reported_unparseable_not_coerced(raw):
    parsed = parse_date(raw)
    assert parsed.ambiguity is DateAmbiguity.UNPARSEABLE
    assert parsed.value is None


def test_an_impossible_date_is_unparseable():
    assert parse_date("31-02-2026").ambiguity is DateAmbiguity.UNPARSEABLE


def test_two_digit_years_say_how_they_were_expanded():
    parsed = parse_date("25/07/26")
    assert parsed.value == date(2026, 7, 25)
    assert "two-digit year" in parsed.explanation


# -- explicit resolution --------------------------------------------------


def test_a_supplied_convention_resolves_and_says_so():
    parsed = parse_date("04-06-2026", dayfirst=True)
    assert parsed.value == date(2026, 6, 4)
    assert parsed.ambiguity is DateAmbiguity.RESOLVED_BY_USER
    assert "day-first" in parsed.explanation

    other = parse_date("04-06-2026", dayfirst=False)
    assert other.value == date(2026, 4, 6)


# -- column-level inference -----------------------------------------------


def test_a_column_resolves_its_own_ambiguous_rows_from_evidence():
    reading = parse_date_column(["25/07/2026", "04-06-2026", "2026-08-03"])

    assert reading.inferred_dayfirst is True
    assert "can only be day-first" in reading.evidence
    resolved = reading.parsed[1]
    assert resolved.value == date(2026, 6, 4)
    assert resolved.ambiguity is DateAmbiguity.RESOLVED_BY_COLUMN
    assert reading.needs_user_confirmation is False


def test_a_month_first_column_is_inferred_too():
    reading = parse_date_column(["07/25/2026", "04-06-2026"])
    assert reading.inferred_dayfirst is False
    assert reading.parsed[1].value == date(2026, 4, 6)


def test_a_column_with_no_evidence_leaves_the_rows_for_the_user():
    reading = parse_date_column(["04-06-2026", "01-02-2026"])

    assert reading.inferred_dayfirst is None
    assert "no evidence" in reading.evidence
    assert reading.needs_user_confirmation is True
    assert len(reading.unresolved) == 2
    assert all(p.value is None for p in reading.unresolved)


def test_a_self_contradicting_column_resolves_nothing():
    """Rows proving both orders means the file is inconsistent. Do not choose."""
    reading = parse_date_column(["25/07/2026", "07/25/2026", "04-06-2026"])

    assert reading.conflicting is True
    assert reading.inferred_dayfirst is None
    assert "internally inconsistent" in reading.evidence
    assert reading.parsed[2].value is None


def test_an_explicit_column_convention_overrides_inference():
    reading = parse_date_column(["25/07/2026", "04-06-2026"], dayfirst=True)
    assert reading.inferred_dayfirst is True
    assert reading.parsed[1].value == date(2026, 6, 4)
    assert "caller supplied" in reading.evidence


def test_column_parsing_preserves_row_order_and_count():
    values = ["25/07/2026", "junk", "2026-08-03", "04-06-2026", ""]
    reading = parse_date_column(values)
    assert len(reading.parsed) == len(values)
    assert [p.raw for p in reading.parsed][:1] == ["25/07/2026"]
