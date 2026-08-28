"""Score the matcher against the real-data answer key.

Run with:  python tools/evaluate_real.py

The figure that matters is recall against the *ceiling* - the pairs that
actually exist - not against every register row. A GSTR-2B is organised by
filing date and a purchase register by purchase date, so the two are partly
disjoint by construction, and a register row whose invoice is not in the
export cannot be matched by anything.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from itc_guard import pipeline  # noqa: E402
from itc_guard.evaluation.real_key import RealAnswerKey, score_against  # noqa: E402

sys.path.insert(0, str(ROOT / "tools"))
from propose_real_pairs import confirmed_mapping  # noqa: E402

REAL = ROOT / "tests" / "fixtures" / "real"
RULE = "=" * 78
THIN = "-" * 78


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, default=REAL)
    parser.add_argument("--detail", type=int, default=8)
    args = parser.parse_args()

    key = RealAnswerKey.load(args.fixtures / "answer_key.json")
    result = pipeline.run(
        export_paths=[args.fixtures / "2b.json"],
        register_path=args.fixtures / "b2b.csv",
        mapping=confirmed_mapping(
            args.fixtures / "b2b.csv", args.fixtures / "register_mapping.json"
        ),
    )
    score = score_against(result.reconciliation, key)

    print(RULE)
    print("ITC GUARD - MATCHER AGAINST THE REAL ANSWER KEY")
    print(RULE)
    print()
    print(f"  Basis: {score.basis}")
    if not key.is_reviewed:
        print("  These pairs were proposed by machine and are NOT yet confirmed")
        print("  by hand. Treat every figure below as provisional.")
    print()

    print(
        "THE CEILING"
        if key.is_reviewed
        else "THE CEILING, UNDER BOTH PROPOSAL BANDS"
    )
    print(THIN)
    print(f"  {key.ceiling_summary()}")
    print()
    for line in key.ceiling_range():
        print(line)
    print()
    print(f"  suppliers on both sides      {len(key.shared_suppliers)}")
    print(f"  register-only suppliers      {len(key.register_only_suppliers)}")
    print(f"  GSTR-2B-only suppliers       {len(key.portal_only_suppliers)}")
    print(
        f"  register docs with no counterpart even inside a shared supplier  "
        f"{len(key.register_without_candidate)}"
    )
    print()

    print("PRECISION AND RECALL")
    print(THIN)
    print(f"  true pairings          {len(score.true_matches)}")
    print(f"  false pairings         {len(score.false_matches)}")
    print(f"  unjudged               {len(score.unjudged)}")
    precision = score.precision
    print(
        f"  precision              "
        f"{'n/a' if precision is None else f'{precision:.1%}'}"
    )
    print()
    recall = score.recall_against_ceiling
    strict = score.recall_against_strict_ceiling
    coverage = score.coverage_of_register
    if key.is_reviewed:
        print(
            f"  recall                     "
            f"{'n/a' if recall is None else f'{recall:.1%}'}"
            f"   ({len(score.true_matches)} of {score.ceiling} confirmed pairs)"
        )
        print(
            f"    against the strict subset  "
            f"{'n/a' if strict is None else f'{strict:.1%}'}"
            f"   ({score.true_within_strict} of {score.strict_ceiling}) - footnote"
        )
    else:
        print(
            f"  recall vs strict ceiling   "
            f"{'n/a' if strict is None else f'{strict:.1%}'}"
            f"   ({score.true_within_strict} of {score.strict_ceiling})"
        )
        print(
            f"  recall vs relative ceiling "
            f"{'n/a' if recall is None else f'{recall:.1%}'}"
            f"   ({len(score.true_matches)} of {score.ceiling})"
        )
    print(
        f"  coverage of register       "
        f"{'n/a' if coverage is None else f'{coverage:.1%}'}"
        f"   ({len(score.true_matches)} of {score.register_total} rows)"
    )
    print()

    print("SURFACED TO THE USER - A DIFFERENT QUESTION FROM RECALL")
    print(THIN)
    print("  Recall counts pairings. This counts whether the row reached the")
    print("  user as a line they can act on: paired, or reported under a")
    print("  headline that says the document IS in the 2B and names it. The")
    print("  two are kept apart on purpose. A row whose amounts disagree is")
    print("  never paired, and is often the most valuable line in the report -")
    print("  somebody has to decide which of the two figures is right.")
    print()
    rate = score.surfaced_rate
    print(f"  paired                      {len(score.true_matches):>4}")
    print(f"  unpaired but reported       {len(score.surfaced_unpaired):>4}")
    print("  " + "-" * 30)
    print(
        f"  surfaced                    {score.surfaced:>4}"
        f"   of {score.ceiling}"
        f"   ({'n/a' if rate is None else f'{rate:.1%}'})"
    )
    print()
    print(
        f"  contradicting themselves      {len(score.named_under_wrong_headline):>2}"
        "   named a document under a headline denying it was filed"
    )
    for item in score.named_under_wrong_headline[: args.detail]:
        print(
            f"    {item.pair.register_number!r} -> "
            f"{item.pair.portal_number!r}   headline: {item.category}"
        )
    print(
        f"  named without a claim         {len(score.named_without_a_claim):>2}"
        "   headline points at no 2B row, which here is honest"
    )
    for item in score.named_without_a_claim[: args.detail]:
        print(
            f"    {item.pair.register_number!r} -> "
            f"{item.pair.portal_number!r}   headline: {item.category}"
        )
    print()
    if score.silent:
        print(
            f"  Never mentioned at all: {len(score.silent)} row(s). These are "
            "the ones that vanish."
        )
        for item in score.silent[: args.detail]:
            print(
                f"    {item.pair.register_number!r} -> "
                f"{item.pair.portal_number!r}   headline: "
                f"{item.category or 'no exception row'}"
            )
        print()

    if score.by_tier:
        print(f"  {'tier':<28}{'true':>6}{'false':>7}{'unjudged':>10}")
        for tier, counts in sorted(score.by_tier.items()):
            print(
                f"  {tier:<28}{counts['true']:>6}{counts['false']:>7}"
                f"{counts['unjudged']:>10}"
            )
        print()

    if score.false_matches:
        print("FALSE PAIRINGS")
        print(THIN)
        for match, note in score.false_matches[: args.detail]:
            rows = list(match.books.provenance.source_row_numbers)
            print(f"  register {rows} {match.books.document_number!r}")
            print(f"    {note}")
            print(f"    {match.reason[:150]}")
        print()

    if score.missed:
        print("PAIRS THE KEY SAYS EXIST THAT WERE NOT FOUND")
        print(THIN)
        for pair in score.missed[: args.detail]:
            print(
                f"  {pair.supplier_gstin}  register {list(pair.register_rows)} "
                f"{pair.register_number!r} -> 2B {pair.portal_number!r}"
            )
            print(f"    {'; '.join(pair.evidence)}")
        if len(score.missed) > args.detail:
            print(f"  ... and {len(score.missed) - args.detail} more")
        print()

    print(RULE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
