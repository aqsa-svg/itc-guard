"""Propose an answer key for the real export/register pair.

Run with:  python tools/propose_real_pairs.py

Writes two files next to the fixtures:

* ``answer_key.json``  - every proposal, each marked ``proposed``
* ``review_sheet.csv`` - the same pairs for a person to work through

Pairs are proposed on supplier, amount and date proximity **only**. Document
numbers are deliberately not consulted: that is the field the matcher is being
measured on, and using it here would be marking our own homework.

Nothing this writes is a fact until somebody changes the verdicts by hand.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from itc_guard.evaluation.real_key import (  # noqa: E402
    RealAnswerKey,
    propose_pairs,
    review_sheet,
)
from itc_guard.parsers.gstr2b import parse_file  # noqa: E402
from itc_guard.parsers.purchase_register import (  # noqa: E402
    ColumnProposal,
    SchemaMapping,
    infer_schema,
    load_rows,
    read_register,
)

REAL = ROOT / "tests" / "fixtures" / "real"


def confirmed_mapping(register: Path, spec: Path) -> SchemaMapping:
    """The mapping a person confirmed for this register, read from disk."""
    recorded = json.loads(spec.read_text(encoding="utf-8"))
    rows, _digest, _sheet = load_rows(register)
    inferred = infer_schema(rows, header_row=recorded["header_row"])
    columns = recorded["columns"]
    return SchemaMapping(
        header_row=recorded["header_row"],
        headers=inferred.headers,
        proposals={
            name: ColumnProposal(
                field=name,
                column_index=index,
                header=inferred.headers[index],
                confidence=1.0,
                evidence=("confirmed by hand; see register_mapping.json",),
            )
            for name, index in columns.items()
        },
        unmapped_columns=tuple(
            i for i in range(len(inferred.headers)) if i not in set(columns.values())
        ),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, default=REAL)
    parser.add_argument(
        "--force",
        action="store_true",
        help="overwrite an answer key that already carries hand-set verdicts",
    )
    args = parser.parse_args()

    export_path = args.fixtures / "2b.json"
    register_path = args.fixtures / "b2b.csv"
    key_path = args.fixtures / "answer_key.json"

    if key_path.exists() and not args.force:
        existing = RealAnswerKey.load(key_path)
        if existing.confirmed or existing.rejected:
            print(
                f"{key_path.name} already carries hand-set verdicts "
                f"({len(existing.confirmed)} confirmed, "
                f"{len(existing.rejected)} rejected). Refusing to overwrite "
                "somebody's review; pass --force if that is really what you "
                "want.",
                file=sys.stderr,
            )
            return 1

    export = parse_file(export_path)
    register = read_register(
        register_path,
        mapping=confirmed_mapping(
            register_path, args.fixtures / "register_mapping.json"
        ),
    )

    key = propose_pairs(
        books=list(register.documents),
        portal=list(export.documents),
        export_file=export_path.name,
        register_file=register_path.name,
    )
    key.save(key_path)
    (args.fixtures / "review_sheet.csv").write_text(
        review_sheet(key), encoding="utf-8"
    )

    unambiguous = [p for p in key.pairs if p.is_unambiguous]
    print(f"register documents        {key.register_total}")
    print(f"GSTR-2B documents         {key.portal_total}")
    print(f"suppliers on both sides   {len(key.shared_suppliers)}")
    print(f"  register only           {len(key.register_only_suppliers)}")
    print(f"  GSTR-2B only            {len(key.portal_only_suppliers)}")
    print()
    print(f"pairs proposed            {len(key.pairs)}")
    print(f"  unambiguous             {len(unambiguous)}")
    print(f"  needing a human look    {len(key.pairs) - len(unambiguous)}")
    print()
    print(f"register docs in a shared supplier with no candidate  "
          f"{len(key.register_without_candidate)}")
    print(f"GSTR-2B docs in a shared supplier with no candidate   "
          f"{len(key.portal_without_candidate)}")
    print()
    print(key.ceiling_summary())
    print()
    for line in key.ceiling_range():
        print(line)
    print()
    print(f"Wrote {key_path} and review_sheet.csv.")
    print("Every verdict is 'proposed'. Set them by hand before relying on it.")
    print("Fill in the 'verdict' and 'reason' columns, then run:")
    print("  python tools/ingest_review.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
