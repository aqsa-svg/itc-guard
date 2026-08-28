"""The real-data answer key: its two ceilings, and reading a review back in.

The key decides what "recall" means, so the two things worth testing hardest
are the knob that sets its denominator and the step that turns a machine's
proposal into a person's verdict. Both are places where an unnoticed slip
would quietly flatter the result.
"""

from __future__ import annotations

import csv
import io
import json
from decimal import Decimal
from pathlib import Path

import pytest

from itc_guard.evaluation.real_key import (
    PRESENT_IN_2B_CATEGORIES,
    RELATIVE_BAND_LABEL,
    STRICT_AMOUNT_BAND,
    STRICT_BAND_LABEL,
    ProposedPair,
    RealAnswerKey,
    ingest_review,
    propose_pairs,
    review_sheet,
    score_against,
    sheet_body,
)
from itc_guard.matching.engine import ExceptionCategory
from itc_guard.parsers.gstr2b import parse_file
from itc_guard.parsers.purchase_register import read_register

REAL = Path(__file__).resolve().parents[1] / "fixtures" / "real"


def _pair(rows, portal_number="GT/CR/3337", delta="0.00", verdict="proposed"):
    """A pair with only the fields the review machinery reads."""
    taxable = Decimal("1000.00")
    return ProposedPair(
        supplier_gstin="22AACFG1974F1ZR",
        register_rows=tuple(rows),
        register_number="3337",
        register_date=None,
        register_taxable=taxable,
        register_total_tax=Decimal("180.00"),
        portal_json_path="data.docdata.b2b[0].inv[0]",
        portal_number=portal_number,
        portal_date=None,
        portal_taxable=taxable + Decimal(delta),
        portal_total_tax=Decimal("180.00"),
        evidence=("taxable value identical",),
        verdict=verdict,
    )


def _key(*pairs):
    return RealAnswerKey(
        export_file="2b.json",
        register_file="b2b.csv",
        pairs=list(pairs),
        register_total=69,
    )


# -- the categories the surfaced metric trusts ----------------------------


def test_present_in_2b_categories_are_real_categories():
    """Held as strings so scoring cannot reach into the matcher.

    The cost of that is that a typo would silently shrink the metric, so the
    strings are checked against the enum here instead.
    """
    known = {c.value for c in ExceptionCategory}
    assert PRESENT_IN_2B_CATEGORIES <= known


def test_not_yet_observable_is_not_a_surfacing_category():
    """A headline saying the supplier may not have filed is not an answer.

    Where the document is demonstrably in the export, that headline is wrong
    however good the near-miss line beneath it reads, so it must never count
    towards the surfaced figure.
    """
    assert ExceptionCategory.NOT_YET_OBSERVABLE.value not in PRESENT_IN_2B_CATEGORIES


# -- two ceilings from one key --------------------------------------------


@pytest.fixture(scope="module")
def real_documents(real_export, real_register, real_mapping):
    """Both sides of the real pair, as the matcher sees them."""
    export = parse_file(real_export)
    register = read_register(real_register, mapping=real_mapping)
    return list(register.documents), list(export.documents)


def test_the_strict_key_is_exactly_the_wide_key_filtered(real_documents):
    """The claim that lets one stored key report two honest ceilings.

    The strict band admits nothing the wide band rejects, so proposing under
    it must give the same pairs as taking the wide key and keeping those whose
    amounts agree to a rupee. If that ever stopped holding, the strict ceiling
    reported beside the wide one would be a number from nowhere.
    """
    books, portal = real_documents
    wide = propose_pairs(books, portal)
    strict = propose_pairs(books, portal, amount_band=STRICT_AMOUNT_BAND)

    def identity(pairs):
        return {(tuple(p.register_rows), p.portal_json_path) for p in pairs}

    assert identity(strict.pairs) == identity(
        [p for p in wide.pairs if p.within_strict_band]
    )
    assert strict.ceiling == wide.strict_ceiling


