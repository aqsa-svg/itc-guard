"""Tiered matching: which tier fires, why, and what the reason says."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from itc_guard.matching.engine import (
    ExceptionCategory,
    ImsAction,
    MatchConfig,
    MatchTier,
    reconcile,
)
from itc_guard.models import CanonicalDoc, DocSection, DocType, TaxAmounts

PORTAL_GSTIN = "29AABCS1429B1ZQ"
_ids = iter(range(1, 100_000))


def make(
    side: str,
    number: str,
    *,
    gstin: str = PORTAL_GSTIN,
    name: str = "Sharma Traders Pvt Ltd",
    taxable: str = "10000.00",
    tax: str = "1800.00",
    when: date = date(2026, 4, 10),
    period: str = "042026",
    filing_period: str | None = "042026",
    doc_type: DocType = DocType.INVOICE,
    ambiguous: bool = False,
) -> CanonicalDoc:
    return CanonicalDoc(
        doc_id=f"{side}:{next(_ids)}",
        side=side,
        section=DocSection.B2B,
        doc_type=doc_type,
        supplier_gstin=gstin,
        supplier_name=name,
        document_number=number,
        document_date=when,
        date_ambiguous=ambiguous,
        amounts=TaxAmounts(
            taxable_value=Decimal(taxable),
            cgst=Decimal(tax) / 2,
            sgst=Decimal(tax) / 2,
        ),
        return_period=period,
        supplier_filing_period=filing_period,
    )


def horizon_to(period: str) -> CanonicalDoc:
    """A 2B document from an unrelated supplier, purely to set the horizon.

    Absence is only evidence of non-filing once the 2B that would have carried
    the invoice has been loaded, so a test about non-filing has to say how far
    the exports reach. This filler never matches anything.
    """
    return make(
        "portal",
        "FILLER/1",
        gstin="27AACCM9910H1ZD",
        name="Mehta Industries Limited",
        period=period,
        filing_period=period,
    )


def only_match(books, portal, **kwargs):
    result = reconcile(books=books, portal=portal, **kwargs)
    assert len(result.matches) == 1, [e.category for e in result.exceptions]
    return result.matches[0]


# -- tier 1 ---------------------------------------------------------------


def test_identical_documents_match_at_tier_1_with_full_confidence():
    match = only_match(
        [make("books", "INV/2026/1")], [make("portal", "INV/2026/1")]
    )
    assert match.tier is MatchTier.EXACT
    assert match.confidence == 1.0
    assert "supplier GSTIN identical" in match.reason
    assert "taxable value identical" in match.reason


# -- tier 2 ---------------------------------------------------------------


def test_a_one_rupee_rounding_difference_matches_at_tier_2():
    match = only_match(
        [make("books", "INV/2026/1", taxable="10000.00")],
        [make("portal", "INV/2026/1", taxable="10001.00")],
    )
    assert match.tier is MatchTier.TOLERANT
    assert "within tolerance" in match.reason
    assert match.confidence < 1.0


def test_a_difference_beyond_tolerance_does_not_match_at_tier_2():
    result = reconcile(
        books=[make("books", "INV/2026/1", taxable="10000.00")],
        portal=[make("portal", "INV/2026/1", taxable="14000.00")],
    )
    assert result.matches == ()
    books_row = next(e for e in result.exceptions if e.side == "books")
    assert books_row.near_misses
    assert "taxable value differs" in books_row.near_misses[0].blocked_by


# -- tier 3 ---------------------------------------------------------------


def test_a_reformatted_document_number_matches_at_tier_3():
    """INV/2026/001 against inv-2026-1: the spec's worked example."""
    match = only_match(
        [make("books", "inv-2026-1")], [make("portal", "INV/2026/001")]
    )
    assert match.tier is MatchTier.FUZZY_NUMBER
    assert "after normalisation" in match.reason
    assert "dropped prefix INV" in match.reason


def test_tier_3_does_not_absorb_an_identical_number():
    """An exact number belongs to Tier 1; letting Tier 3 claim it hides why."""
    match = only_match(
        [make("books", "INV/2026/001")], [make("portal", "INV/2026/001")]
    )
    assert match.tier is MatchTier.EXACT


def test_a_genuinely_different_number_does_not_fuzzy_match():
    result = reconcile(
        books=[make("books", "INV/2026/781")],
        portal=[make("portal", "INV/2026/902")],
    )
    assert result.matches == ()


