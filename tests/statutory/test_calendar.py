"""Due-date logic. These tests are the specification for the statutory rules."""

from __future__ import annotations

from datetime import date

import pytest

from itc_guard.statutory import (
    Cadence,
    CadenceRequired,
    DueDateCalendar,
    DueDateOverride,
    Form,
    FormPeriodMismatch,
    ReturnPeriod,
)


@pytest.fixture
def cal() -> DueDateCalendar:
    return DueDateCalendar()


# -- monthly GSTR-1 -------------------------------------------------------


@pytest.mark.parametrize(
    "period,expected",
    [
        ("042026", date(2026, 5, 11)),
        ("072026", date(2026, 8, 11)),
        ("092026", date(2026, 10, 11)),
        ("122026", date(2027, 1, 11)),  # crosses the calendar year
        ("032027", date(2027, 4, 11)),  # crosses the financial year
    ],
)
def test_monthly_gstr1_due_11th_of_following_month(cal, period, expected):
    assert cal.due_date(period, Cadence.MONTHLY) == expected


# -- quarterly GSTR-1 (QRMP) ---------------------------------------------


@pytest.mark.parametrize(
    "quarter_end,expected,label",
    [
        ("062026", date(2026, 7, 13), "Apr-Jun 2026"),
        ("092026", date(2026, 10, 13), "Jul-Sep 2026"),
        ("122026", date(2027, 1, 13), "Oct-Dec 2026"),
        ("032027", date(2027, 4, 13), "Jan-Mar 2027"),
    ],
)
def test_quarterly_gstr1_due_13th_after_quarter_end(
    cal, quarter_end, expected, label
):
    resolution = cal.resolve(quarter_end, Cadence.QUARTERLY)
    assert resolution.due_date == expected
    assert resolution.form is Form.GSTR1_QUARTERLY
    assert label in resolution.explanation


def test_jul_sep_2026_is_due_13_oct_not_11_oct(cal):
    """The spec's worked example. The 11th belongs to a different form."""
    due = cal.due_date("092026", Cadence.QUARTERLY)
    assert due == date(2026, 10, 13)
    assert due != date(2026, 10, 11)


def test_jan_mar_quarter_due_date_lands_in_the_next_financial_year(cal):
    """Jan-Mar 2027 is Q4 of FY2026-27; its due date falls in FY2027-28."""
    period = ReturnPeriod.parse("032027")
    assert period.financial_year == "2026-27"

    due = cal.due_date(period, Cadence.QUARTERLY)
    assert due == date(2027, 4, 13)
    assert ReturnPeriod(year=due.year, month=due.month).financial_year == "2027-28"


def test_oct_dec_quarter_due_date_crosses_the_calendar_year(cal):
    assert cal.due_date("122026", Cadence.QUARTERLY) == date(2027, 1, 13)


# -- IFF ------------------------------------------------------------------


@pytest.mark.parametrize(
    "period,expected",
    [
        ("072026", date(2026, 8, 13)),  # month 1 of Jul-Sep
        ("082026", date(2026, 9, 13)),  # month 2 of Jul-Sep
        ("012027", date(2027, 2, 13)),  # month 1 of Jan-Mar
    ],
)
def test_iff_due_13th_of_following_month(cal, period, expected):
    resolution = cal.resolve(period, Cadence.QUARTERLY)
    assert resolution.form is Form.IFF
    assert resolution.due_date == expected


def test_iff_is_flagged_optional(cal):
    assert cal.resolve("072026", Cadence.QUARTERLY).is_optional is True
    assert cal.resolve("092026", Cadence.QUARTERLY).is_optional is False
    assert cal.resolve("072026", Cadence.MONTHLY).is_optional is False


def test_quarter_end_month_is_the_quarterly_return_not_iff(cal):
    """A QRMP filer cannot use IFF for month 3; it goes in the quarterly GSTR-1."""
    assert (
        DueDateCalendar.form_for(ReturnPeriod.parse("092026"), Cadence.QUARTERLY)
        is Form.GSTR1_QUARTERLY
    )


# -- form / period guards -------------------------------------------------


def test_quarterly_form_rejects_a_non_quarter_end_period(cal):
    with pytest.raises(FormPeriodMismatch, match="quarter-end"):
        cal.due_date("072026", Cadence.QUARTERLY, form=Form.GSTR1_QUARTERLY)


