"""Score a reconciliation against the fixture answer key.

A coverage figure - "we matched 75% of the register" - says nothing about
whether those pairings are right. This module says whether they are.

The weighting is deliberate. **A false match is worse than no match.** An
unmatched row lands in an exception list and gets human attention; a wrongly
matched row is silently closed, and a rupee figure computed from it is wrong
in a way nobody looks at. So precision leads the report, false matches are
listed individually with the full evidence that produced them, and recall
comes second.

Two tiers are held to a stricter standard than the others. Tier 1 and Tier 2
require the supplier GSTIN and the document number to agree exactly; the only
latitude is rounding on the amount and a few days on the date. Neither tier
guesses, so a false match in either is a logic error rather than a threshold
that wants tuning, and the tests assert zero. Tiers 3 and 4 do guess - a
normalised document number, a supplier resolved by name - so their false
matches are reported with everything the engine compared, for a human to look
at and judge.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum

from ..matching.engine import ExceptionRow, Match, MatchTier, ReconciliationResult
from ..models import CanonicalDoc
from .answer_key import AnswerKey, Identity, TruthEntry

ZERO = Decimal("0.00")


def _when(value) -> str:
    return value.strftime("%d %b %Y") if value else "(no date)"


class Verdict(str, Enum):
    """What the answer key says about one pairing the matcher made."""

    TRUE = "true"
    FALSE = "false"
    #: The key cannot speak to this pairing, so it is neither credited nor
    #: charged. Counted and shown, never hidden inside a precision figure.
    UNVERIFIABLE = "unverifiable"


class UnmatchedKind(str, Enum):
    """Why a register row has no pairing. These mean opposite things."""

    #: The key says no loaded GSTR-2B contains this invoice. The matcher is
    #: right to leave it unmatched; it is a finding, not a failure.
    GENUINE_EXCEPTION = "genuine_exception"
    #: Amendment resolution held the document back before matching ran.
    HELD_FOR_USER = "held_for_user"
    #: The key says a document of this identity is in a loaded 2B. The matcher
    #: should have found it and did not.
    MISSED_MATCH = "missed_match"
    #: No key entry covers this row.
    UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True)
class MatchVerdict:
    """One pairing, judged."""

    match: Match
    verdict: Verdict
    truth: tuple[TruthEntry, ...]
    note: str = ""

    @property
    def tier(self) -> MatchTier:
        return self.match.tier

    def describe(self) -> str:
        books, portal = self.match.books, self.match.portal
        lines = [
            f"register {list(books.provenance.source_row_numbers)} "
            f"{books.document_number!r} {_when(books.document_date)} "
            f"[{books.supplier_gstin or 'no GSTIN'}]",
            f"  paired with 2B {portal.document_number!r} "
            f"{_when(portal.document_date)} "
            f"[{portal.supplier_gstin}] period {portal.return_period}",
        ]
        for entry in self.truth:
            lines.append(f"  answer key says   {entry.describe()}")
            lines.append(
                f"                    category {entry.expected_category}, "
                f"planted {', '.join(entry.planted) or 'nothing'}"
            )
        if not self.truth:
            lines.append("  answer key has no entry for these register rows")
        if self.note:
            lines.append(f"  {self.note}")
        lines.append(f"  matcher's reason: {self.match.reason}")
        lines.append("  evidence compared:")
        for item in self.match.evidence:
            lines.append(
                f"    {item.field:<16} books={item.books_value!r:<28} "
                f"2B={item.portal_value!r:<28} {item.agreement.value}"
                + (f" ({item.note})" if item.note else "")
            )
        return "\n".join(lines)


@dataclass(frozen=True)
class TierScore:
    """Precision for one tier."""

    tier: MatchTier
    true: int = 0
    false: int = 0
    unverifiable: int = 0

    @property
    def judged(self) -> int:
        return self.true + self.false

    @property
    def total(self) -> int:
        return self.judged + self.unverifiable

    @property
    def precision(self) -> float | None:
        """None when the tier fired but nothing could be judged."""
        if not self.judged:
            return None
        return self.true / self.judged


@dataclass(frozen=True)
class UnmatchedRow:
    """One register row with no pairing, and what the key says about it."""

    exception: ExceptionRow
    kind: UnmatchedKind
    truth: TruthEntry | None
    engine_category: str
    expected_category: str | None

    @property
    def category_agrees(self) -> bool | None:
        if self.expected_category is None:
            return None
        return self.engine_category == self.expected_category

    def describe(self) -> str:
        doc = self.exception.document
        head = (
            f"register {list(doc.provenance.source_row_numbers)} "
            f"{doc.document_number!r} {_when(doc.document_date)} "
            f"[{doc.supplier_gstin or 'no GSTIN'}]"
        )
        lines = [head, f"  engine said {self.engine_category}"]
        if self.truth is not None:
            lines.append(
                f"  key says    {self.truth.expected_category} "
                f"(expected {self.truth.expected_tier}), "
                f"planted {', '.join(self.truth.planted) or 'nothing'}"
            )
        for miss in self.exception.near_misses[:1]:
            lines.append(f"  {miss.describe()}")
        return "\n".join(lines)


@dataclass
class EvaluationReport:
    """What the answer key says about a whole reconciliation."""

    key_summary: str
    tiers: tuple[TierScore, ...] = ()
    verdicts: tuple[MatchVerdict, ...] = ()
    unmatched: tuple[UnmatchedRow, ...] = ()
    expected_pairs: int = 0
    pairs_found: int = 0
    missed_pairs: tuple[TruthEntry, ...] = ()
    tier_agreement: "Counter[str]" = field(default_factory=Counter)
    portal_unmatched: int = 0
    portal_unmatched_expected: int = 0
    notes: tuple[str, ...] = ()

    # -- headline figures --------------------------------------------------

    @property
    def false_matches(self) -> "tuple[MatchVerdict, ...]":
        return tuple(v for v in self.verdicts if v.verdict is Verdict.FALSE)

    @property
    def unverifiable_matches(self) -> "tuple[MatchVerdict, ...]":
        return tuple(v for v in self.verdicts if v.verdict is Verdict.UNVERIFIABLE)

    def false_matches_in(self, tier: MatchTier) -> "tuple[MatchVerdict, ...]":
        return tuple(v for v in self.false_matches if v.tier is tier)

    def score_for(self, tier: MatchTier) -> TierScore:
        return next(t for t in self.tiers if t.tier is tier)

    @property
    def precision(self) -> float | None:
        judged = sum(t.judged for t in self.tiers)
        if not judged:
            return None
        return sum(t.true for t in self.tiers) / judged

    @property
    def recall(self) -> float | None:
        if not self.expected_pairs:
            return None
        return self.pairs_found / self.expected_pairs

    def unmatched_of(self, kind: UnmatchedKind) -> "tuple[UnmatchedRow, ...]":
        return tuple(r for r in self.unmatched if r.kind is kind)

    @property
    def wrongly_chased(self) -> "tuple[UnmatchedRow, ...]":
        """Rows the engine blames on the supplier that the key says are ours.

        The one failure the whole IMS split exists to prevent: telling a
        business to chase a supplier who filed on time, when the invoice is
        missing because of the recipient's own IMS rejection.
        """
        return tuple(
            r
            for r in self.unmatched
            if r.engine_category == "in_books_not_in_2b__supplier_not_filed"
            and r.expected_category == "in_books_not_in_2b__excluded_by_ims"
        )

    @property
    def category_disagreements(self) -> "tuple[UnmatchedRow, ...]":
        return tuple(r for r in self.unmatched if r.category_agrees is False)


def _expected_engine_category(entry: TruthEntry) -> str | None:
    from .answer_key import EXPECTED_ENGINE_CATEGORY

    return EXPECTED_ENGINE_CATEGORY.get(entry.expected_category)


def _judge(match: Match, key: AnswerKey, surfaced: "set[Identity]") -> MatchVerdict:
    truth = key.entries_for(match.books)
    if not truth:
        return MatchVerdict(
            match,
            Verdict.UNVERIFIABLE,
            (),
            note="no answer-key entry covers these register rows",
        )

    identities = {e.identity for e in truth}
    if len(identities) > 1:
        # The register rolled up rows belonging to more than one generated
        # document. Which one the pairing should have found is not a question
        # the key can settle, so it is neither credited nor charged.
        return MatchVerdict(
            match,
            Verdict.UNVERIFIABLE,
            truth,
            note=(
                "these register rows come from "
                f"{len(identities)} different documents in the key, so no "
                "single pairing can be called right or wrong"
            ),
        )

    claimed = key.identity_of(match.portal)
    if claimed in identities:
        return MatchVerdict(match, Verdict.TRUE, truth)

    expected = next(iter(identities))
    return MatchVerdict(
        match,
        Verdict.FALSE,
        truth,
        note=(
            f"paired with {claimed[1]!r} dated {claimed[2]} from {claimed[0]}; "
            f"the key says these rows are {expected[1]!r} dated {expected[2]} "
            f"from {expected[0]}"
        ),
    )


def _classify_unmatched(
    row: ExceptionRow, key: AnswerKey, surfaced: "set[Identity]"
) -> UnmatchedRow:
    truth = key.entries_for(row.document)
    engine_category = row.category.value
    if not truth:
        return UnmatchedRow(row, UnmatchedKind.UNVERIFIABLE, None, engine_category, None)

    entry = truth[0]
    expected = _expected_engine_category(entry)
    if entry.is_held:
        kind = UnmatchedKind.HELD_FOR_USER
    elif entry.is_absent_from_2b:
        kind = UnmatchedKind.GENUINE_EXCEPTION
    elif entry.identity in surfaced:
        kind = UnmatchedKind.MISSED_MATCH
    else:
        kind = UnmatchedKind.GENUINE_EXCEPTION
    return UnmatchedRow(row, kind, entry, engine_category, expected)


def evaluate(result: ReconciliationResult, key: AnswerKey) -> EvaluationReport:
    """Score every pairing and every unmatched row against the key."""
    surfaced: set[Identity] = {
        e.identity
        for e in key.entries
        if e.surfaced_in is not None and e.surfaced_in in key.periods
    }

    verdicts = tuple(_judge(m, key, surfaced) for m in result.matches)

    counts: dict[MatchTier, Counter] = defaultdict(Counter)
    for verdict in verdicts:
        counts[verdict.tier][verdict.verdict] += 1
    tiers = tuple(
        TierScore(
            tier=tier,
            true=counts[tier][Verdict.TRUE],
            false=counts[tier][Verdict.FALSE],
            unverifiable=counts[tier][Verdict.UNVERIFIABLE],
        )
        for tier in MatchTier
    )

    # Recall: of the pairs the key says exist, how many were actually found.
    found_identities = {
        e.identity for v in verdicts if v.verdict is Verdict.TRUE for e in v.truth
    }
    expected = key.expected_pairs
    missed = tuple(e for e in expected if e.identity not in found_identities)
    pairs_found = len(expected) - len(missed)

    # Tier agreement, over the entries whose expected tier is meaningful: a
    # superseded original is matched against the amendment that replaced it,
    # on revised figures, so the tier the key predicted for the original no
    # longer applies.
    tier_agreement: Counter[str] = Counter()
    for verdict in verdicts:
        if verdict.verdict is not Verdict.TRUE:
            continue
        for entry in verdict.truth:
            if entry.expected_category not in ("matched", "matched_tax_mismatch"):
                continue
            got = verdict.tier.value
            if got == entry.expected_tier:
                tier_agreement[f"as predicted: {got}"] += 1
            else:
                tier_agreement[f"{entry.expected_tier} -> {got}"] += 1

    unmatched_rows = tuple(
        _classify_unmatched(row, key, surfaced)
        for row in result.exceptions
        if row.side == "books" and row.match is None
    )

    portal_unmatched = sum(
        1 for row in result.exceptions if row.side == "portal" and row.match is None
    )
    portal_expected = sum(
        1 for e in key.entries if e.expected_category == "in_2b_not_in_books"
    )

    notes: list[str] = []
    unverifiable = [v for v in verdicts if v.verdict is Verdict.UNVERIFIABLE]
    if unverifiable:
        notes.append(
            f"{len(unverifiable)} pairing(s) could not be judged and are "
            "excluded from precision, not counted as correct."
        )
    orphan_rows = [r for r in unmatched_rows if r.kind is UnmatchedKind.UNVERIFIABLE]
    if orphan_rows:
        notes.append(
            f"{len(orphan_rows)} unmatched register row(s) have no answer-key "
            "entry, so the key cannot say whether leaving them unmatched is right."
        )

    return EvaluationReport(
        key_summary=key.summary(),
        tiers=tiers,
        verdicts=verdicts,
        unmatched=unmatched_rows,
        expected_pairs=len(expected),
        pairs_found=pairs_found,
        missed_pairs=missed,
        tier_agreement=tier_agreement,
        portal_unmatched=portal_unmatched,
        portal_unmatched_expected=portal_expected,
        notes=tuple(notes),
    )
