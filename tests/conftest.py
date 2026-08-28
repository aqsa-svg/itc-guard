"""Shared fixtures, and the one thing a fresh clone will not have.

`tests/fixtures/real/` needs a genuine GSTR-2B and its register, from a
third-party repository that states no licence. This project uses them and
does not redistribute them, so a clone arrives without them and everything
that depends on them has to say so rather than fail with a missing file - or,
far worse, quietly pass on nothing.

    python tools/fetch_real_fixture.py
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parent / "fixtures"
REAL = FIXTURES / "real"

#: The two files that are not ours. Everything else in that directory - the
#: answer key, the confirmed column mapping, the review sheet - is our own
#: work and is committed.
THIRD_PARTY = (REAL / "2b.json", REAL / "b2b.csv")

FETCH = "python tools/fetch_real_fixture.py"


def real_fixture_present() -> bool:
    return all(path.exists() for path in THIRD_PARTY)


#: Apply to a test, or as `pytestmark`, when it cannot run without them.
needs_real_fixture = pytest.mark.skipif(
    not real_fixture_present(),
    reason=(
        "the third-party GSTR-2B fixture is not in this repository by design. "
        f"Fetch it with:  {FETCH}"
    ),
)


@pytest.fixture(scope="session")
def real_export() -> Path:
    if not real_fixture_present():
        pytest.skip(f"third-party fixture absent; fetch it with: {FETCH}")
    return REAL / "2b.json"


@pytest.fixture(scope="session")
def real_register() -> Path:
    if not real_fixture_present():
        pytest.skip(f"third-party fixture absent; fetch it with: {FETCH}")
    return REAL / "b2b.csv"


@pytest.fixture(scope="session")
def real_mapping():
    """The column mapping a person confirmed for the real register.

    Built here once rather than in four test modules, each of which had its
    own copy of the same twenty lines.
    """
    if not real_fixture_present():
        pytest.skip(f"third-party fixture absent; fetch it with: {FETCH}")

    from itc_guard.parsers.purchase_register import (
        ColumnProposal,
        SchemaMapping,
        infer_schema,
        load_rows,
    )

    recorded = json.loads(
        (REAL / "register_mapping.json").read_text(encoding="utf-8")
    )
    rows, _digest, _sheet = load_rows(REAL / "b2b.csv")
    inferred = infer_schema(rows, header_row=recorded["header_row"])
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
            for name, index in recorded["columns"].items()
        },
        unmapped_columns=tuple(
            i
            for i in range(len(inferred.headers))
            if i not in set(recorded["columns"].values())
        ),
    )
