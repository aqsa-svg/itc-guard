"""Eligibility is an axis of its own, independent of direction.

DocType.itc_sign says which way a document moves the total. It says nothing
about whether that credit may be claimed. Conflating the two would let blocked
credit under s.17(5), a place-of-supply mismatch or a time-barred invoice into
the headline "ITC at risk" figure, and send the user chasing money they were
never entitled to.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from itc_guard.matching.amendments import effective_itc, resolve_amendments
from itc_guard.models import DocSection, DocType, ItcEligibility
from itc_guard.parsers.gstr2b import parse_payload

from .test_amendments import doc


def _headline(*documents) -> Decimal:
    return effective_itc(resolve_amendments(list(documents))).eligible_itc


# -- the two axes are independent -----------------------------------------


def test_identical_amounts_produce_different_headlines_by_eligibility():
    """The whole point: same rupees, different claimability, different total."""
    eligible = doc("INV/2026/A", tax="9000.00", itc_eligibility=ItcEligibility.ELIGIBLE)
    ineligible = doc("INV/2026/B", tax="9000.00", itc_eligibility=ItcEligibility.INELIGIBLE_DECLARED)

    assert eligible.amounts.total_tax == ineligible.amounts.total_tax
    assert _headline(eligible) == Decimal("9000.00")
    assert _headline(ineligible) == Decimal("0.00")
    assert _headline(eligible) != _headline(ineligible)


def test_sign_and_eligibility_do_not_derive_from_one_another():
    ineligible_invoice = doc("INV/2026/C", tax="1000.00", itc_eligibility=ItcEligibility.INELIGIBLE_DECLARED)
    eligible_note = doc(
        "CN-2026-C",
        section=DocSection.CDNR,
        doc_type=DocType.CREDIT_NOTE,
        tax="1000.00",
        itc_eligibility=ItcEligibility.ELIGIBLE,
    )

    # Direction is unchanged by eligibility.
    assert ineligible_invoice.itc_sign == 1
    assert eligible_note.itc_sign == -1
    # Eligibility is unchanged by direction.
    assert ineligible_invoice.itc_eligible is False
    assert eligible_note.itc_eligible is True


def test_an_ineligible_credit_note_still_keeps_its_negative_direction():
    note = doc(
        "CN-2026-D",
        section=DocSection.CDNR,
        doc_type=DocType.CREDIT_NOTE,
        tax="500.00",
        itc_eligibility=ItcEligibility.INELIGIBLE_DECLARED,
    )
    assert note.itc_sign == -1
    assert note.signed_total_tax == Decimal("-500.00")
    assert note.eligible_itc == Decimal("0.00")
    assert note.ineligible_declared_itc == Decimal("-500.00")


def test_a_reason_is_never_used_to_infer_eligibility():
    """An eligible document carrying a stray rsn stays eligible."""
    odd = doc("INV/2026/E", tax="700.00", itc_eligibility=ItcEligibility.ELIGIBLE)
    odd = type(odd)(**{**odd.__dict__, "ineligibility_reason": "P"})

    assert odd.itc_eligible is True
    assert odd.eligible_itc == Decimal("700.00")
    assert odd.ineligible_declared_itc == Decimal("0.00")


def test_ineligibility_never_invents_a_reason():
    blocked = doc("INV/2026/F", tax="700.00", itc_eligibility=ItcEligibility.INELIGIBLE_DECLARED)
    assert blocked.itc_eligible is False
    assert blocked.ineligibility_reason is None


# -- the three buckets partition exactly ----------------------------------


@pytest.mark.parametrize("eligibility", list(ItcEligibility))
@pytest.mark.parametrize("reverse", [False, True])
def test_the_four_buckets_partition_the_signed_total(eligibility, reverse):
    """Every rupee lands in exactly one bucket, whatever the combination."""
    document = doc(
        "INV/2026/G",
        tax="1200.00",
        itc_eligibility=eligibility,
        reverse_charge=reverse,
    )
    buckets = [
        document.eligible_itc,
        document.ineligible_declared_itc,
        document.eligibility_unknown_itc,
        document.reverse_charge_itc,
    ]
    assert sum(buckets) == document.signed_total_tax
    assert sum(1 for b in buckets if b != Decimal("0.00")) <= 1


def test_reverse_charge_is_its_own_bucket_not_folded_into_either():
    reverse = doc("INV/2026/H", tax="3000.00", reverse_charge=True)
    totals = effective_itc(resolve_amendments([reverse]))

    assert totals.eligible_itc == Decimal("0.00")
    assert totals.ineligible_declared_itc == Decimal("0.00")
    assert totals.reverse_charge_itc == Decimal("3000.00")


# -- aggregates state their basis -----------------------------------------


def test_the_aggregate_names_the_basis_it_used():
    totals = effective_itc(resolve_amendments([doc("INV/2026/I", tax="100.00")]))
    assert "eligible-only" in totals.basis
    assert "itcavl=Y" in totals.basis
    assert totals.basis in totals.describe()


def test_ineligible_amounts_are_reported_but_never_folded_in():
    eligible = doc("INV/2026/J", tax="4000.00", itc_eligibility=ItcEligibility.ELIGIBLE)
    blocked = doc("INV/2026/K", tax="6000.00", itc_eligibility=ItcEligibility.INELIGIBLE_DECLARED)

    totals = effective_itc(resolve_amendments([eligible, blocked]))

    assert totals.eligible_itc == Decimal("4000.00")
    assert totals.ineligible_declared_itc == Decimal("6000.00")
    assert totals.gross_signed_tax == Decimal("10000.00")
    assert "Excluded from the headline" in totals.describe()


def test_ineligible_amounts_are_broken_down_by_reason():
    docs = []
    for number, reason, tax in [
        ("INV/2026/L", "N", "1000.00"),
        ("INV/2026/M", "P", "2000.00"),
        ("INV/2026/N", "N", "500.00"),
    ]:
        base = doc(number, tax=tax, itc_eligibility=ItcEligibility.INELIGIBLE_DECLARED)
        docs.append(type(base)(**{**base.__dict__, "ineligibility_reason": reason}))

    totals = effective_itc(resolve_amendments(docs))
    assert totals.ineligible_by_reason == {
        "N": Decimal("1500.00"),
        "P": Decimal("2000.00"),
    }


def test_an_ineligible_document_with_no_reason_is_labelled_unstated():
    blocked = doc("INV/2026/O", tax="800.00", itc_eligibility=ItcEligibility.INELIGIBLE_DECLARED)
    totals = effective_itc(resolve_amendments([blocked]))
    assert totals.ineligible_by_reason == {"unstated": Decimal("800.00")}


# -- parsing itcavl -------------------------------------------------------


def _payload(itcavl, rsn=None):
    return {
        "data": {
            "rtnprd": "042026",
            "gstin": "29AABCI1234A1Z7",
            "docdata": {
                "b2b": [
                    {
                        "ctin": "27AAKCD9988P1ZB",
                        "trdnm": "Deshmukh",
                        "supprd": "042026",
                        "supfildt": "11-05-2026",
                        "inv": [
                            {
                                "inum": "INV-1",
                                "dt": "10-04-2026",
                                "itcavl": itcavl,
                                "rsn": rsn,
                                "items": [
                                    {"rt": 18, "txval": 1000, "igst": 180}
                                ],
                            }
                        ],
                    }
                ]
            },
        }
    }


def test_itcavl_yes_is_eligible_and_records_its_source():
    parsed = parse_payload(_payload("Y")).documents[0]
    assert parsed.itc_eligible is True
    assert parsed.eligibility_basis == "itcavl=Y"


def test_itcavl_no_is_ineligible_and_carries_rsn_verbatim():
    parsed = parse_payload(_payload("N", rsn="P")).documents[0]
    assert parsed.itc_eligible is False
    assert parsed.ineligibility_reason == "P"
    assert parsed.eligibility_basis == "itcavl=N"


def test_an_absent_itcavl_is_unknown_not_ineligible():
    """The failure state must be a gap, never a refusal the portal never made."""
    parsed = parse_payload(_payload(None)).documents[0]

    assert parsed.itc_eligibility is ItcEligibility.UNKNOWN
    assert parsed.itc_eligible is False
    assert parsed.ineligibility_reason is None
    assert "no ITC-availability field found" in parsed.eligibility_basis
    assert "unknown, not refused" in parsed.eligibility_basis


def test_an_unrecognised_rsn_code_is_carried_through_untouched():
    parsed = parse_payload(_payload("N", rsn="ZZ-NEW-CODE")).documents[0]
    assert parsed.ineligibility_reason == "ZZ-NEW-CODE"


# -- the schema-mismatch failure this three-state split exists to catch ----


def test_an_unrecognised_field_name_surfaces_as_unknown_not_as_a_low_headline():
    """The QRMP failure class again: a plausible answer with the guess hidden.

    If a real export spells itcavl differently and every alias misses it, a
    two-state model turns every document into blocked credit and the headline
    collapses to near zero with nothing on screen to say why.
    """
    entries = [
        {
            "inum": f"INV-{n}",
            "dt": "10-04-2026",
            # Not itcavl, and not near enough to any alias.
            "itcEligibilityFlag": "Y",
            "items": [{"rt": 18, "txval": 100000, "igst": 18000}],
        }
        for n in range(12)
    ]
    payload = {
        "data": {
            "rtnprd": "042026",
            "gstin": "29AABCI1234A1Z7",
            "docdata": {
                "b2b": [
                    {
                        "ctin": "27AAKCD9988P1ZB",
                        "trdnm": "Deshmukh",
                        "supprd": "042026",
                        "supfildt": "11-05-2026",
                        "inv": entries,
                    }
                ]
            },
        }
    }

    parsed = parse_payload(payload)
    assert len(parsed.documents) == 12
    assert all(
        d.itc_eligibility is ItcEligibility.UNKNOWN for d in parsed.documents
    )

    totals = effective_itc(resolve_amendments(list(parsed.documents)))

    assert totals.eligible_itc == Decimal("0.00")
    assert totals.eligibility_unknown_itc == Decimal("216000")
    assert totals.eligibility_unknown_documents == 12
    # The crucial part: not silently reported as blocked credit.
    assert totals.ineligible_declared_itc == Decimal("0.00")
    assert totals.ineligible_declared_documents == 0

    assert totals.eligibility_is_suspect
    rendered = totals.describe()
    assert "Eligibility unknown" in rendered
    assert "field name this version does not recognise" in rendered
    assert "More than a fifth" in rendered


def test_a_healthy_export_is_not_flagged_as_suspect():
    good = [doc(f"INV/2026/{n}", tax="100.00") for n in range(10)]
    totals = effective_itc(resolve_amendments(good))
    assert not totals.eligibility_is_suspect
    assert totals.eligibility_unknown_documents == 0
