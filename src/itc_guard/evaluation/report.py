"""Render a matcher evaluation for a person to read.

Ordered by what costs the most to get wrong. False matches first, in full,
because nobody will ever look at them again once the matcher has closed them.
Precision next. Recall after that: a missed match still reaches a human.
"""

from __future__ import annotations

from ..matching.engine import MatchTier
from .evaluate import EvaluationReport, UnmatchedKind

RULE = "=" * 78
THIN = "-" * 78

#: Tiers that agree the GSTIN and the document number exactly. Neither guesses,
#: so a false match in either is a logic error, not a threshold to tune.
STRICT_TIERS = (MatchTier.EXACT, MatchTier.TOLERANT)


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


def render_evaluation(report: EvaluationReport, detail: int = 6) -> str:
    out: list[str] = [
        RULE,
        "ITC GUARD - MATCHER EVALUATION AGAINST THE ANSWER KEY",
        RULE,
        "",
        f"  {report.key_summary}",
        "",
        "  A false match is worse than no match: an unmatched row reaches a",
        "  human, a wrongly matched row does not. Precision is the headline.",
        "",
    ]

    out += _render_false_matches(report, detail)
    out += _render_precision(report)
    out += _render_recall(report)
    out += _render_unmatched(report, detail)
    out += _render_notes(report)
    out.append(RULE)
    return "\n".join(out)


def _render_false_matches(report: EvaluationReport, detail: int) -> "list[str]":
    out = ["FALSE MATCHES", THIN]
    strict = [
        v for v in report.false_matches if v.tier in STRICT_TIERS
    ]
    loose = [v for v in report.false_matches if v.tier not in STRICT_TIERS]

    if not report.false_matches:
        out.append("  None. Every pairing the key could judge was correct.")
        out.append("")
        return out

    if strict:
        out.append(
            f"  {len(strict)} in Tier 1/Tier 2, which do not guess. Each is a "
            "logic error:"
        )
        for verdict in strict:
            out.append("")
            for line in verdict.describe().splitlines():
                out.append(f"    {line}")
        out.append("")

    if loose:
        out.append(
            f"  {len(loose)} in Tier 3/Tier 4, which resolve a reformatted "
            "number or a supplier by"
        )
        out.append("  name. Shown with everything compared, so each can be judged:")
        for verdict in loose[:detail]:
            out.append("")
            for line in verdict.describe().splitlines():
                out.append(f"    {line}")
        if len(loose) > detail:
            out.append("")
            out.append(f"    ... and {len(loose) - detail} more")
    out.append("")
    return out


def _render_precision(report: EvaluationReport) -> "list[str]":
    out = [
        "PRECISION BY TIER",
        THIN,
        f"  {'tier':<28} {'true':>6} {'false':>6} {'unjudged':>9} {'precision':>10}",
    ]
    for score in report.tiers:
        if not score.total:
            out.append(f"  {score.tier.label:<28} {'-':>6} {'-':>6} {'-':>9}"
                       f" {'did not fire':>12}")
            continue
        out.append(
            f"  {score.tier.label:<28} {score.true:>6} {score.false:>6} "
            f"{score.unverifiable:>9} {_pct(score.precision):>10}"
        )
    total_true = sum(t.true for t in report.tiers)
    total_false = sum(t.false for t in report.tiers)
    total_unjudged = sum(t.unverifiable for t in report.tiers)
    out.append(f"  {'':<28} {'-'*6:>6} {'-'*6:>6} {'-'*9:>9} {'-'*10:>10}")
    out.append(
        f"  {'all tiers':<28} {total_true:>6} {total_false:>6} "
        f"{total_unjudged:>9} {_pct(report.precision):>10}"
    )
    out.append("")

    if report.tier_agreement:
        out.append("  Tier the key predicted, against the tier that fired:")
        for label, count in sorted(
            report.tier_agreement.items(), key=lambda kv: (-kv[1], kv[0])
        ):
            out.append(f"    {label:<56} {count:>4}")
        out.append("")
    return out


