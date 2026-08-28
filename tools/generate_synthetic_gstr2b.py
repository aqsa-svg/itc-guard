"""Generate synthetic GSTR-2B exports and a matching purchase register.

Everything produced here is FABRICATED test data. Files are prefixed
``synthetic_`` and every JSON carries a top-level ``"_synthetic": true`` marker.
Nothing in this repository should imply these are real GST portal exports.

The JSON is structurally faithful to a real GSTR-2B download so the parser
exercises real code paths: the same outer envelope, the same ``docdata``
sections, ``inv[]`` for invoices and ``nt[]`` for credit and debit notes,
``oinum``/``oidt`` and ``ontnum``/``ontdt`` on amendments, and dates as
DD-MM-YYYY.

Filing dates come from ``itc_guard.statutory.DueDateCalendar`` rather than
being invented, so a supplier described as an on-time QRMP filer really does
file on the 13th after the quarter end, and the fixtures stay statutorily
coherent with the module they are used to test.

Which 2B a document lands in is derived, not assumed. GSTR-2B for period P is
generated on the 14th of P+1 from filings received by then, so a supplier who
files late has their invoice surface in a *later* period's 2B than the invoice
date. That is the single largest source of false "ITC at risk" findings in real
reconciliation, and the generator produces it naturally.

Usage::

    python tools/generate_synthetic_gstr2b.py --seed 42 --out tests/fixtures
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from itc_guard.statutory import (  # noqa: E402
    Cadence,
    DueDateCalendar,
    Form,
    ReturnPeriod,
    generation_date,
)

SYNTHETIC_MARKER = "_synthetic"
FILE_PREFIX = "synthetic_"

#: The business whose books we are reconciling. Karnataka (state code 29).
RECIPIENT_GSTIN = "29AABCI1234A1Z7"
RECIPIENT_NAME = "Shree Balaji Enterprises"

TWO_PLACES = Decimal("0.01")


def _money(value: Decimal | float | int) -> Decimal:
    return Decimal(str(value)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _ddmmyyyy(day: date) -> str:
    return day.strftime("%d-%m-%Y")


# ---------------------------------------------------------------------------
# Supplier catalogue
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SupplierSpec:
    """A supplier and the filing behaviour the generator should give them."""

    gstin: str
    trade_name: str
    cadence: Cadence
    #: Extra spellings of the trade name, used to force Tier 4 entity matching.
    name_variants: tuple[str, ...] = ()
    #: Positions (1 or 2) within a quarter for which a QRMP filer uses IFF.
    iff_positions: frozenset[int] = frozenset()
    #: Days late, applied to every filing.
    late_days: int = 0
    #: Return periods (MMYYYY) the supplier never files at all.
    non_filing_periods: frozenset[str] = frozenset()
    #: Cadence switch, applied from this period onward.
    switches_to: Cadence | None = None
    switch_from: str | None = None
    invoice_style: str = "plain"
    emits_credit_notes: bool = False
    emits_amendments: bool = False
    note: str = ""

    @property
    def state_code(self) -> str:
        return self.gstin[:2]

    def cadence_for(self, period: ReturnPeriod) -> Cadence:
        if self.switches_to and self.switch_from:
            if period >= ReturnPeriod.parse(self.switch_from):
                return self.switches_to
        return self.cadence

    def files_for(self, period: ReturnPeriod) -> bool:
        """Does this supplier file a return covering ``period`` at all?"""
        if str(period) in self.non_filing_periods:
            return False
        cadence = self.cadence_for(period)
        if cadence is Cadence.MONTHLY:
            return True
        # QRMP: the quarter-end month always, other months only via IFF.
        if period.is_quarter_end:
            return True
        return period.position_in_quarter in self.iff_positions


def build_catalogue() -> list[SupplierSpec]:
    """Eight suppliers, each planted to exercise a specific code path."""
    return [
        SupplierSpec(
            gstin="29AABCS1429B1ZQ",
            trade_name="Sharma Traders Pvt Ltd",
            cadence=Cadence.MONTHLY,
            name_variants=(
                "SHARMA TRADERS P LTD",
                "M/s Sharma Traders",
                "Sharma Traders Private Limited",
            ),
            invoice_style="slash",
            note="monthly, on time; name variants and INV/2026/001 style numbers",
        ),
        SupplierSpec(
            gstin="27AACCM9910H1ZD",
            trade_name="Mehta Industries Limited",
            cadence=Cadence.MONTHLY,
            name_variants=("MEHTA INDUSTRIES LTD", "Mehta Inds. Ltd."),
            late_days=17,
            invoice_style="prefixed",
            note="monthly but chronically late; invoices surface a period late",
        ),
        SupplierSpec(
            gstin="33AAECR2233F1ZV",
            trade_name="Ravi Enterprises",
            cadence=Cadence.QUARTERLY,
            name_variants=("M/s Ravi Enterprises", "RAVI ENTERPRISES"),
            invoice_style="plain",
            note="QRMP, never uses IFF; Jul and Aug invoices surface in Sep 2B",
        ),
        SupplierSpec(
            gstin="06AAGCN7788K1ZP",
            trade_name="Nova Components LLP",
            cadence=Cadence.QUARTERLY,
            iff_positions=frozenset({1}),
            name_variants=("NOVA COMPONENTS L.L.P.",),
            invoice_style="prefixed",
            note="QRMP using IFF in month 1 only; cadence reads as ambiguous",
        ),
        SupplierSpec(
            gstin="29AAFCP5566L1ZQ",
            trade_name="Patel & Sons",
            cadence=Cadence.QUARTERLY,
            switches_to=Cadence.MONTHLY,
            switch_from="102026",
            name_variants=("PATEL AND SONS", "M/s Patel and Sons"),
            invoice_style="slash",
            note="switches QRMP to monthly from Oct 2026; ampersand in name",
        ),
        SupplierSpec(
            gstin="24AAHCG3344M1ZH",
            trade_name="Gupta Steel Co",
            cadence=Cadence.MONTHLY,
            non_filing_periods=frozenset({"082026", "092026", "102026"}),
            name_variants=("GUPTA STEEL COMPANY",),
            invoice_style="plain",
            note="stops filing Aug-Oct 2026; the headline ITC-at-risk supplier",
        ),
        SupplierSpec(
            gstin="29AAJCV1122N1Z0",
            trade_name="Verma Logistics Pvt Ltd",
            cadence=Cadence.MONTHLY,
            name_variants=("VERMA LOGISTICS P LTD",),
            emits_credit_notes=True,
            invoice_style="prefixed",
            note="issues credit notes; exercises cdnr and sign inversion",
        ),
        SupplierSpec(
            gstin="27AAKCD9988P1ZB",
            trade_name="Deshmukh Auto Parts",
            cadence=Cadence.MONTHLY,
            name_variants=("DESHMUKH AUTO PARTS PVT LTD",),
            emits_amendments=True,
            invoice_style="slash",
            note="amends invoices; exercises b2ba supersession",
        ),
    ]


# ---------------------------------------------------------------------------
# Document model
# ---------------------------------------------------------------------------


@dataclass
class TaxLine:
    rate: int
    taxable: Decimal
    igst: Decimal
    cgst: Decimal
    sgst: Decimal
    cess: Decimal


@dataclass
class Document:
    """One generated invoice, credit note or amendment."""

    supplier: SupplierSpec
    number: str
    doc_date: date
    kind: str  # "invoice" | "credit_note" | "amendment"
    lines: list[TaxLine]
    itc_eligible: bool = True
    ineligibility_reason: str | None = None
    reverse_charge: bool = False
    doc_type: str = "R"
    amends_number: str | None = None
    amends_date: date | None = None
    #: The credit note's underlying invoice, for audit in the answer key.
    relates_to: str | None = None
    #: Amendments are filed later than the document they amend, so they need a
    #: filing period of their own rather than the original's.
    override_filing_period: ReturnPeriod | None = None
    #: Emit this document's supplier block without supfildt.
    omit_filing_date: bool = False
    #: Set during surfacing; None means it never reaches a 2B.
    filing_date: date | None = None
    filing_period: ReturnPeriod | None = None
    surfaced_in: ReturnPeriod | None = None
    #: Deliberate divergences planted for the matcher to find.
    planted: tuple[str, ...] = ()

    @property
    def period(self) -> ReturnPeriod:
        return ReturnPeriod(year=self.doc_date.year, month=self.doc_date.month)

    @property
    def is_amendment(self) -> bool:
        return self.kind in ("amendment", "credit_note_amendment")

    @property
    def sign(self) -> int:
        """Credit notes reduce ITC, including when amended."""
        return -1 if self.kind in ("credit_note", "credit_note_amendment") else 1

    @property
    def taxable(self) -> Decimal:
        return _money(sum(line.taxable for line in self.lines))

    @property
    def igst(self) -> Decimal:
        return _money(sum(line.igst for line in self.lines))

    @property
    def cgst(self) -> Decimal:
        return _money(sum(line.cgst for line in self.lines))

    @property
    def sgst(self) -> Decimal:
        return _money(sum(line.sgst for line in self.lines))

    @property
    def cess(self) -> Decimal:
        return _money(sum(line.cess for line in self.lines))

    @property
    def total_tax(self) -> Decimal:
        return _money(self.igst + self.cgst + self.sgst + self.cess)

    @property
    def value(self) -> Decimal:
        return _money(self.taxable + self.total_tax)

    @property
    def key(self) -> str:
        # Two amendments of the same document share supplier, number and kind,
        # so the filing period is what tells them apart in the answer key.
        suffix = (
            f"|{self.override_filing_period}"
            if self.override_filing_period
            else ""
        )
        # Two amendments can share supplier, number, kind, date AND filing
        # period - that is the deliberate ambiguous-order case - so the value
        # is the last thing left to tell them apart in the answer key.
        return (
            f"{self.supplier.gstin}|{self.number}|{self.kind}"
            f"|{self.doc_date.isoformat()}{suffix}|{self.taxable}"
        )


def _make_lines(
    rng: random.Random, interstate: bool, rates: list[int]
) -> list[TaxLine]:
    lines: list[TaxLine] = []
    for rate in rates:
        taxable = _money(rng.randrange(4_000, 260_000) + rng.randrange(0, 100) / 100)
        tax = _money(taxable * Decimal(rate) / Decimal(100))
        if interstate:
            lines.append(
                TaxLine(rate, taxable, tax, Decimal("0.00"), Decimal("0.00"), Decimal("0.00"))
            )
        else:
            half = _money(tax / 2)
            lines.append(
                TaxLine(rate, taxable, Decimal("0.00"), half, half, Decimal("0.00"))
            )
    return lines


def _invoice_number(spec: SupplierSpec, seq: int, doc_date: date) -> str:
    if spec.invoice_style == "slash":
        return f"INV/{doc_date.year}/{seq:03d}"
    if spec.invoice_style == "prefixed":
        return f"GST-{doc_date.year}-{seq:04d}"
    return f"{seq:03d}"


# ---------------------------------------------------------------------------
# Filing and surfacing
# ---------------------------------------------------------------------------


def _filing_period(spec: SupplierSpec, period: ReturnPeriod) -> ReturnPeriod:
    """The period under which a document dated in ``period`` gets filed."""
    cadence = spec.cadence_for(period)
    if cadence is Cadence.MONTHLY:
        return period
    if period.position_in_quarter in spec.iff_positions:
        return period  # filed via IFF under its own month
    return period.quarter_end  # rolls into the quarterly return


def _filing_date(
    calendar: DueDateCalendar, spec: SupplierSpec, filing_period: ReturnPeriod
) -> date:
    cadence = spec.cadence_for(filing_period)
    form = (
        Form.GSTR1_MONTHLY
        if cadence is Cadence.MONTHLY
        else (
            Form.GSTR1_QUARTERLY
            if filing_period.is_quarter_end
            else Form.IFF
        )
    )
    due = calendar.due_date(filing_period, cadence, form=form)
    return due + timedelta(days=spec.late_days)


def _surfacing_period(
    filing_date: date, earliest: ReturnPeriod, horizon: list[ReturnPeriod]
) -> ReturnPeriod | None:
    """First 2B period whose generation run picks this filing up."""
    for candidate in horizon:
        if candidate < earliest:
            continue
        if filing_date < generation_date(candidate):
            return candidate
    return None


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------


@dataclass
class Corpus:
    documents: list[Document] = field(default_factory=list)
    periods: list[ReturnPeriod] = field(default_factory=list)
    suppliers: list[SupplierSpec] = field(default_factory=list)


def generate_documents(
    rng: random.Random, periods: list[ReturnPeriod], suppliers: list[SupplierSpec]
) -> Corpus:
    calendar = DueDateCalendar()
    documents: list[Document] = []
    counters: dict[str, int] = {s.gstin: 100 for s in suppliers}

    for period in periods:
        for spec in suppliers:
            interstate = spec.state_code != RECIPIENT_GSTIN[:2]
            for _ in range(rng.randrange(1, 4)):
                counters[spec.gstin] += 1
                seq = counters[spec.gstin]
                day = rng.randrange(1, 28)
                doc_date = date(period.year, period.month, day)
                rates = [rng.choice([5, 12, 18, 18, 28])]
                if rng.random() < 0.3:
                    rates.append(rng.choice([5, 12, 18]))

                doc = Document(
                    supplier=spec,
                    number=_invoice_number(spec, seq, doc_date),
                    doc_date=doc_date,
                    kind="invoice",
                    lines=_make_lines(rng, interstate, rates),
                )

                # A minority of documents carry no claimable ITC. The headline
                # figure must exclude these, so the fixture has to contain them.
                roll = rng.random()
                if roll < 0.06:
                    doc.itc_eligible = False
                    doc.ineligibility_reason = rng.choice(["P", "N", "O"])
                    doc.planted += ("ineligible_itc",)
                elif roll < 0.09:
                    doc.reverse_charge = True
                    doc.doc_type = "R"
                    doc.planted += ("reverse_charge",)

                documents.append(doc)

    _plant_credit_notes(rng, documents)
    _plant_amendments(rng, documents)
    _plant_orphan_amendment(documents, periods)
    _plant_unorderable_chains(documents, periods)
    _plant_duplicate_numbers(documents)

    # Resolve filing and surfacing for every document.
    for doc in documents:
        spec = doc.supplier
        # An amendment is filed under its own, later period - not the period of
        # the document it amends. Without this, supersession would never be
        # exercised across periods.
        filing_period = doc.override_filing_period or _filing_period(
            spec, doc.period
        )
        if not spec.files_for(doc.period) or str(filing_period) in spec.non_filing_periods:
            doc.planted += ("supplier_did_not_file",)
            continue
        doc.filing_period = filing_period
        doc.filing_date = _filing_date(calendar, spec, filing_period)
        doc.surfaced_in = _surfacing_period(
            doc.filing_date, doc.override_filing_period or doc.period, periods
        )
        if doc.surfaced_in is None:
            doc.planted += ("filed_beyond_horizon",)
        elif doc.surfaced_in != doc.period:
            doc.planted += ("surfaced_in_later_period",)

    return Corpus(documents=documents, periods=periods, suppliers=suppliers)


def _revise(lines: list[TaxLine], factor: str) -> list[TaxLine]:
    multiplier = Decimal(factor)
    return [
        TaxLine(
            line.rate,
            _money(line.taxable * multiplier),
            _money(line.igst * multiplier),
            _money(line.cgst * multiplier),
            _money(line.sgst * multiplier),
            _money(line.cess * multiplier),
        )
        for line in lines
    ]


def _shift(period: ReturnPeriod, months: int) -> ReturnPeriod:
    out = period
    for _ in range(months):
        out = out.next_month()
    return out


def _amendment_of(
    original: Document, kind: str, lag_months: int, factor: str, tag: str
) -> Document:
    """Build an amendment filed ``lag_months`` after the document it amends."""
    return Document(
        supplier=original.supplier,
        number=original.number,
        doc_date=original.doc_date,
        kind=kind,
        lines=_revise(original.lines, factor),
        doc_type=original.doc_type,
        amends_number=original.number,
        amends_date=original.doc_date,
        relates_to=original.relates_to,
        override_filing_period=_shift(original.period, lag_months),
        planted=(tag, "cross_period_amendment" if lag_months else tag),
    )


def _plant_credit_notes(rng: random.Random, documents: list[Document]) -> None:
    """Issue credit notes against invoices that actually exist in the fixture.

    A credit note floating free of any invoice is not a realistic test: the
    engine has to net it against the purchase it reduces.
    """
    by_supplier: dict[str, list[Document]] = {}
    for doc in documents:
        if doc.kind == "invoice" and doc.supplier.emits_credit_notes:
            by_supplier.setdefault(doc.supplier.gstin, []).append(doc)

    for invoices in by_supplier.values():
        invoices.sort(key=lambda d: d.doc_date)
        # Credit a spread of invoices, each note dated after its invoice.
        for invoice in invoices[1::3]:
            issued = invoice.doc_date + timedelta(days=rng.randrange(20, 70))
            documents.append(
                Document(
                    supplier=invoice.supplier,
                    number=f"CN-{issued.year}-{invoice.number[-3:]}",
                    doc_date=issued,
                    kind="credit_note",
                    lines=_revise(invoice.lines, "0.25"),
                    doc_type="C",
                    relates_to=invoice.number,
                    planted=("credit_note", "credit_note_against_invoice"),
                )
            )


def _plant_amendments(rng: random.Random, documents: list[Document]) -> None:
    """Plant every amendment shape the resolver has to handle."""
    invoices = [
        d for d in documents if d.supplier.emits_amendments and d.kind == "invoice"
    ]
    invoices.sort(key=lambda d: (d.doc_date, d.number))
    notes = sorted(
        (d for d in documents if d.kind == "credit_note"),
        key=lambda d: (d.doc_date, d.number),
    )
    planted: list[Document] = []

    # b2ba amending a b2b invoice, landing in a later period than the original.
    for original in invoices[2::6]:
        planted.append(
            _amendment_of(original, "amendment", 2, "1.08", "amendment")
        )
        original.planted += ("superseded_by_amendment",)

    # One invoice amended twice, to exercise chain resolution. The later
    # amendment must win, so the two lags differ.
    if invoices:
        twice = invoices[0]
        planted.append(
            _amendment_of(twice, "amendment", 1, "1.05", "amendment")
        )
        planted.append(
            _amendment_of(twice, "amendment", 4, "1.12", "amendment_final")
        )
        twice.planted += ("superseded_by_amendment", "amended_twice")

    # cdnra amending a credit note, also in a later period than the note.
    for note in notes[1::4]:
        planted.append(
            _amendment_of(
                note, "credit_note_amendment", 2, "1.10", "credit_note_amendment"
            )
        )
        note.planted += ("superseded_by_amendment",)

    documents.extend(planted)


def _plant_unorderable_chains(
    documents: list[Document], periods: list[ReturnPeriod]
) -> None:
    """Force the two states that hold documents back pending a user decision.

    These are the only states that remove rupees from the headline and set
    needs_user_resolution, so without them in the fixtures nothing exercises
    the full path from parser through conservation to the report.
    """
    spec = next(s for s in build_catalogue() if s.emits_amendments)

    def at(index: int) -> ReturnPeriod:
        return periods[min(index, len(periods) - 1)]

    def lines(taxable: str) -> list[TaxLine]:
        value = Decimal(taxable)
        half = _money(value * Decimal("0.09"))
        return [TaxLine(18, value, Decimal("0.00"), half, half, Decimal("0.00"))]

    # Same document amended twice within one filing: identical supfildt and
    # identical return period, so nothing says which came second.
    tied = f"INV/{at(5).year}/TIED-11"
    tied_date = date(at(5).year, at(5).month, 6)
    documents.append(
        Document(
            supplier=spec,
            number=tied,
            doc_date=tied_date,
            kind="invoice",
            lines=lines("70000.00"),
            planted=("tied_amendment_original",),
        )
    )
    for taxable, tag in (("74000.00", "a"), ("76000.00", "b")):
        documents.append(
            Document(
                supplier=spec,
                number=tied,
                doc_date=tied_date,
                kind="amendment",
                lines=lines(taxable),
                amends_number=tied,
                amends_date=tied_date,
                override_filing_period=at(7),
                planted=("amendment", "ambiguous_chain_order", f"tied_{tag}"),
            )
        )

    # A two-amendment chain where the later export carries no supfildt.
    undated = f"INV/{at(6).year}/UNDATED-12"
    undated_date = date(at(6).year, at(6).month, 8)
    documents.append(
        Document(
            supplier=spec,
            number=undated,
            doc_date=undated_date,
            kind="invoice",
            lines=lines("48000.00"),
            planted=("undated_chain_original",),
        )
    )
    documents.append(
        Document(
            supplier=spec,
            number=undated,
            doc_date=undated_date,
            kind="amendment",
            lines=lines("50000.00"),
            amends_number=undated,
            amends_date=undated_date,
            override_filing_period=at(8),
            planted=("amendment", "amendment_filing_date_missing"),
        )
    )
    documents.append(
        Document(
            supplier=spec,
            number=undated,
            doc_date=undated_date,
            kind="amendment",
            lines=lines("52000.00"),
            amends_number=undated,
            amends_date=undated_date,
            override_filing_period=at(10),
            omit_filing_date=True,
            planted=(
                "amendment",
                "amendment_filing_date_missing",
                "supfildt_withheld",
            ),
        )
    )


def _plant_orphan_amendment(
    documents: list[Document], periods: list[ReturnPeriod]
) -> None:
    """An amendment whose original predates every loaded period.

    The resolver must surface this as an explicit orphan state: the tax is
    real, so the document cannot be dropped, but no original exists to
    supersede and none may be invented.
    """
    spec = next(s for s in build_catalogue() if s.emits_amendments)

    def at(index: int) -> ReturnPeriod:
        """Clamp, so a short --months run still gets all three orphan kinds."""
        return periods[min(index, len(periods) - 1)]

    first = periods[0]
    original_date = date(first.year, first.month, 15)
    for _ in range(6):
        previous = original_date.replace(day=1) - timedelta(days=1)
        original_date = previous.replace(day=15)

    def lines(taxable: str) -> list[TaxLine]:
        value = Decimal(taxable)
        half = _money(value * Decimal("0.09"))
        return [TaxLine(18, value, Decimal("0.00"), half, half, Decimal("0.00"))]

    # Kind 1: the original is real but predates every loaded period.
    documents.append(
        Document(
            supplier=spec,
            number=f"INV/{original_date.year}/ORPHAN-77",
            doc_date=original_date,
            kind="amendment",
            lines=lines("64000.00"),
            amends_number=f"INV/{original_date.year}/ORPHAN-77",
            amends_date=original_date,
            override_filing_period=at(2),
            planted=(
                "amendment",
                "orphan_amendment",
                "orphan_original_outside_window",
            ),
        )
    )

    # Kind 2: the amendment names no original at all. The export simply lacks
    # the field, so there is nothing to link to and nothing to supersede.
    dangling_date = date(at(1).year, at(1).month, 9)
    documents.append(
        Document(
            supplier=spec,
            number=f"INV/{dangling_date.year}/NOREF-88",
            doc_date=dangling_date,
            kind="amendment",
            lines=lines("41000.00"),
            amends_number=None,
            amends_date=None,
            override_filing_period=at(3),
            planted=("amendment", "orphan_amendment", "orphan_missing_reference"),
        )
    )

    # Kind 3: two originals share a document number and the amendment's stated
    # original date matches neither, so which one it revises cannot be told.
    # Superseding the wrong one would destroy a real document.
    shared = f"INV/{at(4).year}/AMBIG-99"
    for offset, taxable in ((3, "52000.00"), (17, "58000.00")):
        documents.append(
            Document(
                supplier=spec,
                number=shared,
                doc_date=date(at(4).year, at(4).month, offset),
                kind="invoice",
                lines=lines(taxable),
                planted=("duplicate_number_same_supplier",),
            )
        )
    documents.append(
        Document(
            supplier=spec,
            number=shared,
            doc_date=date(at(4).year, at(4).month, 25),
            kind="amendment",
            lines=lines("60000.00"),
            amends_number=shared,
            amends_date=date(at(4).year, at(4).month, 25),
            override_filing_period=at(6),
            planted=(
                "amendment",
                "orphan_amendment",
                "orphan_unresolvable_reference",
            ),
        )
    )


def _plant_duplicate_numbers(documents: list[Document]) -> None:
    """Give two different suppliers the same invoice number.

    A matcher keyed on invoice number alone will cross-match these. It must not.
    """
    by_supplier: dict[str, list[Document]] = {}
    for doc in documents:
        if doc.kind == "invoice":
            by_supplier.setdefault(doc.supplier.gstin, []).append(doc)

    gstins = sorted(by_supplier)
    if len(gstins) < 2:
        return
    first = by_supplier[gstins[0]]
    second = by_supplier[gstins[1]]
    if not first or not second:
        return
    shared = "001"
    first[0].number = shared
    second[0].number = shared
    first[0].planted += ("duplicate_number_across_suppliers",)
    second[0].planted += ("duplicate_number_across_suppliers",)


# ---------------------------------------------------------------------------
# GSTR-2B JSON emission
# ---------------------------------------------------------------------------


def _items_block(doc: Document) -> list[dict]:
    return [
        {
            "num": index,
            "rt": line.rate,
            "txval": float(line.taxable),
            "igst": float(line.igst),
            "cgst": float(line.cgst),
            "sgst": float(line.sgst),
            "cess": float(line.cess),
        }
        for index, line in enumerate(doc.lines, start=1)
    ]


def _invoice_entry(doc: Document) -> dict:
    entry = {
        "inum": doc.number,
        "typ": doc.doc_type,
        "dt": _ddmmyyyy(doc.doc_date),
        "val": float(doc.value),
        "pos": doc.supplier.state_code,
        "rev": "Y" if doc.reverse_charge else "N",
        "itcavl": "Y" if doc.itc_eligible else "N",
        "rsn": doc.ineligibility_reason,
        "diffprcnt": 1,
        "srctyp": "e-Invoice",
        "irn": hashlib.sha256(doc.key.encode()).hexdigest(),
        "irngendate": _ddmmyyyy(doc.doc_date),
        "items": _items_block(doc),
    }
    if doc.kind == "amendment":
        # Left out entirely when the amendment carries no original reference -
        # one of the three orphan shapes the resolver has to survive.
        if doc.amends_number:
            entry["oinum"] = doc.amends_number
        if doc.amends_date:
            entry["oidt"] = _ddmmyyyy(doc.amends_date)
    return entry


def _note_entry(doc: Document) -> dict:
    entry = {
        "ntnum": doc.number,
        "typ": doc.doc_type,  # "C" credit, "D" debit
        "ntdt": _ddmmyyyy(doc.doc_date),
        "val": float(doc.value),
        "pos": doc.supplier.state_code,
        "rev": "Y" if doc.reverse_charge else "N",
        "itcavl": "Y" if doc.itc_eligible else "N",
        "rsn": doc.ineligibility_reason,
        "diffprcnt": 1,
        "srctyp": "e-Invoice",
        "irn": hashlib.sha256(doc.key.encode()).hexdigest(),
        "irngendate": _ddmmyyyy(doc.doc_date),
        "items": _items_block(doc),
    }
    if doc.kind == "credit_note_amendment":
        # Original note reference. Field names follow the documented cdnra
        # schema but are not confirmed against a real export; the parser
        # accepts several spellings and records which one it found.
        entry["ontnum"] = doc.amends_number
        entry["ontdt"] = (
            _ddmmyyyy(doc.amends_date) if doc.amends_date else None
        )
    return entry


def _section_for(doc: Document) -> str:
    return {
        "invoice": "b2b",
        "amendment": "b2ba",
        "credit_note": "cdnr",
        "credit_note_amendment": "cdnra",
    }[doc.kind]


def _itc_summary(docs: list[Document]) -> dict:
    """Computed stub, arithmetically consistent with the emitted documents."""

    def totals(subset: list[Document]) -> dict:
        return {
            "txval": float(_money(sum(d.sign * d.taxable for d in subset))),
            "iamt": float(_money(sum(d.sign * d.igst for d in subset))),
            "camt": float(_money(sum(d.sign * d.cgst for d in subset))),
            "samt": float(_money(sum(d.sign * d.sgst for d in subset))),
            "cs": float(_money(sum(d.sign * d.cess for d in subset))),
        }

    available = [d for d in docs if d.itc_eligible and not d.reverse_charge]
    blocked = [d for d in docs if not d.itc_eligible or d.reverse_charge]

    def by_section(subset: list[Document]) -> dict:
        out = {}
        for section in ("b2b", "b2ba", "cdnr", "cdnra"):
            members = [d for d in subset if _section_for(d) == section]
            out[section] = totals(members)
        return out

    return {
        "itcavail": by_section(available),
        "itcnotavail": by_section(blocked),
    }


def build_2b(period: ReturnPeriod, docs: list[Document]) -> dict:
    """Assemble one GSTR-2B export for ``period``."""
    sections: dict[str, dict[str, dict]] = {}

    for doc in docs:
        section = _section_for(doc)
        spec = doc.supplier
        header = {
            "ctin": spec.gstin,
            "trdnm": spec.trade_name,
            "supprd": str(doc.filing_period),
            ("nt" if section in ("cdnr", "cdnra") else "inv"): [],
        }
        if not doc.omit_filing_date:
            header["supfildt"] = _ddmmyyyy(doc.filing_date)
        block = sections.setdefault(section, {}).setdefault(
            (spec.gstin, doc.omit_filing_date), header
        )
        key = "nt" if section in ("cdnr", "cdnra") else "inv"
        entry = _note_entry(doc) if key == "nt" else _invoice_entry(doc)
        block[key].append(entry)

    docdata = {
        "b2b": list(sections.get("b2b", {}).values()),
        "b2ba": list(sections.get("b2ba", {}).values()),
        "cdnr": list(sections.get("cdnr", {}).values()),
        "cdnra": list(sections.get("cdnra", {}).values()),
        "isd": [],
        "impg": [],
    }

    data = {
        "rtnprd": str(period),
        "gstin": RECIPIENT_GSTIN,
        "version": "1.0",
        "gendt": _ddmmyyyy(generation_date(period)),
        "itcsumm": _itc_summary(docs),
        "docdata": docdata,
    }

    payload = json.dumps(data, sort_keys=True, separators=(",", ":"))
    return {
        SYNTHETIC_MARKER: True,
        "_disclaimer": (
            "Fabricated test data generated by "
            "tools/generate_synthetic_gstr2b.py. Not a GST portal export."
        ),
        "chksum": hashlib.sha256(payload.encode()).hexdigest(),
        "data": data,
    }


# ---------------------------------------------------------------------------
# IMS actions
# ---------------------------------------------------------------------------


def apply_ims_actions(rng: random.Random, corpus: Corpus) -> list[dict]:
    """Reject or hold a few documents in IMS, so they never reach a 2B.

    From 1 April 2026 GSTR-2B is filtered by the recipient's own IMS actions.
    A book invoice missing from 2B is therefore not proof the supplier failed
    to file: we may have rejected it ourselves. These documents create the
    (b2) bucket, while documents absent for any other reason stay in (b3)
    unless the supplier is independently known not to have filed.
    """
    # TODO(ims-deemed-acceptance): IMS treats an unactioned invoice as ACCEPTED
    # by default, so an incorrect supplier invoice flows into ITC unless it is
    # actively rejected. The reconciliation engine should eventually flag 2B
    # documents that were never explicitly actioned and that the books do not
    # corroborate - those are claimed ITC the business never agreed to. That
    # check hooks in here, once the IMS input carries per-document action
    # timestamps for the whole period rather than only the actions taken.
    protected = {"duplicate_number_same_supplier", "orphan_amendment",
                 "superseded_by_amendment", "amended_twice",
                 "credit_note_against_invoice"}
    eligible = [
        d for d in corpus.documents
        if d.surfaced_in is not None
        and d.kind == "invoice"
        and not protected.intersection(d.planted)
    ]
    rng.shuffle(eligible)

    actions: list[dict] = []
    for doc, action, remark in [
        (d, "REJECTED", "rate dispute raised with supplier")
        for d in eligible[:3]
    ] + [
        (d, "PENDING", "awaiting goods receipt confirmation")
        for d in eligible[3:5]
    ]:
        doc.surfaced_in = None
        # It no longer surfaces anywhere, so the surfacing tag would be a lie.
        doc.planted = tuple(
            tag for tag in doc.planted if tag != "surfaced_in_later_period"
        ) + (f"excluded_by_ims_{action.lower()}",)
        actions.append(
            {
                "ctin": doc.supplier.gstin,
                "doc_num": doc.number,
                "doc_dt": _ddmmyyyy(doc.doc_date),
                "doc_typ": "INV",
                "action": action,
                "action_dt": _ddmmyyyy(doc.doc_date + timedelta(days=40)),
                "remarks": remark,
            }
        )
    return actions


# ---------------------------------------------------------------------------
# Purchase register
# ---------------------------------------------------------------------------

PR_HEADERS = [
    "Sr",
    "Sup. GSTIN No",
    "Party Name",
    "Bill No.",
    "Bill Dt",
    "Basic Value",
    "IGST Amt",
    "CGST Amt",
    "SGST/UTGST Amt",
    "Cess Amt",
    "Total",
    "Narration",
]

#: The register carries two title rows, a blank, then the header on row 4, so
#: the first data row is 5. The answer key states register rows in the same
#: 1-based sheet coordinates the parser reports, so the two can be joined
#: without either side guessing the other's offset.
REGISTER_FIRST_DATA_ROW = 5


def _indian_grouped(value: Decimal) -> str:
    """Format 118000.00 as 1,18,000.00, the Indian digit grouping."""
    whole, _, frac = f"{value:.2f}".partition(".")
    negative = whole.startswith("-")
    whole = whole.lstrip("-")
    if len(whole) <= 3:
        grouped = whole
    else:
        head, tail = whole[:-3], whole[-3:]
        parts: list[str] = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        grouped = ",".join(parts + [tail])
    return ("-" if negative else "") + grouped + "." + frac


def _messy_amount(rng: random.Random, value: Decimal) -> object:
    """Amounts as a real register holds them: numbers, text, currency symbols."""
    roll = rng.random()
    if roll < 0.45:
        return float(value)
    if roll < 0.80:
        return _indian_grouped(value)
    return "Rs. " + _indian_grouped(value)


def _messy_date(rng: random.Random, day: date) -> str:
    """Dates in DD/MM, ISO, and a genuinely ambiguous MM-DD form."""
    roll = rng.random()
    if roll < 0.55:
        return day.strftime("%d/%m/%Y")
    if roll < 0.80:
        return day.strftime("%Y-%m-%d")
    if day.day <= 12:
        # Ambiguous: 07-05-2026 reads as 7 May or 5 July depending on locale.
        return day.strftime("%m-%d-%Y")
    return day.strftime("%d-%b-%Y")


def _scramble_number(number: str) -> str:
    """Reformat an invoice number the way a data-entry clerk would.

    INV/2026/001 becomes inv-2026-1: separators changed, leading zeros lost,
    case flattened. Only Tier 3 normalisation recovers this.
    """
    out = number.lower().replace("/", "-")
    parts = out.split("-")
    parts = [(p.lstrip("0") or "0") if p.isdigit() else p for p in parts]
    return "-".join(parts)


@dataclass
class RegisterRow:
    row_number: int
    values: dict
    document_key: str | None
    planted: tuple[str, ...]


def _register_values(
    rng: random.Random,
    serial: int,
    gstin: object,
    party: str,
    number: str,
    doc_date: date,
    taxable: Decimal,
    igst: Decimal,
    cgst: Decimal,
    sgst: Decimal,
    cess: Decimal,
    doc: Document,
) -> dict:
    sign = doc.sign
    total = _money((taxable + igst + cgst + sgst + cess) * sign)
    return {
        "Sr": serial,
        "Sup. GSTIN No": gstin,
        "Party Name": party,
        "Bill No.": number,
        "Bill Dt": _messy_date(rng, doc_date),
        "Basic Value": _messy_amount(rng, _money(taxable * sign)),
        "IGST Amt": _messy_amount(rng, _money(igst * sign)),
        "CGST Amt": _messy_amount(rng, _money(cgst * sign)),
        "SGST/UTGST Amt": _messy_amount(rng, _money(sgst * sign)),
        "Cess Amt": float(_money(cess * sign)),
        "Total": _messy_amount(rng, total),
        "Narration": "Credit note" if doc.kind == "credit_note" else "Purchase",
    }


def build_register(
    rng: random.Random, corpus: Corpus
) -> tuple[list[RegisterRow], list[dict]]:
    """Build the purchase register and the ground truth that explains it."""
    rows: list[RegisterRow] = []
    truth: list[dict] = []
    serial = 0

    bookable = [
        d for d in corpus.documents if d.kind in ("invoice", "credit_note")
    ]
    bookable.sort(key=lambda d: (d.doc_date, d.supplier.gstin, d.number))

    for doc in bookable:
        spec = doc.supplier
        planted = list(doc.planted)

        # A few 2B documents were simply never entered in the books.
        if doc.surfaced_in is not None and rng.random() < 0.04:
            planted.append("missing_from_books")
            truth.append(_truth_entry(doc, tuple(planted), []))
            continue

        number = doc.number
        gstin: object = spec.gstin
        party = spec.trade_name
        taxable = doc.taxable
        igst, cgst, sgst = doc.igst, doc.cgst, doc.sgst

        roll = rng.random()
        if roll < 0.18:
            number = _scramble_number(doc.number)
            planted.append("invoice_number_reformatted")
        elif roll < 0.30:
            # Rounding drift, within the default one-rupee tolerance.
            drift = Decimal(rng.choice(["-1.00", "0.60", "1.00"]))
            taxable = _money(taxable + drift)
            planted.append("amount_rounding_drift")
        elif roll < 0.38:
            # GSTIN missing or wrong, name spelled differently: Tier 4 only.
            gstin = "" if rng.random() < 0.6 else spec.gstin[:-1] + "X"
            party = rng.choice(spec.name_variants or (spec.trade_name,))
            planted.append("gstin_absent_or_wrong")
        elif roll < 0.44:
            # A real tax mismatch, well beyond any rounding tolerance.
            if cgst:
                cgst = _money(cgst + Decimal("500.00"))
            if igst:
                igst = _money(igst + Decimal("500.00"))
            planted.append("tax_amount_mismatch")

        if rng.random() < 0.25 and spec.name_variants:
            party = rng.choice(spec.name_variants)
            planted.append("supplier_name_variant")

        # Some invoices are booked one row per tax rate, some as a single row.
        row_numbers: list[int] = []
        if len(doc.lines) > 1 and rng.random() < 0.5:
            planted.append("split_across_rows")
            spread = (taxable - doc.taxable) / len(doc.lines)
            for line in doc.lines:
                serial += 1
                rows.append(
                    RegisterRow(
                        row_number=serial,
                        values=_register_values(
                            rng, serial, gstin, party, number, doc.doc_date,
                            _money(line.taxable + spread),
                            line.igst, line.cgst, line.sgst, line.cess, doc,
                        ),
                        document_key=doc.key,
                        planted=tuple(planted),
                    )
                )
                row_numbers.append(serial)
        else:
            serial += 1
            rows.append(
                RegisterRow(
                    row_number=serial,
                    values=_register_values(
                        rng, serial, gstin, party, number, doc.doc_date,
                        taxable, igst, cgst, sgst, doc.cess, doc,
                    ),
                    document_key=doc.key,
                    planted=tuple(planted),
                )
            )
            row_numbers.append(serial)

        truth.append(_truth_entry(doc, tuple(planted), row_numbers))

    # Amendments are never booked - the business recorded the original invoice
    # and the supplier later revised it. They still reach a 2B, so they must
    # appear in the answer key or a conservation check against it is hollow.
    for doc in corpus.documents:
        if doc.is_amendment:
            truth.append(_truth_entry(doc, doc.planted, []))

    return rows, truth


# ---------------------------------------------------------------------------
# Ground truth
# ---------------------------------------------------------------------------


def _expected_category(doc: Document, planted: set[str], booked: bool) -> str:
    if doc.is_amendment:
        if "orphan_amendment" in planted:
            return "orphan_amendment"
        if "ambiguous_chain_order" in planted:
            return "anomaly__ambiguous_chain_order"
        if "amendment_filing_date_missing" in planted:
            return "anomaly__amendment_filing_date_missing"
        # Supersedes its original; counted once, on the revised figures.
        return "amendment_supersedes_original"
    if "missing_from_books" in planted:
        return "in_2b_not_in_books"
    if "tied_amendment_original" in planted:
        return "anomaly__ambiguous_chain_order"
    if "undated_chain_original" in planted:
        return "anomaly__amendment_filing_date_missing"
    if "superseded_by_amendment" in planted:
        return "superseded"
    if not booked:
        return "not_booked"
    if doc.surfaced_in is None:
        if "excluded_by_ims_rejected" in planted:
            return "in_books_not_in_2b__excluded_by_ims_rejected"
        if "excluded_by_ims_pending" in planted:
            return "in_books_not_in_2b__excluded_by_ims_pending"
        if "supplier_did_not_file" in planted:
            return "in_books_not_in_2b__supplier_not_filed"
        # Honest third state: nothing in the data distinguishes a supplier who
        # did not file from an invoice we filtered out ourselves.
        return "in_books_not_in_2b__cannot_distinguish"
    if "tax_amount_mismatch" in planted:
        return "matched_tax_mismatch"
    return "matched"


def _expected_tier(doc: Document, planted: set[str]) -> str:
    if doc.is_amendment:
        return "amendment_resolved_before_matching"
    if doc.surfaced_in is None or "missing_from_books" in planted:
        return "unmatched"
    if "gstin_absent_or_wrong" in planted:
        return "tier5_supplier_entity"
    if "invoice_number_reformatted" in planted:
        return "tier3_fuzzy_invoice_number"
    if "amount_rounding_drift" in planted:
        return "tier2_tolerant"
    return "tier1_exact"


def _truth_entry(
    doc: Document, planted: tuple[str, ...], row_numbers: list[int]
) -> dict:
    tags = set(planted)
    return {
        "document_key": doc.key,
        "supplier_gstin": doc.supplier.gstin,
        "supplier_trade_name": doc.supplier.trade_name,
        "document_number": doc.number,
        "document_date": _ddmmyyyy(doc.doc_date),
        "kind": doc.kind,
        "sign": doc.sign,
        "relates_to_document": doc.relates_to,
        "amends_document_number": doc.amends_number,
        "amends_document_date": (
            _ddmmyyyy(doc.amends_date) if doc.amends_date else None
        ),
        "taxable_value": float(doc.taxable),
        "total_tax": float(doc.total_tax),
        "itc_eligible": doc.itc_eligible,
        "ineligibility_reason": doc.ineligibility_reason,
        "reverse_charge": doc.reverse_charge,
        "invoice_period": str(doc.period),
        "surfaced_in_2b_period": str(doc.surfaced_in) if doc.surfaced_in else None,
        "supplier_filing_date": (
            _ddmmyyyy(doc.filing_date) if doc.filing_date else None
        ),
        "register_row_numbers": row_numbers,
        "register_excel_rows": [
            REGISTER_FIRST_DATA_ROW + n - 1 for n in row_numbers
        ],
        "planted": sorted(tags),
        "expected_category": _expected_category(doc, tags, bool(row_numbers)),
        "expected_match_tier": _expected_tier(doc, tags),
    }


# ---------------------------------------------------------------------------
# Excel emission
# ---------------------------------------------------------------------------


def write_register_xlsx(path: Path, rows: list[RegisterRow]) -> None:
    """Write the register with the mess a real one carries.

    Three rows of title block before the header, amounts held as text, a
    trailing TOTAL row and sign-off lines below the data. A parser that assumes
    row 1 is the header, or that a column is numeric, will fail here.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font

    book = Workbook()
    sheet = book.active
    sheet.title = "Purchase Register"
    width = len(PR_HEADERS)

    sheet.append([RECIPIENT_NAME] + [None] * (width - 1))
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=width)
    sheet.cell(row=1, column=1).font = Font(bold=True, size=14)
    sheet.cell(row=1, column=1).alignment = Alignment(horizontal="center")

    sheet.append(["Purchase Register - FY 2026-27 (SYNTHETIC TEST DATA)"])
    sheet.merge_cells(start_row=2, start_column=1, end_row=2, end_column=width)
    sheet.cell(row=2, column=1).alignment = Alignment(horizontal="center")

    sheet.append([])
    sheet.append(PR_HEADERS)
    for cell in sheet[4]:
        cell.font = Font(bold=True)

    # The answer key states sheet rows, so the layout above and the constant
    # must never drift apart.
    assert sheet.max_row + 1 == REGISTER_FIRST_DATA_ROW, (
        f"title block is {sheet.max_row} rows, so data starts at "
        f"{sheet.max_row + 1}, not REGISTER_FIRST_DATA_ROW="
        f"{REGISTER_FIRST_DATA_ROW}"
    )
    for row in rows:
        sheet.append([row.values[header] for header in PR_HEADERS])

    sheet.append([])
    total_row = ["", "", "", "", "TOTAL"]
    total_row += [""] * (width - len(total_row))
    sheet.append(total_row)
    sheet.append([])
    sheet.append(["Prepared by: R. Kulkarni"])
    sheet.append(["Checked by: ______________"])
    sheet.append(["*** SYNTHETIC DATA - NOT A REAL PURCHASE REGISTER ***"])

    for index, header in enumerate(PR_HEADERS, start=1):
        sheet.column_dimensions[
            sheet.cell(row=4, column=index).column_letter
        ].width = max(12, len(header) + 3)

    book.save(path)


