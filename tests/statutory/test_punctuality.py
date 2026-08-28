"""Punctuality scoring, including the two ways it could defame a supplier."""

from __future__ import annotations

from datetime import date

from itc_guard.statutory import (
    CadenceConfidence,
    CadenceVerdict,
    Cadence,
    DueDateCalendar,
    DueDateOverride,
    FilingObservation,
    Form,
    PunctualityAssessor,
    PunctualityOutcome,
    ReturnPeriod,
)

GSTIN = "29AABCS1429B1ZQ"


def obs(period: str, filed: date | None) -> FilingObservation:
    return FilingObservation(
        supplier_gstin=GSTIN,
        return_period=ReturnPeriod.parse(period),
        filing_date=filed,
    )


def assess(observations):
    return PunctualityAssessor().assess_supplier(observations)


def verdict_for(result, period: str):
    target = ReturnPeriod.parse(period)
    return next(v for v in result.verdicts if v.return_period == target)


# -- the headline rule: never call an on-time QRMP filer late -------------


def test_qrmp_filer_meeting_the_13th_is_on_time_not_two_days_late():
    """Scoring a QRMP filer against the monthly 11th would defame them."""
    result = assess(
        [
            obs("062026", date(2026, 7, 13)),
            obs("092026", date(2026, 10, 13)),
            obs("122026", date(2027, 1, 13)),
        ]
    )

    for period in ("092026", "122026"):
        v = verdict_for(result, period)
        assert v.cadence is Cadence.QUARTERLY
        assert v.outcome is PunctualityOutcome.ON_TIME
        assert v.days_late == 0
        assert v.form is Form.GSTR1_QUARTERLY

    assert result.late_count == 0


def test_a_monthly_classified_filer_filing_on_the_13th_gets_the_grace():
    """Covers the case where the filer is really QRMP using IFF every month."""
    result = assess(
        [
            obs("072026", date(2026, 8, 13)),
            obs("082026", date(2026, 9, 13)),
            obs("092026", date(2026, 10, 13)),
            obs("102026", date(2026, 11, 13)),
        ]
    )

    v = verdict_for(result, "102026")
    assert v.cadence is Cadence.MONTHLY
    assert v.days_beyond_due == 2
    assert v.grace_days == 2
    assert v.outcome is PunctualityOutcome.ON_TIME
    assert "within the 2-day cadence-ambiguity grace" in v.explanation


# -- IFF is optional; its absence is never lateness ----------------------


def test_absent_iff_months_produce_no_verdict_at_all():
    """A QRMP supplier skipping IFF in months 1 and 2 has broken no deadline.

    Absence must not even generate a verdict, let alone a late one.
    """
    result = assess(
        [obs("092026", date(2026, 10, 13)), obs("122026", date(2027, 1, 13))]
    )

    scored = {str(v.return_period) for v in result.verdicts}
    assert scored == {"092026", "122026"}
    for skipped in ("072026", "082026", "102026", "112026"):
        assert skipped not in scored

    assert result.late_count == 0
    assert all(
        v.outcome is not PunctualityOutcome.LATE for v in result.verdicts
    )


def test_only_the_quarter_end_filing_scores_for_a_known_qrmp_supplier():
    """For a confirmed QRMP filer, months 1 and 2 carry only the optional IFF.

    Exercised at the rule's own level, with the cadence supplied, because a
    detector fed this history would rightly call the cadence ambiguous.
    """
    quarterly = CadenceVerdict(
        cadence=Cadence.QUARTERLY,
        confidence=CadenceConfidence.HIGH,
        reason="confirmed QRMP filer",
        periods_observed=4,
        quarters_observed=2,
    )
    assessor = PunctualityAssessor()

    iff = assessor.assess_one(obs("072026", date(2026, 9, 30)), quarterly)
    assert iff.outcome is PunctualityOutcome.NOT_ASSESSED_IFF_OPTIONAL
    assert iff.counts_toward_score is False
    assert iff.form is Form.IFF
    assert "optional IFF" in iff.explanation

    quarter_end = assessor.assess_one(obs("092026", date(2026, 10, 30)), quarterly)
    assert quarter_end.outcome is PunctualityOutcome.LATE
    assert quarter_end.form is Form.GSTR1_QUARTERLY


# -- the undecidable middle -----------------------------------------------


def test_a_late_filing_under_an_ambiguous_cadence_is_reported_undecidable():
    """QRMP history, then one non-quarter-end filing arrives late.

    That month is either a late monthly GSTR-1 or an optional IFF with no
    deadline at all. Calling it late could defame a compliant supplier, so the
    verdict says it cannot be determined and stays out of the score.
    """
    result = assess(
        [
            obs("062026", date(2026, 7, 13)),
            obs("092026", date(2026, 10, 13)),
            obs("122026", date(2027, 1, 13)),
            obs("012027", date(2027, 3, 28)),
        ]
    )

    v = verdict_for(result, "012027")
    assert v.outcome is PunctualityOutcome.LATE_IF_MONTHLY
    assert v.counts_toward_score is False
    assert v.days_late == 0
    assert "cannot be determined" in v.explanation
    assert "optional IFF" in v.explanation

    assert result.late_count == 0
    assert result.cadence_timeline.for_period("012027").iff_ambiguous is True