# -- tier 4 ---------------------------------------------------------------


@pytest.mark.parametrize(
    "variant",
    ["SHARMA TRADERS P LTD", "M/s Sharma Traders", "Sharma Traders Private Limited"],
)
def test_a_missing_gstin_falls_back_to_supplier_name(variant):
    match = only_match(
        [make("books", "INV/2026/1", gstin="", name=variant)],
        [make("portal", "INV/2026/1")],
    )
    assert match.tier is MatchTier.SUPPLIER_ENTITY
    assert "supplier GSTIN absent" in match.reason
    assert match.confidence <= 0.80, "a name match is never as good as a GSTIN"


def test_a_mistyped_gstin_falls_back_to_supplier_name():
    match = only_match(
        [make("books", "INV/2026/1", gstin=PORTAL_GSTIN[:-1] + "X")],
        [make("portal", "INV/2026/1")],
    )
    assert match.tier is MatchTier.SUPPLIER_ENTITY


def test_a_different_supplier_does_not_match_on_name():
    result = reconcile(
        books=[make("books", "INV/2026/1", gstin="", name="Gupta Steel Co")],
        portal=[make("portal", "INV/2026/1")],
    )
    assert result.matches == ()


# -- cardinality ----------------------------------------------------------


def test_a_duplicate_booking_cannot_steal_a_match():
    books = [
        make("books", "INV/2026/1", taxable="10000.00"),
        make("books", "INV/2026/1", taxable="10000.00"),
    ]
    result = reconcile(books=books, portal=[make("portal", "INV/2026/1")])

    assert len(result.matches) == 1, "one portal document, one match"
    duplicates = [
        e
        for e in result.exceptions
        if e.category is ExceptionCategory.DUPLICATE_IN_BOOKS
    ]
    assert len(duplicates) == 1
    assert duplicates[0].itc_at_risk == Decimal("0.00")


def test_the_same_number_from_different_suppliers_never_cross_matches():
    other = "27AACCM9910H1ZD"
    result = reconcile(
        books=[make("books", "001"), make("books", "001", gstin=other,
                                          name="Mehta Industries Limited")],
        portal=[make("portal", "001"), make("portal", "001", gstin=other,
                                            name="Mehta Industries Limited")],
    )
    assert len(result.matches) == 2
    for match in result.matches:
        assert match.books.supplier_gstin == match.portal.supplier_gstin


# -- tax mismatch ---------------------------------------------------------


def test_a_tax_difference_matches_but_is_flagged():
    result = reconcile(
        books=[make("books", "INV/2026/1", tax="1800.00")],
        portal=[make("portal", "INV/2026/1", tax="2300.00")],
    )
    assert len(result.matches) == 1
    assert result.matches[0].has_tax_mismatch
    row = next(
        e for e in result.exceptions if e.category is ExceptionCategory.TAX_MISMATCH
    )
    assert row.itc_at_risk == Decimal("500.00")
    assert "Tax differs by" in row.explanation


# -- the IMS three-way split ---------------------------------------------


def test_a_book_invoice_whose_supplier_filed_nothing_is_at_risk():
    result = reconcile(
        books=[make("books", "INV/2026/1")],
        portal=[
            make("portal", "INV/2026/9", period="052026",
                 filing_period="052026"),
            horizon_to("062026"),
        ],
    )
    row = next(e for e in result.exceptions if e.side == "books")
    assert row.category is ExceptionCategory.MISSING_IN_2B_SUPPLIER_NOT_FILED
    assert row.itc_at_risk == Decimal("1800.00")
    assert row.category.is_itc_at_risk


def test_an_ims_rejection_is_never_reported_as_supplier_non_filing():
    """Telling a user to chase a supplier who filed is the failure to avoid."""
    result = reconcile(
        books=[make("books", "INV/2026/1")],
        portal=[],
        ims_actions=[
            ImsAction(
                supplier_gstin=PORTAL_GSTIN,
                document_number="INV/2026/1",
                document_date=date(2026, 4, 10),
                action="REJECTED",
                remarks="rate dispute",
            )
        ],
    )
    row = next(e for e in result.exceptions if e.side == "books")
    assert row.category is ExceptionCategory.MISSING_IN_2B_EXCLUDED_BY_IMS
    assert row.itc_at_risk == Decimal("0.00")
    assert not row.category.is_itc_at_risk
    assert "your own action" in row.explanation
    assert "rate dispute" in row.explanation