def test_both_ceilings_are_reported_by_name():
    """A denominator chosen by the reporter has to be named to be checkable."""
    key = _key(_pair([1]), _pair([2], delta="500.00"))
    text = "\n".join(key.ceiling_range())
    assert STRICT_BAND_LABEL in text
    assert RELATIVE_BAND_LABEL in text
    assert "1 of 69" in text  # strict: only the pair whose amounts agree
    assert "2 of 69" in text  # relative: both


def test_the_strict_ceiling_never_exceeds_the_wide_one():
    key = _key(_pair([1]), _pair([2], delta="500.00"), _pair([3], delta="0.50"))
    assert key.strict_ceiling <= key.ceiling
    assert key.strict_ceiling == 2


# -- the real pair, as a regression --------------------------------------


def test_the_real_pair_contradicts_itself_nowhere(
    real_export, real_register, real_mapping
):
    """Five rows once named their 2B document under "may not have filed yet".

    Pinned against the real pair rather than the five documents by name, so
    that a change reintroducing the fault anywhere in the export fails here
    even if it spares those five.
    """
    from itc_guard import pipeline

    result = pipeline.run(
        export_paths=[real_export],
        register_path=real_register,
        mapping=real_mapping,
    )
    key = RealAnswerKey.load(REAL / "answer_key.json")
    score = score_against(result.reconciliation, key)

    assert score.named_under_wrong_headline == (), [
        f"{s.pair.register_number} -> {s.pair.portal_number} under {s.category}"
        for s in score.named_under_wrong_headline
    ]
    assert score.silent == ()


def test_a_reviewed_key_leads_with_the_confirmed_figure():
    """The band proposed; a person decided. Say so, and demote the band.

    While nothing is reviewed, the band is the only warrant behind the
    denominator and both settings carry equal weight. Once somebody has been
    through the pairs one at a time that is no longer true, and going on
    presenting two ceilings would understate what the key now rests on.
    """
    key = _key(
        _pair([1], verdict="confirmed"),
        _pair([2], delta="500.00", verdict="confirmed"),
    )
    for pair in key.pairs:
        pair.reason = "checked by hand"
    text = chr(10).join(key.ceiling_range())

    assert "confirmed by hand, one pair at a time" in text
    assert "Footnote" in text
    assert STRICT_BAND_LABEL in text  # kept on the record, not led with
    assert text.index("confirmed by hand") < text.index("Footnote")


def test_an_unreviewed_key_gives_both_bands_equal_weight():
    key = _key(_pair([1]), _pair([2], delta="500.00"))
    text = chr(10).join(key.ceiling_range())

    assert "Footnote" not in text
    assert "The wide band is the honest ceiling" in text


# -- reading a review back in ---------------------------------------------


def _sheet_rows(text):
    return list(csv.DictReader(io.StringIO(sheet_body(text))))


def _rewrite(text, changes):
    """Apply {register_rows: {column: value}} to a sheet and return the CSV."""
    rows = _sheet_rows(text)
    for row in rows:
        for column, value in changes.get(row["register_rows"], {}).items():
            row[column] = value
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=rows[0].keys(), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def test_a_verdict_and_its_reason_are_stored_together():
    key = _key(_pair([1]), _pair([2]))
    sheet = _rewrite(
        review_sheet(key),
        {
            "1": {"verdict": "confirmed", "reason": "same invoice, I raised the PO"},
            "2": {"verdict": "rejected", "reason": "different site, coincidence"},
        },
    )
    report = ingest_review(key, sheet)

    assert report.ok
    assert (report.confirmed, report.rejected) == (1, 1)
    assert key.pairs[0].verdict == "confirmed"
    assert key.pairs[0].reason == "same invoice, I raised the PO"
    assert key.pairs[1].verdict == "rejected"
    assert key.pairs[1].reason == "different site, coincidence"
    assert key.is_reviewed


