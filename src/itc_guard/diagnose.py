"""What a GSTR-2B export actually contains, before anything is computed from it.

The first run against a real portal export is not a reconciliation. It is a
question: are the field names we guessed at the field names the portal uses?
Every figure downstream rests on that answer, and a figure is a terrible way
to find out - a parser that read the wrong key does not crash, it quietly
reports less credit and everything looks plausible.

So this mode deliberately produces **no reconciliation and no rupee totals**.
It reports which aliases matched, which expected fields were absent, how many
records each section held, how eligibility was distributed, and which keys in
the file the parser has no name for at all.

Anything that would make the figures untrustworthy is printed at the top, in
its own block, before the detail. A warning below three screens of tables is
a warning nobody read.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from .models.enums import ItcEligibility
from .parsers.gstr2b import (
    _EXPECTED,
    ALIASES_TRIED,
    DOCUMENTED_ALIASES,
    KNOWN_UNUSED,
    TAX_COMPONENTS,
    FieldObservations,
    Gstr2bParseError,
    ParseResult,
    parse_file,
)

RULE = "=" * 78
THIN = "-" * 78


def diagnose(paths: "list[str | Path]") -> str:
    """Parse each export and report only what it contained."""
    reports: list[ParseResult] = []
    failures: list[tuple[str, str]] = []
    for path in paths:
        try:
            reports.append(parse_file(path))
        except Gstr2bParseError as failure:
            failures.append((Path(path).name, str(failure)))
        except Exception as failure:  # noqa: BLE001 - reported, never swallowed
            failures.append(
                (Path(path).name, f"{type(failure).__name__}: {failure}")
            )

    out = [
        RULE,
        "ITC GUARD - EXPORT DIAGNOSTIC",
        RULE,
        "",
        "  No reconciliation was run and no figure is reported here. This says",
        "  only what the file contains and what the parser could name.",
        "",
    ]
    out += _alarms(reports, failures)
    if not reports:
        out.append(RULE)
        return "\n".join(out)

    out += _files(reports)
    out += _sections(reports)
    out += _cross_check(reports)
    out += _aliases(reports)
    out += _tax_keys(reports)
    out += _absences(reports)
    out += _unclaimed(reports)
    out += _eligibility(reports)
    out += _skipped(reports)
    out.append(RULE)
    return "\n".join(out)


# -- the block that must not be missed ------------------------------------


def _alarms(
    reports: "list[ParseResult]", failures: "list[tuple[str, str]]"
) -> "list[str]":
    """Everything that would make a later figure untrustworthy, up front."""
    alarms: list[str] = []

    for name, message in failures:
        alarms.append(f"{name} COULD NOT BE PARSED: {message}")

    for report in reports:
        unknown = _eligibility_counts([report]).get(ItcEligibility.UNKNOWN, 0)
        total = len(report.documents)
        if total and unknown / total > 0.2:
            alarms.append(
                f"{report.file_name}: {unknown} of {total} document(s) carry no "
                "ITC-availability field. Eligibility is UNKNOWN for those, and "
                "any headline built on this export would be understated. Check "
                f"the field name before trusting a figure (tried "
                f"{', '.join(ALIASES_TRIED['itc_available'])})."
            )
        elif unknown:
            alarms.append(
                f"{report.file_name}: {unknown} of {total} document(s) carry no "
                "ITC-availability field."
            )

        for name, count in report.fields.notable_absences:
            where, _ = _EXPECTED[name]
            alarms.append(
                f"{report.file_name}: {name} absent from {count} record(s) - "
                f"expected on the {where}, under one of "
                f"{', '.join(ALIASES_TRIED.get(name, ('?',)))}."
            )

        for canonical, alias, count in report.fields.unexpected_aliases:
            documented = ", ".join(repr(a) for a in DOCUMENTED_ALIASES[canonical])
            alarms.append(
                f"{report.file_name}: {canonical} was read from {alias!r} in "
                f"{count} record(s). That was a guess - the documented "
                f"spelling is {documented}. The parser handled it; the schema "
                "note in the code should be corrected to match this export."
            )

        for path in report.fields.rows_with_no_tax_named[:5]:
            alarms.append(
                f"{report.file_name}: {path} carries a taxable value but no "
                "tax component this parser can name. Missing one component is "
                "routine - an intra-state invoice has no IGST - but missing "
                "all of them is what a wrong field name looks like."
            )

        crossed = report.cross_check()
        for scope in crossed.unmatched_scopes:
            alarms.append(f"{report.file_name}: {scope}.")
        for check in crossed.disagreements[:10]:
            alarms.append(
                f"{report.file_name}: {check.describe()}. Both sides are "
                "summing the same records, so this is our parsing, not the "
                "data."
            )

        if not report.conservation_holds():
            alarms.append(
                f"{report.file_name}: {sum(report.section_counts.values())} "
                f"record(s) in the file, {report.total_records_seen} accounted "
                "for. Some records reached neither a document nor a skip."
            )

    if not alarms:
        return [
            "NOTHING NEEDS YOUR ATTENTION BEFORE THE FIGURES",
            THIN,
            "  Every expected field was present under a documented name, no",
            "  guessed-at spelling was needed, every record in the file is",
            "  accounted for, and our arithmetic agrees with the export's own",
            "  totals wherever it stated them.",
            "",
        ]

    out = ["READ THIS FIRST", THIN]
    for alarm in alarms:
        out.append(f"  !! {alarm}")
    out.append("")
    return out


# -- the detail -----------------------------------------------------------


def _files(reports: "list[ParseResult]") -> "list[str]":
    out = ["FILES", THIN]
    for report in reports:
        generated = (
            report.generated_on.strftime("%d %b %Y")
            if report.generated_on
            else "not stated"
        )
        out.append(
            f"  {report.file_name}: period {report.return_period or 'not stated'}, "
            f"recipient {report.recipient_gstin or 'not stated'}, "
            f"generated {generated}"
        )
        out.append(
            f"    {len(report.documents)} document(s), "
            f"{len(report.skipped)} record(s) not modelled, "
            f"sha256 {report.file_sha256[:12]}"
        )
        if report.is_synthetic:
            out.append("    ! marked synthetic - this is not a real export")
    out.append("")
    return out


def _sections(reports: "list[ParseResult]") -> "list[str]":
    counts: Counter[str] = Counter()
    for report in reports:
        for name, count in report.section_counts.items():
            counts[name] += count
    out = ["SECTION COUNTS", THIN, f"  {'section':<16}{'records':>10}"]
    for name, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        out.append(f"  {name:<16}{count:>10}")
    out.append(f"  {'total':<16}{sum(counts.values()):>10}")
    out.append("")
    return out


def _cross_check(reports: "list[ParseResult]") -> "list[str]":
    """Our arithmetic against the export's own, which is the strongest check.

    A GSTR-2B states, per supplier, how many documents it carries and what
    they total. That sum was done independently of ours over the same records,
    so agreement is real evidence the field names are right - far better than
    any absence table, which can only say what we failed to find.
    """
    out = ["THE EXPORT'S OWN TOTALS, AGAINST OURS", THIN]
    any_available = False
    for report in reports:
        crossed = report.cross_check()
        if not crossed.available:
            out.append(
                f"  {report.file_name}: no cpsumm or itcsumm block, so the "
                "file offers no independent check"
            )
            continue
        any_available = True
        mark = "agree" if crossed.holds else "DISAGREE"
        out.append(
            f"  {report.file_name}: {len(crossed.checks)} figure(s) checked, "
            f"{len(crossed.disagreements)} disagreement(s) - {mark}"
        )
        out.append(
            f"    {len(report.supplier_totals)} supplier-period total(s) from "
            f"cpsumm, {len(report.portal_itc)} ITC total(s) from itcsumm"
        )
        for check in crossed.disagreements[:6]:
            out.append(f"    !! {check.describe()}")
        for scope in crossed.unmatched_scopes[:6]:
            out.append(f"    !! {scope}")
    if any_available:
        out.append("")
        out.append(
            "  Agreement here means every taxable value and tax component we "
            "read adds"
        )
        out.append(
            "  up to what the portal says it should. It is the closest thing "
            "to proof"
        )
        out.append("  that this parser understood the file.")
    out.append("")
    return out


def _tax_keys(reports: "list[ParseResult]") -> "list[str]":
    """The shape of the tax keys, which is data, not a list of faults.

    A real export omits a tax key rather than writing zero, so most line items
    are missing at least one component. Reporting that as absent fields would
    produce one finding per invoice and hide everything that matters.
    """
    merged = _merged(reports)
    out = ["TAX KEYS ON LINE ITEMS", THIN]
    if not merged.item_rows:
        out.append("  No line items were read.")
        out.append("")
        return out

    out.append(
        f"  {merged.item_rows} line item(s). An absent tax key means zero, not "
        "a missing field:"
    )
    out.append("  an intra-state invoice carries no IGST and an inter-state one")
    out.append("  carries no CGST or SGST.")
    out.append("")
    out.append(f"  {'component':<12}{'present':>9}{'absent':>9}   absent means")
    for component in TAX_COMPONENTS:
        present = merged.tax_present.get(component, 0)
        absent = merged.tax_absent[component]
        note = "zero on those lines" if present else "never seen in this file"
        out.append(f"  {component:<12}{present:>9}{absent:>9}   {note}")
    out.append("")

    out.append("  Combinations actually present:")
    for combination, count in merged.item_combinations.most_common():
        names = ", ".join(combination) if combination else "(no tax keys at all)"
        out.append(f"    {count:>5}  {names}")
    out.append("")

    if merged.rows_with_no_tax_named:
        out.append(
            f"  !! {len(merged.rows_with_no_tax_named)} line(s) carry a taxable "
            "value and no nameable tax key:"
        )
        for path in merged.rows_with_no_tax_named[:5]:
            out.append(f"       {path}")
        out.append("")
    else:
        out.append(
            "  Every line carrying a value had at least one tax component we "
            "could name,"
        )
        out.append(
            "  so no absence here is evidence of a wrong name."
        )
        out.append("")
    return out


def _merged(reports: "list[ParseResult]") -> FieldObservations:
    merged = FieldObservations()
    for report in reports:
        merged.records += report.fields.records
        for canonical, counts in report.fields.matched.items():
            merged.matched[canonical].update(counts)
        merged.absent.update(report.fields.absent)
        merged.empty.update(report.fields.empty)
        merged.item_rows += report.fields.item_rows
        merged.item_combinations.update(report.fields.item_combinations)
        merged.tax_present.update(report.fields.tax_present)
        merged.rows_with_no_tax_named.extend(
            f"{report.file_name} :: {path}"
            for path in report.fields.rows_with_no_tax_named
        )
        for key, path in report.fields.unclaimed.items():
            merged.note_unclaimed(key, f"{report.file_name} :: {path}")
    return merged


def _aliases(reports: "list[ParseResult]") -> "list[str]":
    merged = _merged(reports)
    out = [
        "FIELD ALIASES THAT MATCHED",
        THIN,
        f"  Across {merged.records} record(s).",
        "",
        f"  {'field':<24}{'read from':<18}{'records':>9}   also tried",
    ]
    for canonical in ALIASES_TRIED:
        counts = merged.matched.get(canonical)
        tried = ", ".join(ALIASES_TRIED[canonical])
        if not counts:
            out.append(f"  {canonical:<24}{'(never matched)':<18}{0:>9}   {tried}")
            continue
        for alias, count in counts.most_common():
            others = ", ".join(a for a in ALIASES_TRIED[canonical] if a != alias)
            out.append(f"  {canonical:<24}{alias:<18}{count:>9}   {others or '-'}")
    out.append("")
    return out


def _absences(reports: "list[ParseResult]") -> "list[str]":
    """Expected fields that were absent, and the ones present but empty.

    These look identical once parsed - both leave the value unset - but they
    are opposite evidence. A field present as '' is the portal answering
    "nothing applies here", which tells us we asked under the right name. A
    field absent is the portal not answering, which might mean we asked under
    the wrong one.
    """
    merged = _merged(reports)
    out = ["EXPECTED FIELDS: ABSENT, OR PRESENT BUT EMPTY", THIN]
    if not merged.absent and not merged.empty:
        out.append("  None. Every field the parser expects carried a value.")
        out.append("")
        return out

    out.append(
        f"  {'field':<24}{'absent':>8}{'empty':>8}  {'matters?':<10}where expected"
    )
    names = sorted(
        set(merged.absent) | set(merged.empty),
        key=lambda n: (-(merged.absent[n] + merged.empty[n]), n),
    )
    for name in names:
        where, notable = _EXPECTED.get(name, ("unknown", True))
        flag = "YES" if notable and merged.absent[name] else "routine"
        out.append(
            f"  {name:<24}{merged.absent[name]:>8}{merged.empty[name]:>8}  "
            f"{flag:<10}{where}"
        )
    out.append("")
    out.append(
        "  absent = the key is not in the record at all. empty = the key is"
    )
    out.append(
        "  there holding '' or null, which is the portal stating that nothing"
    )
    out.append(
        "  applies. Only the first can mean we are looking under a wrong name."
    )
    out.append("")
    out.append(
        "  'routine' means absence is expected here - a reason code appears"
    )
    out.append("  only where the portal blocked the credit.")
    out.append("")
    return out


def _unclaimed(reports: "list[ParseResult]") -> "list[str]":
    """Keys the parser does not read, split by whether we know what they are.

    Six keys we already understand should not make a genuinely new one hard to
    spot. The unnamed list is the one to read on a new export.
    """
    merged = _merged(reports)
    out = ["KEYS THE PARSER DOES NOT READ", THIN]

    unnamed = merged.unnamed_keys
    known = merged.recognised_unused_keys

    out.append("  Nothing here was lost - these are read past, never dropped.")
    out.append("")

    if unnamed:
        out.append(
            f"  NO NAME FOR THESE ({len(unnamed)}) - worth investigating on a "
            "new export:"
        )
        for key, example in sorted(unnamed.items()):
            out.append(f"    {key:<32}first seen at {example}")
    else:
        out.append(
            "  Nothing unrecognised. Every key in the file is one this version"
        )
        out.append("  has a name for, whether or not it reads it.")
    out.append("")

    if known:
        out.append(f"  RECOGNISED, DELIBERATELY UNUSED ({len(known)}):")
        for key in sorted(known):
            out.append(f"    {key:<32}{KNOWN_UNUSED[key]}")
        out.append("")
    return out


def _eligibility_counts(
    reports: "list[ParseResult]",
) -> "dict[ItcEligibility, int]":
    counts: Counter[ItcEligibility] = Counter()
    for report in reports:
        for doc in report.documents:
            counts[doc.itc_eligibility] += 1
    return dict(counts)


def _eligibility(reports: "list[ParseResult]") -> "list[str]":
    counts = _eligibility_counts(reports)
    total = sum(counts.values())
    out = ["ELIGIBILITY STATES", THIN]
    if not total:
        out.append("  No documents were parsed.")
        out.append("")
        return out
    for state in ItcEligibility:
        count = counts.get(state, 0)
        out.append(f"  {state.value:<24}{count:>9}  {count / total:>7.1%}")
    out.append("")

    unknown = counts.get(ItcEligibility.UNKNOWN, 0)
    if unknown:
        out.append(
            "  UNKNOWN is not a refusal. It means no ITC-availability field was"
        )
        out.append(
            "  found, so the parser declined to decide either way. One example:"
        )
        example = next(
            (
                doc
                for report in reports
                for doc in report.documents
                if doc.itc_eligibility is ItcEligibility.UNKNOWN
            ),
            None,
        )
        if example is not None:
            out.append(f"    {example.provenance.json_path}")
            out.append(f"    {example.eligibility_basis}")
        out.append("")

    reasons: Counter[str] = Counter()
    for report in reports:
        for doc in report.documents:
            if doc.ineligibility_reason:
                reasons[doc.ineligibility_reason] += 1
    if reasons:
        out.append("  Reason codes carried verbatim, never interpreted:")
        for code, count in reasons.most_common():
            out.append(f"    {code:<20}{count:>6}")
        out.append("")
    return out


def _skipped(reports: "list[ParseResult]") -> "list[str]":
    reasons: Counter[str] = Counter()
    examples: dict[str, str] = {}
    for report in reports:
        for skip in report.skipped:
            reasons[skip.reason] += 1
            examples.setdefault(
                skip.reason, f"{report.file_name} :: {skip.json_path}"
            )
    out = ["RECORDS NOT TURNED INTO DOCUMENTS", THIN]
    if not reasons:
        out.append("  None. Every record became a document.")
        out.append("")
        return out
    for reason, count in reasons.most_common():
        out.append(f"  {reason:<34}{count:>6}   e.g. {examples[reason]}")
    out.append("")
    return out
