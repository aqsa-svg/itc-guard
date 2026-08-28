"""Deciding when two rows describe the same supplier.

A register records one business several ways: the correct GSTIN on most rows, a
mistyped one where somebody fat-fingered a character, a blank where nobody had
it to hand, and the trade name spelled three different ways. Treating those as
separate suppliers splits the money between them, so the biggest problem stops
looking like the biggest problem.

Two passes.

**PAN.** The first ten characters of a GSTIN identify the business itself. It
survives a wrong check digit and it is shared by every state registration the
business holds, so it is the strongest handle available.

**Name.** Rows with no usable GSTIN at all are folded into a PAN group that
used the same normalised trade name. Only when exactly one PAN answers to that
name: if two businesses trade under one name, merging would move one's credit
onto the other, so the groups stay apart and say why.

Every surface that groups suppliers - the action list, the supplier analytics,
the Excel export - uses this, so a supplier cannot be one entity in one view
and two in another.
"""

from __future__ import annotations

from typing import Protocol

from ..models import CanonicalDoc
from ..normalize.identifiers import normalise_supplier_name, read_gstin


def supplier_identity(doc: CanonicalDoc) -> "tuple[str, bool]":
    """The supplier's grouping key, and whether it came from a PAN."""
    reading = read_gstin(doc.supplier_gstin)
    if reading.pan:
        return reading.pan, True
    core = normalise_supplier_name(doc.supplier_name).core
    return core or doc.supplier_gstin.upper() or "unidentified", False


class Groupable(Protocol):
    """What a group must offer for the second pass to fold it."""

    name_cores: set
    merge_declined: str

    def absorb(self, other: "Groupable") -> None: ...


def fold_name_groups(groups: "dict[str, Groupable]", keyed_by_pan: "set[str]") -> None:
    """Rejoin name-keyed groups to the PAN group naming the same business.

    Mutates ``groups`` in place: a folded group is absorbed and removed, and a
    group whose name matches several PANs is left alone with the reason set.
    """
    by_core: dict[str, set[str]] = {}
    for identity in keyed_by_pan:
        for core in groups[identity].name_cores:
            by_core.setdefault(core, set()).add(identity)

    for identity in [k for k in groups if k not in keyed_by_pan]:
        group = groups[identity]
        candidates = {
            pan for core in group.name_cores for pan in by_core.get(core, ())
        }
        if len(candidates) == 1:
            groups[candidates.pop()].absorb(group)
            del groups[identity]
        elif len(candidates) > 1:
            group.merge_declined = (
                f"{len(candidates)} different PANs trade under this name, so "
                "these rows were not merged into any of them"
            )
