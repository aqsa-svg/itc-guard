"""The diagnostic: what an export contains, and nothing computed from it.

The first run against a real portal export is the riskiest moment this tool
has. A parser that read the wrong key does not crash - it reports less credit,
plausibly. So these tests hold the diagnostic to two promises: it reports no
figures, and anything that would make a later figure untrustworthy is at the
top where it cannot be missed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from itc_guard.cli import main
from itc_guard.diagnose import diagnose
from itc_guard.parsers.gstr2b import Gstr2bParseError, parse_payload

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "gstr2b"


def envelope(docdata: dict, period: str = "072026") -> dict:
    return {
        "data": {
            "rtnprd": period,
            "gstin": "29AABCI1234A1Z7",
            "gendt": "14-08-2026",
            "docdata": docdata,
        }
    }


def write(tmp_path: Path, payload: dict, name: str = "probe.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


# -- it reports what was read, not what it is worth -----------------------


def test_the_diagnostic_reports_no_money_at_all():
    """A figure is a terrible way to learn the field names were wrong."""
    import re

    text = diagnose(sorted(FIXTURES.glob("*.json")))
    for banned in ("ITC at risk", "Eligible (headline)", "Total ITC", "Rs "):
        assert banned not in text, banned
    # No rupee-shaped number anywhere: nothing here is a total.
    money = re.findall(r"\d{1,3}(?:,\d{2,3})+\.\d{2}|\d+\.\d{2}", text)
    assert not money, money
    assert "No reconciliation was run and no figure is reported here" in text


def test_it_names_every_alias_that_matched_and_the_ones_it_also_tried():
    text = diagnose([next(iter(sorted(FIXTURES.glob("*.json"))))])
    assert "FIELD ALIASES THAT MATCHED" in text
    assert "itc_available           itcavl" in text
    # The alternatives are shown too, so a reader can see what we looked for.
    assert "itc_avl, itcavail, itcavailable" in text


def test_it_counts_records_per_section(tmp_path):
    text = diagnose(sorted(FIXTURES.glob("*.json")))
    assert "SECTION COUNTS" in text
    for section in ("b2b", "b2ba", "cdnr", "cdnra", "isd", "impg"):
        assert section in text


def test_it_reports_the_eligibility_distribution():
    text = diagnose(sorted(FIXTURES.glob("*.json")))
    assert "ELIGIBILITY STATES" in text
    assert "eligible" in text
    assert "ineligible_declared" in text
    assert "eligibility_unknown" in text


def test_it_lists_keys_the_parser_does_not_read():
    """On a real file this is how we learn what the portal actually sends."""
    text = diagnose(sorted(FIXTURES.glob("*.json")))
    assert "KEYS THE PARSER DOES NOT READ" in text
    assert "record.irn" in text
    assert "never dropped" in text


def test_a_key_we_understand_is_kept_apart_from_one_we_do_not():
    """Six keys we already know must not hide a genuinely new one."""
    text = diagnose(sorted(FIXTURES.glob("*.json")))
    assert "RECOGNISED, DELIBERATELY UNUSED" in text
    # These are understood, so they belong in the recognised list.
    known = text.split("RECOGNISED, DELIBERATELY UNUSED")[1]
    for key in ("record.irn", "record.srctyp", "record.val"):
        assert key in known


# -- the alarms are at the top --------------------------------------------


def _hostile() -> dict:
    return envelope(
        {
            "b2b": [
                {
                    "ctin": "27AAKCD9988P1ZB",
                    "trdnm": "Some Supplier",
                    "supprd": "072026",
                    # supfildt withheld
                    "inv": [
                        {
                            "inum": "A-1",
                            "dt": "10-07-2026",
                            "typ": "R",
                            # no ITC-availability field under any spelling
                            "itms": [{"rt": 18, "txval": 1000, "iamt": 180}],
                        },
                        {
                            "inum": "A-2",
                            "dt": "11-07-2026",
                            "typ": "R",
                            "itcavail": "N",
                            "items": [{"rt": 18, "txval": 2000, "igst": 360}],
                        },
                    ],
                }
            ]
        }
    )


@pytest.fixture
def hostile_report(tmp_path) -> str:
    return diagnose([write(tmp_path, _hostile(), "hostile.json")])


def test_alarms_come_before_the_detail(hostile_report):
    assert "READ THIS FIRST" in hostile_report
    assert hostile_report.index("READ THIS FIRST") < hostile_report.index("FILES")
    assert hostile_report.index("READ THIS FIRST") < hostile_report.index(
        "FIELD ALIASES THAT MATCHED"
    )


def test_a_suspect_eligibility_share_is_the_loudest_thing_on_the_page(
    hostile_report,
):
    alarms = hostile_report.split("FILES")[0]
    assert "carry no ITC-availability field" in alarms
    assert "would be understated" in alarms
    assert "itcavl, itc_avl, itcavail, itcavailable" in alarms


def test_an_absent_expected_field_is_raised_by_name(hostile_report):
    alarms = hostile_report.split("FILES")[0]
    assert "supplier_filing_date absent from" in alarms
    assert "supfildt" in alarms


def test_a_guessed_at_spelling_that_paid_off_is_raised(hostile_report):
    """If a guess matched, the documented name was wrong. Say so."""
    alarms = hostile_report.split("FILES")[0]
    assert "itc_available was read from 'itcavail'" in alarms
    assert "That was a guess" in alarms
    assert "the documented spelling is 'itcavl'" in alarms


def test_a_documented_alternate_spelling_is_not_raised(hostile_report):
    """itms and iamt both appear in real exports; neither is a discovery."""
    alarms = hostile_report.split("FILES")[0]
    assert "items was read from" not in alarms
    assert "igst was read from" not in alarms
    assert "itms" in hostile_report  # still in the detail table


def test_a_clean_export_says_so_rather_than_staying_silent():
    """Silence is ambiguous: it could mean nothing was checked."""
    text = diagnose([FIXTURES / "synthetic_gstr2b_042026.json"])
    assert "NOTHING NEEDS YOUR ATTENTION BEFORE THE FIGURES" in text
    assert "READ THIS FIRST" not in text


def test_a_section_spelling_that_is_simply_correct_is_not_an_alarm():
    """ntnum on a credit note is right, not a surprise.

    Raising it would bury the genuine findings under one line per note.
    """
    text = diagnose(sorted(FIXTURES.glob("*.json")))
    alarms = text.split("FILES")[0]
    for field_name in ("document_number", "document_date"):
        assert f"{field_name} was read from" not in alarms
    # Still visible in the detail table, where it belongs.
    assert "document_number         ntnum" in text
    assert "document_date           ntdt" in text


def test_the_fixtures_own_planted_gaps_are_the_only_alarms():
    text = diagnose(sorted(FIXTURES.glob("*.json")))
    alarms = [
        line for line in text.split("FILES")[0].splitlines() if line.strip().startswith("!!")
    ]
    assert len(alarms) == 3, alarms
    assert any("supplier_filing_date absent" in a for a in alarms)
    assert any("amends_number absent" in a for a in alarms)
    assert any("amends_date absent" in a for a in alarms)


def test_a_routine_absence_is_not_raised_as_an_alarm():
    """rsn appears only where credit was blocked; its absence is normal."""
    text = diagnose(sorted(FIXTURES.glob("*.json")))
    alarms = text.split("FILES")[0]
    assert "ineligibility_reason absent" not in alarms
    assert "ineligibility_reason" in text  # still in the detail table


# -- failing informatively on a shape we do not recognise -----------------


@pytest.mark.parametrize(
    "payload, expected",
    [
        ([1, 2, 3], "a list of 3 item(s) at the top level"),
        ("nonsense", "at the top level"),
        ({"something": "else"}, "has no 'data' key"),
        ({"data": [1, 2]}, "'data' is a list of 2 item(s)"),
        ({"data": None}, "'data' is null"),
        ({"data": {"docdata": [1]}}, "'docdata' is a list of 1 item(s)"),
        ({"data": {"docdata": {"b2b": {"ctin": "x"}}}}, "expected a list of supplier blocks"),
    ],
)
def test_an_unrecognised_shape_is_refused_by_name(payload, expected):
    with pytest.raises(Gstr2bParseError) as raised:
        parse_payload(payload, file_name="probe.json")
    assert expected in str(raised.value)
    assert "probe.json" in str(raised.value)


def test_the_wrong_return_is_refused_rather_than_read_as_zero_documents():
    """Zero documents reads as "no supplier filed anything" - the worst answer."""
    gstr1 = {"data": {"gstin": "29AABCI1234A1Z7", "fp": "072026", "b2b": []}}
    with pytest.raises(Gstr2bParseError) as raised:
        parse_payload(gstr1, file_name="gstr1.json")
    message = str(raised.value)
    assert "no 'docdata' key" in message
    assert "wrong return" in message
    assert "every supplier having filed nothing" in message


def test_a_period_with_no_purchases_still_parses():
    """An empty 2B is legitimate and must not be confused with a bad file."""
    parsed = parse_payload(envelope({}), file_name="empty.json")
    assert parsed.documents == ()
    assert parsed.return_period == "072026"


def test_a_file_that_cannot_be_parsed_is_named_in_the_alarms(tmp_path):
    path = write(tmp_path, {"something": "else"}, "wrong.json")
    text = diagnose([path])
    assert "READ THIS FIRST" in text
    assert "wrong.json COULD NOT BE PARSED" in text
    assert "no 'data' key" in text


def test_one_bad_file_does_not_stop_the_others(tmp_path):
    good = write(tmp_path, _hostile(), "good.json")
    bad = write(tmp_path, {"nope": True}, "bad.json")
    text = diagnose([bad, good])
    assert "bad.json COULD NOT BE PARSED" in text
    assert "good.json" in text
    assert "FIELD ALIASES THAT MATCHED" in text


# -- nothing is lost on the way through -----------------------------------


def test_every_record_of_an_unknown_section_is_accounted_for():
    """The count and the skip list must walk the file the same way."""
    parsed = parse_payload(
        envelope({"mystery": [{"ctin": "x", "inv": [{}, {}, {}]}]}),
        file_name="probe.json",
    )
    assert parsed.section_counts["mystery"] == 3
    assert len(parsed.skipped) == 3
    assert parsed.conservation_holds()


def test_a_conservation_failure_is_raised_in_the_alarms(tmp_path, monkeypatch):
    path = write(tmp_path, _hostile(), "hostile.json")
    import itc_guard.diagnose as module

    real = module.parse_file

    def broken(target):
        result = real(target)
        result.section_counts["b2b"] = 99
        return result

    monkeypatch.setattr(module, "parse_file", broken)
    text = module.diagnose([path])
    assert "reached neither a document nor a skip" in text.split("FILES")[0]


# -- the command line -----------------------------------------------------


def test_the_cli_diagnoses_a_directory_of_exports(capsys):
    assert main(["--diagnose", str(FIXTURES)]) == 0
    out = capsys.readouterr().out
    assert "ITC GUARD - EXPORT DIAGNOSTIC" in out
    assert "SECTION COUNTS" in out


def test_the_cli_refuses_to_reconcile_from_the_command_line(capsys):
    with pytest.raises(SystemExit):
        main([str(FIXTURES)])
    assert "only --diagnose is available" in capsys.readouterr().err


def test_the_cli_names_a_file_it_cannot_find(capsys, tmp_path):
    assert main(["--diagnose", str(tmp_path / "nope.json")]) == 2
    assert "no such file" in capsys.readouterr().err