def test_a_verdict_without_a_reason_is_refused():
    """A verdict nobody can audit is not worth storing."""
    key = _key(_pair([1]))
    sheet = _rewrite(review_sheet(key), {"1": {"verdict": "confirmed"}})
    report = ingest_review(key, sheet)

    assert not report.ok
    assert key.pairs[0].verdict == "proposed"
    assert "no reason" in report.refused[0][1]


def test_an_unknown_verdict_is_refused_not_guessed():
    key = _key(_pair([1]))
    sheet = _rewrite(
        review_sheet(key), {"1": {"verdict": "probably", "reason": "looks right"}}
    )
    report = ingest_review(key, sheet)

    assert not report.ok
    assert key.pairs[0].verdict == "proposed"


def test_a_misaligned_sheet_is_refused_rather_than_applied():
    """A row shifted by one would silently attach verdicts to the wrong pairs.

    The sheet carries the 2B document number for exactly this reason: if it
    disagrees with the key, the line is not about the pair it claims to be
    about and nothing on it can be trusted.
    """
    key = _key(_pair([1]), _pair([2], portal_number="GT/CR/3338"))
    sheet = _rewrite(
        review_sheet(key),
        {
            "1": {
                "verdict": "confirmed",
                "reason": "yes",
                "portal_number": "SOMETHING/ELSE",
            }
        },
    )
    report = ingest_review(key, sheet)

    assert not report.ok
    assert "misaligned" in report.refused[0][1]
    assert key.pairs[0].verdict == "proposed"


def test_a_file_that_is_not_a_review_sheet_is_refused():
    key = _key(_pair([1]))
    report = ingest_review(key, "supplier,amount\nACME,100\n")

    assert not report.ok
    assert "does not look like a review sheet" in report.refused[0][1]
    assert key.pairs[0].verdict == "proposed"


def test_every_sheet_row_lands_in_exactly_one_bucket():
    """The same conservation rule the rest of the tool works under."""
    key = _key(_pair([1]), _pair([2]), _pair([3]))
    sheet = _rewrite(
        review_sheet(key),
        {
            "1": {"verdict": "confirmed", "reason": "checked against the PO"},
            "2": {"verdict": "rejected"},  # no reason: refused
            # 3 left as proposed: unchanged
        },
    )
    report = ingest_review(key, sheet)

    assert len(report.applied) + len(report.refused) + len(report.unchanged) == 3


def test_pairs_the_sheet_never_mentions_are_reported_not_forgotten():
    key = _key(_pair([1]), _pair([2]))
    sheet = review_sheet(_key(_pair([1])))
    report = ingest_review(key, sheet)

    assert report.missing_from_sheet == ["2"]


def test_a_reason_containing_a_comma_survives_the_round_trip():
    key = _key(_pair([1]))
    reason = "same invoice, rebilled after the site visit"
    sheet = _rewrite(
        review_sheet(key), {"1": {"verdict": "confirmed", "reason": reason}}
    )
    ingest_review(key, sheet)
    assert key.pairs[0].reason == reason

    # And it must still be there when the sheet is written out again.
    again = _sheet_rows(review_sheet(key))
    assert again[0]["reason"] == reason
    assert again[0]["verdict"] == "confirmed"


def test_regenerating_the_sheet_does_not_discard_a_partial_review():
    key = _key(_pair([1], verdict="confirmed"), _pair([2]))
    key.pairs[0].reason = "confirmed by hand earlier"
    rows = {r["register_rows"]: r for r in _sheet_rows(review_sheet(key))}

    assert rows["1"]["verdict"] == "confirmed"
    assert rows["1"]["reason"] == "confirmed by hand earlier"
    assert rows["2"]["verdict"] == "proposed"


# -- surfaced, which is deliberately not recall ---------------------------


class _Prov:
    def __init__(self, rows=(), path=""):
        self.source_row_numbers = tuple(rows)
        self.json_path = path


class _Doc:
    def __init__(self, number, rows=(), path="", side="books"):
        self.document_number = number
        self.provenance = _Prov(rows, path)
        self.side = side


