"""GSTR-2B parsing: schema tolerance, and nothing dropped in silence."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from itc_guard.models import DocSection, DocType
from itc_guard.parsers.gstr2b import (
    Gstr2bParseError,
    parse_file,
    parse_payload,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "gstr2b"


def envelope(docdata: dict, period: str = "042026") -> dict:
    return {
        "_synthetic": True,
        "data": {
            "rtnprd": period,
            "gstin": "29AABCI1234A1Z7",
            "version": "1.0",
            "gendt": "14-05-2026",
            "docdata": docdata,
        },
    }


def supplier_block(entries: list[dict], key: str = "inv") -> dict:
    return {
        "ctin": "27AAKCD9988P1ZB",
        "trdnm": "Deshmukh Auto Parts",
        "supprd": "042026",
        "supfildt": "11-05-2026",
        key: entries,
    }


def invoice(**overrides) -> dict:
    base = {
        "inum": "INV/2026/1",
        "typ": "R",
        "dt": "10-04-2026",
        "val": 11800,
        "pos": "27",
        "rev": "N",
        "itcavl": "Y",
        "rsn": None,
        "items": [
            {"num": 1, "rt": 18, "txval": 10000, "igst": 1800,
             "cgst": 0, "sgst": 0, "cess": 0}
        ],
    }
    base.update(overrides)
    return base


# -- schema tolerance -----------------------------------------------------


def test_both_item_shapes_are_read():
    """items/igst and itms/iamt both appear in real exports."""
    modern = parse_payload(envelope({"b2b": [supplier_block([invoice()])]}))
    legacy = parse_payload(
        envelope(
            {
                "b2b": [
                    supplier_block(
                        [
                            invoice(
                                items=None,
                                itms=[
                                    {
                                        "num": 1,
                                        "rt": 18,
                                        "txval": 10000,
                                        "iamt": 1800,
                                        "camt": 0,
                                        "samt": 0,
                                        "csamt": 0,
                                    }
                                ],
                            )
                        ]
                    )
                ]
            }
        )
    )

    assert modern.documents[0].amounts.igst == Decimal("1800")
    assert legacy.documents[0].amounts.igst == Decimal("1800")
    assert legacy.documents[0].provenance.field_aliases["items"] == "itms"
    assert legacy.documents[0].provenance.field_aliases["igst"] == "iamt"


@pytest.mark.parametrize("alias", ["oinum", "onum", "oinvnum"])
def test_b2ba_original_reference_aliases_are_accepted_and_recorded(alias):
    payload = envelope(
        {
            "b2ba": [
                supplier_block(
                    [invoice(**{alias: "INV/2026/1", "oidt": "10-04-2026"})]
                )
            ]
        }
    )
    parsed = parse_payload(payload)
    doc = parsed.documents[0]

    assert doc.amends_number == "INV/2026/1"
    assert doc.amends_date == date(2026, 4, 10)
    assert doc.provenance.field_aliases["amends_number"] == alias


@pytest.mark.parametrize("alias", ["ontnum", "onum", "ont", "ontnm"])
def test_cdnra_original_reference_aliases_are_accepted_and_recorded(alias):
    note = {
        "ntnum": "CN-2026-1",
        "typ": "C",
        "ntdt": "20-04-2026",
        "items": [{"rt": 18, "txval": 1000, "igst": 180}],
        alias: "CN-2026-1",
        "ontdt": "20-04-2026",
    }
    parsed = parse_payload(envelope({"cdnra": [supplier_block([note], key="nt")]}))
    doc = parsed.documents[0]

    assert doc.section is DocSection.CDNRA
    assert doc.doc_type is DocType.CREDIT_NOTE
    assert doc.amends_number == "CN-2026-1"
    assert doc.provenance.field_aliases["amends_number"] == alias


def test_credit_and_debit_notes_map_to_the_right_type():
    notes = [
        {"ntnum": "CN-1", "typ": "C", "ntdt": "20-04-2026",
         "items": [{"rt": 18, "txval": 1000, "igst": 180}]},
        {"ntnum": "DN-1", "typ": "D", "ntdt": "21-04-2026",
         "items": [{"rt": 18, "txval": 500, "igst": 90}]},
    ]
    parsed = parse_payload(envelope({"cdnr": [supplier_block(notes, key="nt")]}))
    types = {d.document_number: d.doc_type for d in parsed.documents}

    assert types["CN-1"] is DocType.CREDIT_NOTE
    assert types["DN-1"] is DocType.DEBIT_NOTE
    assert types["CN-1"].itc_sign == -1
    assert types["DN-1"].itc_sign == 1


def test_a_b2b_typ_of_r_is_not_mistaken_for_a_note_type():
    """b2b typ is R/SEZWP/DE, nothing to do with credit or debit notes."""
    parsed = parse_payload(envelope({"b2b": [supplier_block([invoice(typ="R")])]}))
    assert parsed.documents[0].doc_type is DocType.INVOICE


# -- nothing disappears ---------------------------------------------------


def test_an_unmodelled_section_is_reported_not_dropped():
    parsed = parse_payload(
        envelope(
            {
                "b2b": [supplier_block([invoice()])],
                "isd": [{"ctin": "29AAA", "doclist": [{}]}],
            }
        )
    )

    assert len(parsed.documents) == 1
    reasons = {s.reason for s in parsed.skipped}
    assert "section not modelled" in reasons
    assert parsed.section_counts["isd"] == 1


def test_a_record_with_no_line_items_is_reported_not_dropped():
    parsed = parse_payload(
        envelope({"b2b": [supplier_block([invoice(items=[])])]})
    )
    assert parsed.documents == ()
    assert parsed.skipped[0].reason == "no line items"
    assert "INV/2026/1" in parsed.skipped[0].detail


def test_a_record_with_no_document_number_is_reported_not_dropped():
    broken = invoice()
    del broken["inum"]
    parsed = parse_payload(envelope({"b2b": [supplier_block([broken])]}))

    assert parsed.documents == ()
    assert parsed.skipped[0].reason == "no document number"
    assert "keys present" in parsed.skipped[0].detail


def test_an_unrecognised_note_type_is_reported_not_dropped():
    note = {"ntnum": "X-1", "typ": "Z", "ntdt": "20-04-2026",
            "items": [{"rt": 18, "txval": 1, "igst": 0}]}
    parsed = parse_payload(envelope({"cdnr": [supplier_block([note], key="nt")]}))

    assert parsed.documents == ()
    assert parsed.skipped[0].reason == "unrecognised note type"


def test_every_skip_names_the_json_path_it_came_from():
    parsed = parse_payload(
        envelope({"b2b": [supplier_block([invoice(items=[])])]})
    )
    assert parsed.skipped[0].json_path == "data.docdata.b2b[0].inv[0]"


def test_a_file_that_is_not_a_2b_export_raises():
    with pytest.raises(Gstr2bParseError, match="not a GSTR-2B export"):
        parse_payload({"something": "else"}, file_name="wrong.json")


# -- portal date convention ----------------------------------------------


def test_portal_dates_use_the_declared_dd_mm_convention():
    """The portal declares DD-MM-YYYY, so 04-06-2026 is 4 June, not 6 April.

    Ambiguity is a purchase-register problem; this side has a stated format.
    """
    parsed = parse_payload(
        envelope({"b2b": [supplier_block([invoice(dt="04-06-2026")])]})
    )
    assert parsed.documents[0].document_date == date(2026, 6, 4)


# -- against the real fixtures -------------------------------------------


def test_the_generated_fixtures_parse_with_conservation_intact():
    files = sorted(FIXTURES.glob("*.json"))
    assert files, "run tools/generate_synthetic_gstr2b.py first"

    for path in files:
        parsed = parse_file(path)
        assert parsed.is_synthetic is True
        assert parsed.conservation_holds(), (
            f"{path.name}: {sum(parsed.section_counts.values())} records seen, "
            f"{parsed.total_records_seen} accounted for"
        )


def test_provenance_pins_every_document_to_its_file_and_node():
    path = sorted(FIXTURES.glob("*.json"))[0]
    parsed = parse_file(path)
    raw = json.loads(path.read_text(encoding="utf-8"))

    for doc in parsed.documents:
        assert doc.provenance.file_name == path.name
        assert len(doc.provenance.file_sha256) == 64
        assert doc.provenance.json_path.startswith("data.docdata.")
        assert doc.provenance.return_period == raw["data"]["rtnprd"]
