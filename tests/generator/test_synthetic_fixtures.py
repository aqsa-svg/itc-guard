"""The generator is a test asset, so it needs tests of its own.

These lock the three things the rest of the suite will depend on: the fixtures
are deterministic, they are unmistakably marked as fabricated, and the ground
truth accounts for every document.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path

import pytest

from itc_guard.statutory import Cadence, DueDateCalendar, ReturnPeriod
from tools.generate_synthetic_gstr2b import (
    FILE_PREFIX,
    SYNTHETIC_MARKER,
    build_catalogue,
    generate,
)

SEED = 42


@pytest.fixture(scope="module")
def fixtures(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("fixtures")
    generate(seed=SEED, out_dir=out, start="042026", months=12)
    return out


def _exports(root: Path) -> list[dict]:
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((root / "gstr2b").glob("*.json"))
    ]


def _truth(root: Path) -> list[dict]:
    payload = json.loads(
        (root / f"{FILE_PREFIX}ground_truth.json").read_text(encoding="utf-8")
    )
    return payload["documents"]


# -- nothing may pass for a real export ----------------------------------


def test_every_generated_file_is_prefixed_synthetic(fixtures):
    produced = [
        p
        for p in fixtures.rglob("*")
        if p.is_file() and p.suffix in (".json", ".xlsx")
    ]
    assert produced
    for path in produced:
        assert path.name.startswith(FILE_PREFIX), path.name


def test_every_json_carries_the_synthetic_marker(fixtures):
    for path in fixtures.rglob("*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload.get(SYNTHETIC_MARKER) is True, path.name


def test_exports_carry_a_disclaimer(fixtures):
    for export in _exports(fixtures):
        assert "Not a GST portal export" in export["_disclaimer"]


def test_the_register_says_so_on_its_face(fixtures):
    from openpyxl import load_workbook

    path = next((fixtures / "registers").glob("*.xlsx"))
    sheet = load_workbook(path).active
    text = " ".join(
        str(sheet.cell(row=r, column=1).value or "")
        for r in list(range(1, 5)) + list(range(sheet.max_row - 3, sheet.max_row + 1))
    )
    assert "SYNTHETIC" in text.upper()


# -- determinism ----------------------------------------------------------


def test_the_same_seed_reproduces_identical_json(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    generate(seed=SEED, out_dir=first, start="042026", months=6)
    generate(seed=SEED, out_dir=second, start="042026", months=6)

    left = sorted((first / "gstr2b").glob("*.json"))
    right = sorted((second / "gstr2b").glob("*.json"))
    assert [p.name for p in left] == [p.name for p in right]
    for a, b in zip(left, right):
        assert a.read_bytes() == b.read_bytes(), a.name


def test_a_different_seed_produces_different_data(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    generate(seed=1, out_dir=first, start="042026", months=6)
    generate(seed=2, out_dir=second, start="042026", months=6)
    assert (
        (first / f"{FILE_PREFIX}ground_truth.json").read_bytes()
        != (second / f"{FILE_PREFIX}ground_truth.json").read_bytes()
    )


# -- structural fidelity --------------------------------------------------


def test_the_envelope_matches_a_real_export(fixtures):
    for export in _exports(fixtures):
        data = export["data"]
        assert set(data) >= {
            "rtnprd",
            "gstin",
            "version",
            "gendt",
            "itcsumm",
            "docdata",
        }
        assert set(data["docdata"]) >= {
            "b2b",
            "b2ba",
            "cdnr",
            "cdnra",
            "isd",
            "impg",
        }
        ReturnPeriod.parse(data["rtnprd"])  # raises if malformed


def test_b2b_blocks_carry_the_confirmed_supplier_fields(fixtures):
    seen = 0
    for export in _exports(fixtures):
        for block in export["data"]["docdata"]["b2b"]:
            seen += 1
            assert set(block) >= {"ctin", "trdnm", "supprd", "supfildt", "inv"}
            ReturnPeriod.parse(block["supprd"])
            datetime.strptime(block["supfildt"], "%d-%m-%Y")
            for invoice in block["inv"]:
                assert set(invoice) >= {
                    "inum",
                    "typ",
                    "dt",
                    "val",
                    "pos",
                    "rev",
                    "itcavl",
                    "items",
                }
                assert invoice["itcavl"] in ("Y", "N")
                assert invoice["rev"] in ("Y", "N")
                for item in invoice["items"]:
                    assert set(item) >= {
                        "rt",
                        "txval",
                        "igst",
                        "cgst",
                        "sgst",
                        "cess",
                    }
    assert seen > 0


def test_credit_notes_use_the_nt_shape_not_the_inv_shape(fixtures):
    notes = 0
    for export in _exports(fixtures):
        for block in export["data"]["docdata"]["cdnr"]:
            assert "nt" in block and "inv" not in block
            for note in block["nt"]:
                notes += 1
                assert set(note) >= {"ntnum", "ntdt", "typ", "val", "items"}
                assert note["typ"] in ("C", "D")
                datetime.strptime(note["ntdt"], "%d-%m-%Y")
    assert notes > 0, "no credit notes generated"


def test_amendments_reference_the_document_they_supersede(fixtures):
    """Every b2ba names its original, except the deliberate no-reference orphan."""
    referencing = 0
    unreferenced = 0
    for export in _exports(fixtures):
        for block in export["data"]["docdata"]["b2ba"]:
            for invoice in block["inv"]:
                if "oinum" not in invoice:
                    unreferenced += 1
                    continue
                referencing += 1
                assert invoice["oinum"]
                datetime.strptime(invoice["oidt"], "%d-%m-%Y")
    assert referencing > 0, "no amendments generated"
    assert unreferenced == 1, (
        "expected exactly one amendment with no original reference, the "
        f"planted orphan case; found {unreferenced}"
    )


def test_invoice_totals_agree_with_their_line_items(fixtures):
    for export in _exports(fixtures):
        for block in export["data"]["docdata"]["b2b"]:
            for invoice in block["inv"]:
                lines = invoice["items"]
                computed = sum(
                    line["txval"]
                    + line["igst"]
                    + line["cgst"]
                    + line["sgst"]
                    + line["cess"]
                    for line in lines
                )
                assert invoice["val"] == pytest.approx(computed, abs=0.05)


# -- statutory coherence --------------------------------------------------


def test_on_time_filers_file_on_the_statutory_date(fixtures):
    """Filing dates come from the calendar, so they must agree with it."""
    calendar = DueDateCalendar()
    punctual = {
        spec.gstin: spec
        for spec in build_catalogue()
        if spec.late_days == 0 and not spec.non_filing_periods
    }

    checked = 0
    for export in _exports(fixtures):
        for block in export["data"]["docdata"]["b2b"]:
            spec = punctual.get(block["ctin"])
            if spec is None:
                continue
            period = ReturnPeriod.parse(block["supprd"])
            cadence = spec.cadence_for(period)
            if cadence is Cadence.QUARTERLY and not period.is_quarter_end:
                continue  # filed via IFF
            filed = datetime.strptime(block["supfildt"], "%d-%m-%Y").date()
            assert filed == calendar.due_date(period, cadence)
            checked += 1
    assert checked > 0


def test_a_qrmp_supplier_files_only_in_quarter_end_periods(fixtures):
    quarterly = next(
        s
        for s in build_catalogue()
        if s.cadence is Cadence.QUARTERLY
        and not s.iff_positions
        and s.switches_to is None
    )
    periods = set()
    for export in _exports(fixtures):
        for block in export["data"]["docdata"]["b2b"]:
            if block["ctin"] == quarterly.gstin:
                periods.add(ReturnPeriod.parse(block["supprd"]))
    assert periods
    assert all(p.is_quarter_end for p in periods)


def test_late_filings_surface_in_a_later_2b_than_the_invoice_date(fixtures):
    """The cross-period case a single-period reconciliation gets wrong."""
    late = [
        entry
        for entry in _truth(fixtures)
        if "surfaced_in_later_period" in entry["planted"]
    ]
    assert late, "no cross-period surfacing generated"
    for entry in late:
        assert ReturnPeriod.parse(
            entry["surfaced_in_2b_period"]
        ) > ReturnPeriod.parse(entry["invoice_period"])


# -- the answer key accounts for everything -------------------------------


def test_ground_truth_covers_every_document_exactly_once(fixtures):
    entries = _truth(fixtures)
    keys = [entry["document_key"] for entry in entries]
    duplicates = [key for key, count in Counter(keys).items() if count > 1]
    assert not duplicates, duplicates

    in_exports = {
        (block["ctin"], doc.get("inum") or doc.get("ntnum"))
        for export in _exports(fixtures)
        for section in ("b2b", "b2ba", "cdnr", "cdnra")
        for block in export["data"]["docdata"][section]
        for doc in block.get("inv", []) + block.get("nt", [])
    }
    covered = {
        (entry["supplier_gstin"], entry["document_number"]) for entry in entries
    }
    assert in_exports <= covered, in_exports - covered


def test_every_register_row_is_claimed_by_the_answer_key(fixtures):
    from openpyxl import load_workbook

    path = next((fixtures / "registers").glob("*.xlsx"))
    sheet = load_workbook(path).active
    serials = {
        sheet.cell(row=r, column=1).value
        for r in range(5, sheet.max_row + 1)
        if isinstance(sheet.cell(row=r, column=1).value, int)
    }

    claimed: Counter[int] = Counter()
    for entry in _truth(fixtures):
        claimed.update(entry["register_row_numbers"])

    assert serials == set(claimed), serials.symmetric_difference(set(claimed))
    assert all(count == 1 for count in claimed.values()), "a row was claimed twice"


def test_every_planted_case_the_matcher_must_handle_is_present(fixtures):
    planted = Counter(
        tag for entry in _truth(fixtures) for tag in entry["planted"]
    )
    required = [
        "invoice_number_reformatted",
        "amount_rounding_drift",
        "supplier_name_variant",
        "gstin_absent_or_wrong",
        "duplicate_number_across_suppliers",
        "credit_note",
        "amendment",
        "superseded_by_amendment",
        "tax_amount_mismatch",
        "missing_from_books",
        "supplier_did_not_file",
        "surfaced_in_later_period",
        "split_across_rows",
        "ineligible_itc",
        "reverse_charge",
        "excluded_by_ims_rejected",
        "excluded_by_ims_pending",
        "credit_note_against_invoice",
        "credit_note_amendment",
        "cross_period_amendment",
        "amended_twice",
        "orphan_amendment",
    ]
    missing = [tag for tag in required if planted[tag] == 0]
    assert not missing, f"planted cases absent from fixtures: {missing}"


def test_duplicate_invoice_numbers_belong_to_different_suppliers(fixtures):
    entries = [
        e
        for e in _truth(fixtures)
        if "duplicate_number_across_suppliers" in e["planted"]
    ]
    assert len(entries) >= 2
    assert len({e["document_number"] for e in entries}) == 1
    assert len({e["supplier_gstin"] for e in entries}) == len(entries)


def test_the_ims_bucket_is_split_three_ways(fixtures):
    """(b1) not filed, (b2) our own IMS action, (b3) cannot distinguish."""
    categories = Counter(
        entry["expected_category"] for entry in _truth(fixtures)
    )
    assert categories["in_books_not_in_2b__supplier_not_filed"] > 0
    assert (
        categories["in_books_not_in_2b__excluded_by_ims_rejected"]
        + categories["in_books_not_in_2b__excluded_by_ims_pending"]
        > 0
    )
    assert categories["in_books_not_in_2b__cannot_distinguish"] > 0


def test_ims_actions_name_documents_absent_from_every_2b(fixtures):
    payload = json.loads(
        (fixtures / f"{FILE_PREFIX}ims_actions.json").read_text(encoding="utf-8")
    )
    actions = payload["actions"]
    assert actions
    present = {
        (block["ctin"], doc["inum"], doc["dt"])
        for export in _exports(fixtures)
        for block in export["data"]["docdata"]["b2b"]
        for doc in block["inv"]
    }
    for action in actions:
        assert action["action"] in ("REJECTED", "PENDING", "ACCEPTED")
        if action["action"] in ("REJECTED", "PENDING"):
            # Identity needs the date: one supplier may reuse a number.
            assert (
                action["ctin"],
                action["doc_num"],
                action["doc_dt"],
            ) not in present
