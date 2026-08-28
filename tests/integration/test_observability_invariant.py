"""One rule, checked over every row this tool can produce.

The tool must never tell somebody to chase a supplier who filed on time.
"The supplier may not have filed yet" is that same wrong advice in a softer
voice, and it is at its worst when the row's own near-miss line names the
document sitting in the loaded export directly beneath it. A reader who
believes the headline picks up the phone; a reader who reads three lines down
finds the invoice.

This is checked as a property of every exception row on both fixture sets
rather than as a case-by-case assertion, because the shape of the bug is one
branch running before the evidence that contradicts it - and that can be
reintroduced anywhere, by a change to the classifier that looks unrelated.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from itc_guard import pipeline
from itc_guard.matching.engine import ExceptionCategory
from itc_guard.parsers.purchase_register import (
    ColumnProposal,
    SchemaMapping,
    infer_schema,
    load_rows,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
REAL = FIXTURES / "real"


def _period_of(document) -> str:
    when = document.document_date
    return f"{when.month:02d}{when.year}" if when else ""


def violations(result, portal) -> "list[str]":
    """Rows that say "too early to tell" about a filing we are holding.

    Two ways a row can break the rule, and both are reported by name so a
    failure says which document to look at rather than only that one exists:
    the supplier filed for the period at all, or the row's own near-miss names
    a document they filed for it.
    """
    filed = {
        (doc.supplier_gstin.upper(), doc.supplier_filing_period) for doc in portal
    }
    broken: list[str] = []
    for row in result.exceptions:
        if row.category is not ExceptionCategory.NOT_YET_OBSERVABLE:
            continue
        book = row.document
        period = _period_of(book)
        supplier = book.supplier_gstin.upper()
        if (supplier, period) in filed:
            broken.append(
                f"{book.document_number} ({supplier}): they filed for {period} "
                "and that export is loaded, yet the row says it is too early "
                "to tell"
            )
            continue
        for miss in row.near_misses:
            candidate = miss.candidate
            if (
                candidate.supplier_gstin.upper() == supplier
                and candidate.supplier_filing_period == period
            ):
                broken.append(
                    f"{book.document_number} ({supplier}): the near-miss names "
                    f"{candidate.document_number}, filed for {period}, yet the "
                    "row says it is too early to tell"
                )
                break
    return broken


# -- the real export ------------------------------------------------------


@pytest.fixture(scope="module")
def real_run(real_export, real_register, real_mapping):
    return pipeline.run(
        export_paths=[real_export],
        register_path=real_register,
        mapping=real_mapping,
    )


def test_no_row_defers_judgement_on_a_real_filing_we_are_holding(real_run):
    """The pair that exposed this: five rows, all of them wrong the same way."""
    broken = violations(real_run.reconciliation, list(real_run.effective))
    assert broken == [], "\n".join(broken)


def test_the_real_pair_still_defers_where_it_genuinely_should(real_run):
    """The fix must not have simply deleted the category.

    One export means one filing per supplier, so most of the register is
    genuinely beyond what a single 2B can settle. If this ever reaches zero,
    the tool has started claiming knowledge it does not have.
    """
    deferred = [
        row
        for row in real_run.reconciliation.exceptions
        if row.category is ExceptionCategory.NOT_YET_OBSERVABLE
    ]
    assert deferred, "nothing is deferred any more, which cannot be right"


# -- the synthetic fixtures -----------------------------------------------


@pytest.fixture(scope="module")
def synthetic_run():
    exports = sorted((FIXTURES / "gstr2b").glob("*.json"))
    assert exports, "run tools/generate_synthetic_gstr2b.py first"
    return pipeline.run(
        export_paths=exports,
        register_path=FIXTURES / "registers" / "synthetic_purchase_register.xlsx",
        ims_path=FIXTURES / "synthetic_ims_actions.json",
    )


def test_no_row_defers_judgement_on_a_synthetic_filing_we_are_holding(
    synthetic_run,
):
    """Fifteen periods and every awkward case the generator plants on purpose."""
    broken = violations(synthetic_run.reconciliation, list(synthetic_run.effective))
    assert broken == [], "\n".join(broken)
