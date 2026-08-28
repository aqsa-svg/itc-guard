"""Parse a GSTR-2B export into canonical documents.

Two kinds of tolerance are built in, because portal exports vary by version and
some field names have not been checked against a real download.

* **Item shape.** Some exports carry ``items`` with ``igst``/``cgst``/``sgst``/
  ``cess``; others carry ``itms`` with ``iamt``/``camt``/``samt``/``csamt``.
  Both are read.
* **Original-document references on amendments.** ``b2ba`` is expected to use
  ``oinum``/``oidt`` and ``cdnra`` to use ``ontnum``/``ontdt``, but neither is
  confirmed. Several plausible spellings are accepted and *the one that
  actually matched is recorded in provenance*, so a schema surprise shows up in
  the output instead of being quietly absorbed.

Nothing is dropped silently. Every record either becomes a document or appears
in ``skipped`` with a reason and its JSON path.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..models.documents import (
    CanonicalDoc,
    Provenance,
    TaxAmounts,
)
from ..models.enums import DocSection, DocType, ItcEligibility

#: Sections this version turns into documents. The rest are counted, reported,
#: and left out - visibly, never silently.
MODELLED_SECTIONS = (
    DocSection.B2B,
    DocSection.B2BA,
    DocSection.CDNR,
    DocSection.CDNRA,
)

_ITEM_KEYS = ("items", "itms")

_TAX_ALIASES = {
    "igst": ("igst", "iamt"),
    "cgst": ("cgst", "camt"),
    "sgst": ("sgst", "samt"),
    "cess": ("cess", "csamt", "cs"),
}

_DOC_NUMBER_ALIASES = {
    DocSection.B2B: ("inum",),
    DocSection.B2BA: ("inum",),
    DocSection.CDNR: ("ntnum", "nt_num", "num"),
    DocSection.CDNRA: ("ntnum", "nt_num", "num"),
}

_DOC_DATE_ALIASES = {
    DocSection.B2B: ("dt",),
    DocSection.B2BA: ("dt",),
    DocSection.CDNR: ("ntdt", "nt_dt"),
    DocSection.CDNRA: ("ntdt", "nt_dt"),
}

#: Unconfirmed. Accept the documented spelling plus near neighbours.
_ORIGINAL_NUMBER_ALIASES = {
    DocSection.B2BA: ("oinum", "onum", "oinvnum"),
    DocSection.CDNRA: ("ontnum", "onum", "ont", "ontnm"),
}

#: itcavl has one documented spelling, but a miss here must not read as a
#: refusal, so near neighbours are tried and the failure state is UNKNOWN.
_ITC_AVAILABLE_ALIASES = ("itcavl", "itc_avl", "itcavail", "itcavailable")

_REASON_ALIASES = ("rsn", "itcrsn", "reason")

_ORIGINAL_DATE_ALIASES = {
    DocSection.B2BA: ("oidt", "odt", "oinvdt"),
    DocSection.CDNRA: ("ontdt", "odt", "ontdate"),
}


#: Which canonical fields each section is expected to carry, and where they
#: live. Absence is not always a fault - an intra-state invoice has no IGST,
#: and rsn is present only when the portal blocked the credit - so each is
#: marked with whether a miss is worth a reader's attention.
_EXPECTED: dict[str, tuple[str, bool]] = {
    # canonical field -> (where it lives, absence is notable)
    "supplier_gstin": ("supplier block", True),
    "supplier_name": ("supplier block", True),
    "supplier_filing_period": ("supplier block", True),
    "supplier_filing_date": ("supplier block", True),
    "document_number": ("record", True),
    "document_date": ("record", True),
    "items": ("record", True),
    "itc_available": ("record", True),
    "ineligibility_reason": ("record", False),
    "amends_number": ("amendment record", True),
    "amends_date": ("amendment record", True),
}

#: Tax components are deliberately absent from ``_EXPECTED``. A real export
#: omits the key rather than writing a zero, so an intra-state invoice has no
#: ``igst`` key and an inter-state one has no ``cgst``/``sgst``. Absence there
#: is the *common* case and means zero; counting it as a missing field would
#: bury every real finding under one line per invoice.
#:
#: What would be a finding is a line carrying taxable value and no tax key this
#: parser can name at all. That is the shape a wrong name takes, and it is
#: tracked on its own as ``rows_with_no_tax_named``.
TAX_COMPONENTS = ("igst", "cgst", "sgst", "cess")

#: Keys a real export carries that this version knowingly does not model, kept
#: apart from genuinely unrecognised ones. On the next new export a key nobody
#: has seen before should stand out, not sit in a list of six we understand.
KNOWN_UNUSED: dict[str, str] = {
    "record.val": "invoice value including tax; computed from items instead",
    "record.pos": "place of supply; unused until inter-state rules are modelled",
    "record.diffprcnt": "differential percentage, for the 65% rate cases",
    "record.irn": "e-invoice reference, present only on e-invoiced records",
    "record.irngendate": "e-invoice generation date, e-invoiced records only",
    "record.srctyp": "how the record reached the portal, e.g. E-Invoice",
    "record.typ": "supply type: R, SEZWP, SEZWOP, DE",
    "record.rev": "reverse charge flag; read, under its own name",
    "payload.chksum": "the portal's checksum over the payload",
    "payload.data": "the export itself",
    "data.version": "schema version of the export",
    "data.itcsumm": "the portal's own ITC totals; read as a cross-check",
    "data.cpsumm": "the portal's own per-supplier totals; read as a cross-check",
    "data.gstin": "the recipient GSTIN; read",
    "data.rtnprd": "the return period; read",
    "data.gendt": "the generation date; read",
    "data.docdata": "the documents themselves",
}

#: Every alias the parser will try, so a diagnostic can say what it looked for.
ALIASES_TRIED: dict[str, tuple[str, ...]] = {
    "items": _ITEM_KEYS,
    "igst": _TAX_ALIASES["igst"],
    "cgst": _TAX_ALIASES["cgst"],
    "sgst": _TAX_ALIASES["sgst"],
    "cess": _TAX_ALIASES["cess"],
    "itc_available": _ITC_AVAILABLE_ALIASES,
    "ineligibility_reason": _REASON_ALIASES,
    "supplier_gstin": ("ctin",),
    "supplier_name": ("trdnm",),
    "supplier_filing_period": ("supprd",),
    "supplier_filing_date": ("supfildt",),
    "document_number": tuple(
        dict.fromkeys(a for v in _DOC_NUMBER_ALIASES.values() for a in v)
    ),
    "document_date": tuple(
        dict.fromkeys(a for v in _DOC_DATE_ALIASES.values() for a in v)
    ),
    "amends_number": tuple(
        dict.fromkeys(a for v in _ORIGINAL_NUMBER_ALIASES.values() for a in v)
    ),
    "amends_date": tuple(
        dict.fromkeys(a for v in _ORIGINAL_DATE_ALIASES.values() for a in v)
    ),
}


#: The spellings we are confident about, per canonical field. Anything the
#: parser matched that is *not* here was one of its speculative guesses - and a
#: speculative guess paying off means the documented name was wrong, which is
#: worth telling somebody. A credit note using ``ntnum`` is not a surprise; a
#: credit note using ``nt_num`` is.
DOCUMENTED_ALIASES: dict[str, tuple[str, ...]] = {
    "items": ("items", "itms"),
    "igst": ("igst", "iamt"),
    "cgst": ("cgst", "camt"),
    "sgst": ("sgst", "samt"),
    "cess": ("cess", "csamt"),
    "itc_available": ("itcavl",),
    "ineligibility_reason": ("rsn",),
    "supplier_gstin": ("ctin",),
    "supplier_name": ("trdnm",),
    "supplier_filing_period": ("supprd",),
    "supplier_filing_date": ("supfildt",),
    "document_number": ("inum", "ntnum"),
    "document_date": ("dt", "ntdt"),
    "amends_number": ("oinum", "ontnum"),
    "amends_date": ("oidt", "ontdt"),
}


@dataclass
class FieldObservations:
    """What the parser looked for in this file, and what it found.

    The point of the first run against a real export is to learn whether our
    field names are the portal's field names. So this records every alias that
    matched and how often, and every expected field that was absent - before
    any figure is computed from them.
    """

    records: int = 0
    #: canonical field -> alias actually seen -> how many records used it.
    matched: dict = field(default_factory=lambda: defaultdict(Counter))
    #: canonical field -> how many records the field was absent from.
    absent: "Counter[str]" = field(default_factory=Counter)
    #: canonical field -> records carrying the key with an empty value.
    #: Present-as-empty is the portal saying "nothing applies here"; absent is
    #: the portal saying nothing at all. The value stored is the same either
    #: way, but only one of them is evidence that our field name is right.
    empty: "Counter[str]" = field(default_factory=Counter)
    #: Keys present in the data that no alias claimed, with an example path.
    unclaimed: dict = field(default_factory=dict)

    # -- line items, which is the grain tax components live at ------------
    item_rows: int = 0
    #: Which tax components were present together, and how often.
    item_combinations: "Counter[tuple[str, ...]]" = field(default_factory=Counter)
    #: canonical tax component -> line items carrying it.
    tax_present: "Counter[str]" = field(default_factory=Counter)
    #: Line items with taxable value but no tax key we can name. Missing one
    #: component is routine; missing all of them, on a line that has a value,
    #: is what a wrong name looks like.
    rows_with_no_tax_named: list = field(default_factory=list)

    def saw(self, canonical: str, alias: str) -> None:
        self.matched[canonical][alias] += 1

    def missed(self, canonical: str) -> None:
        self.absent[canonical] += 1

    def saw_empty(self, canonical: str) -> None:
        self.empty[canonical] += 1

    def note_unclaimed(self, key: str, json_path: str) -> None:
        self.unclaimed.setdefault(key, json_path)

    def saw_item(self, present, taxable, json_path: str) -> None:
        self.item_rows += 1
        self.item_combinations[tuple(present)] += 1
        for component in present:
            self.tax_present[component] += 1
        if not present and taxable:
            self.rows_with_no_tax_named.append(json_path)

    @property
    def tax_absent(self):
        """Line items missing each component. Normal, and reported as shape."""
        return {
            component: self.item_rows - self.tax_present.get(component, 0)
            for component in TAX_COMPONENTS
        }

    @property
    def unnamed_keys(self):
        """Keys we have no name for at all - the ones worth investigating."""
        return {
            key: path
            for key, path in self.unclaimed.items()
            if key not in KNOWN_UNUSED
        }

    @property
    def recognised_unused_keys(self):
        """Keys we understand and deliberately do not model."""
        return {
            key: path for key, path in self.unclaimed.items() if key in KNOWN_UNUSED
        }

    @property
    def notable_absences(self) -> "list[tuple[str, int]]":
        """Absent fields a reader should look at, commonest first."""
        return sorted(
            (
                (name, count)
                for name, count in self.absent.items()
                if _EXPECTED.get(name, ("", False))[1] and count
            ),
            key=lambda item: (-item[1], item[0]),
        )

    @property
    def unexpected_aliases(self) -> "list[tuple[str, str, int]]":
        """Aliases that matched but were only ever a guess.

        The export is using a spelling the parser hoped for rather than the
        one it documents, so the schema notes in the code are wrong. Section
        spellings that are simply correct - ``ntnum`` on a credit note - are
        not surprises and are left to the detail table.
        """
        out = []
        for canonical, counts in self.matched.items():
            documented = DOCUMENTED_ALIASES.get(canonical, ())
            for alias, count in counts.items():
                if documented and alias not in documented:
                    out.append((canonical, alias, count))
        return sorted(out, key=lambda item: (-item[2], item[0]))


@dataclass(frozen=True)
class SupplierTotals:
    """One entry of ``data.cpsumm`` - the portal's own sum for one supplier.

    The export states, per supplier, how many documents it carries and what
    they add up to. That is arithmetic done independently of ours, over the
    same records, and it is the only external check on this parser that exists
    inside the file itself. If our sum and theirs disagree, we read something
    wrong - and no reconciliation built on it can be trusted.
    """

    section: str
    supplier_gstin: str
    supplier_name: str
    #: The supplier's own return period. A late filer appears in this 2B once
    #: per period they caught up on, so this is part of their identity here -
    #: two blocks for one GSTIN is normal, not a duplicate.
    return_period: str
    filing_date: date | None
    total_documents: int
    amounts: TaxAmounts
    #: Which figures this entry actually stated, so an absent one is never
    #: compared against a zero we invented for it.
    stated_fields: tuple = ()


@dataclass(frozen=True)
class PortalItcTotals:
    """``data.itcsumm`` - the portal's own ITC arithmetic for the whole file."""

    category: str
    section: str
    amounts: TaxAmounts
    stated_fields: tuple = ()


