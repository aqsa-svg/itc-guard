"""Print the statutory module's verdicts for four representative suppliers.

Run with:  python tools/demo_statutory.py
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from itc_guard.statutory import (  # noqa: E402
    FilingObservation,
    PunctualityAssessor,
    ReturnPeriod,
)

SUPPLIERS: dict[str, tuple[str, list[tuple[str, date | None]]]] = {
    "QRMP filer, always on the 13th": (
        "29AABCS1429B1ZQ",
        [
            ("062026", date(2026, 7, 13)),
            ("092026", date(2026, 10, 13)),
            ("122026", date(2027, 1, 13)),
        ],
    ),
    "Monthly filer, one badly late month": (
        "27AACCM9910H1ZD",
        [
            ("072026", date(2026, 8, 11)),
            ("082026", date(2026, 9, 10)),
            ("092026", date(2026, 10, 11)),
            ("102026", date(2026, 11, 29)),
        ],
    ),
    "QRMP filer who took up IFF (cadence ambiguous)": (
        "33AAECR2233F1ZV",
        [
            ("062026", date(2026, 7, 13)),
            ("092026", date(2026, 10, 13)),
            ("122026", date(2027, 1, 13)),
            ("012027", date(2027, 3, 28)),
        ],
    ),
    "New supplier, one period only": (
        "06AAGCN7788K1ZP",
        [("092026", date(2026, 12, 25))],
    ),
}


def main() -> None:
    assessor = PunctualityAssessor()

    for title, (gstin, filings) in SUPPLIERS.items():
        observations = [
            FilingObservation(
                supplier_gstin=gstin,
                return_period=ReturnPeriod.parse(period),
                filing_date=filed,
            )
            for period, filed in filings
        ]
        result = assessor.assess_supplier(observations)

        print("=" * 78)
        print(f"{title}\n  {gstin}")
        print(f"  {result.summary}")
        print("-" * 78)
        for verdict in result.verdicts:
            cadence = result.cadence_timeline.for_period(verdict.return_period)
            print(
                f"  {verdict.return_period.label:>9}  "
                f"{verdict.outcome.value:<28}  "
                f"cadence={cadence.cadence.value}/{cadence.confidence.value}"
            )
            print(f"             {verdict.explanation}")
        print()


if __name__ == "__main__":
    main()
