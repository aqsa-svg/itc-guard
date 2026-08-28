"""Rank suppliers by the credit at risk with them.

One supplier must appear once. A register that records the same business under
a correct GSTIN on some rows, a mistyped one on others and a blank on the rest
would otherwise produce three entries, each holding a third of the money - so
the list is ordered wrong, and the biggest problem does not appear at the top.

Grouping happens in two passes.

The first keys on PAN, which survives a mistyped check digit and covers a
supplier registered in several states. Rows with no usable GSTIN at all fall
back to their normalised trade name.

The second pass folds those name-keyed groups into a PAN group that used the
same name. This is where the blank-GSTIN rows rejoin the supplier they belong
to. It is done only when exactly one PAN group answers to that name: if two
different PANs trade under one name, merging would attribute one business's
credit to another, so the groups stay apart and say so.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from ..analytics.identity import fold_name_groups, supplier_identity
from ..matching.engine import ExceptionCategory, ExceptionRow
from ..normalize.identifiers import normalise_supplier_name, read_gstin

ZERO = Decimal("0.00")


@dataclass
class SupplierAction:
    """One supplier, everything at risk with them, and what to do."""

    identity: str
    name: str
    amount: Decimal = ZERO
    document_count: int = 0
    categories: set = field(default_factory=set)
    gstins: set = field(default_factory=set)
    invalid_gstins: set = field(default_factory=set)
    name_cores: set = field(default_factory=set)
    rows: list = field(default_factory=list)
    #: Set when a name matched more than one PAN, so the fold was declined.
    merge_declined: str = ""

    @property
    def is_certain(self) -> bool:
        """False when any row might be the recipient's own IMS exclusion."""
        return all(
            c is not ExceptionCategory.MISSING_IN_2B_CANNOT_DISTINGUISH
            for c in self.categories
        )

    @property
    def qualifier(self) -> str:
        if self.merge_declined:
            return self.merge_declined
        if not self.is_certain:
            return "check IMS first - may be your own rejection"
        return ""

    def identifiers(self) -> str:
        parts = sorted(self.gstins)
        parts += [f"{g} (not valid)" for g in sorted(self.invalid_gstins)]
        if not parts:
            return "no valid GSTIN in the register"
        return ", ".join(parts)

    def absorb(self, other: "SupplierAction") -> None:
        self.amount += other.amount
        self.document_count += other.document_count
        self.categories |= other.categories
        self.gstins |= other.gstins
        self.invalid_gstins |= other.invalid_gstins
        self.name_cores |= other.name_cores
        self.rows.extend(other.rows)


def rank_suppliers(exceptions: "list[ExceptionRow]") -> "list[SupplierAction]":
    """Group at-risk rows by supplier and rank by rupees."""
    groups: dict[str, SupplierAction] = {}
    keyed_by_pan: set[str] = set()

    for row in exceptions:
        if not row.category.is_itc_at_risk:
            continue
        doc = row.document
        gstin = read_gstin(doc.supplier_gstin)
        core = normalise_supplier_name(doc.supplier_name).core
        identity, is_pan = supplier_identity(doc)

        group = groups.get(identity)
        if group is None:
            group = SupplierAction(identity=identity, name=doc.supplier_name or identity)
            groups[identity] = group
            if is_pan:
                keyed_by_pan.add(identity)

        group.amount += row.itc_at_risk
        group.document_count += 1
        group.categories.add(row.category)
        group.rows.append(row)
        if core:
            group.name_cores.add(core)
        if gstin.is_usable:
            group.gstins.add(gstin.normalised)
            # Prefer the name that arrived alongside a GSTIN that validates.
            if doc.supplier_name:
                group.name = doc.supplier_name
        elif doc.supplier_gstin:
            group.invalid_gstins.add(gstin.normalised or doc.supplier_gstin)

    fold_name_groups(groups, keyed_by_pan)

    return sorted(groups.values(), key=lambda g: (-g.amount, g.name))
