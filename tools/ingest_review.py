"""Apply a reviewed review sheet to the real-data answer key.

Run with:  python tools/ingest_review.py [--sheet path/to/review_sheet.csv]

The answer key ships with every verdict set to ``proposed``, because a machine
proposing a pair and a person confirming it are not the same claim. This is
the step that turns one into the other: it reads back the sheet with the
verdicts filled in, stores each verdict together with the one line the
reviewer wrote to justify it, and rewrites ``answer_key.json``.

Nothing is applied on trust. A verdict with no reason is refused, and so is a
row whose stated 2B document no longer agrees with the key - which is what a
sheet edited out of alignment looks like. Every row of the sheet is reported
in exactly one bucket, so a review that half-landed cannot look like one that
landed.

By default the key is only written when every row was accepted. Pass
``--partial`` to store what was accepted and keep the rest as proposals.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from itc_guard.evaluation.real_key import (  # noqa: E402
    RealAnswerKey,
    ingest_review,
    review_sheet,
)

REAL = ROOT / "tests" / "fixtures" / "real"
THIN = "-" * 78


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, default=REAL)
    parser.add_argument(
        "--sheet",
        type=Path,
        default=None,
        help="the reviewed CSV (default: review_sheet.csv in --fixtures)",
    )
    parser.add_argument(
        "--partial",
        action="store_true",
        help="write the key even if some rows were refused",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would change without writing anything",
    )
    args = parser.parse_args()

    key_path = args.fixtures / "answer_key.json"
    sheet_path = args.sheet or (args.fixtures / "review_sheet.csv")

    key = RealAnswerKey.load(key_path)
    report = ingest_review(key, sheet_path.read_text(encoding="utf-8"))

    print(f"Reading {sheet_path}")
    print(f"Against {key_path}")
    print()
    print(f"  applied      {len(report.applied):>4}   "
          f"({report.confirmed} confirmed, {report.rejected} rejected)")
    print(f"  unchanged    {len(report.unchanged):>4}")
    print(f"  refused      {len(report.refused):>4}")
    print(f"  pairs not in the sheet at all  {len(report.missing_from_sheet)}")
    print()

    if report.refused:
        print("REFUSED - nothing on these lines was applied")
        print(THIN)
        for where, why in report.refused:
            print(f"  {where}")
            print(f"    {why}")
        print()

    if report.missing_from_sheet:
        print("PAIRS THE SHEET DID NOT MENTION - left as they were")
        print(THIN)
        for rows in report.missing_from_sheet[:20]:
            print(f"  register rows {rows}")
        if len(report.missing_from_sheet) > 20:
            print(f"  ... and {len(report.missing_from_sheet) - 20} more")
        print()

    if args.dry_run:
        print("Dry run: nothing written.")
        return 0 if report.ok else 1

    if report.refused and not args.partial:
        print(
            "Refusing to write the key while any row is unaccounted for. Fix "
            "the sheet, or pass --partial to store what was accepted and keep "
            "the rest as proposals.",
            file=sys.stderr,
        )
        return 1

    key.save(key_path)
    (args.fixtures / "review_sheet.csv").write_text(
        review_sheet(key), encoding="utf-8"
    )
    print(f"Wrote {key_path.name} and review_sheet.csv.")
    print(f"  {key.basis}")
    if key.is_reviewed:
        print()
        print("The key is now fully reviewed. Regenerate the scorecards:")
        print("  python tools/write_scorecards.py")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
