"""Supplier profiles: the money joined to the filing record, without invention."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from itc_guard import pipeline
from itc_guard.analytics import build_profiles
from itc_guard.analytics.identity import fold_name_groups, supplier_identity
from itc_guard.matching.engine import reconcile
from itc_guard.models import CanonicalDoc, DocSection, DocType, TaxAmounts
from itc_guard.statutory import Cadence

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"

NOVA = "06AAGCN7788K1ZP"


def doc(gstin: str, name: str, side: str = "portal") -> CanonicalDoc:
    return CanonicalDoc(
        doc_id=f"{side}:{gstin}:{name}",
        side=side,
        section=DocSection.B2B,
        doc_type=DocType.INVOICE,
        supplier_gstin=gstin,
        supplier_name=name,
        document_number="INV/1",
        document_date=date(2026, 4, 10),
        amounts=TaxAmounts(taxable_value=Decimal("1000")),
    )


# -- one supplier, one identity, everywhere -------------------------------


def test_a_pan_identifies_a_supplier_through_a_mistyped_check_digit():
    good, _ = supplier_identity(doc(NOVA, "Nova Components LLP"))
    typo, _ = supplier_identity(doc(NOVA[:-1] + "X", "Nova Components LLP"))
    assert good == typo


def test_a_blank_gstin_falls_back_to_the_normalised_name():
    identity, is_pan = supplier_identity(doc("", "M/s Nova Components L.L.P."))
    assert not is_pan
    assert identity == "NOVACOMPONENTS"


class _Group:
    def __init__(self, cores, value):
        self.name_cores = set(cores)
        self.merge_declined = ""
        self.value = value

    def absorb(self, other):
        self.value += other.value
        self.name_cores |= other.name_cores


def test_the_fold_moves_a_name_group_into_the_one_pan_that_answers_to_it():
    groups = {"AAGCN7788K": _Group({"NOVACOMPONENTS"}, 10), "NOVACOMPONENTS": _Group({"NOVACOMPONENTS"}, 5)}
    fold_name_groups(groups, {"AAGCN7788K"})
    assert set(groups) == {"AAGCN7788K"}
    assert groups["AAGCN7788K"].value == 15


def test_the_fold_declines_when_a_name_covers_two_businesses():
    groups = {
        "PAN0000001": _Group({"NOVACOMPONENTS"}, 10),
        "PAN0000002": _Group({"NOVACOMPONENTS"}, 10),
        "NOVACOMPONENTS": _Group({"NOVACOMPONENTS"}, 5),
    }
    fold_name_groups(groups, {"PAN0000001", "PAN0000002"})
    assert len(groups) == 3
    assert "2 different PANs" in groups["NOVACOMPONENTS"].merge_declined


# -- punctuality is never invented ----------------------------------------


def test_a_supplier_with_no_observed_filings_is_not_scored():
    result = reconcile(books=[], portal=[doc(NOVA, "Nova Components LLP")])
    profiles = build_profiles(result, [doc(NOVA, "Nova Components LLP")])
    assert len(profiles) == 1
    assert profiles[0].on_time_rate is None
    assert profiles[0].reliability == "not scored"
    assert "punctuality is unknown" in profiles[0].filing_summary


def test_the_label_says_it_measures_only_the_filings_that_were_seen(result):
    """A bare "files on time" beside a large at-risk figure would mislead."""
    for profile in build_profiles(result.reconciliation, list(result.effective)):
        if profile.is_scored:
            assert "filing(s) seen" in profile.reliability


# -- against the real fixtures --------------------------------------------


@pytest.fixture(scope="module")
def result():
    return pipeline.run(
        export_paths=sorted((FIXTURES / "gstr2b").glob("*.json")),
        register_path=FIXTURES / "registers" / "synthetic_purchase_register.xlsx",
        ims_path=FIXTURES / "synthetic_ims_actions.json",
    )


@pytest.fixture(scope="module")
def profiles(result):
    return build_profiles(result.reconciliation, list(result.effective))


def test_there_is_one_profile_per_supplier_in_the_fixtures(profiles):
    assert len(profiles) == 8, [p.name for p in profiles]


def test_profiles_are_ranked_by_credit_at_risk(profiles):
    amounts = [p.itc_at_risk for p in profiles]
    assert amounts == sorted(amounts, reverse=True)


def test_the_at_risk_total_matches_the_reconciliation(profiles, result):
    assert sum(p.itc_at_risk for p in profiles) == result.reconciliation.itc_at_risk


def test_the_qrmp_supplier_is_detected_as_quarterly(profiles):
    ravi = next(p for p in profiles if "Ravi" in p.name)
    assert ravi.cadence is Cadence.QUARTERLY
    assert ravi.filings_observed < 8, (
        "a quarterly filer files roughly once a quarter, not monthly"
    )


def test_a_habitually_late_supplier_is_reported_as_late(profiles):
    mehta = next(p for p in profiles if "Mehta" in p.name)
    assert mehta.punctuality.late_count > 0
    assert "late" in mehta.reliability


def test_every_document_on_both_sides_reaches_a_profile(profiles, result):
    recon = result.reconciliation
    matched = sum(p.matched_count for p in profiles)
    assert matched == len(recon.matches)