@dataclass(frozen=True)
class CrossCheck:
    """One figure of ours set against the same figure of the portal's."""

    scope: str
    field: str
    ours: Decimal
    portal: Decimal

    @property
    def difference(self) -> Decimal:
        return self.ours - self.portal

    @property
    def agrees(self) -> bool:
        return self.difference == Decimal("0.00")

    def describe(self) -> str:
        return (
            f"{self.scope}: {self.field} - we read {self.ours:,.2f}, the export "
            f"states {self.portal:,.2f} (difference {self.difference:+,.2f})"
        )


@dataclass(frozen=True)
class CrossCheckReport:
    """Everything the export's own totals had to say about our parsing."""

    checks: tuple[CrossCheck, ...] = ()
    #: Suppliers in cpsumm we produced no documents for, and vice versa.
    unmatched_scopes: tuple[str, ...] = ()
    available: bool = False

    @property
    def disagreements(self) -> "tuple[CrossCheck, ...]":
        return tuple(c for c in self.checks if not c.agrees)

    @property
    def holds(self) -> bool:
        return not self.disagreements and not self.unmatched_scopes

    def summary(self) -> str:
        if not self.available:
            return (
                "the export carries no cpsumm or itcsumm block, so it offers "
                "no independent check on our parsing"
            )
        if self.holds:
            return (
                f"all {len(self.checks)} figure(s) agree with the export's own "
                "totals"
            )
        return (
            f"{len(self.disagreements)} of {len(self.checks)} figure(s) "
            f"disagree with the export's own totals"
        )


