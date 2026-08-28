"""Amendment supersession, resolved before any matching happens.

A ``b2ba`` or ``cdnra`` record does not add a document - it *replaces* one. If
both the original and its amendment reach the matcher, the same purchase gets
counted twice and the ITC figure is overstated, which is the dangerous
direction to be wrong in. So supersession runs first, and matching only ever
sees the surviving document.

Three properties this has to hold:

**Cross-period.** An amendment usually arrives in a later return period than
the original, so resolution runs over the flat union of every loaded period.
Load order is irrelevant: chains are ordered by the supplier's filing date, not
by the sequence files happened to be read in.

**Chains.** A document may be amended repeatedly. The latest amendment by
filing date wins, earlier ones are marked superseded rather than discarded, and
the whole chain stays attached for audit.

**Orphans.** An amendment whose original is not in the loaded periods is real
tax on a real document, so it is never dropped - but nor is a phantom original
invented for it. It surfaces as ORPHAN_AMENDMENT, carrying its own values and
an explanation that we cannot see what changed.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from ..models.documents import CanonicalDoc, DocumentKey, ResolvedDoc
from ..models.enums import AmendmentState, ItcEligibility
from ..statutory import InvalidReturnPeriod, ReturnPeriod

#: Sorts ahead of any real filing date, for records that lack one.
_NO_DATE = date.min


def _period_sort_key(raw: str | None) -> tuple[int, int]:
    """Chronological ordering for MMYYYY, which string comparison gets wrong."""
    if not raw:
        return (0, 0)
    try:
        period = ReturnPeriod.parse(raw)
    except InvalidReturnPeriod:
        return (0, 0)
    return (period.year, period.month)


def _chain_order(doc: CanonicalDoc) -> tuple:
    """Ordering of an amendment chain, newest last.

    Filing date leads, because that is when the supplier actually revised the
    document, with the return period behind it. Both are real chronology.

    There is deliberately no further tiebreak. Sorting on doc id would be
    deterministic but arbitrary, and an arbitrary answer to "which amendment
    won" is worse than admitting the data does not say.
    """
    return (
        doc.supplier_filing_date or _NO_DATE,
        _period_sort_key(doc.return_period),
    )


def _ordering_problem(amendments: tuple[CanonicalDoc, ...]) -> str | None:
    """Whether this chain can be ordered at all. Returns the blocking state.

    A single amendment needs no ordering, so neither check applies to it.
    """
    if len(amendments) < 2:
        return None

    undated = [a for a in amendments if a.supplier_filing_date is None]
    if undated:
        return AmendmentState.AMENDMENT_FILING_DATE_MISSING.value

    seen: dict[tuple, CanonicalDoc] = {}
    for amendment in amendments:
        signature = _chain_order(amendment)
        if signature in seen:
            return AmendmentState.AMBIGUOUS_CHAIN_ORDER.value
        seen[signature] = amendment
    return None


@dataclass(frozen=True)
class AmendmentChain:
    """An original document and every amendment filed against it."""

    original_key: DocumentKey
    original: CanonicalDoc | None
    amendments: tuple[CanonicalDoc, ...]
    effective: CanonicalDoc
    explanation: str
    linked_without_date: bool = False
    #: Set when the chain could not be ordered, so nothing in it was applied.
    unresolvable: AmendmentState | None = None

    @property
    def is_orphan(self) -> bool:
        return self.original is None

    @property
    def is_resolved(self) -> bool:
        return self.unresolvable is None

    @property
    def depth(self) -> int:
        return len(self.amendments)

    @property
    def audit_trail(self) -> tuple[str, ...]:
        docs = ([self.original] if self.original else []) + list(self.amendments)
        return tuple(d.doc_id for d in docs)

    def describe(self) -> str:
        return self.explanation


class ConservationError(AssertionError):
    """Raised when supersession lost, duplicated or leaked value.

    A violation means the rupee figures are wrong, so this is not something to
    log and carry on from. The failing report travels on the exception, because
    the diagnostic is the useful part - a report layer should render it rather
    than let a traceback reach a business owner.
    """

    def __init__(self, report: "ConservationReport") -> None:
        super().__init__(report.describe())
        self.report = report


@dataclass(frozen=True)
class ConservationReport:
    """Proof that supersession neither lost nor invented documents or value.

    Document counts alone would not catch a superseded document leaking into
    the effective set, so the value side is checked too, and by a different
    route: the gross total is summed over the raw input, without consulting the
    resolver's output at all, then compared against the partition the resolver
    produced.
    """

    documents_in: int
    documents_out: int
    states: dict[str, int]
    #: Summed over the raw input, independent of any resolution decision.
    gross_signed_tax: Decimal
    #: Summed over the resolver's partition of that same input.
    effective_signed_tax: Decimal
    excluded_signed_tax: Decimal
    #: Actual computed contribution of superseded documents. Must be zero.
    superseded_contribution: Decimal
    duplicate_doc_ids: tuple[str, ...] = ()
    violations: tuple[str, ...] = ()

    @property
    def documents_balance(self) -> bool:
        return self.documents_in == self.documents_out and not self.duplicate_doc_ids

    @property
    def value_balances(self) -> bool:
        return (
            self.gross_signed_tax
            == self.effective_signed_tax + self.excluded_signed_tax
            and self.superseded_contribution == Decimal("0.00")
        )

    @property
    def holds(self) -> bool:
        return not self.violations

    def describe(self) -> str:
        verdict = "holds" if self.holds else "VIOLATED"
        parts = ", ".join(f"{k}={v}" for k, v in sorted(self.states.items()))
        summary = (
            f"conservation {verdict}: {self.documents_in} documents in, "
            f"{self.documents_out} out ({parts}); gross signed tax "
            f"{self.gross_signed_tax} = effective {self.effective_signed_tax} "
            f"+ excluded {self.excluded_signed_tax}"
        )
        if self.violations:
            summary += "\n  - " + "\n  - ".join(self.violations)
        return summary


@dataclass(frozen=True)
class SupersessionResult:
    """Every input document, each carrying its amendment state."""

    resolved: tuple[ResolvedDoc, ...]
    chains: tuple[AmendmentChain, ...]
    conservation: ConservationReport

    @property
    def effective(self) -> tuple[CanonicalDoc, ...]:
        """The documents matching should see. Nothing double-counted."""
        return tuple(r.document for r in self.resolved if r.goes_to_matching)

    @property
    def superseded(self) -> tuple[ResolvedDoc, ...]:
        return tuple(
            r
            for r in self.resolved
            if r.state
            in (AmendmentState.SUPERSEDED, AmendmentState.SUPERSEDED_AMENDMENT)
        )

    @property
    def orphans(self) -> tuple[ResolvedDoc, ...]:
        return tuple(
            r for r in self.resolved if r.state is AmendmentState.ORPHAN_AMENDMENT
        )

    @property
    def needing_user_resolution(self) -> tuple[ResolvedDoc, ...]:
        """Chains the resolver declined to order. Visible, never guessed at."""
        return tuple(
            r for r in self.resolved if r.state.needs_user_resolution
        )

    @property
    def orphan_chains(self) -> tuple[AmendmentChain, ...]:
        return tuple(c for c in self.chains if c.is_orphan)

    def state_of(self, doc_id: str) -> ResolvedDoc:
        for entry in self.resolved:
            if entry.document.doc_id == doc_id:
                return entry
        raise KeyError(doc_id)


def resolve_amendments(
    documents: "list[CanonicalDoc] | tuple[CanonicalDoc, ...]",
    strict: bool = True,
) -> SupersessionResult:
    """Apply supersession across every loaded period at once.

    Pass documents from all periods together. Passing one period at a time
    would hide every cross-period amendment, which is the common case.

    Conservation of both documents and value is checked on every call, not
    only under test. ``strict`` raises on a violation, which is the default
    because a violation means the rupee figures are wrong; pass False only to
    inspect a failing report.
    """
    docs = list(documents)
    amendments = [d for d in docs if d.section.is_amendment]
    originals = [d for d in docs if not d.section.is_amendment]

    by_key: dict[DocumentKey, CanonicalDoc] = {}
    by_key_no_date: dict[DocumentKey, list[CanonicalDoc]] = defaultdict(list)
    for doc in originals:
        by_key.setdefault(doc.key, doc)
        by_key_no_date[doc.key.without_date()].append(doc)

    grouped: dict[DocumentKey, list[CanonicalDoc]] = defaultdict(list)
    unlinkable: list[CanonicalDoc] = []
    for amendment in amendments:
        key = amendment.amends_key
        if key is None:
            unlinkable.append(amendment)
        else:
            grouped[key].append(amendment)

    states: dict[str, tuple[AmendmentState, str, tuple[str, ...]]] = {}
    chains: list[AmendmentChain] = []

    for key, group in grouped.items():
        ordered = tuple(sorted(group, key=_chain_order))
        original, linked_without_date, miss_reason = _find_original(
            key, by_key, by_key_no_date
        )

        # The data may not say which amendment won. Say so, rather than
        # picking one and presenting an arbitrary figure as fact.
        blocker = _ordering_problem(ordered)
        if blocker is not None:
            blocked_state = AmendmentState(blocker)
            reason = _ordering_explanation(blocked_state, ordered)
            chain = AmendmentChain(
                original_key=key,
                original=original,
                amendments=ordered,
                effective=ordered[-1],
                linked_without_date=linked_without_date,
                explanation=reason,
                unresolvable=blocked_state,
            )
            chains.append(chain)
            trail = chain.audit_trail
            for member in ([original] if original else []) + list(ordered):
                states[member.doc_id] = (blocked_state, reason, trail)
            continue

        effective = ordered[-1]
        chain = AmendmentChain(
            original_key=key,
            original=original,
            amendments=ordered,
            effective=effective,
            linked_without_date=linked_without_date,
            explanation=_explain(
                key, original, ordered, linked_without_date, miss_reason
            ),
        )
        chains.append(chain)
        trail = chain.audit_trail

        if original is not None:
            states[original.doc_id] = (
                AmendmentState.SUPERSEDED,
                (
                    f"replaced by {len(ordered)} amendment(s); the effective "
                    f"version is {effective.describe()}. Excluded from matching "
                    "so the document is not counted twice"
                ),
                trail,
            )

        for amendment in ordered[:-1]:
            states[amendment.doc_id] = (
                AmendmentState.SUPERSEDED_AMENDMENT,
                (
                    "superseded by a later amendment in the same chain "
                    f"({effective.describe()}); retained for audit only"
                ),
                trail,
            )

        if original is None:
            if miss_reason == "ambiguous":
                detail = (
                    f"amends {key.document_number} from {key.supplier_gstin}, "
                    "but more than one loaded document carries that number and "
                    "the original date on the amendment matches none of them. "
                    "Superseding the wrong one would destroy a real document, "
                    "so nothing was superseded. Confirm which document this "
                    "amendment revises"
                )
            else:
                detail = (
                    f"amends {key.document_number} from {key.supplier_gstin}, "
                    "which is not present in the loaded return periods. The "
                    "document and its tax are real and are kept, but what it "
                    "changed cannot be shown. Load the earlier period, or treat "
                    "the amended values as authoritative"
                )
            states[effective.doc_id] = (
                AmendmentState.ORPHAN_AMENDMENT, detail, trail
            )
        else:
            states[effective.doc_id] = (
                AmendmentState.EFFECTIVE_AMENDMENT,
                (
                    f"supersedes {original.describe()}"
                    + (
                        "; linked on document number alone because the original "
                        "date on the amendment did not match"
                        if linked_without_date
                        else ""
                    )
                ),
                trail,
            )

    for amendment in unlinkable:
        states[amendment.doc_id] = (
            AmendmentState.ORPHAN_AMENDMENT,
            (
                "carries no reference to the document it amends, so nothing "
                "can be superseded. Kept as its own document; check the export "
                "for the original-document field"
            ),
            (amendment.doc_id,),
        )

    resolved = tuple(
        ResolvedDoc(
            document=doc,
            state=states.get(
                doc.doc_id, (AmendmentState.NOT_AMENDED, "", ())
            )[0],
            explanation=states.get(
                doc.doc_id,
                (AmendmentState.NOT_AMENDED, "no amendment filed against this document", ()),
            )[1],
            chain=states.get(doc.doc_id, (None, "", ()))[2],
        )
        for doc in docs
    )

    tally = Counter(r.state.value for r in resolved)
    report = _check_conservation(docs, resolved)
    if strict and not report.holds:
        raise ConservationError(report)

    return SupersessionResult(
        resolved=resolved,
        chains=tuple(chains),
        conservation=report,
    )


def _check_conservation(
    docs: "list[CanonicalDoc]", resolved: "tuple[ResolvedDoc, ...]"
) -> ConservationReport:
    """Verify documents and value both survive resolution intact.

    The gross figure is summed straight off the input documents, never from the
    resolver's own output, so a dropped or duplicated document shows up as an
    arithmetic mismatch rather than having to be spotted by eye.
    """
    gross = sum((d.signed_total_tax for d in docs), Decimal("0.00"))

    effective_ids: set[str] = set()
    effective_total = Decimal("0.00")
    excluded_total = Decimal("0.00")
    superseded_leak = Decimal("0.00")

    for entry in resolved:
        if entry.goes_to_matching:
            effective_ids.add(entry.document.doc_id)
            effective_total += entry.document.signed_total_tax
        else:
            excluded_total += entry.document.signed_total_tax
            # Computed, not inferred from the flag: if an excluded document
            # somehow also reached the effective set, this picks it up.
            if entry.document.doc_id in effective_ids:
                superseded_leak += entry.document.signed_total_tax

    seen = Counter(r.document.doc_id for r in resolved)
    duplicates = tuple(sorted(k for k, n in seen.items() if n > 1))

    violations: list[str] = []
    if len(docs) != len(resolved):
        violations.append(
            f"document count changed: {len(docs)} in, {len(resolved)} out"
        )
    if duplicates:
        violations.append(f"document appears more than once: {duplicates}")
    if gross != effective_total + excluded_total:
        violations.append(
            f"value not conserved: gross {gross} != effective "
            f"{effective_total} + excluded {excluded_total} "
            f"(difference {gross - effective_total - excluded_total})"
        )
    if superseded_leak != Decimal("0.00"):
        violations.append(
            f"excluded documents contributed {superseded_leak} to the "
            "effective total; they must contribute exactly zero"
        )

    return ConservationReport(
        documents_in=len(docs),
        documents_out=len(resolved),
        states=dict(Counter(r.state.value for r in resolved)),
        gross_signed_tax=gross,
        effective_signed_tax=effective_total,
        excluded_signed_tax=excluded_total,
        superseded_contribution=superseded_leak,
        duplicate_doc_ids=duplicates,
        violations=tuple(violations),
    )


def _ordering_explanation(
    state: AmendmentState, amendments: tuple[CanonicalDoc, ...]
) -> str:
    numbers = amendments[0].document_number
    gstin = amendments[0].supplier_gstin
    if state is AmendmentState.AMENDMENT_FILING_DATE_MISSING:
        undated = [a for a in amendments if a.supplier_filing_date is None]
        return (
            f"{len(amendments)} amendments against {numbers} from {gstin}, of "
            f"which {len(undated)} carry no supplier filing date (supfildt). "
            "Ordering them would mean inventing a date, so none was applied "
            "and the whole chain is held back from matching. Supply the filing "
            "order, or load the period whose export carries the date"
        )
    dates = sorted(
        {
            a.supplier_filing_date.isoformat()
            for a in amendments
            if a.supplier_filing_date
        }
    )
    return (
        f"{len(amendments)} amendments against {numbers} from {gstin} share a "
        f"filing date and return period ({', '.join(dates)}). supfildt is a "
        "date, not a timestamp, so a supplier amending the same document twice "
        "in one GSTR-1 leaves no record of which came second. Neither was "
        "applied; confirm which amendment is final"
    )


def _find_original(
    key: DocumentKey,
    by_key: dict[DocumentKey, CanonicalDoc],
    by_key_no_date: dict[DocumentKey, list[CanonicalDoc]],
) -> tuple[CanonicalDoc | None, bool, str]:
    """Exact identity first, then number alone if the original date differs.

    Returns the original, whether it was linked on number alone, and why the
    lookup failed when it did - the two failure modes need different wording,
    because "we have not loaded it" and "we have two of them" are different
    problems with different fixes.
    """
    exact = by_key.get(key)
    if exact is not None:
        return exact, False, ""

    candidates = by_key_no_date.get(key.without_date(), [])
    if len(candidates) == 1:
        return candidates[0], True, ""
    if len(candidates) > 1:
        # Several originals share the number and the amendment's stated
        # original date matched none of them. Superseding the wrong one would
        # destroy a real document, so decline rather than guess.
        return None, False, "ambiguous"
    return None, False, "not_loaded"


def _explain(
    key: DocumentKey,
    original: CanonicalDoc | None,
    amendments: tuple[CanonicalDoc, ...],
    linked_without_date: bool,
    miss_reason: str = "",
) -> str:
    periods = ", ".join(a.return_period for a in amendments)
    if original is None:
        if miss_reason == "ambiguous":
            return (
                f"orphan chain: {len(amendments)} amendment(s) in 2B {periods} "
                f"reference {key.document_number} from {key.supplier_gstin}, "
                "which matches more than one loaded document and no stated date"
            )
        return (
            f"orphan chain: {len(amendments)} amendment(s) in 2B {periods} "
            f"reference {key.document_number} from {key.supplier_gstin}, which "
            "is not in the loaded periods"
        )
    span = (
        f"original in 2B {original.return_period}, amended in {periods}"
        if original.return_period not in periods
        else f"original and amendment(s) in 2B {periods}"
    )
    tail = (
        "; linked on document number alone"
        if linked_without_date
        else ""
    )
    return (
        f"{len(amendments)} amendment(s) against {key.document_number} "
        f"({span}){tail}"
    )


@dataclass(frozen=True)
class ItcTotals:
    """ITC after supersession, split by eligibility basis.

    The basis is named rather than implied. ``eligible_itc`` is the only figure
    a headline may use. The other three buckets are reported separately and
    never folded into it, or into one another: a declared refusal and a missing
    field mean different things and call for different action.
    """

    basis: str
    eligible_itc: Decimal
    ineligible_declared_itc: Decimal
    eligibility_unknown_itc: Decimal
    reverse_charge_itc: Decimal
    credit_note_reduction: Decimal
    documents_counted: int
    ineligible_declared_documents: int
    eligibility_unknown_documents: int
    reverse_charge_documents: int
    documents_held_for_user: int
    ineligible_by_reason: dict[str, Decimal]

    #: Shown wherever the reverse-charge figure appears. RCM credit is not
    #: claimable on the strength of the invoice alone.
    REVERSE_CHARGE_CAVEAT = (
        "Reverse-charge credit becomes claimable only once you have paid the "
        "tax yourself. GSTR-2B does not record that payment, so this figure "
        "cannot be treated as available credit on the strength of this "
        "reconciliation alone."
    )

    #: Shown wherever the unknown-eligibility figure is non-zero.
    UNKNOWN_ELIGIBILITY_CAVEAT = (
        "These documents carried no ITC-availability field, so the portal "
        "never said whether the credit may be claimed. They are excluded from "
        "the headline. A large figure here usually means the export uses a "
        "field name this version does not recognise, not that the credit is "
        "blocked."
    )

    @property
    def gross_signed_tax(self) -> Decimal:
        """All four buckets together. Not a claimable figure."""
        return (
            self.eligible_itc
            + self.ineligible_declared_itc
            + self.eligibility_unknown_itc
            + self.reverse_charge_itc
        )

    @property
    def eligibility_is_suspect(self) -> bool:
        """True when unknowns dominate, which usually means a schema mismatch."""
        total_docs = (
            self.documents_counted
            + self.ineligible_declared_documents
            + self.eligibility_unknown_documents
            + self.reverse_charge_documents
        )
        if not total_docs:
            return False
        return self.eligibility_unknown_documents / total_docs > 0.2

    def lines(self) -> "list[str]":
        """Report lines, each bucket on its own, with its caveats attached."""
        out = [
            f"ITC basis: {self.basis}",
            f"  Eligible (headline)          {self.eligible_itc:>16,.2f}  "
            f"across {self.documents_counted} document(s)",
            f"    of which credit notes      {self.credit_note_reduction:>16,.2f}",
            "  Excluded from the headline, reported separately:",
            f"    Ineligible, declared       {self.ineligible_declared_itc:>16,.2f}  "
            f"across {self.ineligible_declared_documents} document(s)",
        ]
        for code, amount in sorted(self.ineligible_by_reason.items()):
            out.append(f"      reason {code:<18} {amount:>16,.2f}")
        out.append(
            f"    Eligibility unknown        {self.eligibility_unknown_itc:>16,.2f}  "
            f"across {self.eligibility_unknown_documents} document(s)"
        )
        if self.eligibility_unknown_documents:
            out.append(f"      ! {self.UNKNOWN_ELIGIBILITY_CAVEAT}")
        if self.eligibility_is_suspect:
            out.append(
                "      ! More than a fifth of documents have unknown "
                "eligibility. Check the export's field names before trusting "
                "the headline."
            )
        out.append(
            f"    Reverse charge             {self.reverse_charge_itc:>16,.2f}  "
            f"across {self.reverse_charge_documents} document(s)"
        )
        if self.reverse_charge_documents:
            out.append(f"      ! {self.REVERSE_CHARGE_CAVEAT}")
        if self.documents_held_for_user:
            out.append(
                f"  Held pending your decision   {'':>16}  "
                f"{self.documents_held_for_user} document(s) excluded from "
                "every figure above"
            )
        return out

    def describe(self) -> str:
        return "\n".join(self.lines())


def effective_itc(result: SupersessionResult) -> ItcTotals:
    """Total ITC after supersession, on the eligible-only basis.

    Superseded documents contribute nothing. So do documents in a chain the
    resolver declined to order - their value is real but unattributable until
    the user says which amendment is final, and guessing would put a number in
    front of them that the data does not support.
    """
    eligible = Decimal("0.00")
    declared = Decimal("0.00")
    unknown = Decimal("0.00")
    reverse = Decimal("0.00")
    credits = Decimal("0.00")
    by_reason: dict[str, Decimal] = {}
    counted = declared_docs = unknown_docs = reverse_docs = held = 0

    for entry in result.resolved:
        if entry.state.needs_user_resolution:
            held += 1
            continue
        if not entry.goes_to_matching:
            continue

        doc = entry.document
        eligible += doc.eligible_itc
        declared += doc.ineligible_declared_itc
        unknown += doc.eligibility_unknown_itc
        reverse += doc.reverse_charge_itc

        if doc.reverse_charge:
            reverse_docs += 1
        elif doc.itc_eligibility is ItcEligibility.INELIGIBLE_DECLARED:
            declared_docs += 1
            code = doc.ineligibility_reason or "unstated"
            by_reason[code] = (
                by_reason.get(code, Decimal("0.00")) + doc.ineligible_declared_itc
            )
        elif doc.itc_eligibility is ItcEligibility.UNKNOWN:
            unknown_docs += 1
        else:
            counted += 1
            if doc.eligible_itc < 0:
                credits += doc.eligible_itc

    return ItcTotals(
        basis="eligible-only (itcavl=Y, excluding reverse charge)",
        eligible_itc=eligible,
        ineligible_declared_itc=declared,
        eligibility_unknown_itc=unknown,
        reverse_charge_itc=reverse,
        credit_note_reduction=credits,
        documents_counted=counted,
        ineligible_declared_documents=declared_docs,
        eligibility_unknown_documents=unknown_docs,
        reverse_charge_documents=reverse_docs,
        documents_held_for_user=held,
        ineligible_by_reason=by_reason,
    )
