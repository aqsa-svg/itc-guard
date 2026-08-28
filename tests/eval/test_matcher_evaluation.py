"""The matcher, scored against the answer key.

Coverage is not correctness. These tests hold the matcher to the key: which
pairings are right, which pairs were missed, and - the one that matters most -
whether any pairing is wrong.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from itc_guard import pipeline
from itc_guard.evaluation import AnswerKey, UnmatchedKind, Verdict, evaluate
from itc_guard.evaluation.report import STRICT_TIERS, render_evaluation
from itc_guard.matching.engine import MatchTier

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


@pytest.fixture(scope="module")
def key() -> AnswerKey:
    return AnswerKey.load(FIXTURES / "synthetic_ground_truth.json")


@pytest.fixture(scope="module")
def result():
    run = pipeline.run(
        export_paths=sorted((FIXTURES / "gstr2b").glob("*.json")),
        register_path=FIXTURES / "registers" / "synthetic_purchase_register.xlsx",
        ims_path=FIXTURES / "synthetic_ims_actions.json",
    )
    assert run.ok and run.reconciliation is not None, run.failure
    return run.reconciliation


@pytest.fixture(scope="module")
def report(result, key):
    return evaluate(result, key)


# -- the key joins to the data it explains --------------------------------


def test_the_answer_key_covers_every_register_row(result, key):
    """A key that cannot be joined would silently score nothing."""
    unexplained = [
        doc
        for doc in (m.books for m in result.matches)
        if not key.entries_for(doc)
    ]
    assert not unexplained, [d.doc_id for d in unexplained]


def test_the_key_refuses_to_load_from_data_not_marked_synthetic(tmp_path):
    from itc_guard.evaluation import AnswerKeyError

    path = tmp_path / "not_synthetic.json"
    path.write_text('{"documents": [], "periods": []}', encoding="utf-8")
    with pytest.raises(AnswerKeyError, match="not marked synthetic"):
        AnswerKey.load(path)


# -- precision: the figure that matters -----------------------------------


@pytest.mark.parametrize("tier", STRICT_TIERS)
def test_a_tier_that_does_not_guess_makes_no_false_match(report, tier):
    """Tier 1 and Tier 2 agree the GSTIN and the number exactly.

    Their only latitude is rounding on the amount and a few days on the date.
    Neither tier guesses, so a false match here is a logic error rather than a
    threshold that wants tuning, and no tolerance for it is correct.
    """
    false = report.false_matches_in(tier)
    assert not false, "\n\n".join(v.describe() for v in false)


def test_every_false_match_is_reported_with_the_evidence_that_produced_it(report):
    """Tiers 3 and 4 do guess. What they get wrong must be inspectable."""
    for verdict in report.false_matches:
        assert verdict.match.evidence
        text = verdict.describe()
        for item in verdict.match.evidence:
            assert item.field in text
        assert verdict.note, "a false match must say what it should have been"


def test_precision_is_reported_per_tier_and_overall(report):
    for score in report.tiers:
        if score.judged:
            assert 0.0 <= score.precision <= 1.0
    judged = sum(t.judged for t in report.tiers)
    assert judged == len([v for v in report.verdicts if v.verdict is not Verdict.UNVERIFIABLE])
    assert report.precision is not None


def test_an_unjudgeable_pairing_is_never_counted_as_correct(report):
    """Silence from the key is not a pass mark."""
    for score in report.tiers:
        assert score.judged == score.true + score.false
        assert score.total == score.judged + score.unverifiable


# -- recall ---------------------------------------------------------------


def test_recall_is_measured_against_the_pairs_the_key_says_exist(report):
    assert report.expected_pairs > 0
    assert report.pairs_found <= report.expected_pairs
    assert report.recall == report.pairs_found / report.expected_pairs


def test_the_matcher_finds_the_overwhelming_majority_of_planted_pairs(report):
    assert report.recall >= 0.90, (
        f"recall fell to {report.recall:.1%}; "
        + "; ".join(e.describe() for e in report.missed_pairs[:5])
    )


# -- the unmatched, split by what they mean -------------------------------


def test_the_unmatched_are_split_into_findings_and_failures(report, result):
    """A planted exception and a missed match mean opposite things."""
    kinds = {kind: len(report.unmatched_of(kind)) for kind in UnmatchedKind}
    assert sum(kinds.values()) == len(report.unmatched)
    assert kinds[UnmatchedKind.GENUINE_EXCEPTION] > 0
    # Every unmatched books row is accounted for by exactly one kind.
    unmatched_books = [
        r for r in result.exceptions if r.side == "books" and r.match is None
    ]
    assert len(report.unmatched) == len(unmatched_books)


def test_most_unmatched_rows_are_genuine_findings_not_matcher_failures(report):
    genuine = len(report.unmatched_of(UnmatchedKind.GENUINE_EXCEPTION))
    missed = len(report.unmatched_of(UnmatchedKind.MISSED_MATCH))
    assert genuine > missed, (
        f"{missed} missed matches against {genuine} genuine exceptions"
    )


def test_no_register_row_is_unmatched_without_the_key_being_asked(report):
    assert not report.unmatched_of(UnmatchedKind.UNVERIFIABLE)


# -- the failure the IMS split exists to prevent --------------------------


def test_no_supplier_is_chased_for_an_invoice_we_excluded_ourselves(report):
    wrong = report.wrongly_chased
    assert not wrong, "\n\n".join(r.describe() for r in wrong)


# -- the report itself ----------------------------------------------------


def test_the_evaluation_renders_precision_before_recall(report):
    text = render_evaluation(report)
    assert "FALSE MATCHES" in text
    assert "PRECISION BY TIER" in text
    assert "RECALL" in text
    assert text.index("FALSE MATCHES") < text.index("PRECISION BY TIER")
    assert text.index("PRECISION BY TIER") < text.index("RECALL")


def test_the_evaluation_names_every_tier_that_fired(report):
    text = render_evaluation(report)
    for tier in MatchTier:
        assert tier.label in text


# -- the gated transposition rule, on real fixtures -----------------------

TRANSPOSITION_NOTE = "read the wrong way round"


def test_every_transposition_resolved_pairing_is_correct(result, report):
    """The rule fires 12 times on these fixtures. All twelve must be right."""
    resolved = {
        m.books.doc_id
        for m in result.matches
        if any(TRANSPOSITION_NOTE in e.note for e in m.evidence)
    }
    assert resolved, "the rule no longer fires; the fixtures have drifted"
    judged = [v for v in report.verdicts if v.match.books.doc_id in resolved]
    assert len(judged) == len(resolved)
    assert all(v.verdict is Verdict.TRUE for v in judged), [
        v.describe() for v in judged if v.verdict is not Verdict.TRUE
    ]


def test_a_transposition_only_resolves_when_nothing_else_is_in_doubt(result):
    """The gate: supplier, number and amount must already agree exactly."""
    from itc_guard.matching.engine import Agreement

    for match in result.matches:
        if not any(TRANSPOSITION_NOTE in e.note for e in match.evidence):
            continue
        by_field = {e.field: e for e in match.evidence}
        assert by_field["supplier GSTIN"].agreement is Agreement.EXACT
        assert by_field["document number"].agreement is Agreement.EXACT
        assert by_field["taxable value"].agreement is Agreement.EXACT


def test_a_row_the_gate_declines_is_never_blamed_on_the_supplier(result):
    """Refusing to pair must not turn into an accusation.

    A date the register may have read the wrong way round is not evidence that
    the supplier failed to file - and GSTR-2B holding the same document number
    from the same supplier is evidence that they did.
    """
    from itc_guard.matching.engine import ExceptionCategory

    blamed = ExceptionCategory.MISSING_IN_2B_SUPPLIER_NOT_FILED
    for row in result.exceptions:
        if row.side != "books" or row.match is not None:
            continue
        if row.category is not blamed:
            continue
        for miss in row.near_misses:
            assert "date" not in miss.blocked_by.lower(), row.describe()