class Gstr2bParseError(ValueError):
    """Raised when a file is not a GSTR-2B export at all."""


@dataclass(frozen=True)
class SkippedRecord:
    json_path: str
    reason: str
    detail: str = ""


@dataclass
class ParseResult:
    """Everything one export yielded, including what it did not."""

    documents: tuple[CanonicalDoc, ...]
    return_period: str
    recipient_gstin: str
    file_name: str
    file_sha256: str
    generated_on: date | None = None
    is_synthetic: bool = False
    skipped: tuple[SkippedRecord, ...] = ()
    section_counts: dict[str, int] = field(default_factory=dict)
    #: What the parser looked for and what it found. Diagnostic only; no
    #: figure is derived from it.
    fields: FieldObservations = field(default_factory=lambda: FieldObservations())
    #: The export's own per-supplier totals, if it carries them.
    supplier_totals: tuple = ()
    #: The export's own ITC totals, if it carries them.
    portal_itc: tuple = ()

    @property
    def total_records_seen(self) -> int:
        return len(self.documents) + len(self.skipped)

    def conservation_holds(self) -> bool:
        """Every record in the file became a document or a reported skip."""
        return sum(self.section_counts.values()) == self.total_records_seen

    def cross_check(self) -> CrossCheckReport:
        """Set our arithmetic against the export's own, figure by figure.

        Nothing here is reconciled or interpreted. Both sides are summing the
        same records, so any difference is a parsing fault on our side - a tax
        component read under the wrong name, a line item skipped, a document
        counted twice - and it is reported as ours, not as the data's.
        """
        checks: list[CrossCheck] = []
        unmatched: list[str] = []

        # Keyed on the supplier's own return period as well as their GSTIN: a
        # supplier who files two periods late appears once per period, and
        # merging those would compare six documents against a total for three.
        ours: dict[tuple[str, str, str], list[CanonicalDoc]] = defaultdict(list)
        for doc in self.documents:
            ours[
                (
                    doc.section.value,
                    doc.supplier_gstin.upper(),
                    doc.supplier_filing_period or "",
                )
            ].append(doc)

        seen: set[tuple[str, str, str]] = set()
        for stated in self.supplier_totals:
            key = (
                stated.section,
                stated.supplier_gstin.upper(),
                stated.return_period,
            )
            seen.add(key)
            mine = ours.get(key)
            scope = (
                f"{stated.supplier_gstin} {stated.section} "
                f"period {stated.return_period}"
            )
            if mine is None:
                unmatched.append(
                    f"the export states totals for {scope}, but we produced no "
                    "documents for it"
                )
                continue
            checks.append(
                CrossCheck(scope, "documents", Decimal(len(mine)),
                           Decimal(stated.total_documents))
            )
            checks.extend(
                _amount_checks(scope, mine, stated.amounts, stated.stated_fields)
            )

        for key, mine in ours.items():
            if key in seen or not self.supplier_totals:
                continue
            unmatched.append(
                f"we produced {len(mine)} document(s) for {key[1]} in {key[0]} "
                f"period {key[2]}, which the export's own totals do not mention"
            )

        for stated in self.portal_itc:
            mine = [
                d
                for d in self.documents
                if d.section.value == stated.section and not d.reverse_charge
            ]
            scope = f"whole file, {stated.category} ({stated.section})"
            checks.extend(
                _amount_checks(scope, mine, stated.amounts, stated.stated_fields)
            )

        return CrossCheckReport(
            checks=tuple(checks),
            unmatched_scopes=tuple(unmatched),
            available=bool(self.supplier_totals or self.portal_itc),
        )