def test_a_supplier_who_filed_without_this_invoice_is_undecidable():
    result = reconcile(
        books=[make("books", "INV/2026/1")],
        portal=[make("portal", "INV/2026/9"), horizon_to("062026")],
    )
    row = next(e for e in result.exceptions if e.side == "books")
    assert row.category is ExceptionCategory.MISSING_IN_2B_CANNOT_DISTINGUISH
    assert "cannot tell the two apart" in row.explanation
    assert "Check IMS" in row.explanation


# -- portal-side leftovers ------------------------------------------------


def test_a_2b_document_absent_from_the_books_is_not_counted_at_risk():
    result = reconcile(books=[], portal=[make("portal", "INV/2026/1")])
    row = next(e for e in result.exceptions if e.side == "portal")
    assert row.category is ExceptionCategory.MISSING_IN_BOOKS
    assert row.itc_at_risk == Decimal("0.00")


# -- date transposition ---------------------------------------------------


def test_a_day_month_transposition_is_recognised_not_reported_at_risk():
    """The register said 04-03; the portal says 03 Apr. Same digits, read wrong."""
    match = only_match(
        [make("books", "INV/2026/1", when=date(2026, 3, 4), ambiguous=True)],
        [make("portal", "INV/2026/1", when=date(2026, 4, 3))],
    )
    assert "read the wrong way round" in match.reason


def test_an_unambiguous_date_difference_is_still_a_difference():
    result = reconcile(
        books=[make("books", "INV/2026/1", when=date(2026, 3, 4), ambiguous=False)],
        portal=[make("portal", "INV/2026/1", when=date(2026, 4, 3))],
    )
    assert result.matches == ()


def test_two_real_invoices_that_transpose_into_each_other_do_not_match():
    """The rule's failure mode, made concrete.

    One supplier, one amount, two invoices: 04-06 and 06-04. Each date is the
    other read the wrong way round. The document numbers differ, so the date is
    not the sole remaining discrepancy and the transposition rule must not fire
    - otherwise two genuinely different invoices are declared the same.
    """
    result = reconcile(
        books=[
            make("books", "INV/2026/41", when=date(2026, 6, 4), ambiguous=True),
            make("books", "INV/2026/58", when=date(2026, 4, 6), ambiguous=True),
        ],
        portal=[
            make("portal", "INV/2026/41", when=date(2026, 6, 4)),
            make("portal", "INV/2026/58", when=date(2026, 4, 6)),
        ],
    )
    assert len(result.matches) == 2
    for match in result.matches:
        assert match.books.document_number == match.portal.document_number
        assert match.books.document_date == match.portal.document_date


def test_the_transposition_rule_never_stacks_with_a_fuzzy_document_number():
    """Two guesses at once: a normalised number and a re-read date."""
    result = reconcile(
        books=[make("books", "inv-2026-41", when=date(2026, 6, 4), ambiguous=True)],
        portal=[make("portal", "INV/2026/041", when=date(2026, 4, 6))],
    )
    assert result.matches == ()
    row = next(e for e in result.exceptions if e.side == "books")
    assert row.near_misses
    assert "date" in row.near_misses[0].blocked_by


def test_the_transposition_rule_never_stacks_with_a_name_resolved_supplier():
    """The date may only be the *sole* remaining discrepancy."""
    result = reconcile(
        books=[
            make(
                "books",
                "INV/2026/41",
                gstin="",
                name="M/s Sharma Traders",
                when=date(2026, 6, 4),
                ambiguous=True,
            )
        ],
        portal=[make("portal", "INV/2026/41", when=date(2026, 4, 6))],
    )
    assert result.matches == ()


def test_a_transposition_with_everything_else_identical_still_resolves():
    """The gate must not throw away the case the rule exists for."""
    match = only_match(
        [make("books", "INV/2026/1", when=date(2026, 3, 4), ambiguous=True)],
        [make("portal", "INV/2026/1", when=date(2026, 4, 3))],
    )
    assert match.tier is MatchTier.TOLERANT
    assert "read the wrong way round" in match.reason
    assert match.confidence < 1.0, "a re-read date is not a certain match"


# -- reasons and conservation --------------------------------------------