def _render_recall(report: EvaluationReport) -> "list[str]":
    out = ["RECALL", THIN]
    out.append(
        f"  {report.pairs_found} of {report.expected_pairs} pair(s) the answer "
        f"key says exist were found ({_pct(report.recall)})"
    )
    out.append(
        "  A pair exists when the invoice is in the register and a document of"
    )
    out.append(
        "  the same identity is in a loaded 2B - the original, or the amendment"
    )
    out.append("  that superseded it.")
    if report.missed_pairs:
        out.append("")
        out.append(f"  {len(report.missed_pairs)} pair(s) not found:")
        by_reason: dict[str, list] = {}
        for entry in report.missed_pairs:
            reason = entry.expected_category
            by_reason.setdefault(reason, []).append(entry)
        for reason, entries in sorted(by_reason.items(), key=lambda kv: -len(kv[1])):
            out.append(f"    {reason:<44} {len(entries):>4}")
            for entry in entries[:3]:
                out.append(f"      {entry.describe()}")
                out.append(
                    f"        planted: {', '.join(entry.planted) or 'nothing'}"
                )
            if len(entries) > 3:
                out.append(f"      ... and {len(entries) - 3} more")
    out.append("")

    out.append(
        f"  GSTR-2B documents with no register entry: {report.portal_unmatched} "
        f"(key plants {report.portal_unmatched_expected})"
    )
    out.append("")
    return out


def _render_unmatched(report: EvaluationReport, detail: int) -> "list[str]":
    out = [
        "THE UNMATCHED REGISTER ROWS",
        THIN,
        "  These mean opposite things and are never totalled together.",
        "",
    ]
    labels = {
        UnmatchedKind.GENUINE_EXCEPTION: (
            "genuine exception - the key says no loaded 2B has it"
        ),
        UnmatchedKind.HELD_FOR_USER: (
            "held back by amendment resolution before matching ran"
        ),
        UnmatchedKind.MISSED_MATCH: (
            "MISSED MATCH - the key says a 2B document of this identity exists"
        ),
        UnmatchedKind.UNVERIFIABLE: "no answer-key entry covers the row",
    }
    for kind in UnmatchedKind:
        rows = report.unmatched_of(kind)
        out.append(f"  {len(rows):>4}  {labels[kind]}")
    out.append("")

    genuine = report.unmatched_of(UnmatchedKind.GENUINE_EXCEPTION)
    if genuine:
        out.append("  Genuine exceptions, by what the key planted:")
        counts: dict[str, int] = {}
        for row in genuine:
            reason = row.truth.expected_category if row.truth else "unknown"
            counts[reason] = counts.get(reason, 0) + 1
        for reason, count in sorted(counts.items(), key=lambda kv: -kv[1]):
            out.append(f"    {reason:<48} {count:>4}")
        out.append("")

    missed = report.unmatched_of(UnmatchedKind.MISSED_MATCH)
    if missed:
        out.append(f"  Missed matches, in full ({len(missed)}):")
        for row in missed[:detail]:
            out.append("")
            for line in row.describe().splitlines():
                out.append(f"    {line}")
        if len(missed) > detail:
            out.append("")
            out.append(f"    ... and {len(missed) - detail} more")
        out.append("")

    out.append("  Category the engine assigned, against the category the key expects:")
    agree = sum(1 for r in report.unmatched if r.category_agrees is True)
    disagree = report.category_disagreements
    silent = sum(1 for r in report.unmatched if r.category_agrees is None)
    out.append(f"    {agree:>4}  agree")
    out.append(f"    {len(disagree):>4}  disagree")
    out.append(f"    {silent:>4}  the key states no engine-side category")
    for row in disagree[:detail]:
        out.append("")
        for line in row.describe().splitlines():
            out.append(f"      {line}")
    if len(disagree) > detail:
        out.append(f"      ... and {len(disagree) - detail} more")
    out.append("")

    if report.wrongly_chased:
        out.append(
            f"  ** {len(report.wrongly_chased)} row(s) blamed on the supplier "
            "that the key says are the recipient's"
        )
        out.append("     own IMS exclusion. This is the failure the IMS split "
                   "exists to prevent. **")
        for row in report.wrongly_chased:
            for line in row.describe().splitlines():
                out.append(f"       {line}")
        out.append("")
    else:
        out.append(
            "  No supplier is blamed for an invoice the key says we excluded "
            "ourselves."
        )
        out.append("")
    return out


def _render_notes(report: EvaluationReport) -> "list[str]":
    if not report.notes:
        return []
    out = ["WHAT THIS REPORT CANNOT SAY", THIN]
    for note in report.notes:
        out.append(f"  - {note}")
    out.append("")
    return out