def _amount_checks(
    scope: str, mine, stated: TaxAmounts, fields: "tuple[str, ...]"
) -> "list[CrossCheck]":
    """Compare the components the summary actually states, and only those.

    ``itcsumm`` carries tax but no taxable value, so comparing our taxable
    total against an absent one would manufacture a disagreement out of a
    field the export never claimed to hold.
    """
    ours = TaxAmounts(
        taxable_value=sum((d.amounts.taxable_value for d in mine), Decimal("0.00")),
        igst=sum((d.amounts.igst for d in mine), Decimal("0.00")),
        cgst=sum((d.amounts.cgst for d in mine), Decimal("0.00")),
        sgst=sum((d.amounts.sgst for d in mine), Decimal("0.00")),
        cess=sum((d.amounts.cess for d in mine), Decimal("0.00")),
    )
    available = {
        "taxable value": (ours.taxable_value, stated.taxable_value),
        "igst": (ours.igst, stated.igst),
        "cgst": (ours.cgst, stated.cgst),
        "sgst": (ours.sgst, stated.sgst),
        "cess": (ours.cess, stated.cess),
    }
    return [
        CrossCheck(scope, name, _money(available[name][0]), _money(available[name][1]))
        for name in fields
        if name in available
    ]


def _money(value: Decimal) -> Decimal:
    """Two places, so a float in the export cannot fail an exact comparison."""
    return Decimal(value).quantize(Decimal("0.01"))