def test_every_match_reason_is_generated_from_its_evidence():
    result = reconcile(
        books=[make("books", "inv-2026-1"), make("books", "INV/2026/2")],
        portal=[make("portal", "INV/2026/001"), make("portal", "INV/2026/2")],
    )
    for match in result.matches:
        assert match.evidence
        for item in match.evidence:
            assert item.describe() in match.reason
        assert f"{match.confidence:.0%}" in match.reason


def test_every_document_on_both_sides_is_accounted_for():
    books = [make("books", f"INV/2026/{n}") for n in range(1, 6)]
    portal = [make("portal", f"INV/2026/{n}") for n in range(3, 9)]
    result = reconcile(books=books, portal=portal)

    holds, problems = result.conservation()
    assert holds, problems


def test_held_documents_are_reported_and_counted():
    result = reconcile(
        books=[make("books", "INV/2026/1")],
        portal=[make("portal", "INV/2026/1")],
        held_documents=[make("portal", "INV/2026/HELD")],
    )
    held = [
        e for e in result.exceptions if e.category is ExceptionCategory.HELD_FOR_USER
    ]
    assert len(held) == 1
    holds, problems = result.conservation()
    assert holds, problems


def test_thresholds_are_configurable():
    strict = MatchConfig(rounding_tolerance=Decimal("0.00"))
    result = reconcile(
        books=[make("books", "INV/2026/1", taxable="10000.00")],
        portal=[make("portal", "INV/2026/1", taxable="10001.00")],
        config=strict,
    )
    assert result.matches == ()


# -- the supplier filed; something else disagrees -------------------------


def test_a_supplier_who_filed_this_number_is_never_reported_as_not_filing():
    """The register's figure and the 2B's differ, so no tier pairs them.

    What must not happen is the conclusion that the supplier failed to file:
    their return plainly carries this document number.
    """
    result = reconcile(
        books=[make("books", "INV/2026/1", taxable="10000.00", tax="1800.00")],
        portal=[
            make("portal", "INV/2026/1", taxable="14000.00", tax="2520.00"),
            horizon_to("062026"),
        ],
    )
    assert result.matches == ()
    row = next(e for e in result.exceptions if e.side == "books")
    assert row.category is ExceptionCategory.IN_2B_DETAILS_DISAGREE
    assert "they have filed it" in row.explanation
    assert "nobody to chase" in row.explanation


def test_only_the_unsupported_difference_is_counted_at_risk():
    """GSTR-2B carries the document, so the whole invoice is not at risk.

    The taxable values are far enough apart that no tier will pair them - with
    an identical taxable value this is a Tier 1 match with a tax mismatch,
    which is a different finding.
    """
    result = reconcile(
        books=[make("books", "INV/2026/1", taxable="10000.00", tax="1800.00")],
        portal=[
            make("portal", "INV/2026/1", taxable="14000.00", tax="2520.00"),
            horizon_to("062026"),
        ],
    )
    row = next(
        e
        for e in result.exceptions
        if e.category is ExceptionCategory.IN_2B_DETAILS_DISAGREE
    )
    assert row.itc_at_risk == Decimal("720.00")
    assert row.category.is_itc_at_risk


def test_a_credit_note_never_answers_for_an_invoice_of_the_same_number():
    result = reconcile(
        books=[make("books", "X-1", taxable="10000.00")],
        portal=[
            make("portal", "X-1", taxable="14000.00", doc_type=DocType.CREDIT_NOTE),
            horizon_to("062026"),
        ],
    )
    row = next(e for e in result.exceptions if e.side == "books")
    assert row.category is not ExceptionCategory.IN_2B_DETAILS_DISAGREE


# -- absence before the 2B exists is silence, not evidence ----------------


def test_an_invoice_too_recent_to_have_reached_a_2b_is_not_blamed_on_anyone():
    """Chasing a supplier whose deadline has not arrived is the failure here."""
    result = reconcile(
        books=[make("books", "INV/2026/1", when=date(2026, 4, 10))],
        portal=[horizon_to("042026")],
    )
    row = next(e for e in result.exceptions if e.side == "books")
    assert row.category is ExceptionCategory.NOT_YET_OBSERVABLE
    assert row.itc_at_risk == Decimal("0.00")
    assert not row.category.is_itc_at_risk
    assert "not evidence of anything" in row.explanation