def test_an_ambiguous_cadence_still_scores_the_quarter_end_month():
    """The undecidable state is scoped to months 1 and 2, not the whole supplier.

    A quarter-end month is a real deadline under either reading, so lateness
    there is still reported.
    """
    result = assess(
        [
            obs("062026", date(2026, 7, 13)),
            obs("092026", date(2026, 10, 13)),
            obs("102026", date(2026, 11, 13)),
            obs("122026", date(2027, 1, 30)),
        ]
    )

    v = verdict_for(result, "122026")
    assert v.outcome is PunctualityOutcome.LATE
    assert v.days_late > 0


def test_a_settled_monthly_filer_is_not_given_the_undecidable_treatment():
    """Every quarter shows non-quarter-end months, so lateness is real signal."""
    result = assess(
        [
            obs("072026", date(2026, 8, 11)),
            obs("082026", date(2026, 9, 11)),
            obs("102026", date(2026, 11, 29)),
        ]
    )

    assert result.cadence_timeline.for_period("102026").iff_ambiguous is False
    assert verdict_for(result, "102026").outcome is PunctualityOutcome.LATE


# -- cold start -----------------------------------------------------------


def test_unknown_cadence_excludes_punctuality_but_records_why():
    result = assess([obs("092026", date(2026, 12, 25))])
    v = verdict_for(result, "092026")

    assert v.outcome is PunctualityOutcome.NOT_ASSESSED_UNKNOWN_CADENCE
    assert v.counts_toward_score is False
    assert v.days_late == 0
    assert "insufficient history" in v.explanation
    assert result.on_time_rate is None
    assert "not scored" in result.summary


def test_missing_filing_date_is_reported_not_assumed():
    result = assess(
        [
            obs("062026", date(2026, 7, 13)),
            obs("092026", date(2026, 10, 13)),
            obs("122026", None),
        ]
    )

    v = verdict_for(result, "122026")
    assert v.outcome is PunctualityOutcome.NOT_ASSESSED_NO_FILING_DATE
    assert v.due_date == date(2027, 1, 13)
    assert "supfildt" in v.explanation


# -- genuine lateness -----------------------------------------------------


def test_a_genuinely_late_monthly_filer_is_called_late_with_the_day_count():
    result = assess(
        [
            obs("072026", date(2026, 8, 11)),
            obs("082026", date(2026, 9, 11)),
            obs("092026", date(2026, 10, 11)),
            obs("102026", date(2026, 11, 29)),
        ]
    )

    v = verdict_for(result, "102026")
    assert v.outcome is PunctualityOutcome.LATE
    assert v.days_beyond_due == 18
    assert v.days_late == 16  # 18 minus the 2-day ambiguity grace
    assert v.due_date == date(2026, 11, 11)
    assert result.late_count == 1
    assert result.worst_delay_days == 16


def test_a_late_qrmp_quarterly_filing_has_no_grace_applied():
    result = assess(
        [
            obs("062026", date(2026, 7, 13)),
            obs("092026", date(2026, 10, 23)),
        ]
    )

    v = verdict_for(result, "092026")
    assert v.outcome is PunctualityOutcome.LATE
    assert v.grace_days == 0
    assert v.days_late == 10


def test_early_filing_is_reported_as_early():
    result = assess(
        [
            obs("062026", date(2026, 7, 2)),
            obs("092026", date(2026, 10, 5)),
        ]
    )
    v = verdict_for(result, "092026")
    assert v.outcome is PunctualityOutcome.ON_TIME
    assert v.days_beyond_due == -8
    assert "8 day(s) early" in v.explanation


# -- overrides flow through ----------------------------------------------


def test_a_cbic_extension_makes_an_otherwise_late_filing_on_time():
    cal = DueDateCalendar()
    cal.add_override(
        DueDateOverride(
            "092026",
            Form.GSTR1_QUARTERLY,
            date(2026, 10, 25),
            notification="CBIC 12/2026-CT",
        )
    )
    assessor = PunctualityAssessor(calendar=cal)

    result = assessor.assess_supplier(
        [obs("062026", date(2026, 7, 13)), obs("092026", date(2026, 10, 23))]
    )

    v = verdict_for(result, "092026")
    assert v.outcome is PunctualityOutcome.ON_TIME
    assert v.due_date_rule == "override"
    assert "CBIC 12/2026-CT" in v.explanation


# -- explanations ---------------------------------------------------------


def test_every_verdict_names_the_rule_and_the_due_date_used():
    result = assess(
        [
            obs("062026", date(2026, 7, 13)),
            obs("072026", date(2026, 8, 13)),
            obs("092026", date(2026, 10, 30)),
            obs("122026", None),
        ]
    )

    for v in result.verdicts:
        assert v.explanation.strip(), f"empty explanation for {v.return_period}"
        if v.due_date is not None:
            assert v.due_date.strftime("%d %b %Y") in v.explanation


def test_summary_separates_assessed_from_excluded():
    result = assess(
        [
            obs("062026", date(2026, 7, 13)),
            obs("072026", date(2026, 8, 13)),
            obs("092026", date(2026, 10, 13)),
        ]
    )
    assert len(result.assessed) + len(result.excluded) == len(result.verdicts)
    assert "excluded from scoring" in result.summary