#: Summary key -> the name the cross-check reports it under.
_SUMMARY_FIELDS = {
    "txval": "taxable value",
    "igst": "igst",
    "cgst": "cgst",
    "sgst": "sgst",
    "cess": "cess",
}


def _summary_amounts(source: dict) -> "tuple[TaxAmounts, tuple[str, ...]]":
    """The stated totals, and which of them were actually stated."""
    amounts = TaxAmounts(
        taxable_value=_decimal(source.get("txval")),
        igst=_decimal(source.get("igst")),
        cgst=_decimal(source.get("cgst")),
        sgst=_decimal(source.get("sgst")),
        cess=_decimal(source.get("cess")),
    )
    stated = tuple(
        label for key, label in _SUMMARY_FIELDS.items() if key in source
    )
    return amounts, stated


def _parse_cpsumm(cpsumm: Any) -> "tuple[SupplierTotals, ...]":
    """Read ``data.cpsumm``: the export's own per-supplier arithmetic."""
    if not isinstance(cpsumm, dict):
        return ()
    out: list[SupplierTotals] = []
    for section_name, entries in cpsumm.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            amounts, stated = _summary_amounts(entry)
            out.append(
                SupplierTotals(
                    section=str(section_name),
                    supplier_gstin=str(entry.get("ctin") or ""),
                    supplier_name=str(entry.get("trdnm") or ""),
                    return_period=str(entry.get("supprd") or ""),
                    filing_date=_portal_date(entry.get("supfildt")),
                    total_documents=int(entry.get("ttldocs") or 0),
                    amounts=amounts,
                    stated_fields=stated,
                )
            )
    return tuple(out)


def _parse_itcsumm(itcsumm: Any) -> "tuple[PortalItcTotals, ...]":
    """Read ``data.itcsumm``: the export's own ITC totals.

    The shape nests category (itcavl, itcnotavl) then supply type (nonrevsup,
    revsup) then section, with each level also carrying its own totals. Only
    the section-level entries are taken, since those are the ones our own
    documents can be summed to match.
    """
    if not isinstance(itcsumm, dict):
        return ()
    out: list[PortalItcTotals] = []
    for category, by_supply in itcsumm.items():
        if not isinstance(by_supply, dict):
            continue
        for supply_type, sections in by_supply.items():
            if not isinstance(sections, dict):
                continue
            for section_name, totals in sections.items():
                if not isinstance(totals, dict):
                    continue
                amounts, stated = _summary_amounts(totals)
                out.append(
                    PortalItcTotals(
                        category=f"{category}/{supply_type}",
                        section=str(section_name),
                        amounts=amounts,
                        stated_fields=stated,
                    )
                )
    return tuple(out)


def _first_present(source: dict, names: tuple[str, ...]) -> tuple[str | None, Any]:
    for name in names:
        if name in source and source[name] not in (None, ""):
            return name, source[name]
    return None, None


def _decimal(value: Any) -> Decimal:
    if value in (None, ""):
        return Decimal("0.00")
    return Decimal(str(value))


def _portal_date(raw: Any) -> date | None:
    """Portal dates are DD-MM-YYYY by convention, so no ambiguity arises here.

    The ambiguity problem belongs to the purchase register, where no convention
    is declared. This is a defined format, so it is read as one.
    """
    if raw in (None, ""):
        return None
    text = str(raw).strip()
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _yes(value: Any) -> bool:
    return str(value or "").strip().upper().startswith("Y")


def _eligibility(entry: dict) -> tuple[ItcEligibility, str, str | None]:
    """Classify eligibility into three states, recording where it came from.

    An absent field is UNKNOWN, never ineligible. Reading a missing field as a
    refusal would mean an export that spells itcavl differently silently turns
    every document into blocked credit, collapsing the headline to near zero
    with nothing on screen to show that a guess was made.
    """
    name, raw = _first_present(entry, _ITC_AVAILABLE_ALIASES)
    if name is None:
        return (
            ItcEligibility.UNKNOWN,
            (
                "no ITC-availability field found in this record (tried "
                f"{', '.join(_ITC_AVAILABLE_ALIASES)}); eligibility is "
                "unknown, not refused"
            ),
            None,
        )

    value = str(raw).strip()
    if _yes(raw):
        return ItcEligibility.ELIGIBLE, f"{name}={value}", name
    return ItcEligibility.INELIGIBLE_DECLARED, f"{name}={value}", name