def test_the_window_uses_the_cadence_the_supplier_actually_files_to():
    """A proven monthly filer is judged on the monthly deadline, not the QRMP one."""
    from itc_guard.matching.observability import ObservationWindow
    from itc_guard.statutory import Cadence, ReturnPeriod

    monthly = [
        make(
            "portal",
            f"P/{index}",
            period=period,
            filing_period=period,
        )
        for index, period in enumerate(
            ["042026", "052026", "062026", "072026", "082026", "092026"]
        )
    ]
    for doc, filed in zip(
        monthly,
        [
            date(2026, 5, 11), date(2026, 6, 11), date(2026, 7, 11),
            date(2026, 8, 11), date(2026, 9, 11), date(2026, 10, 11),
        ],
    ):
        object.__setattr__(doc, "supplier_filing_date", filed)

    window = ObservationWindow.from_portal(monthly)
    assert window.horizon == ReturnPeriod.parse("092026")
    assert window.cadence_for(PORTAL_GSTIN, ReturnPeriod.parse("092026")) is (
        Cadence.MONTHLY
    )
    verdict = window.assess(PORTAL_GSTIN, ReturnPeriod.parse("092026"))
    assert verdict.conclusive, verdict.explanation


def test_an_unknown_cadence_is_held_to_the_later_quarterly_deadline():
    """Same failure class as the QRMP bug: never guess monthly to look decisive."""
    from itc_guard.matching.observability import ObservationWindow
    from itc_guard.statutory import Cadence, ReturnPeriod

    window = ObservationWindow.from_portal(
        [make("portal", "P/1", period="042026", filing_period="042026")]
    )
    assert window.cadence_for(PORTAL_GSTIN, ReturnPeriod.parse("042026")) is (
        Cadence.UNKNOWN
    )
    verdict = window.assess(PORTAL_GSTIN, ReturnPeriod.parse("042026"))
    assert not verdict.conclusive
    assert verdict.earliest_2b == ReturnPeriod.parse("062026")
    assert "quarterly deadline" in verdict.explanation


# -- the supplier revised it, and the user is told so ---------------------


def revision_for(books_taxable="10000.00", books_tax="1800.00",
                 revised_taxable="14000.00", revised_tax="2520.00",
                 doc_type=DocType.INVOICE, times=1):
    from itc_guard.matching.engine import Revision

    original = make("portal", "INV/2026/1", taxable=books_taxable,
                    tax=books_tax, doc_type=doc_type, period="042026")
    amendment = make("portal", "INV/2026/1", taxable=revised_taxable,
                     tax=revised_tax, doc_type=doc_type, period="062026",
                     filing_period="062026")
    amendments = tuple(
        make("portal", "INV/2026/1", taxable=revised_taxable, tax=revised_tax,
             doc_type=doc_type, period="062026", filing_period="062026")
        for _ in range(times - 1)
    ) + (amendment,)
    return Revision(effective=amendment, original=original,
                    amendments=amendments), amendment


def test_an_amended_invoice_is_reported_as_a_revision_not_a_disagreement():
    revision, amendment = revision_for()
    result = reconcile(
        books=[make("books", "INV/2026/1", taxable="10000.00", tax="1800.00")],
        portal=[amendment, horizon_to("062026")],
        revisions=[revision],
    )
    row = next(e for e in result.exceptions if e.side == "books")
    assert row.category is ExceptionCategory.REVISED_BY_SUPPLIER
    assert row.explanation.startswith("Your supplier revised this invoice")


def test_the_revision_states_both_figures_the_document_and_the_period():
    revision, _ = revision_for()
    text = revision.narrate(None)
    assert "from Rs 10,000.00 to Rs 14,000.00" in text
    assert "in their Jun 2026 return" in text
    assert "reached your Jun 2026 GSTR-2B as INV/2026/1" in text


def test_being_revised_twice_is_said_out_loud():
    revision, _ = revision_for(times=2)
    assert revision.times_revised == 2
    assert "revised this invoice twice" in revision.narrate(None)


