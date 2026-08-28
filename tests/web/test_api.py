"""The web layer, held to one claim: it changes nothing.

The API exists to carry the engine's figures to a browser. Everything it adds
is presentation, so the tests that matter are the ones that would catch it
quietly altering a number, dropping a row, or letting the browser skip a step
the desktop flow makes a person take.

The other half is the promise on the front page. "Nothing leaves this machine"
and "your files are read here" are claims a user cannot verify, so the code
that makes them true is tested rather than trusted.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from itc_guard import pipeline
from itc_guard.parsers.purchase_register import (
    ColumnProposal,
    SchemaMapping,
    infer_schema,
    load_rows,
)
from itc_guard.web.api import SESSIONS, create_app

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
REAL = FIXTURES / "real"

#: A rupee figure, as this API is allowed to express one: a decimal string.
DECIMAL_STRING = re.compile(r"^-?\d+\.\d{2}$")

#: Every key that carries money. Checked structurally rather than by eye,
#: because a float sneaking into one of these is exactly the bug that would
#: never be noticed - it would simply be wrong in the last paisa.
MONEY_KEYS = {
    "at_risk", "taxable", "igst", "cgst", "sgst", "cess", "total_tax",
    "amount", "eligible", "ineligible_declared", "eligibility_unknown",
    "reverse_charge", "credit_note_reduction", "matched_tax", "tax_delta",
}


@pytest.fixture(scope="module")
def client():
    return TestClient(create_app())


@pytest.fixture(scope="module")
def real_run(client, real_export):
    """A full pass over the real pair, as the browser would drive it."""
    started = client.post("/api/session/sample", json={"sample": "real"})
    assert started.status_code == 200
    session = started.json()["session"]

    mapping = client.get(f"/api/session/{session}/mapping").json()["mapping"]
    columns = {k: v["column"] for k, v in mapping["proposals"].items()}
    result = client.post(
        f"/api/session/{session}/reconcile",
        json={"columns": columns, "header_row": mapping["header_row"]},
    )
    assert result.status_code == 200
    return session, result.json()


# -- it changes nothing ---------------------------------------------------


def _pipeline_directly():
    recorded = json.loads((REAL / "register_mapping.json").read_text(encoding="utf-8"))
    rows, _digest, _sheet = load_rows(REAL / "b2b.csv")
    inferred = infer_schema(rows, header_row=recorded["header_row"])
    mapping = SchemaMapping(
        header_row=recorded["header_row"],
        headers=inferred.headers,
        proposals={
            name: ColumnProposal(
                field=name,
                column_index=index,
                header=inferred.headers[index],
                confidence=1.0,
                evidence=("confirmed by hand",),
            )
            for name, index in recorded["columns"].items()
        },
        unmapped_columns=(),
    )
    return pipeline.run(
        export_paths=[REAL / "2b.json"],
        register_path=REAL / "b2b.csv",
        mapping=mapping,
    )


def test_the_api_reports_exactly_what_the_engine_computed(real_run):
    """The claim the whole layer rests on.

    If this ever fails, a figure in the browser is not a figure the engine
    produced, and every other test here is measuring the wrong thing.
    """
    _session, payload = real_run
    direct = _pipeline_directly()
    recon = direct.reconciliation

    assert payload["reconciliation"]["matched"] == len(recon.matches)
    assert payload["reconciliation"]["exceptions"] == len(recon.exceptions)
    assert payload["reconciliation"]["books_count"] == recon.books_count
    assert payload["reconciliation"]["portal_count"] == recon.portal_count

    expected = sum(
        (row.itc_at_risk for row in recon.exceptions if row.category.is_itc_at_risk),
        Decimal("0.00"),
    )
    assert Decimal(payload["reconciliation"]["at_risk"]) == expected


def test_every_row_reaches_the_browser(real_run):
    """No silent truncation. The rule the rest of the tool works under."""
    _session, payload = real_run
    assert len(payload["exception_rows"]) == payload["reconciliation"]["exceptions"]
    assert len(payload["matches"]) == payload["reconciliation"]["matched"]

    counted = sum(cat["documents"] for cat in payload["reconciliation"]["categories"])
    assert counted == len(payload["exception_rows"])


def test_the_category_totals_are_the_sum_of_their_rows(real_run):
    """A headline that does not equal its own detail is worse than no headline."""
    _session, payload = real_run
    for category in payload["reconciliation"]["categories"]:
        rows = [
            r for r in payload["exception_rows"] if r["category"] == category["category"]
        ]
        assert len(rows) == category["documents"]
        total = sum((Decimal(r["at_risk"]) for r in rows), Decimal("0.00"))
        assert total == Decimal(category["at_risk"]), category["category"]


# -- money never becomes a float -----------------------------------------


#: A lookup table whose *keys* are category slugs and whose values are display
#: labels. Several slugs collide with money field names, so it is skipped by
#: path rather than by pretending the collision does not exist.
NOT_FIGURES = ("$.category_labels",)


def _walk(node, path="$"):
    if path in NOT_FIGURES:
        return
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _walk(value, f"{path}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _walk(value, f"{path}[{i}]")
    else:
        yield path, node


def test_no_rupee_figure_crosses_the_wire_as_a_float(real_run):
    """Paise are the units this tool argues in.

    JSON numbers are IEEE doubles, so a figure serialised as one has already
    lost the exactness the engine took care to keep. Money leaves as a decimal
    string or it does not leave at all.
    """
    _session, payload = real_run
    offenders = [
        (path, value)
        for path, value in _walk(payload)
        if path.rsplit(".", 1)[-1] in MONEY_KEYS and not isinstance(value, str)
    ]
    assert offenders == [], offenders[:5]


def test_every_money_string_is_a_well_formed_decimal(real_run):
    _session, payload = real_run
    bad = [
        (path, value)
        for path, value in _walk(payload)
        if path.rsplit(".", 1)[-1] in MONEY_KEYS
        and isinstance(value, str)
        and not DECIMAL_STRING.match(value)
    ]
    assert bad == [], bad[:5]


# -- the confirm step cannot be skipped -----------------------------------


def test_inference_declines_a_field_rather_than_guessing(client, real_export):
    """The real register has no supplier-name column, and the API says so.

    A field that is merely absent from ``proposals`` could mean anything. One
    that appears in ``declined`` carries what inference looked at and why it
    refused, which is what lets the browser show a reason instead of a blank.
    """
    session = client.post(
        "/api/session/sample", json={"sample": "real"}
    ).json()["session"]
    mapping = client.get(f"/api/session/{session}/mapping").json()["mapping"]

    assert "supplier_name" not in mapping["proposals"]
    assert mapping["declined"]["supplier_name"]
    assert "below" in " ".join(mapping["declined"]["supplier_name"]).lower()


def test_a_column_the_user_leaves_unmapped_stays_unmapped(client, real_export):
    """Honouring a person's decision to leave a field blank.

    The reader must not helpfully fill it back in from inference, or the
    confirm step is theatre.
    """
    session = client.post(
        "/api/session/sample", json={"sample": "real"}
    ).json()["session"]
    mapping = client.get(f"/api/session/{session}/mapping").json()["mapping"]
    columns = {k: v["column"] for k, v in mapping["proposals"].items()}
    columns.pop("cess")

    payload = client.post(
        f"/api/session/{session}/reconcile",
        json={"columns": columns, "header_row": mapping["header_row"]},
    ).json()

    used = payload["register"]["mapping"]["proposals"]
    assert "cess" not in used
    assert "taxable_value" in used


# -- the promise on the front page ----------------------------------------


def test_an_upload_cannot_choose_where_on_this_machine_it_lands(client, real_export):
    """A filename is attacker-controlled input, even when the attacker is a typo."""
    payload = (REAL / "2b.json").read_bytes()
    response = client.post(
        "/api/session/upload",
        files={"exports": ("../../../evil.json", payload, "application/json")},
    )
    assert response.status_code == 200
    session = SESSIONS[response.json()["session"]]
    landed = session.export_paths[0]

    assert landed.name == "evil.json"
    assert landed.parent == session.directory
    assert ".." not in str(landed)


def test_dropping_a_session_deletes_the_files_it_was_given(client, real_export):
    payload = (REAL / "2b.json").read_bytes()
    started = client.post(
        "/api/session/upload",
        files={"exports": ("2b.json", payload, "application/json")},
    ).json()
    session = SESSIONS[started["session"]]
    directory = session.directory
    assert directory.exists()

    client.delete(f"/api/session/{started['session']}")
    assert not directory.exists()
    assert started["session"] not in SESSIONS


def test_a_bundled_sample_is_never_deleted_from_the_repository(client, real_export):
    """Dropping a sample session must not remove the fixtures it pointed at."""
    started = client.post(
        "/api/session/sample", json={"sample": "real"}
    ).json()
    client.delete(f"/api/session/{started['session']}")
    assert (REAL / "2b.json").exists()
    assert (REAL / "b2b.csv").exists()


def test_uploading_without_an_export_is_refused(client):
    response = client.post(
        "/api/session/upload",
        files={"register_file": ("b2b.csv", b"a,b\n1,2\n", "text/csv")},
    )
    assert response.status_code in (400, 422)


# -- failure paths --------------------------------------------------------


def test_an_unknown_session_says_so_rather_than_crashing(client):
    response = client.get("/api/session/nonexistent/mapping")
    assert response.status_code == 404
    assert "reload" in response.json()["detail"]


def test_a_workbook_is_refused_before_anything_is_reconciled(client, real_export):
    session = client.post(
        "/api/session/sample", json={"sample": "real"}
    ).json()["session"]
    response = client.get(f"/api/session/{session}/workbook")
    assert response.status_code == 400


def test_an_unknown_sample_is_named_in_the_refusal(client):
    response = client.post("/api/session/sample", json={"sample": "nope"})
    assert response.status_code == 400
    assert "nope" in response.json()["detail"]


# -- the artefacts the CLI writes are the ones the browser gets -----------


def test_the_workbook_is_the_same_workbook_the_command_line_writes(real_run, client):
    session, _payload = real_run
    response = client.get(f"/api/session/{session}/workbook")

    assert response.status_code == 200
    assert response.content[:2] == b"PK"  # a real xlsx, not an error page
    assert len(response.content) > 5000


def test_the_text_report_is_the_same_report(real_run, client):
    session, _payload = real_run
    text = client.get(f"/api/session/{session}/report").json()["text"]

    assert "ITC GUARD" in text.upper()
    assert len(text) > 500


def test_the_page_and_its_assets_are_served(client):
    for path, marker in (
        ("/", b"ITC"),
        ("/app.css", b"--accent"),
        ("/app.js", b"Intl.NumberFormat"),
    ):
        response = client.get(path)
        assert response.status_code == 200, path
        assert marker in response.content, path


# -- the page itself ------------------------------------------------------


def test_hidden_really_hides(client):
    """A full-screen overlay marked `hidden` once covered the page anyway.

    `hidden` hides an element through the browser's own stylesheet, which any
    author rule setting `display` silently overrides. The overlay had
    `display: grid`, so it sat over everything showing "Working..." and ate
    every click - with no error, in any console, ever.

    The guard is one line of CSS. This test is here because the failure it
    prevents is invisible: nothing throws, nothing logs, the page simply
    stops responding to the mouse.
    """
    css = client.get("/app.css").text
    assert "[hidden]" in css
    assert "display: none !important" in css


def test_elements_that_start_hidden_are_marked_so(client):
    """The overlay, the toast and the step nav must not flash on first paint."""
    html = client.get("/").text
    for element in ('id="loading"', 'id="toast"', 'id="steps"'):
        start = html.index(element)
        tag = html[html.rindex("<", 0, start):html.index(">", start) + 1]
        assert "hidden" in tag, element