def _tax_amounts(
    entry: dict,
    aliases: dict[str, str],
    fields: "FieldObservations | None" = None,
    json_path: str = "",
) -> tuple[TaxAmounts, int]:
    key, items = _first_present(entry, _ITEM_KEYS)
    if key:
        aliases["items"] = key
    lines = items or []

    taxable = Decimal("0.00")
    totals = {"igst": Decimal("0.00"), "cgst": Decimal("0.00"),
              "sgst": Decimal("0.00"), "cess": Decimal("0.00")}

    for index, line in enumerate(lines):
        line_taxable = _decimal(line.get("txval"))
        taxable += line_taxable
        present: list[str] = []
        for canonical, names in _TAX_ALIASES.items():
            # A key present holding 0 counts as present; only a key that is
            # not there at all, or empty, is absent - and absent means zero.
            name, value = _first_present(line, names)
            if name:
                aliases[canonical] = name
                present.append(canonical)
                totals[canonical] += _decimal(value)
        if fields is not None:
            fields.saw_item(present, line_taxable, f"{json_path}.items[{index}]")

    return (
        TaxAmounts(
            taxable_value=taxable,
            igst=totals["igst"],
            cgst=totals["cgst"],
            sgst=totals["sgst"],
            cess=totals["cess"],
        ),
        len(lines),
    )


def parse_file(path: str | Path) -> ParseResult:
    """Parse a GSTR-2B JSON export from disk."""
    path = Path(path)
    raw = path.read_bytes()
    payload = json.loads(raw.decode("utf-8"))
    return parse_payload(
        payload,
        file_name=path.name,
        file_sha256=hashlib.sha256(raw).hexdigest(),
    )


def _shape(value: Any) -> str:
    """Describe what we got, so a rejection can say more than "invalid"."""
    if isinstance(value, dict):
        keys = sorted(value)
        shown = ", ".join(repr(k) for k in keys[:12])
        more = f", and {len(keys) - 12} more" if len(keys) > 12 else ""
        return f"an object with keys {shown}{more}" if keys else "an empty object"
    if isinstance(value, list):
        return f"a list of {len(value)} item(s)"
    if value is None:
        return "null"
    return f"a {type(value).__name__} ({value!r:.40})"


def parse_payload(
    payload: dict, file_name: str = "", file_sha256: str = ""
) -> ParseResult:
    """Parse an already-loaded GSTR-2B payload.

    Every structural expectation is checked and refused by name. A file that
    is not a 2B must not parse to zero documents: downstream, zero documents
    reads as "none of your suppliers filed anything", which is the most
    alarming and most wrong thing this tool could say.
    """
    where = file_name or "payload"
    if not isinstance(payload, dict):
        raise Gstr2bParseError(
            f"{where} is {_shape(payload)} at the top level; a GSTR-2B export "
            "is an object with a 'data' key"
        )
    if "data" not in payload:
        raise Gstr2bParseError(
            f"{where} has no 'data' key; not a GSTR-2B export. Found "
            f"{_shape(payload)}"
        )

    data = payload["data"]
    if not isinstance(data, dict):
        raise Gstr2bParseError(
            f"{where}: 'data' is {_shape(data)}; a GSTR-2B export has an "
            "object there, holding 'docdata'"
        )

    if "docdata" not in data:
        raise Gstr2bParseError(
            f"{where}: 'data' has no 'docdata' key, so there is nothing to "
            f"read. Found {_shape(data)}. If this is GSTR-1, GSTR-2A or an "
            "anx-2 download it is the wrong return; if it is a 2B for a "
            "period with no purchases, send this file in - an empty 'docdata' "
            "is expected even then, and parsing it as zero documents would "
            "read as every supplier having filed nothing"
        )

    docdata = data["docdata"] or {}
    if not isinstance(docdata, dict):
        raise Gstr2bParseError(
            f"{where}: 'docdata' is {_shape(docdata)}; expected an object "
            "keyed by section name (b2b, b2ba, cdnr, cdnra, isd, impg)"
        )

    return_period = str(data.get("rtnprd") or "")
    recipient = str(data.get("gstin") or "")
    supplier_totals = _parse_cpsumm(data.get("cpsumm"))
    portal_itc = _parse_itcsumm(data.get("itcsumm"))

    documents: list[CanonicalDoc] = []
    skipped: list[SkippedRecord] = []
    counts: dict[str, int] = {}
    fields = FieldObservations()
    _observe_envelope(fields, payload, where, prefix="payload")
    _observe_envelope(fields, data, f"{where} :: data", prefix="data")

    for section_name, blocks in docdata.items():
        if blocks is not None and not isinstance(blocks, list):
            raise Gstr2bParseError(
                f"{where}: 'docdata.{section_name}' is {_shape(blocks)}; "
                "expected a list of supplier blocks"
            )
        try:
            section = DocSection(section_name)
        except ValueError:
            paths = _record_paths(section_name, blocks)
            counts[section_name] = _count_entries(blocks)
            for path in paths:
                skipped.append(
                    SkippedRecord(
                        json_path=path,
                        reason="unknown section",
                        detail=(
                            f"section {section_name!r} is not part of the "
                            "GSTR-2B schema this version models"
                        ),
                    )
                )
            continue

        if blocks is not None and not isinstance(blocks, list):
            raise Gstr2bParseError(
                f"{where}: 'docdata.{section_name}' is {_shape(blocks)}; "
                "expected a list of supplier blocks. Reading past it would "
                "silently lose every document in the section"
            )

        counts[section_name] = _count_entries(blocks)

        if section not in MODELLED_SECTIONS:
            for path in _record_paths(section_name, blocks):
                skipped.append(
                    SkippedRecord(
                        json_path=path,
                        reason="section not modelled",
                        detail=(
                            f"{section_name} has no purchase-register "
                            "counterpart to reconcile against in this version"
                        ),
                    )
                )
            continue

        _parse_section(
            section,
            blocks or [],
            return_period,
            file_name,
            file_sha256,
            documents,
            skipped,
            fields,
        )

    return ParseResult(
        documents=tuple(documents),
        return_period=return_period,
        recipient_gstin=recipient,
        file_name=file_name,
        file_sha256=file_sha256,
        fields=fields,
        supplier_totals=supplier_totals,
        portal_itc=portal_itc,
        generated_on=_portal_date(data.get("gendt")),
        is_synthetic=bool(payload.get("_synthetic")),
        skipped=tuple(skipped),
        section_counts=counts,
    )


