"""Run the full reconciliation over the synthetic fixtures and print it.

    python tools/demo_reconcile.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from itc_guard import pipeline  # noqa: E402
from itc_guard.report import render  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"


def main() -> None:
    result = pipeline.run(
        export_paths=sorted((FIXTURES / "gstr2b").glob("*.json")),
        register_path=FIXTURES / "registers" / "synthetic_purchase_register.xlsx",
        ims_path=FIXTURES / "synthetic_ims_actions.json",
    )
    print(render(result))


if __name__ == "__main__":
    main()
