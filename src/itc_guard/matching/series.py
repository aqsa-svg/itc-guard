"""Learning a supplier's invoice-numbering series from their own filings.

A business writes `3337` in its purchase register. The supplier filed that same
invoice as `GT/CR/3337`. Nothing about those two strings is 82% similar, so
fuzzy matching refuses them - correctly, because on similarity alone `3337` is
no closer to `GT/CR/3337` than to `GT/CR/3338`, which is a different invoice.

What makes the pairing safe is not similarity but *context*. Look at everything
this one supplier filed - `GT/CR/3337`, `GT/CR/3497`, `GT/CR/3592` - and the
shape is obvious: a fixed prefix they put on every invoice, and a number that
changes. Once the prefix is known, `3337` is not a fuzzy match for the core, it
is an exact one.

Three rules keep that from becoming a licence to guess.

**A series is learned per supplier and used only there.** Cores are never
compared across suppliers. Two businesses both numbering from 1 would otherwise
match each other's invoices, which is the worst failure this tool can produce.

**One document is not a series.** Nor is a set whose numbers vary in more than
one place, because then there is no way to say which part is the core. Both
decline rather than guess.

**A core match is never sufficient on its own.** The caller must corroborate
with the amount. `1` matching the core of `A0000001` means nothing without it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..models import CanonicalDoc
from ..normalize.identifiers import normalise_invoice_number, read_gstin

#: Alternating runs of digits and non-digits: 'GT/CR/3337' -> ['GT/CR/', '3337'].
_SEGMENTS = re.compile(r"\d+|\D+")

#: Below this many documents there is no series to speak of. Two is the least
#: that can show a part varying against a part that does not.
MIN_DOCUMENTS = 2

#: Documents needed before a series counts as fully established. Confidence
#: climbs to the tier ceiling across this range.
WELL_ESTABLISHED = 6


def segments(number: str) -> "tuple[str, ...]":
    return tuple(_SEGMENTS.findall(number.strip()))


@dataclass(frozen=True)
class NumberSeries:
    """One supplier's numbering pattern, learned from what they filed."""

    supplier: str
    prefix: str
    suffix: str
    documents: int
    #: Normalised core -> the document number it was taken from.
    cores: dict

    @property
    def strength(self) -> float:
        """0 when barely a series, 1 when thoroughly established."""
        span = WELL_ESTABLISHED - MIN_DOCUMENTS
        return min(1.0, max(0.0, (self.documents - MIN_DOCUMENTS) / span))

    def describe(self) -> str:
        affix = f"{self.prefix!r}" if self.prefix else f"suffix {self.suffix!r}"
        return (
            f"supplier's series prefix {affix} learned from "
            f"{self.documents} documents"
        )

    def core_of(self, number: str) -> str | None:
        """The core this number would have, if it fits the series."""
        text = number.strip()
        if not text.startswith(self.prefix) or not text.endswith(self.suffix):
            return None
        inner = text[len(self.prefix) : len(text) - len(self.suffix) or None]
        return normalise_invoice_number(inner).normalised or None

    def matches(self, bare_number: str) -> "tuple[str, str] | None":
        """Does a bare register number equal one of this series' cores?

        Returns the normalised core and the full document number it belongs
        to, or None. The comparison is exact after normalisation - a series
        removes the need to guess, it does not licence a fuzzy match.
        """
        normalised = normalise_invoice_number(bare_number).normalised
        if not normalised:
            return None
        full = self.cores.get(normalised)
        return (normalised, full) if full else None


def supplier_key(doc: CanonicalDoc) -> str:
    """The identity a series is scoped to. Never a name, never a PAN.

    A PAN covers several registrations, and two registrations of one business
    may number independently. The GSTIN as written is the narrowest identity
    available, which is the right one here.
    """
    return read_gstin(doc.supplier_gstin).normalised or doc.supplier_gstin.upper()


def learn_series(documents: "list[CanonicalDoc]") -> "dict[str, NumberSeries]":
    """Learn one series per supplier from the documents they filed."""
    by_supplier: dict[str, list[CanonicalDoc]] = {}
    for doc in documents:
        if doc.document_number:
            by_supplier.setdefault(supplier_key(doc), []).append(doc)

    learned: dict[str, NumberSeries] = {}
    for supplier, docs in by_supplier.items():
        series = _learn_one(supplier, docs)
        if series is not None:
            learned[supplier] = series
    return learned


def _learn_one(
    supplier: str, documents: "list[CanonicalDoc]"
) -> NumberSeries | None:
    numbers = sorted({d.document_number.strip() for d in documents if d.document_number})
    if len(numbers) < MIN_DOCUMENTS:
        return None

    shapes = {segments(n) for n in numbers}
    lengths = {len(shape) for shape in shapes}
    if len(lengths) != 1:
        # The supplier's numbers are not all built the same way, so there is
        # no single position that means "the invoice number".
        return None
    width = lengths.pop()
    if width < 2:
        # A bare number with no affix. Tier 1 already matches those, and
        # stripping nothing from nothing would let any number match any other.
        return None

    columns = [segments(n) for n in numbers]
    varying = [
        index
        for index in range(width)
        if len({column[index] for column in columns}) > 1
    ]
    if len(varying) != 1:
        # Nothing varies (one repeated number), or several parts vary and the
        # core is ambiguous. Either way, decline.
        return None

    position = varying[0]
    if not all(column[position].isdigit() for column in columns):
        return None

    prefix = "".join(columns[0][:position])
    suffix = "".join(columns[0][position + 1 :])
    if not prefix and not suffix:
        return None

    cores: dict[str, str] = {}
    for number, column in zip(numbers, columns):
        core = normalise_invoice_number(column[position]).normalised
        if not core:
            continue
        # A core that two documents share cannot identify either of them.
        if core in cores and cores[core] != number:
            cores[core] = ""
        else:
            cores.setdefault(core, number)
    cores = {core: full for core, full in cores.items() if full}
    if not cores:
        return None

    return NumberSeries(
        supplier=supplier,
        prefix=prefix,
        suffix=suffix,
        documents=len(numbers),
        cores=cores,
    )