class _Miss:
    def __init__(self, candidate, blocked_by):
        self.candidate = candidate
        self.blocked_by = blocked_by


class _Exc:
    def __init__(self, document, category, near_misses=()):
        self.document = document
        self.category = ExceptionCategory(category)
        self.near_misses = tuple(near_misses)


class _Recon:
    def __init__(self, matches=(), exceptions=()):
        self.matches = tuple(matches)
        self.exceptions = tuple(exceptions)


PATH = "data.docdata.b2b[0].inv[0]"


def _exception_naming(rows, category, path=PATH):
    """A books exception whose near-miss names the 2B document at `path`."""
    return _Exc(
        _Doc("3337", rows=rows),
        category,
        [_Miss(_Doc("GT/CR/3337", path=path, side="portal"), "amounts differ")],
    )


def test_an_unpaired_row_reported_as_in_the_2b_counts_as_surfaced():
    """The amounts disagree, so nothing is paired - and that is the finding.

    Somebody has to decide which of the two figures is right, and they cannot
    do that unless the row reaches them.
    """
    key = _key(_pair([1]))
    recon = _Recon(
        exceptions=[_exception_naming([1], "in_2b_but_details_disagree")]
    )
    score = score_against(recon, key)

    assert score.recall_against_ceiling == 0.0
    assert score.surfaced == 1
    assert score.surfaced_rate == 1.0
    assert score.named_under_wrong_headline == ()


def test_surfaced_and_recall_are_never_merged():
    """Two questions with two answers: paired, and reached the user."""
    key = _key(_pair([1]), _pair([2]))
    matched = _Doc("3337", rows=(1,))
    portal = _Doc("GT/CR/3337", path=PATH, side="portal")

    match = type(
        "M",
        (),
        {
            "books": matched,
            "portal": portal,
            "tier": type("T", (), {"value": "tier1_exact"})(),
        },
    )()
    recon = _Recon(
        matches=[match],
        exceptions=[_exception_naming([2], "in_2b_but_details_disagree")],
    )
    score = score_against(recon, key)

    assert len(score.true_matches) == 1
    assert score.recall_against_ceiling == 0.5
    assert score.surfaced == 2
    assert score.surfaced_rate == 1.0


def test_the_right_document_under_the_wrong_headline_counts_as_neither():
    """The detail is right and the advice contradicts it.

    A row saying the supplier may not have filed yet, whose own near-miss line
    names the document sitting in the export, is worse than a row that says
    nothing. It is not recall and it is not surfaced.
    """
    key = _key(_pair([1]))
    recon = _Recon(exceptions=[_exception_naming([1], "not_yet_observable")])
    score = score_against(recon, key)

    assert score.surfaced == 0
    assert len(score.named_under_wrong_headline) == 1
    assert score.named_under_wrong_headline[0].category == "not_yet_observable"
    assert score.silent == ()


def test_a_pair_the_report_never_mentions_is_counted_as_silent():
    key = _key(_pair([1]))
    recon = _Recon(
        exceptions=[
            _Exc(_Doc("3337", rows=(1,)), "in_books_not_in_2b__cannot_distinguish")
        ]
    )
    score = score_against(recon, key)

    assert score.surfaced == 0
    assert len(score.silent) == 1


def test_every_missed_pair_is_accounted_for_exactly_once():
    """Conservation again: a pair cannot fall between the four buckets."""
    key = _key(_pair([1]), _pair([2]), _pair([3]), _pair([4]))
    recon = _Recon(
        exceptions=[
            _exception_naming([1], "in_2b_but_details_disagree"),
            _exception_naming([2], "not_yet_observable"),
            _exception_naming([3], "in_books_not_in_2b__cannot_distinguish"),
            _Exc(_Doc("3337", rows=(4,)), "not_yet_observable"),
        ]
    )
    score = score_against(recon, key)

    assert len(score.surfaced_unpaired) == 1
    assert len(score.named_under_wrong_headline) == 1
    assert len(score.named_without_a_claim) == 1
    assert len(score.silent) == 1
    assert (
        len(score.surfaced_unpaired)
        + len(score.named_under_wrong_headline)
        + len(score.named_without_a_claim)
        + len(score.silent)
        == len(score.missed)
        == 4
    )


