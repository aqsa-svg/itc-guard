"""The parser against a real GSTR-2B export, and the shapes it actually has.

Everything else in `tests/fixtures/` we wrote ourselves, so it can only prove
the parser agrees with our own assumptions. `tests/fixtures/real/2b.json` is a
genuine portal export from a third party (see its README). It is the only
evidence in the repository that our field names are the portal's field names.

The combinations below are not invented. They are the six that occur in that
file, at the counts they occur, and they are pinned here so a later change to
the parser has to keep working against real data rather than against a fixture
we could have quietly bent to fit.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from itc_guard.models.enums import ItcEligibility
from itc_guard.parsers.gstr2b import parse_file, parse_payload

from tests.conftest import needs_real_fixture

REAL = Path(__file__).resolve().parent / "fixtures" / "real"
EXPORT = REAL / "2b.json"

#: Every test here reads the real export. Without it there is nothing to
#: assert against, and asserting against a substitute we wrote would
#: defeat the only external check this project has.
pytestmark = needs_real_fixture


@pytest.fixture(scope="module")
def parsed():
    return parse_file(EXPORT)


# -- the file is what the README says it is -------------------------------


def test_the_real_export_is_not_marked_synthetic(parsed):
    """It must never acquire the marker our own fixtures carry."""
    assert parsed.is_synthetic is False
    raw = json.loads(EXPORT.read_text(encoding="utf-8"))
    assert "_synthetic" not in raw


def test_it_parses_completely(parsed):
    assert len(parsed.documents) == 80
    assert parsed.skipped == ()
    assert parsed.conservation_holds()
    assert parsed.return_period == "012022"


# -- zero-valued tax keys are simply absent -------------------------------

#: The six tax-key combinations in the real export, and how many line items
#: carry each. Read off the file, not chosen.
REAL_COMBINATIONS = {
    ("cgst", "sgst", "cess"): 69,
    ("igst", "cgst", "sgst", "cess"): 18,
    ("igst", "cess"): 3,
    ("igst",): 1,
    ("cgst", "sgst"): 1,
    ("igst", "cgst", "sgst"): 1,
}


def test_the_real_files_tax_key_combinations_are_what_we_expect(parsed):
    assert dict(parsed.fields.item_combinations) == REAL_COMBINATIONS
    assert parsed.fields.item_rows == sum(REAL_COMBINATIONS.values()) == 93


def test_an_absent_tax_key_reads_as_zero_and_never_raises():
    """The common case: the portal omits the key rather than writing zero."""
    for combination in REAL_COMBINATIONS:
        item = {"num": 1, "rt": 18, "txval": 1000}
        for component in combination:
            item[component] = 180
        payload = {
            "data": {
                "rtnprd": "012022",
                "gstin": "22AEZPA0778G1ZF",
                "docdata": {
                    "b2b": [
                        {
                            "ctin": "22ABRPN7104Q1Z5",
                            "trdnm": "A Supplier",
                            "supprd": "012022",
                            "supfildt": "10-02-2022",
                            "inv": [
                                {
                                    "inum": "1",
                                    "dt": "04-01-2022",
                                    "typ": "R",
                                    "rev": "N",
                                    "itcavl": "Y",
                                    "rsn": "",
                                    "items": [item],
                                }
                            ],
                        }
                    ]
                },
            }
        }
        result = parse_payload(payload, file_name="probe.json")  # must not raise
        doc = result.documents[0]
        for component in ("igst", "cgst", "sgst", "cess"):
            value = getattr(doc.amounts, component)
            if component in combination:
                assert value == Decimal("180"), combination
            else:
                assert value == Decimal("0.00"), (
                    f"{component} absent from {combination} must read as zero"
                )


def test_absent_tax_keys_are_not_counted_as_missing_fields(parsed):
    """70 of 93 lines have no igst. That is the data, not 70 findings."""
    for component in ("igst", "cgst", "sgst", "cess"):
        assert component not in parsed.fields.absent
    assert parsed.fields.tax_absent["igst"] == 70
    assert parsed.fields.tax_absent["cgst"] == 4
    assert parsed.fields.tax_absent["sgst"] == 4
    assert parsed.fields.tax_absent["cess"] == 3


def test_absent_tax_keys_trip_no_warning_at_all(parsed):
    from itc_guard.diagnose import diagnose

    assert not parsed.fields.notable_absences
    assert parsed.fields.rows_with_no_tax_named == []
    alarms = diagnose([EXPORT]).split("FILES")[0]
    for component in ("igst", "cgst", "sgst", "cess"):
        assert f"{component} absent" not in alarms


def test_a_line_with_no_nameable_tax_is_a_finding_not_a_zero():
    """The one absence that does mean something: none of them matched."""
    payload = {
        "data": {
            "rtnprd": "012022",
            "gstin": "22AEZPA0778G1ZF",
            "docdata": {
                "b2b": [
                    {
                        "ctin": "22ABRPN7104Q1Z5",
                        "trdnm": "A Supplier",
                        "supprd": "012022",
                        "supfildt": "10-02-2022",
                        "inv": [
                            {
                                "inum": "1",
                                "dt": "04-01-2022",
                                "typ": "R",
                                "itcavl": "Y",
                                # Value present, but every tax key renamed.
                                "items": [
                                    {"num": 1, "rt": 18, "txval": 1000,
                                     "integratedTax": 180}
                                ],
                            }
                        ],
                    }
                ]
            },
        }
    }
    result = parse_payload(payload, file_name="renamed.json")
    assert len(result.fields.rows_with_no_tax_named) == 1

    from itc_guard.diagnose import diagnose

    text = diagnose([EXPORT])
    assert "no tax component this parser can name" not in text.split("FILES")[0]


# -- rsn: present as empty, which is not the same as absent ---------------


def test_rsn_is_present_as_an_empty_string_on_every_record(parsed):
    """The portal answers the question with 'nothing applies', not silence."""
    assert parsed.fields.empty["ineligibility_reason"] == 80
    assert parsed.fields.absent.get("ineligibility_reason", 0) == 0


def test_empty_and_absent_reason_codes_reach_the_same_eligibility_state():
    """Decision: '' and absent are one state in the model, two in the report.

    An empty string is not a reason code, so storing it would put a
    meaningless value in the field. Both therefore yield None. But only a
    field present-as-empty is evidence that we asked under the right name, so
    the parser records which happened and the diagnostic shows them apart.
    """
    def build(record: dict) -> dict:
        return {
            "data": {
                "rtnprd": "012022",
                "gstin": "22AEZPA0778G1ZF",
                "docdata": {
                    "b2b": [
                        {
                            "ctin": "22ABRPN7104Q1Z5",
                            "trdnm": "A Supplier",
                            "supprd": "012022",
                            "supfildt": "10-02-2022",
                            "inv": [record],
                        }
                    ]
                },
            }
        }

    base = {
        "inum": "1", "dt": "04-01-2022", "typ": "R", "itcavl": "Y",
        "items": [{"num": 1, "rt": 18, "txval": 1000, "cgst": 90, "sgst": 90}],
    }
    empty = parse_payload(build({**base, "rsn": ""}), file_name="empty.json")
    absent = parse_payload(build(dict(base)), file_name="absent.json")

    # Same state in the model.
    assert empty.documents[0].ineligibility_reason is None
    assert absent.documents[0].ineligibility_reason is None
    assert (
        empty.documents[0].itc_eligibility
        is absent.documents[0].itc_eligibility
        is ItcEligibility.ELIGIBLE
    )

    # Told apart in the observations.
    assert empty.fields.empty["ineligibility_reason"] == 1
    assert empty.fields.absent.get("ineligibility_reason", 0) == 0
    assert absent.fields.absent["ineligibility_reason"] == 1
    assert absent.fields.empty.get("ineligibility_reason", 0) == 0


# -- optional-by-design fields --------------------------------------------


def test_e_invoice_fields_are_recognised_not_reported_as_absent(parsed):
    """irn, irngendate and srctyp are on 12 of 80 records. That is by design."""
    for key in ("record.irn", "record.irngendate", "record.srctyp"):
        assert key in parsed.fields.recognised_unused_keys
        assert key not in parsed.fields.unnamed_keys
    for name in ("irn", "irngendate", "srctyp"):
        assert name not in parsed.fields.absent


def test_the_real_export_holds_no_key_we_have_no_name_for(parsed):
    """If this ever fails, the portal has added something. Read it."""
    assert parsed.fields.unnamed_keys == {}


# -- the export's own totals ----------------------------------------------


def test_the_portals_own_per_supplier_totals_are_read(parsed):
    assert len(parsed.supplier_totals) == 43
    assert len(parsed.portal_itc) == 1
    stated = parsed.portal_itc[0]
    assert stated.category == "itcavl/nonrevsup"
    assert stated.section == "b2b"
    # itcsumm carries tax but no taxable value; it must not be compared on one.
    assert "taxable value" not in stated.stated_fields


def test_our_arithmetic_agrees_with_the_export_figure_for_figure(parsed):
    """The strongest evidence available that this parser read the file right."""
    report = parsed.cross_check()
    assert report.available
    assert report.holds, [c.describe() for c in report.disagreements]
    assert len(report.checks) == 262
    assert report.unmatched_scopes == ()


def test_a_supplier_who_filed_two_late_periods_is_two_blocks_not_a_duplicate(
    parsed,
):
    """V4 Agency filed Jun-2021 and Sep-2021 on the same day in Feb 2022.

    Both land in this 2B as separate supplier blocks with separate totals, so
    the cross-check has to key on the supplier's return period as well as
    their GSTIN or it compares six documents against a total for three.
    """
    theirs = [
        t for t in parsed.supplier_totals if t.supplier_gstin == "22AAEHV9549P1ZA"
    ]
    assert len(theirs) == 2
    assert {t.return_period for t in theirs} == {"062021", "092021"}
    assert all(t.total_documents == 3 for t in theirs)

    ours = [
        d for d in parsed.documents if d.supplier_gstin == "22AAEHV9549P1ZA"
    ]
    assert len(ours) == 6
    assert {d.supplier_filing_period for d in ours} == {"062021", "092021"}


def test_a_disagreement_with_the_export_is_reported_as_ours(parsed, monkeypatch):
    """A mismatch means we parsed wrongly, and the wording must say so."""
    from itc_guard.parsers.gstr2b import SupplierTotals
    from itc_guard.models.documents import TaxAmounts
    import itc_guard.diagnose as module

    broken = SupplierTotals(
        section="b2b",
        supplier_gstin="22ABRPN7104Q1Z5",
        supplier_name="A Supplier",
        return_period="012022",
        filing_date=None,
        total_documents=999,
        amounts=TaxAmounts(taxable_value=Decimal("1")),
        stated_fields=("taxable value",),
    )
    real = module.parse_file

    def patched(path):
        result = real(path)
        result.supplier_totals = parsed.supplier_totals + (broken,)
        return result

    monkeypatch.setattr(module, "parse_file", patched)
    alarms = module.diagnose([EXPORT]).split("FILES")[0]
    assert "documents - we read" in alarms
    assert "this is our parsing, not the data" in alarms


# -- eligibility ----------------------------------------------------------


def test_every_document_in_the_real_export_is_eligible(parsed):
    states = {d.itc_eligibility for d in parsed.documents}
    assert states == {ItcEligibility.ELIGIBLE}
    assert all(d.eligibility_basis for d in parsed.documents)


# -- reconciling the real pair --------------------------------------------
#
# These pin behaviour, never the match rate. The rate on one file is a fact
# about that file, and writing it into a test would turn a number we want to
# improve into one a change has to preserve.


@pytest.fixture(scope="module")
def confirmed_mapping():
    """The mapping a user would confirm in the UI for this register."""
    from itc_guard.parsers.purchase_register import (
        ColumnProposal,
        SchemaMapping,
        infer_schema,
        load_rows,
    )

    columns = {
        "supplier_gstin": 0,
        "document_number": 1,
        "document_date": 2,
        "total": 3,
        "taxable_value": 8,
        "igst": 9,
        "cgst": 10,
        "sgst": 11,
        "cess": 12,
    }
    rows, _digest, _sheet = load_rows(REAL / "b2b.csv")
    inferred = infer_schema(rows)
    return SchemaMapping(
        header_row=inferred.header_row,
        headers=inferred.headers,
        proposals={
            name: ColumnProposal(
                field=name,
                column_index=index,
                header=inferred.headers[index],
                confidence=1.0,
                evidence=("confirmed by the user",),
            )
            for name, index in columns.items()
        },
        unmapped_columns=tuple(
            i for i in range(len(inferred.headers)) if i not in set(columns.values())
        ),
    )


@pytest.fixture(scope="module")
def reconciled(confirmed_mapping):
    from itc_guard import pipeline

    return pipeline.run(
        export_paths=[EXPORT],
        register_path=REAL / "b2b.csv",
        mapping=confirmed_mapping,
    )


def test_the_real_pair_reconciles_without_losing_anything(reconciled):
    assert reconciled.ok
    assert reconciled.register.conservation_holds()
    holds, problems = reconciled.reconciliation.conservation()
    assert holds, problems


def test_the_real_register_reads_a_month_of_alphabetic_dates(reconciled):
    """04-Jan-2022 is unambiguous, and must not be flagged as a guess."""
    documents = reconciled.register.documents
    assert all(d.document_date is not None for d in documents)
    assert not any(d.date_ambiguous for d in documents)
    assert reconciled.register.unresolved_dates == 0


def test_one_2b_period_cannot_support_a_non_filing_conclusion(reconciled):
    """The observability rule, on real data.

    With a single 2B loaded and no filing history to read a cadence from, an
    invoice absent from it proves nothing - the return may not even be due.
    Reporting those as unfiled would send this business to chase 53 suppliers
    who may have done nothing wrong.
    """
    from itc_guard.matching.engine import ExceptionCategory

    grouped = reconciled.reconciliation.by_category()
    assert ExceptionCategory.MISSING_IN_2B_SUPPLIER_NOT_FILED not in grouped
    assert grouped[ExceptionCategory.NOT_YET_OBSERVABLE]
    assert all(
        row.itc_at_risk == Decimal("0.00")
        for row in grouped[ExceptionCategory.NOT_YET_OBSERVABLE]
    )


def test_a_multi_rate_invoice_rolls_up_to_one_document(reconciled):
    """Three rows, one invoice: same supplier, number, date, three tax rates."""
    document = next(
        d for d in reconciled.register.documents if d.document_number == "30767"
    )
    assert len(document.provenance.source_row_numbers) == 3
    assert document.amounts.taxable_value == Decimal("28372.25")


def test_the_report_renders_for_the_real_pair(reconciled):
    from itc_guard.report import render

    text = render(reconciled)
    assert "SYNTHETIC TEST DATA" not in text
    assert "DO THIS NEXT" in text
    assert "Traceback" not in text
