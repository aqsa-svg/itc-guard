"""Turn engine objects into plain JSON-safe dictionaries.

Kept apart from the routes on purpose. The engine's types carry Decimals,
dates and enums that no JSON encoder will take, and the rules for converting
them are the sort of thing that goes quietly wrong: a Decimal rendered through
a float loses paise, and paise are the units this tool argues in.

So money crosses the wire as a **string**, never a float, and the frontend
formats it without ever doing arithmetic on it. Every figure the browser shows
was computed in Python, in Decimal, by code that is already tested.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

ZERO = Decimal("0.00")


def money(value: "Decimal | None") -> str:
    """Rupees as a string. Never a float: 0.1 + 0.2 is not 0.3 in binary."""
    return f"{Decimal(value or ZERO):.2f}"


def when(value: "date | None") -> "str | None":
    return value.isoformat() if value else None


def document(doc) -> dict:
    """One canonical document, with its provenance intact.

    The provenance is what makes a figure traceable back to the row it came
    from, so it travels with every document rather than being looked up later.
    """
    prov = doc.provenance
    return {
        "id": doc.doc_id,
        "side": doc.side,
        "section": doc.section.value,
        "type": doc.doc_type.value,
        "supplier_gstin": doc.supplier_gstin,
        "supplier_name": doc.supplier_name,
        "number": doc.document_number,
        "date": when(doc.document_date),
        "date_ambiguous": doc.date_ambiguous,
        "taxable": money(doc.amounts.taxable_value),
        "igst": money(doc.amounts.igst),
        "cgst": money(doc.amounts.cgst),
        "sgst": money(doc.amounts.sgst),
        "cess": money(doc.amounts.cess),
        "total_tax": money(doc.amounts.total_tax),
        "return_period": doc.return_period,
        "filing_period": doc.supplier_filing_period,
        # `is_` because it is a flag, not the reverse-charge *amount* that
        # lives on the ITC totals under a similar name.
        "is_reverse_charge": doc.reverse_charge,
        "eligibility": doc.itc_eligibility.value if doc.itc_eligibility else None,
        "ineligibility_reason": doc.ineligibility_reason,
        "source_rows": list(prov.source_row_numbers) if prov else [],
        "json_path": prov.json_path if prov else "",
        "source_file": prov.file_name if prov else "",
        "sheet": prov.sheet_name if prov else None,
    }


def evidence(item) -> dict:
    return {
        "field": item.field,
        "books": item.books_value,
        "portal": item.portal_value,
        "agreement": item.agreement.value,
        "similarity": item.similarity,
        "note": item.note,
        "described": item.describe(),
    }


def brief(doc) -> dict:
    """A document as a table cell needs it: who, which, when, how much.

    The full ``document`` form carries provenance, every tax component and the
    eligibility state - forty-odd fields. A match table shows five of them,
    and sending the other thirty-five for every row on the chance somebody
    expands one is how a summary screen turns into a megabyte.
    """
    return {
        "number": doc.document_number,
        "date": when(doc.document_date),
        "supplier_gstin": doc.supplier_gstin,
        "supplier_name": doc.supplier_name,
        "taxable": money(doc.amounts.taxable_value),
        "total_tax": money(doc.amounts.total_tax),
        "source_rows": list(doc.provenance.source_row_numbers)
        if doc.provenance
        else [],
    }


def match(item) -> dict:
    """One pairing, as the table shows it.

    ``reason`` is generated from the evidence, so shipping both would be
    sending the same argument twice - once for a person and once for nobody.
    """
    return {
        "books": brief(item.books),
        "portal": brief(item.portal),
        "tier": item.tier.value,
        "tier_label": item.tier.label,
        "confidence": item.confidence,
        "reason": item.reason,
        "tax_delta": money(item.tax_delta.total_tax),
        "has_tax_mismatch": item.has_tax_mismatch,
        "cross_period": item.cross_period,
    }


def near_miss(item) -> dict:
    """Why the closest candidate was turned down.

    ``described`` is the whole of what the browser prints, so the candidate
    document itself does not travel - it is already named inside that
    sentence.
    """
    return {
        "score": item.score,
        "tier": item.tier.value if item.tier else None,
        "described": item.describe(),
    }


def exception_row(row) -> dict:
    return {
        "document": brief(row.document),
        "category": row.category.value,
        "at_risk": money(row.itc_at_risk),
        "is_at_risk": row.category.is_itc_at_risk,
        "explanation": row.explanation,
        "near_misses": [near_miss(m) for m in row.near_misses],
        "matched_to": brief(row.match.portal) if row.match else None,
    }


def supplier_action(entry, profile=None) -> dict:
    return {
        "identity": entry.identity,
        "name": entry.name,
        "amount": money(entry.amount),
        "documents": entry.document_count,
        "categories": sorted(c.value for c in entry.categories),
        "gstins": sorted(entry.gstins),
        "invalid_gstins": sorted(entry.invalid_gstins),
        "is_certain": entry.is_certain,
        "qualifier": entry.qualifier,
        "merge_declined": entry.merge_declined,
        "reliability": profile.reliability if profile else "not scored",
    }


def supplier_profile(profile) -> dict:
    """One supplier, joining what they cost you to how they file.

    ``reliability`` is a sentence rather than a score, because with a single
    period there is no cadence to score and the honest output is "on time in
    all 1 filing(s) seen" - which a number would flatter into something it is
    not.
    """
    return {
        "identity": profile.identity,
        "name": profile.name,
        "gstins": sorted(profile.gstins),
        "invalid_gstins": sorted(profile.invalid_gstins),
        "documents": profile.document_count,
        "matched": profile.matched_count,
        "exceptions": profile.exception_count,
        "matched_tax": money(profile.matched_tax),
        "at_risk": money(profile.itc_at_risk),
        "match_rate": profile.match_rate,
        "on_time_rate": profile.on_time_rate,
        "is_scored": profile.is_scored,
        "reliability": profile.reliability,
        "filing_summary": profile.filing_summary,
        "filings_observed": profile.filings_observed,
        "cadence": profile.cadence.value,
        "identifiers": profile.identifiers(),
        "categories": {
            (c.value if hasattr(c, "value") else str(c)): n
            for c, n in profile.categories.items()
        },
        "merge_declined": profile.merge_declined,
    }


def _declined(entry) -> "list[str]":
    """The reasoning behind a refusal, as lines a person can read.

    Inference writes this as one sentence already - the column it liked best,
    what it scored, and why that was not enough. It is carried across whole
    rather than reformatted, so the browser shows the same words the command
    line does.
    """
    return [str(entry)]


def column_proposal(proposal) -> dict:
    return {
        "field": proposal.field,
        "column": proposal.column_index,
        "header": proposal.header,
        "confidence": proposal.confidence,
        "evidence": list(proposal.evidence),
    }


def mapping(schema, required: "tuple[str, ...]", fields: "tuple[str, ...]") -> dict:
    """The inferred mapping, plus what inference refused to guess at.

    ``declined`` is as important as ``proposals``. A field inference could not
    place is shown as unmapped with its reasoning, never as its least-bad
    guess, and the frontend has to be able to tell the two apart.
    """
    return {
        "header_row": schema.header_row,
        "headers": list(schema.headers),
        "fields": list(fields),
        "required": list(required),
        "proposals": {
            name: column_proposal(p) for name, p in schema.proposals.items()
        },
        # A declined field records what inference *did* find and why it was
        # not good enough - the best column, its score and the evidence. That
        # is more useful to a person choosing a column by hand than a bare
        # "not found", and it is the difference between the tool admitting a
        # gap and the tool having no opinion at all.
        "declined": {
            name: _declined(entry) for name, entry in (schema.declined or {}).items()
        },
        "missing_required": list(schema.missing_required),
        "unmapped_columns": list(schema.unmapped_columns),
    }


def itc_totals(totals) -> "dict | None":
    if totals is None:
        return None
    return {
        "basis": totals.basis,
        "eligible": money(totals.eligible_itc),
        "ineligible_declared": money(totals.ineligible_declared_itc),
        "eligibility_unknown": money(totals.eligibility_unknown_itc),
        "reverse_charge": money(totals.reverse_charge_itc),
        "credit_note_reduction": money(totals.credit_note_reduction),
        "documents": totals.documents_counted,
        "ineligible_documents": totals.ineligible_declared_documents,
        "unknown_documents": totals.eligibility_unknown_documents,
        "reverse_charge_documents": totals.reverse_charge_documents,
        "held_documents": totals.documents_held_for_user,
        "eligibility_is_suspect": totals.eligibility_is_suspect,
        "reverse_charge_caveat": totals.REVERSE_CHARGE_CAVEAT,
        "ineligible_by_reason": {
            reason: money(amount)
            for reason, amount in (totals.ineligible_by_reason or {}).items()
        },
    }


def revision(item) -> dict:
    return {
        "original": brief(item.original),
        "effective": brief(item.effective),
        "amendments": [brief(a) for a in item.amendments],
        "narrated": item.narrate(item.original),
    }