def test_a_revision_that_raised_the_value_puts_nothing_at_risk():
    """GSTR-2B is the authority once the supplier has amended."""
    revision, amendment = revision_for()
    result = reconcile(
        books=[make("books", "INV/2026/1", taxable="10000.00", tax="1800.00")],
        portal=[amendment, horizon_to("062026")],
        revisions=[revision],
    )
    row = next(
        e for e in result.exceptions
        if e.category is ExceptionCategory.REVISED_BY_SUPPLIER
    )
    assert row.itc_at_risk == Decimal("0.00")
    assert "supports Rs 720.00 more credit than you have recorded" in (
        row.explanation
    )


def test_a_revision_that_cut_the_value_puts_the_shortfall_at_risk():
    revision, amendment = revision_for(
        revised_taxable="6000.00", revised_tax="1080.00"
    )
    result = reconcile(
        books=[make("books", "INV/2026/1", taxable="10000.00", tax="1800.00")],
        portal=[amendment, horizon_to("062026")],
        revisions=[revision],
    )
    row = next(
        e for e in result.exceptions
        if e.category is ExceptionCategory.REVISED_BY_SUPPLIER
    )
    assert row.itc_at_risk == Decimal("720.00")
    assert "Claim the revised figure" in row.explanation


def test_a_revised_credit_note_moves_the_credit_the_other_way():
    """A bigger credit note takes more credit away, not less.

    Comparing raw tax totals would report the loss as a gain, which is the
    sign bug the DocType convention exists to prevent.
    """
    revision, amendment = revision_for(
        books_taxable="10000.00", books_tax="1800.00",
        revised_taxable="14000.00", revised_tax="2520.00",
        doc_type=DocType.CREDIT_NOTE,
    )
    result = reconcile(
        books=[
            make("books", "INV/2026/1", taxable="10000.00", tax="1800.00",
                 doc_type=DocType.CREDIT_NOTE)
        ],
        portal=[amendment, horizon_to("062026")],
        revisions=[revision],
    )
    row = next(
        e for e in result.exceptions
        if e.category is ExceptionCategory.REVISED_BY_SUPPLIER
    )
    assert "revised this credit note" in row.explanation
    assert "-1,800.00 to Rs -2,520.00" in row.explanation
    assert row.itc_at_risk == Decimal("720.00")


def test_the_trail_names_every_document_in_the_chain():
    revision, _ = revision_for(times=2)
    trail = revision.trail()
    assert len(trail) == 3
    assert all("GSTR-2B" in step for step in trail)


def test_an_orphan_revision_says_it_has_nothing_to_compare_against():
    from itc_guard.matching.engine import Revision

    _, amendment = revision_for()
    orphan = Revision(effective=amendment, original=None, amendments=(amendment,))
    assert "not in any period loaded" in orphan.narrate(None)
    assert orphan.taxable_delta == Decimal("0")


# -- never "too early to tell" about a filing we are holding ---------------
#
# The rule this tool is built around is that it must never tell somebody to
# chase a supplier who filed on time. "The supplier may not have filed yet" is
# that same wrong advice in a softer voice, and it is worse when the row's own
# near-miss line names the document sitting in the export underneath it.
#
# These tests fix that as a structural property rather than a spot fix: the
# observability branch is unreachable whenever the loaded exports contain the
# supplier's filing for the period in question.


def _books_rows(result):
    return [e for e in result.exceptions if e.side == "books"]


def observability_invariant_holds(result, portal) -> "list[str]":
    """Every row that says 'not yet observable', checked against the evidence.

    Returns the violations, so a caller can report which rows broke it rather
    than only that something did.
    """
    filed = {
        (doc.supplier_gstin.upper(), doc.supplier_filing_period)
        for doc in portal
    }
    violations = []
    for row in result.exceptions:
        if row.category is not ExceptionCategory.NOT_YET_OBSERVABLE:
            continue
        book = row.document
        period = (
            f"{book.document_date.month:02d}{book.document_date.year}"
            if book.document_date
            else ""
        )
        if (book.supplier_gstin.upper(), period) in filed:
            violations.append(
                f"{book.document_number}: the supplier filed for {period} and "
                "the export is loaded, yet the row says it is too early to tell"
            )
            continue
        for miss in row.near_misses:
            candidate = miss.candidate
            if (
                candidate.supplier_gstin.upper() == book.supplier_gstin.upper()
                and candidate.supplier_filing_period == period
            ):
                violations.append(
                    f"{book.document_number}: near-miss names "
                    f"{candidate.document_number}, which this supplier filed "
                    f"for {period}, yet the row says it is too early to tell"
                )
    return violations