def _count_entries(blocks: Any) -> int:
    if not blocks:
        return 0
    total = 0
    for block in blocks:
        if not isinstance(block, dict):
            total += 1
            continue
        entries = block.get("inv") or block.get("nt")
        total += len(entries) if entries else 1
    return total


def _record_paths(section_name: str, blocks: Any) -> "list[str]":
    """One JSON path per record ``_count_entries`` counts.

    The counter and the skip list must walk the file the same way. When they
    do not, a section with several entries reports one skip for many records
    and the conservation check reads as broken - or worse, hides a record that
    really was dropped.
    """
    paths: list[str] = []
    for block_index, block in enumerate(blocks or []):
        base = f"data.docdata.{section_name}[{block_index}]"
        if not isinstance(block, dict):
            paths.append(base)
            continue
        entries = block.get("inv") or block.get("nt")
        if not entries:
            paths.append(base)
            continue
        key = "inv" if block.get("inv") else "nt"
        paths.extend(f"{base}.{key}[{i}]" for i in range(len(entries)))
    return paths


def _parse_section(
    section: DocSection,
    blocks: list,
    return_period: str,
    file_name: str,
    file_sha256: str,
    documents: list[CanonicalDoc],
    skipped: list[SkippedRecord],
    fields: FieldObservations,
) -> None:
    entry_key = "nt" if section.uses_note_shape else "inv"

    for block_index, block in enumerate(blocks):
        base_path = f"data.docdata.{section.value}[{block_index}]"
        gstin = str(block.get("ctin") or "")
        trade_name = str(block.get("trdnm") or "")
        filing_period = block.get("supprd")
        filing_date = _portal_date(block.get("supfildt"))
        block_fields = {
            "supplier_gstin": gstin,
            "supplier_name": trade_name,
            "supplier_filing_period": filing_period,
            "supplier_filing_date": block.get("supfildt"),
        }

        entries = block.get(entry_key)
        if entries is None:
            # The other shape, in case an export disagrees with expectation.
            other = "inv" if entry_key == "nt" else "nt"
            entries = block.get(other)
            if entries is not None:
                skipped.append(
                    SkippedRecord(
                        json_path=base_path,
                        reason="unexpected entry key",
                        detail=(
                            f"{section.value} block used {other!r} where "
                            f"{entry_key!r} was expected; parsed anyway"
                        ),
                    )
                )
        if not entries:
            skipped.append(
                SkippedRecord(
                    json_path=base_path,
                    reason="empty supplier block",
                    detail=f"no {entry_key}[] entries for {gstin}",
                )
            )
            continue

        for entry_index, entry in enumerate(entries):
            json_path = f"{base_path}.{entry_key}[{entry_index}]"
            aliases: dict[str, str] = {}

            number_key, number = _first_present(
                entry, _DOC_NUMBER_ALIASES[section]
            )
            if not number_key:
                skipped.append(
                    SkippedRecord(
                        json_path=json_path,
                        reason="no document number",
                        detail=(
                            "expected one of "
                            f"{_DOC_NUMBER_ALIASES[section]}; keys present: "
                            f"{sorted(entry)}"
                        ),
                    )
                )
                continue
            aliases["document_number"] = number_key

            date_key, date_value = _first_present(
                entry, _DOC_DATE_ALIASES[section]
            )
            if date_key:
                aliases["document_date"] = date_key

            if section.uses_note_shape:
                try:
                    doc_type = DocType.from_note_type(entry.get("typ"))
                except ValueError as exc:
                    skipped.append(
                        SkippedRecord(
                            json_path=json_path,
                            reason="unrecognised note type",
                            detail=str(exc),
                        )
                    )
                    continue
            else:
                doc_type = DocType.INVOICE

            amounts, line_count = _tax_amounts(entry, aliases, fields, json_path)
            if line_count == 0:
                skipped.append(
                    SkippedRecord(
                        json_path=json_path,
                        reason="no line items",
                        detail=(
                            f"document {number} carries no items[]; tax cannot "
                            "be derived"
                        ),
                    )
                )
                continue

            amends_number = None
            amends_date = None
            if section.is_amendment:
                original_key, amends_number = _first_present(
                    entry, _ORIGINAL_NUMBER_ALIASES[section]
                )
                if original_key:
                    aliases["amends_number"] = original_key
                original_date_key, original_date = _first_present(
                    entry, _ORIGINAL_DATE_ALIASES[section]
                )
                if original_date_key:
                    aliases["amends_date"] = original_date_key
                    amends_date = _portal_date(original_date)

            eligibility, basis, itcavl_field = _eligibility(entry)
            if itcavl_field:
                aliases["itc_available"] = itcavl_field
            reason_field, reason = _first_present(entry, _REASON_ALIASES)
            if reason_field:
                aliases["ineligibility_reason"] = reason_field

            _observe(fields, section, entry, block, block_fields, aliases, json_path)

            documents.append(
                CanonicalDoc(
                    doc_id=f"{return_period}:{json_path}",
                    side="portal",
                    section=section,
                    doc_type=doc_type,
                    supplier_gstin=gstin,
                    supplier_name=trade_name,
                    document_number=str(number),
                    document_date=_portal_date(date_value),
                    amounts=amounts,
                    itc_eligibility=eligibility,
                    eligibility_basis=basis,
                    # rsn verbatim. Never used to infer eligibility, and never
                    # invented when the portal declined to give one.
                    ineligibility_reason=reason,
                    reverse_charge=_yes(entry.get("rev")),
                    return_period=return_period,
                    supplier_filing_period=(
                        str(filing_period) if filing_period else None
                    ),
                    supplier_filing_date=filing_date,
                    amends_number=(
                        str(amends_number) if amends_number else None
                    ),
                    amends_date=amends_date,
                    provenance=Provenance(
                        file_name=file_name,
                        file_sha256=file_sha256,
                        json_path=json_path,
                        return_period=return_period,
                        field_aliases=aliases,
                    ),
                )
            )


