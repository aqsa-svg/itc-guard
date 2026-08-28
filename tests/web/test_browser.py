"""The application driven through a real browser.

Every other test in this repository runs Python. They prove the engine is
right and the API carries its figures out unaltered, and on the day the page
was completely unusable - a full-screen overlay swallowing every click - all
531 of them passed. `TestClient` fetches HTML and JSON without ever laying out
a page, so a CSS rule silently defeating an HTML attribute was invisible to
the entire suite.

These tests lay the page out, click the buttons and read what appears. They
are the only tests here that can fail because the *product* is broken rather
than because the code is wrong, and that distinction is the whole reason they
exist.

Skipped, never silently, when the browser is not installed:
    python -m playwright install chromium
"""

from __future__ import annotations

import socket
import threading
import time
from contextlib import closing

import pytest

playwright_api = pytest.importorskip(
    "playwright.sync_api", reason="pip install playwright && playwright install chromium"
)
from playwright.sync_api import Error as PlaywrightError  # noqa: E402
from playwright.sync_api import expect, sync_playwright  # noqa: E402

from itc_guard.web.api import create_app  # noqa: E402
from tests.conftest import real_fixture_present  # noqa: E402

expect.set_options(timeout=15_000)


def _free_port() -> int:
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture(scope="module")
def server():
    """The real application, on a real port, in a background thread."""
    import uvicorn

    port = _free_port()
    config = uvicorn.Config(
        create_app(), host="127.0.0.1", port=port, log_level="error"
    )
    running = uvicorn.Server(config)
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()

    deadline = time.time() + 20
    while not running.started and time.time() < deadline:
        time.sleep(0.05)
    if not running.started:
        pytest.fail("the server did not start")

    yield f"http://127.0.0.1:{port}"

    running.should_exit = True
    thread.join(timeout=10)


@pytest.fixture(scope="module")
def browser():
    try:
        with sync_playwright() as driver:
            instance = driver.chromium.launch()
            yield instance
            instance.close()
    except PlaywrightError as error:  # browser binary absent
        pytest.skip(f"chromium is not installed: {error}")


needs_real = pytest.mark.skipif(
    not real_fixture_present(),
    reason="third-party fixture absent; run: python tools/fetch_real_fixture.py",
)


@pytest.fixture
def page(browser, server):
    """A fresh page, with console errors collected rather than swallowed."""
    context = browser.new_context(viewport={"width": 1400, "height": 1000})
    page = context.new_page()
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.on(
        "console",
        lambda m: page.errors.append(m.text) if m.type == "error" else None,
    )
    page.goto(server)
    yield page
    context.close()


# -- the bug that started all this ----------------------------------------


def test_nothing_invisible_is_covering_the_page(page):
    """The exact failure: an overlay marked `hidden` that `display: grid` unhid.

    Asked of the browser rather than of the stylesheet, so it holds however
    the overlay is styled in future. What matters is not which rule wins but
    whether a person can click the thing they are looking at.
    """
    for selector in ("#loading", "#toast"):
        assert page.locator(selector).is_hidden(), (
            f"{selector} is covering the page before anything has happened"
        )

    # And prove it by using the page, which is the claim that actually matters.
    target = page.locator(".sample").first
    expect(target).to_be_visible()
    box = target.bounding_box()
    topmost = page.evaluate(
        "([x, y]) => { const el = document.elementFromPoint(x, y);"
        " return el ? (el.id || el.className) : 'nothing'; }",
        [box["x"] + box["width"] / 2, box["y"] + box["height"] / 2],
    )
    assert "loading" not in str(topmost), (
        f"the overlay is on top of the sample buttons (hit test found {topmost!r})"
    )


def test_the_page_loads_without_a_single_console_error(page):
    expect(page.locator(".sample").first).to_be_visible()
    assert page.errors == [], page.errors


# -- the flow, end to end -------------------------------------------------


def _reconcile_the_real_sample(page):
    page.locator('.sample[data-sample="real"]').click()
    expect(page.locator("#view-columns")).to_be_visible()
    page.locator("#run-reconcile").click()
    expect(page.locator("#view-results")).to_be_visible()
    expect(page.locator("#loading")).to_be_hidden()


@needs_real
def test_a_person_can_get_from_the_front_page_to_a_figure(page):
    """Three clicks, no typing. If this fails the product does not work.

    Deliberately makes no assertion about *which* figures appear - that is
    tested against the engine elsewhere, in Decimal, where it belongs. This
    asks only whether a human being can reach them.
    """
    _reconcile_the_real_sample(page)

    tiles = page.locator(".tile")
    expect(tiles.first).to_be_visible()
    assert tiles.count() >= 2

    at_risk = page.locator(".tile", has_text="ITC at risk").locator(".v")
    expect(at_risk).to_contain_text("₹")
    assert page.errors == [], page.errors


