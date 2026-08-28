"""Return-period arithmetic, especially quarter boundaries."""

from __future__ import annotations

import pytest

from itc_guard.statutory import InvalidReturnPeriod, ReturnPeriod


@pytest.mark.parametrize(
    "month,quarter_end_month,position,label",
    [
        (1, 3, 1, "Jan-Mar"),
        (2, 3, 2, "Jan-Mar"),
        (3, 3, 3, "Jan-Mar"),
        (4, 6, 1, "Apr-Jun"),
        (5, 6, 2, "Apr-Jun"),
        (6, 6, 3, "Apr-Jun"),
        (7, 9, 1, "Jul-Sep"),
        (8, 9, 2, "Jul-Sep"),
        (9, 9, 3, "Jul-Sep"),
        (10, 12, 1, "Oct-Dec"),
        (11, 12, 2, "Oct-Dec"),
        (12, 12, 3, "Oct-Dec"),
    ],
)
def test_every_month_maps_to_the_right_quarter(
    month, quarter_end_month, position, label
):
    period = ReturnPeriod(year=2026, month=month)
    assert period.quarter_end.month == quarter_end_month
    assert period.quarter_end.year == 2026  # never rolls into the next year
    assert period.position_in_quarter == position
    assert period.quarter_label == f"{label} 2026"
    assert period.is_quarter_end is (position == 3)


@pytest.mark.parametrize(
    "period,financial_year",
    [
        ("032026", "2025-26"),  # Jan-Mar belongs to the FY that began last Apr
        ("042026", "2026-27"),
        ("122026", "2026-27"),
        ("032027", "2026-27"),
        ("042027", "2027-28"),
    ],
)
def test_financial_year_runs_april_to_march(period, financial_year):
    assert ReturnPeriod.parse(period).financial_year == financial_year


def test_month_arithmetic_rolls_the_year():
    assert ReturnPeriod.parse("122026").next_month() == ReturnPeriod(2027, 1)
    assert ReturnPeriod.parse("012027").previous_month() == ReturnPeriod(2026, 12)


def test_periods_sort_chronologically():
    raw = ["012027", "122026", "092026", "022027"]
    ordered = sorted(ReturnPeriod.parse(p) for p in raw)
    assert [str(p) for p in ordered] == ["092026", "122026", "012027", "022027"]


def test_round_trips_through_the_mmyyyy_form():
    for raw in ("012026", "092026", "122026"):
        assert str(ReturnPeriod.parse(raw)) == raw


@pytest.mark.parametrize(
    "bad", ["", "72026", "132026", "002026", "2026-07", "july2026", None, "0720266"]
)
def test_malformed_periods_are_rejected_not_coerced(bad):
    with pytest.raises(InvalidReturnPeriod):
        ReturnPeriod.parse(bad)