def _observe(
    fields: FieldObservations,
    section: DocSection,
    entry: dict,
    block: dict,
    block_fields: dict,
    aliases: "dict[str, str]",
    json_path: str,
) -> None:
    """Record which names this record used, and which we looked for in vain."""
    fields.records += 1

    for canonical, alias in aliases.items():
        fields.saw(canonical, alias)

    for canonical, value in block_fields.items():
        alias = ALIASES_TRIED[canonical][0]
        if value is None:
            fields.missed(canonical)
        elif value == "":
            fields.saw_empty(canonical)
        else:
            fields.saw(canonical, alias)

    # Tax components are not checked here. They live on line items, not on the
    # record, and a real export omits the key rather than writing a zero - so
    # their absence is data shape and is recorded in _tax_amounts instead.
    for canonical, names in (
        ("document_date", _DOC_DATE_ALIASES[section]),
        ("items", _ITEM_KEYS),
        ("itc_available", _ITC_AVAILABLE_ALIASES),
        ("ineligibility_reason", _REASON_ALIASES),
    ):
        if canonical in aliases:
            continue
        # Present but empty is the portal answering "nothing applies"; absent
        # is the portal not answering. Both store the same value, but only the
        # first is evidence that we are asking under the right name.
        if any(name in entry and entry[name] == "" for name in names):
            fields.saw_empty(canonical)
        else:
            fields.missed(canonical)

    if section.is_amendment:
        for canonical in ("amends_number", "amends_date"):
            if canonical not in aliases:
                fields.missed(canonical)

    # Keys in the export that no alias claimed - not just the ones that failed
    # to match on this record, but the ones the parser has no name for at all.
    # On a real file these are how we learn what the portal actually calls
    # things, so a field we know about but that happened to be null here must
    # not appear as a discovery.
    claimed = (
        {alias for names in ALIASES_TRIED.values() for alias in names}
        | set(_ITEM_KEYS)
        | {"typ", "rev", "num", "rt", "txval"}
    )
    for key in entry:
        if key not in claimed:
            fields.note_unclaimed(f"record.{key}", json_path)
    for key in block:
        if key not in {"ctin", "trdnm", "supprd", "supfildt", "inv", "nt"}:
            fields.note_unclaimed(f"supplier block.{key}", json_path)


def _observe_envelope(
    fields: FieldObservations, source: dict, where: str, prefix: str
) -> None:
    """Keys outside the records. cpsumm was found here; the next one will be."""
    for key in source:
        fields.note_unclaimed(f"{prefix}.{key}", where)


def parse_many(paths: "list[str | Path]") -> list[ParseResult]:
    """Parse several exports. Order does not matter to anything downstream."""
    return [parse_file(path) for path in paths]