# ---------------------------------------------------------------------------
# Fixture README
# ---------------------------------------------------------------------------


def _readme(corpus: Corpus, seed: int, truth: list[dict]) -> str:
    lines = [
        "# Synthetic GSTR-2B and purchase register fixtures",
        "",
        "**These files are fabricated. They are not real GST portal exports,",
        "and no real business, GSTIN or invoice is represented here.**",
        "",
        "Every file is prefixed `synthetic_` and every JSON carries a top-level",
        '`"_synthetic": true` marker. Do not remove either. Nothing in this',
        "repository should present these as genuine filings.",
        "",
        f"Regenerate with: `python tools/generate_synthetic_gstr2b.py --seed {seed}`",
        "",
        "Output is deterministic for a given seed.",
        "",
        "## Files",
        "",
        "| File | Contents |",
        "| --- | --- |",
        "| `synthetic_gstr2b_<MMYYYY>.json` | One GSTR-2B export per return period |",
        "| `synthetic_purchase_register.xlsx` | The matching purchase register |",
        "| `synthetic_ims_actions.json` | Recipient IMS accept/reject/pending actions |",
        "| `synthetic_ground_truth.json` | Answer key: expected category and tier per document |",
        "",
        "## Provisional field names",
        "",
        "The `b2b` shape is confirmed. `cdnr` uses `nt[]` with `ntnum`/`ntdt`",
        "and `typ` of C or D; `b2ba` carries `oinum`/`oidt`. Both follow the",
        "documented 2B schema but have not been checked against a real export.",
        "Verify before trusting the parser against portal data.",
        "",
        "The IMS action file is modelled as a **separate input**, since it is",
        "not confirmed whether GSTR-2B embeds the recipient's action inline.",
        "The parser should tolerate an inline field appearing later.",
        "",
        "## Suppliers",
        "",
        "| GSTIN | Trade name | Behaviour |",
        "| --- | --- | --- |",
    ]
    for spec in corpus.suppliers:
        lines.append(f"| `{spec.gstin}` | {spec.trade_name} | {spec.note} |")

    counts: dict[str, int] = {}
    for entry in truth:
        counts[entry["expected_category"]] = (
            counts.get(entry["expected_category"], 0) + 1
        )
        for tag in entry["planted"]:
            counts[f"planted:{tag}"] = counts.get(f"planted:{tag}", 0) + 1

    lines += [
        "",
        "## Planted cases in this generation",
        "",
        "| Case | Count |",
        "| --- | --- |",
    ]
    for key in sorted(counts):
        lines.append(f"| `{key}` | {counts[key]} |")

    lines += [
        "",
        "## Amendment semantics",
        "",
        "`b2ba` and `cdnra` records **supersede** the document they name; they",
        "are not additional documents. Matching one alongside its original",
        "double-counts the purchase and overstates ITC.",
        "",
        "The fixtures contain, deliberately:",
        "",
        "- amendments landing in a **later** period than the original, for both",
        "  `b2ba` (invoices) and `cdnra` (credit notes), so supersession has to",
        "  work across periods rather than within one file;",
        "- one invoice **amended twice**, so chain resolution has to pick the",
        "  latest by filing date rather than the first or last one seen;",
        "- one **orphan amendment** whose original is dated six months before",
        "  the first loaded period. It must surface as an explicit orphan state:",
        "  the tax is real so it cannot be dropped, and no original may be",
        "  invented for it.",
        "",
        "Credit notes carry `sign: -1` in the answer key and **reduce** ITC.",
        "An amended credit note keeps that sign.",
        "",
        "## Cross-period surfacing",
        "",
        "GSTR-2B for period P is generated on the 14th of P+1. A supplier who",
        "files late, or a QRMP filer whose month 1 and 2 invoices roll into the",
        "quarterly return, therefore has invoices surface in a **later** 2B than",
        "the invoice date. Documents tagged `surfaced_in_later_period` are",
        "correct matches, not mismatches. A single-period reconciliation would",
        "report every one of them as ITC at risk.",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _period_range(start: str, months: int) -> list[ReturnPeriod]:
    period = ReturnPeriod.parse(start)
    out = []
    for _ in range(months):
        out.append(period)
        period = period.next_month()
    return out


def generate(seed: int, out_dir: Path, start: str, months: int) -> dict:
    rng = random.Random(seed)
    periods = _period_range(start, months)
    suppliers = build_catalogue()

    corpus = generate_documents(rng, periods, suppliers)
    ims_actions = apply_ims_actions(rng, corpus)
    rows, truth = build_register(rng, corpus)

    out_dir.mkdir(parents=True, exist_ok=True)
    gstr2b_dir = out_dir / "gstr2b"
    register_dir = out_dir / "registers"
    gstr2b_dir.mkdir(parents=True, exist_ok=True)
    register_dir.mkdir(parents=True, exist_ok=True)

    written: list[str] = []
    for period in periods:
        docs = [d for d in corpus.documents if d.surfaced_in == period]
        payload = build_2b(period, docs)
        path = gstr2b_dir / f"{FILE_PREFIX}gstr2b_{period}.json"
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        written.append(path.name)

    register_path = register_dir / f"{FILE_PREFIX}purchase_register.xlsx"
    write_register_xlsx(register_path, rows)

    ims_path = out_dir / f"{FILE_PREFIX}ims_actions.json"
    ims_path.write_text(
        json.dumps(
            {
                SYNTHETIC_MARKER: True,
                "gstin": RECIPIENT_GSTIN,
                "actions": ims_actions,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    truth_path = out_dir / f"{FILE_PREFIX}ground_truth.json"
    truth_path.write_text(
        json.dumps(
            {
                SYNTHETIC_MARKER: True,
                "seed": seed,
                "recipient_gstin": RECIPIENT_GSTIN,
                "periods": [str(p) for p in periods],
                "documents": truth,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    (out_dir / "README.md").write_text(
        _readme(corpus, seed, truth), encoding="utf-8"
    )

    surfaced = sum(1 for d in corpus.documents if d.surfaced_in is not None)
    return {
        "documents": len(corpus.documents),
        "surfaced_in_a_2b": surfaced,
        "register_rows": len(rows),
        "ground_truth_entries": len(truth),
        "gstr2b_files": written,
        "ims_actions": len(ims_actions),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate synthetic GSTR-2B and purchase register fixtures."
    )
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "tests" / "fixtures",
    )
    parser.add_argument("--start", default="042026", help="first period, MMYYYY")
    parser.add_argument("--months", type=int, default=12)
    args = parser.parse_args()

    summary = generate(args.seed, args.out, args.start, args.months)

    print(f"Wrote synthetic fixtures to {args.out}")
    for key, value in summary.items():
        if key == "gstr2b_files":
            print(f"  {key:22} {len(value)} files")
        else:
            print(f"  {key:22} {value}")


if __name__ == "__main__":
    main()
