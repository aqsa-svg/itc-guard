"""Score the matcher against the synthetic answer key.

Run with:  python tools/evaluate_matcher.py

Coverage is not correctness. This prints precision per tier, recall against
the pairs the key says exist, and every false match with the evidence that
produced it.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from itc_guard import pipeline  # noqa: E402
from itc_guard.evaluation import AnswerKey, evaluate, render_evaluation  # noqa: E402
from itc_guard.report import render  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fixtures", type=Path, default=ROOT / "tests" / "fixtures"
    )
    parser.add_argument("--detail", type=int, default=6)
    parser.add_argument(
        "--with-report",
        action="store_true",
        help="also print the user-facing reconciliation report",
    )
    args = parser.parse_args()

    result = pipeline.run(
        export_paths=sorted((args.fixtures / "gstr2b").glob("*.json")),
        register_path=(
            args.fixtures / "registers" / "synthetic_purchase_register.xlsx"
        ),
        ims_path=args.fixtures / "synthetic_ims_actions.json",
    )
    if not result.ok or result.reconciliation is None:
        print(render(result))
        return 1

    key = AnswerKey.load(args.fixtures / "synthetic_ground_truth.json")
    report = evaluate(result.reconciliation, key)
    print(render_evaluation(report, detail=args.detail))

    if args.with_report:
        print()
        print(render(result))

    # A false match in a tier that does not guess is a logic error.
    from itc_guard.evaluation.report import STRICT_TIERS

    strict_false = sum(len(report.false_matches_in(t)) for t in STRICT_TIERS)
    return 1 if strict_false else 0


if __name__ == "__main__":
    raise SystemExit(main())