def test_iff_form_rejects_a_quarter_end_period(cal):
    with pytest.raises(FormPeriodMismatch, match="months 1 and 2"):
        cal.due_date("092026", Cadence.QUARTERLY, form=Form.IFF)


def test_unknown_cadence_refuses_to_produce_a_due_date(cal):
    """Guessing here would mean a punctuality verdict wrong by ~60 days."""
    with pytest.raises(CadenceRequired, match="without a known cadence"):
        cal.due_date("092026", Cadence.UNKNOWN)


# -- CBIC extension overrides --------------------------------------------


def test_override_table_starts_empty(cal):
    assert cal.overrides == []


def test_cbic_extension_overrides_the_statutory_date():
    cal = DueDateCalendar()
    cal.add_override(
        DueDateOverride(
            "092026",
            Form.GSTR1_QUARTERLY,
            date(2026, 10, 20),
            notification="CBIC 12/2026-CT",
        )
    )

    resolution = cal.resolve("092026", Cadence.QUARTERLY)
    assert resolution.due_date == date(2026, 10, 20)
    assert resolution.rule == "override"
    assert "CBIC 12/2026-CT" in resolution.explanation
    assert "all-India" in resolution.explanation


def test_extension_applies_only_to_its_own_period_and_form():
    cal = DueDateCalendar()
    cal.add_override(
        DueDateOverride("092026", Form.GSTR1_QUARTERLY, date(2026, 10, 20))
    )

    # Different period, and same period under a different form, are untouched.
    assert cal.due_date("122026", Cadence.QUARTERLY) == date(2027, 1, 13)
    assert cal.due_date("092026", Cadence.MONTHLY) == date(2026, 10, 11)


def test_state_wise_extension_applies_only_to_that_state():
    cal = DueDateCalendar()
    cal.add_override(
        DueDateOverride(
            "092026",
            Form.GSTR1_QUARTERLY,
            date(2026, 10, 25),
            state_code="33",  # Tamil Nadu
            notification="CBIC 15/2026-CT",
            note="cyclone relief",
        )
    )

    tn = cal.resolve("092026", Cadence.QUARTERLY, state_code="33")
    assert tn.due_date == date(2026, 10, 25)
    assert "state 33" in tn.explanation
    assert "cyclone relief" in tn.explanation

    ka = cal.resolve("092026", Cadence.QUARTERLY, state_code="29")
    assert ka.due_date == date(2026, 10, 13)
    assert ka.rule == "statutory"


def test_state_wise_extension_beats_the_all_india_one():
    cal = DueDateCalendar()
    cal.add_override(
        DueDateOverride("092026", Form.GSTR1_QUARTERLY, date(2026, 10, 20))
    )
    cal.add_override(
        DueDateOverride(
            "092026", Form.GSTR1_QUARTERLY, date(2026, 10, 31), state_code="33"
        )
    )

    assert cal.due_date(
        "092026", Cadence.QUARTERLY, state_code="33"
    ) == date(2026, 10, 31)
    assert cal.due_date(
        "092026", Cadence.QUARTERLY, state_code="29"
    ) == date(2026, 10, 20)


def test_a_later_override_replaces_an_earlier_one_for_the_same_key():
    cal = DueDateCalendar()
    key = ("092026", Form.GSTR1_QUARTERLY)
    cal.add_override(DueDateOverride(*key, date(2026, 10, 20)))
    cal.add_override(DueDateOverride(*key, date(2026, 10, 28)))

    assert cal.due_date("092026", Cadence.QUARTERLY) == date(2026, 10, 28)
    assert len(cal.overrides) == 1


# -- explanations ---------------------------------------------------------


def test_every_resolution_explains_the_rule_and_names_the_due_date(cal):
    cases = [
        ("072026", Cadence.MONTHLY),
        ("092026", Cadence.QUARTERLY),
        ("072026", Cadence.QUARTERLY),
    ]
    for period, cadence in cases:
        resolution = cal.resolve(period, cadence)
        assert resolution.explanation
        assert resolution.due_date.strftime("%d %b %Y") in resolution.explanation
        assert resolution.form.label in resolution.explanation