@needs_real
def test_the_column_step_stands_between_loading_and_reconciling(page):
    """The confirm step is the product's central promise, so it is checked here.

    Not that the mapping is right - that is the inference tests' job - but
    that a person is actually shown it before any figure is computed.
    """
    page.locator('.sample[data-sample="real"]').click()
    expect(page.locator("#view-columns")).to_be_visible()
    expect(page.locator("#view-results")).to_be_hidden()

    rows = page.locator(".map-row")
    assert rows.count() >= 8
    expect(page.locator("#mapping-fields select").first).to_be_visible()


@needs_real
def test_a_field_inference_declined_is_shown_as_declined(page):
    """The register has no supplier-name column and the page must say so.

    A blank dropdown could mean anything. This checks the reader is told which
    column was considered and why it was refused - the difference between the
    tool admitting a gap and appearing to have no opinion.
    """
    page.locator('.sample[data-sample="real"]').click()
    expect(page.locator("#view-columns")).to_be_visible()

    row = page.locator(".map-row", has_text="Supplier Name")
    expect(row).to_be_visible()
    expect(row.locator(".confidence")).to_have_text("not mapped")
    expect(row.locator(".map-evidence")).to_contain_text("below")


@needs_real
def test_every_tab_opens_and_none_of_them_throw(page):
    """A tab that throws leaves the last tab's contents on screen.

    That reads as "nothing to show here" rather than as a failure, which is
    the sort of wrong answer this project exists to avoid.
    """
    _reconcile_the_real_sample(page)

    tabs = page.locator("#tabs .tab")
    count = tabs.count()
    assert count >= 4

    for index in range(count):
        label = tabs.nth(index).inner_text()
        tabs.nth(index).click()
        expect(page.locator("#tab-body")).not_to_be_empty()
        assert page.errors == [], f"{label}: {page.errors}"


@needs_real
def test_the_exception_filter_actually_filters(page):
    _reconcile_the_real_sample(page)
    page.locator("#tabs .tab", has_text="Exceptions").click()

    before = page.locator("#exc-body tbody tr").count()
    assert before > 0

    page.locator("#exc-filter").fill("zzz-nothing-matches-this")
    expect(page.locator("#exc-body")).to_contain_text("Nothing matches")

    page.locator("#exc-filter").fill("")
    assert page.locator("#exc-body tbody tr").count() == before


def test_rupees_are_grouped_the_indian_way(page):
    """12,34,567.89 and not 1,234,567.89.

    Not decoration. An accountant reading lakhs scans for the group breaks,
    and Western grouping makes them count digits instead.

    Asked of the formatter rather than of whatever figures happen to be on
    screen: the real sample's suppliers all sit below a lakh, so reading the
    rendered table would have tested nothing while appearing to pass.
    """
    cases = page.evaluate(
        "() => ['1234567.89', '100000.00', '9999.50', '-250000.00', '0.00']"
        ".map((v) => [v, money(v)])"
    )
    formatted = dict(cases)

    assert formatted["1234567.89"] == "₹12,34,567.89"
    assert formatted["100000.00"] == "₹1,00,000.00"
    assert formatted["9999.50"] == "₹9,999.50"
    assert formatted["0.00"] == "₹0.00"
    # A negative is a credit note reducing the claim. It must read as one.
    assert formatted["-250000.00"].startswith("−")
    assert "2,50,000.00" in formatted["-250000.00"]


@needs_real
def test_no_rupee_figure_on_screen_loses_its_paise(page):
    """Every figure rendered keeps two decimal places, exactly as sent."""
    _reconcile_the_real_sample(page)
    figures = [
        text for text in page.locator("td.num").all_inner_texts()
        if "₹" in text
    ]
    assert figures
    for figure in figures:
        assert figure.split(".")[-1].isdigit()
        assert len(figure.split(".")[-1]) == 2, figure


@needs_real
def test_the_workbook_downloads(page):
    """The export path, exercised as a person exercises it."""
    _reconcile_the_real_sample(page)
    page.locator("#tabs .tab", has_text="Exceptions").click()

    with page.expect_download(timeout=30_000) as download:
        page.locator("#dl-workbook").click()
    assert download.value.suggested_filename.endswith(".xlsx")


# -- what the page promises about itself ----------------------------------


def test_the_page_says_where_the_data_goes(page):
    """A user cannot audit the network. The claim must at least be present."""
    expect(page.locator(".local-badge")).to_contain_text("locally")
    expect(page.locator(".privacy")).to_contain_text("nowhere")


def test_the_theme_toggle_works_in_both_directions(page):
    toggle = page.locator("#theme-toggle")
    first = page.evaluate("document.documentElement.dataset.theme || 'system'")
    toggle.click()
    second = page.evaluate("document.documentElement.dataset.theme")
    assert second != first
    toggle.click()
    assert page.evaluate("document.documentElement.dataset.theme") != second


def test_the_page_is_usable_on_a_narrow_window(page):
    """Laptop screens in accountants' offices are not 1400px wide."""
    page.set_viewport_size({"width": 820, "height": 900})
    expect(page.locator(".sample").first).to_be_visible()

    overflow = page.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 1, f"the page scrolls sideways by {overflow}px"
