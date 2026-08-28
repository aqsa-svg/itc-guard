"""Cadence detection from supprd / supfildt."""

from __future__ import annotations

from datetime import date

from itc_guard.statutory import (
    Cadence,
    CadenceConfidence,
    CadenceDetector,
    FilingObservation,
    ReturnPeriod,
)

GSTIN = "29AABCS1429B1ZQ"


def obs(period: str, filed: date | None = None) -> FilingObservation:
    return FilingObservation(
        supplier_gstin=GSTIN,
        return_period=ReturnPeriod.parse(period),
        filing_date=filed,
    )


def detect(*periods: str):
    return CadenceDetector().detect([obs(p) for p in periods])


# -- cold start -----------------------------------------------------------


def test_single_period_is_unknown_not_a_guess():
    timeline = detect("092026")
    verdict = timeline.for_period("092026")

    assert verdict.cadence is Cadence.UNKNOWN
    assert verdict.confidence is CadenceConfidence.NONE
    assert "insufficient history" in verdict.reason
    assert "1 period(s)" in verdict.reason


def test_one_quarter_of_monthly_filings_is_still_unknown():
    """Three months inside a single quarter is one quarter of history."""
    timeline = detect("072026", "082026", "092026")
    for period in ("072026", "082026", "092026"):
        assert timeline.for_period(period).cadence is Cadence.UNKNOWN


def test_unknown_reason_is_never_a_bare_null():
    verdict = detect("092026").for_period("092026")
    assert verdict.reason.strip()
    assert "Jul-Sep 2026" in verdict.reason


def test_an_unobserved_period_yields_an_explained_unknown():
    verdict = detect("092026", "122026").for_period("062026")
    assert verdict.cadence is Cadence.UNKNOWN
    assert "no filing observed" in verdict.reason


# -- QRMP quarterly -------------------------------------------------------


def test_only_quarter_end_months_across_two_quarters_is_quarterly():
    timeline = detect("092026", "122026")
    verdict = timeline.for_period("122026")

    assert verdict.cadence is Cadence.QUARTERLY
    assert verdict.confidence is CadenceConfidence.HIGH
    assert "quarter-end months" in verdict.reason
    assert verdict.grace_days == 0


def test_quarterly_detection_holds_across_a_financial_year_boundary():
    timeline = detect("122026", "032027", "062027")
    assert timeline.for_period("032027").cadence is Cadence.QUARTERLY
    assert timeline.for_period("062027").cadence is Cadence.QUARTERLY


# -- monthly --------------------------------------------------------------


def test_non_quarter_end_months_across_two_quarters_is_monthly():
    timeline = detect("082026", "092026", "102026")
    verdict = timeline.for_period("102026")

    assert verdict.cadence is Cadence.MONTHLY
    assert verdict.confidence is CadenceConfidence.MEDIUM


def test_monthly_verdict_admits_the_iff_ambiguity_and_carries_a_grace():
    """A QRMP filer using IFF every month is indistinguishable from monthly.

    The verdict must say so, and must carry the grace that makes the possible
    misclassification harmless rather than defamatory.
    """
    verdict = detect("082026", "092026", "102026").for_period("102026")

    assert "IFF" in verdict.reason
    assert "identical" in verdict.reason
    assert verdict.grace_days == 2


# -- mid-year cadence switch ---------------------------------------------


def test_cadence_is_a_property_of_supplier_and_period_not_supplier_alone():
    """Quarterly for Jun/Sep, then monthly from Oct onward."""
    timeline = detect(
        "062026", "092026", "102026", "112026", "122026", "012027"
    )

    assert timeline.for_period("092026").cadence is Cadence.QUARTERLY
    assert timeline.for_period("122026").cadence is Cadence.MONTHLY
    assert timeline.for_period("012027").cadence is Cadence.MONTHLY
    assert timeline.switched is True


def test_a_supplier_that_never_switches_is_not_flagged_as_switching():
    assert detect("062026", "092026", "122026").switched is False


# -- deduplication --------------------------------------------------------


def test_many_invoices_in_one_period_count_as_one_filing():
    """A supplier block carries many invoices under a single supprd/supfildt."""
    observations = [obs("092026", date(2026, 10, 13)) for _ in range(25)]
    observations += [obs("122026", date(2027, 1, 13)) for _ in range(40)]

    verdict = CadenceDetector().detect(observations).for_period("122026")
    assert verdict.periods_observed == 2
    assert verdict.quarters_observed == 2


def test_conflicting_filing_dates_keep_the_earliest():
    observations = [
        obs("092026", date(2026, 10, 20)),
        obs("092026", date(2026, 10, 13)),
    ]
    deduped = CadenceDetector()._dedupe(observations)
    assert deduped[ReturnPeriod.parse("092026")].filing_date == date(2026, 10, 13)


def test_empty_observations_produce_an_empty_timeline():
    timeline = CadenceDetector().detect([])
    assert timeline.verdicts == {}
    assert timeline.for_period("092026").cadence is Cadence.UNKNOWN
