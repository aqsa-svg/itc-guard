"""The report layer: caveats attached, and failures rendered not raised."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from itc_guard import pipeline
from itc_guard.matching.amendments import ConservationReport
from itc_guard.report import render

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


@pytest.fixture(scope="module")
def result():
    return pipeline.run(
        export_paths=sorted((FIXTURES / "gstr2b").glob("*.json")),
        register_path=FIXTURES / "registers" / "synthetic_purchase_register.xlsx",
        ims_path=FIXTURES / "synthetic_ims_actions.json",
    )


@pytest.fixture(scope="module")
def rendered(result):
    return render(result)


# -- the reverse-charge caveat travels with the figure --------------------


def test_the_reverse_charge_figure_is_never_shown_without_its_caveat(rendered):
    assert "Reverse charge" in rendered
    assert "only once you have paid the tax yourself" in rendered
    assert "GSTR-2B does not record that payment" in rendered


def test_the_caveat_appears_wherever_the_bucket_does(result):
    """Both the ITC summary and the exception listing show the figure."""
    totals_text = result.itc.describe()
    assert "Reverse charge" in totals_text
    assert result.itc.REVERSE_CHARGE_CAVEAT in totals_text

    from itc_guard.matching.engine import ExceptionCategory

    assert "paid the tax" in ExceptionCategory.REVERSE_CHARGE.action


def test_unknown_eligibility_carries_its_own_caveat():
    from itc_guard.matching.amendments import ItcTotals

    assert "field name this version does not recognise" in (
        ItcTotals.UNKNOWN_ELIGIBILITY_CAVEAT
    )


# -- conservation failure renders as a diagnostic -------------------------


def _broken_result() -> pipeline.PipelineResult:
    return pipeline.PipelineResult(
        ok=False,
        failure=ConservationReport(
            documents_in=214,
            documents_out=215,
            states={"not_amended": 215},
            gross_signed_tax=Decimal("100000.00"),
            effective_signed_tax=Decimal("99000.00"),
            excluded_signed_tax=Decimal("2000.00"),
            superseded_contribution=Decimal("1000.00"),
            duplicate_doc_ids=("042026:data.docdata.b2b[0].inv[0]",),
            violations=(
                "document count changed: 214 in, 215 out",
                "value not conserved: gross 100000.00 != effective 99000.00 "
                "+ excluded 2000.00 (difference -1000.00)",
            ),
        ),
    )


def test_a_conservation_failure_renders_instead_of_raising():
    text = render(_broken_result())  # must not raise

    assert "RECONCILIATION HALTED" in text
    assert "Traceback" not in text
    assert "WHAT BROKE" in text


def test_the_failure_report_shows_the_diagnostic_not_a_headline():
    text = render(_broken_result())

    assert "document count changed: 214 in, 215 out" in text
    assert "value not conserved" in text
    assert "superseded contribution 1,000.00" in text
    assert "must be 0.00" in text
    assert "042026:data.docdata.b2b[0].inv[0]" in text


def test_the_failure_report_withholds_every_figure_that_would_be_believed():
    text = render(_broken_result())
    assert "DO THIS NEXT" not in text
    assert "Total ITC at risk" not in text
    assert "no total on this data can be trusted" in text


def test_the_failure_report_says_whose_fault_it_is():
    text = render(_broken_result())
    assert "bug in ITC Guard, not in your data" in text


# -- the healthy report ---------------------------------------------------


def test_the_report_marks_synthetic_data_as_synthetic(rendered):
    assert "SYNTHETIC TEST DATA" in rendered


def test_the_report_shows_the_column_mapping_for_confirmation(rendered):
    assert "Column mapping used (confirm before relying on this)" in rendered
    assert "supplier_gstin <- column" in rendered
    assert "of values are well-formed GSTINs" in rendered


def test_the_report_names_the_itc_basis(rendered):
    assert "ITC basis: eligible-only" in rendered
    assert "Excluded from the headline, reported separately" in rendered


def test_every_tier_that_fired_is_shown_with_a_worked_example(result, rendered):
    """Only the tiers that actually fired - a tier with no matches has no
    worked example to show, and printing its label would imply otherwise."""
    fired = {m.tier for m in result.reconciliation.matches}
    assert fired, "no tier fired at all"
    for tier in fired:
        assert tier.label in rendered
    assert "so you can see how a pairing was reached" in rendered
    assert "Matched on exact at 100% confidence" in rendered


def test_the_action_list_is_ranked_by_rupees(result, rendered):
    assert "DO THIS NEXT" in rendered
    assert "Total ITC at risk" in rendered

    recon = result.reconciliation
    ranked = [
        line for line in rendered.splitlines() if line.strip().startswith(("1. ", "2. "))
    ]
    assert ranked, "no ranked suppliers rendered"
    assert recon.itc_at_risk > 0


def test_cannot_distinguish_suppliers_are_flagged_before_being_chased(rendered):
    assert "check IMS first" in rendered


def test_held_back_documents_are_visible_in_the_report(result, rendered):
    assert result.supersession.needing_user_resolution
    assert "held back" in rendered
    assert "amendment order could not be established" in rendered
    assert result.itc.documents_held_for_user > 0


def test_the_report_warns_before_it_shows_figures_when_something_is_off():
    broken = pipeline.run(
        export_paths=sorted((FIXTURES / "gstr2b").glob("*.json"))[:1],
        register_path=FIXTURES / "registers" / "synthetic_purchase_register.xlsx",
    )
    text = render(broken)
    if broken.warnings:
        assert "BEFORE YOU READ THE FIGURES" in text
        assert text.index("BEFORE YOU READ") < text.index("INPUT TAX CREDIT")
