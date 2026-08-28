"""The Streamlit app runs, and shows the things a user must not miss.

These drive the real script through Streamlit's own test harness, so a
traceback in the app is a failing test rather than something a person finds
during a demo.
"""

from __future__ import annotations

from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[2] / "src" / "itc_guard" / "ui" / "app.py"

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402
from tests.conftest import needs_real_fixture


@pytest.fixture(scope="module")
def app():
    at = AppTest.from_file(str(APP), default_timeout=180)
    at.run()
    return at


def text_of(app) -> str:
    parts = [
        *(e.value for e in app.markdown),
        *(e.value for e in app.caption),
        *(e.value for e in app.warning),
        *(e.value for e in app.error),
        *(e.value for e in app.info),
        *(e.label for e in app.metric),
        *(str(e.value) for e in app.metric),
        *(e.label for e in app.tabs),
    ]
    return "\n".join(str(p) for p in parts)


# -- it runs --------------------------------------------------------------


def test_the_app_offers_both_bundled_samples_and_your_own_files(app):
    from itc_guard.ui.app import OWN_FILES, REAL_SAMPLE, SYNTHETIC_SAMPLE

    choices = app.sidebar.radio[0].options
    assert list(choices) == [SYNTHETIC_SAMPLE, REAL_SAMPLE, OWN_FILES]


@needs_real_fixture
def test_the_real_sample_reconciles_in_the_app():
    """The walkthrough has to be reproducible, so the app must open it."""
    from itc_guard.ui.app import REAL_SAMPLE

    at = AppTest.from_file(str(APP), default_timeout=180)
    at.run()
    at.sidebar.radio[0].set_value(REAL_SAMPLE).run()
    assert not at.exception, [e.value for e in at.exception]
    labels = [m.label for m in at.metric]
    assert "ITC at risk" in labels
    body = chr(10).join(str(c.value) for c in at.caption)
    assert "Third-party data" in body


def test_the_app_runs_without_raising(app):
    assert not app.exception, [e.value for e in app.exception]


def test_the_sample_data_path_produces_a_reconciliation(app):
    labels = [m.label for m in app.metric]
    assert "Eligible ITC in GSTR-2B" in labels
    assert "ITC at risk" in labels
    assert "Register invoices matched" in labels
    assert "Held for your decision" in labels


def test_every_view_a_user_needs_is_present(app):
    labels = [t.label for t in app.tabs]
    assert labels == [
        "Do this next",
        "What suppliers changed",
        "Exceptions",
        "Matches",
        "Suppliers",
        "Sources",
    ]


# -- the things that must never be shown without their caveat -------------


def test_synthetic_data_is_declared_as_synthetic(app):
    assert "synthetic" in text_of(app).lower()


def test_the_reverse_charge_figure_carries_its_condition(app):
    body = text_of(app)
    assert "Reverse charge" in body
    assert "paid the tax yourself" in body


def test_the_at_risk_tile_says_what_it_excludes(app):
    tile = next(m for m in app.metric if m.label == "ITC at risk")
    assert "Excludes ineligible, reverse-charge and held-back" in (tile.help or "")


def test_the_column_mapping_is_put_in_front_of_the_user_before_figures(app):
    """The first non-negotiable: the reader proposes, the user confirms."""
    fields = {s.label.rstrip(" *") for s in app.sidebar.selectbox}
    assert {"supplier_gstin", "document_number", "taxable_value"} <= fields


def test_the_user_can_override_the_detected_header_row(app):
    assert any(
        "Header row" in (w.label or "") for w in app.sidebar.number_input
    )


@needs_real_fixture
def test_switching_register_does_not_carry_the_previous_columns_over():
    """The stale-state bug: widget keys must be scoped to the file.

    Streamlit remembers a widget's value by its key. With a key of
    `map_supplier_gstin`, switching from the synthetic register to the real one
    kept the synthetic column positions and applied them to a sheet with
    different columns - a mapping wrong in a way nothing complains about,
    which is the exact failure the confirm step exists to prevent.
    """
    from itc_guard.ui.app import REAL_SAMPLE, SYNTHETIC_SAMPLE

    at = AppTest.from_file(str(APP), default_timeout=300)
    at.run()
    at.sidebar.radio[0].set_value(SYNTHETIC_SAMPLE).run()
    at.sidebar.radio[0].set_value(REAL_SAMPLE).run()
    assert not at.exception, [e.value for e in at.exception]

    chosen = {
        box.label.rstrip(" *"): list(box.options)[box.value]
        for box in at.sidebar.selectbox
    }
    assert chosen["supplier_gstin"].endswith("GSTIN of Supplier")
    assert chosen["document_number"].endswith("Invoice Number")
    assert chosen["taxable_value"].endswith("Taxable Value")

    matched = next(m for m in at.metric if m.label == "Register invoices matched")
    assert matched.value != "0 / 0"


@needs_real_fixture
def test_a_declined_field_offers_its_reason_in_the_confirm_step():
    from itc_guard.ui.app import REAL_SAMPLE

    at = AppTest.from_file(str(APP), default_timeout=300)
    at.run()
    at.sidebar.radio[0].set_value(REAL_SAMPLE).run()
    box = next(b for b in at.sidebar.selectbox if b.label.rstrip(" *") == "supplier_name")
    assert list(box.options)[box.value] == "(not in this register)"
    assert "below the" in (box.help or "")