def test_a_careful_headline_is_not_counted_as_a_contradiction():
    """"They filed, but not this document" contradicts no near-miss.

    It declines to name a document, which is a different thing from naming the
    wrong one. Counting it as a contradiction would push the tool towards
    guessing in order to score better.
    """
    key = _key(_pair([1]))
    recon = _Recon(
        exceptions=[
            _exception_naming([1], "in_books_not_in_2b__cannot_distinguish")
        ]
    )
    score = score_against(recon, key)

    assert score.named_under_wrong_headline == ()
    assert len(score.named_without_a_claim) == 1
    assert score.surfaced == 0


def test_recall_is_reported_against_both_ceilings():
    key = _key(_pair([1]), _pair([2], delta="500.00"))
    matched = _Doc("3337", rows=(1,))
    match = type(
        "M",
        (),
        {
            "books": matched,
            "portal": _Doc("GT/CR/3337", path=PATH, side="portal"),
            "tier": type("T", (), {"value": "tier1_exact"})(),
        },
    )()
    score = score_against(_Recon(matches=[match]), key)

    assert (score.ceiling, score.strict_ceiling) == (2, 1)
    assert score.recall_against_ceiling == 0.5
    assert score.recall_against_strict_ceiling == 1.0


# -- crediting data that is not ours --------------------------------------


def test_the_sheet_credits_the_source_above_its_header():
    """The attribution travels with the identifiers, not in a README.

    A review sheet is full of real GSTINs and invoice numbers belonging to
    third parties, and it is the artefact most likely to be opened on its own
    in a spreadsheet, away from anything explaining where it came from.
    """
    key = _key(_pair([1]))
    first = review_sheet(key).splitlines()[0]

    assert first.lstrip('"').startswith("#")
    assert "github.com/vkWeb/gstr-reconciliation" in first


def test_the_credit_line_does_not_confuse_the_reader():
    """Writing it and reading it back must agree about what a comment is."""
    key = _key(_pair([1]))
    sheet = _rewrite(
        review_sheet(key), {"1": {"verdict": "confirmed", "reason": "checked"}}
    )
    report = ingest_review(key, sheet)

    assert report.ok, report.refused
    assert key.pairs[0].verdict == "confirmed"


def test_a_saved_key_carries_the_credit_inside_it(tmp_path):
    key = _key(_pair([1]))
    path = key.save(tmp_path / "answer_key.json")
    saved = json.loads(path.read_text(encoding="utf-8"))

    assert any(
        "github.com/vkWeb/gstr-reconciliation" in line
        for line in saved["_comment"]
    )


# -- what the key says about itself ---------------------------------------


def test_an_unreviewed_key_says_its_figures_are_provisional():
    key = _key(_pair([1]))
    assert "provisional" in key.basis
    assert not key.is_reviewed


def test_a_reviewed_key_drops_the_word_provisional():
    key = _key(
        _pair([1], verdict="confirmed"), _pair([2], verdict="rejected")
    )
    assert key.is_reviewed
    assert "provisional" not in key.basis
    assert "confirmed by hand" in key.basis


def test_a_rejected_pair_leaves_the_ceiling():
    """Rejecting a proposal must shrink the denominator, not just the numerator."""
    key = _key(_pair([1], verdict="confirmed"), _pair([2], verdict="rejected"))
    assert key.ceiling == 1


def test_the_reason_survives_being_saved_and_loaded(tmp_path):
    key = _key(_pair([1], verdict="confirmed"))
    key.pairs[0].reason = "the supplier rebilled it"
    path = key.save(tmp_path / "answer_key.json")

    reloaded = RealAnswerKey.load(path)
    assert reloaded.pairs[0].verdict == "confirmed"
    assert reloaded.pairs[0].reason == "the supplier rebilled it"