def test_a_filing_we_are_holding_beats_an_inference_from_a_deadline():
    """The window reasons from cadence; a filing in hand is not an inference.

    With one export there is no filing history, so the window cannot establish
    a cadence and falls back to the later quarterly deadline - which has not
    passed, so it concludes nothing. That is right in the absence of evidence
    and wrong in its presence: the supplier's own return for the period is
    sitting in the export being reconciled.
    """
    result = reconcile(
        books=[make("books", "INV/2026/1")],
        portal=[make("portal", "INV/2026/9")],
    )
    row = _books_rows(result)[0]

    assert row.category is not ExceptionCategory.NOT_YET_OBSERVABLE
    assert row.category is ExceptionCategory.MISSING_IN_2B_CANNOT_DISTINGUISH
    assert observability_invariant_holds(result, [make("portal", "INV/2026/9")]) == []


def test_a_supplier_absent_from_the_export_is_still_not_yet_observable():
    """The fix must not swallow the case the category exists for.

    A supplier who appears nowhere in the loaded exports has not been shown to
    have filed or not filed. Silence is still silence.
    """
    result = reconcile(
        books=[make("books", "INV/2026/1", gstin="24AAACC4175D1ZL")],
        portal=[make("portal", "INV/2026/9")],
    )
    row = _books_rows(result)[0]

    assert row.category is ExceptionCategory.NOT_YET_OBSERVABLE
    assert "absent from every GSTR-2B loaded" in row.explanation


def test_a_supplier_the_register_writes_short_numbers_for_is_named_not_deferred():
    """The case that produced the bug, in miniature.

    The register carries ``2487``; the supplier files ``STR/2122/02487``. No
    tier pairs them, and until this was fixed the row read "too early to tell"
    with the document named in the near-miss line directly beneath it.
    """
    result = reconcile(
        books=[make("books", "2487")],
        portal=[make("portal", "STR/2122/02487", taxable="9800.00")],
    )
    row = _books_rows(result)[0]

    assert row.category is ExceptionCategory.IN_2B_DETAILS_DISAGREE
    assert "STR/2122/02487" in row.explanation
    assert "so they have filed it" in row.explanation
    assert "there is nobody to chase" in row.explanation


def test_two_numbers_from_one_series_are_two_invoices_not_one():
    """The guard that keeps the reading above from swallowing everything.

    ``INV/2026/1`` and ``INV/2026/9`` share a supplier, an amount and a date,
    and differ only in the position their series varies. That is evidence of
    two invoices, not of one written two ways, so the row must not claim the
    2B carries this document.
    """
    result = reconcile(
        books=[make("books", "INV/2026/1")],
        portal=[make("portal", "INV/2026/9")],
    )
    row = _books_rows(result)[0]

    assert row.category is not ExceptionCategory.IN_2B_DETAILS_DISAGREE


def test_a_short_bare_number_is_not_read_as_the_tail_of_a_longer_one():
    """The trap `partial_ratio` falls into, refused explicitly.

    A register holding ``1`` must not be told the supplier filed it as
    ``SS-21-1940`` merely because that number ends in a one.
    """
    result = reconcile(
        books=[make("books", "1")],
        portal=[make("portal", "SS-21-1941")],
    )
    row = _books_rows(result)[0]

    assert row.category is not ExceptionCategory.IN_2B_DETAILS_DISAGREE


def test_two_filings_ending_in_the_same_digits_are_ambiguous_and_declined():
    """If two of a supplier's numbers end the same way, neither is the answer.

    The two numbers here share no structure, so no series can be learned from
    them and the reading below is all there is - and it fits both. Naming
    either one would be a coin toss presented as a finding. The row must still
    not say "too early to tell", though: whichever invoice this is, the
    supplier plainly filed for the period.
    """
    result = reconcile(
        books=[make("books", "1940")],
        portal=[
            make("portal", "SS-21-1940", taxable="9000.00"),
            make("portal", "XX/99/1940", taxable="9500.00"),
        ],
    )
    row = _books_rows(result)[0]

    assert row.category is not ExceptionCategory.IN_2B_DETAILS_DISAGREE
    assert row.category is not ExceptionCategory.NOT_YET_OBSERVABLE
    assert row.category is ExceptionCategory.MISSING_IN_2B_CANNOT_DISTINGUISH
