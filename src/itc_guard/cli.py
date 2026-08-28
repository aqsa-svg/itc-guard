"""Command line entry points.

Only ``--diagnose`` for now. It exists because the riskiest moment in this
tool's life is the first real GSTR-2B export: if the portal's field names are
not the ones the parser looks for, nothing crashes - the figures just come out
quietly wrong. So the first run should produce no figures at all.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .diagnose import diagnose


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(
        prog="itc-guard",
        description="Reconcile a purchase register against GSTR-2B.",
    )
    parser.add_argument(
        "--diagnose",
        action="store_true",
        help=(
            "Report what an export contains - matched aliases, absent fields, "
            "section counts, eligibility states - and nothing else. No "
            "reconciliation, no figures."
        ),
    )
    parser.add_argument(
        "paths",
        nargs="+",
        type=Path,
        help="GSTR-2B export files, or directories of them.",
    )
    args = parser.parse_args(argv)

    files: list[Path] = []
    for path in args.paths:
        if path.is_dir():
            files.extend(sorted(path.glob("*.json")))
        else:
            files.append(path)

    missing = [f for f in files if not f.exists()]
    if missing:
        for path in missing:
            print(f"no such file: {path}", file=sys.stderr)
        return 2
    if not files:
        print("no JSON exports found in the paths given", file=sys.stderr)
        return 2

    if not args.diagnose:
        parser.error(
            "only --diagnose is available from the command line. Run the "
            "reconciliation with `streamlit run app.py`."
        )

    print(diagnose(files))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
