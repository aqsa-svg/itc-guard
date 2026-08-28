"""Normalisers for the things two parties spell differently.

The portal has the supplier's version of an invoice number and trade name; the
purchase register has whatever the person doing data entry typed. Tier 3 and
Tier 4 matching live or die on absorbing that difference without absorbing so
much that two genuinely different documents collide.

Every normaliser here returns the normalised value *and* what it did, so a
match reason can say "matched after stripping the INV prefix and leading
zeros" rather than presenting a bare similarity score.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# -- GSTIN ----------------------------------------------------------------

_GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][0-9A-Z]Z[0-9A-Z]$")
_GSTIN_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

STATE_CODES = {
    "01": "Jammu and Kashmir", "02": "Himachal Pradesh", "03": "Punjab",
    "04": "Chandigarh", "05": "Uttarakhand", "06": "Haryana", "07": "Delhi",
    "08": "Rajasthan", "09": "Uttar Pradesh", "10": "Bihar", "11": "Sikkim",
    "12": "Arunachal Pradesh", "13": "Nagaland", "14": "Manipur",
    "15": "Mizoram", "16": "Tripura", "17": "Meghalaya", "18": "Assam",
    "19": "West Bengal", "20": "Jharkhand", "21": "Odisha",
    "22": "Chhattisgarh", "23": "Madhya Pradesh", "24": "Gujarat",
    "26": "Dadra and Nagar Haveli and Daman and Diu", "27": "Maharashtra",
    "29": "Karnataka", "30": "Goa", "31": "Lakshadweep", "32": "Kerala",
    "33": "Tamil Nadu", "34": "Puducherry", "35": "Andaman and Nicobar",
    "36": "Telangana", "37": "Andhra Pradesh", "38": "Ladakh",
}


@dataclass(frozen=True)
class GstinReading:
    raw: str
    normalised: str
    is_well_formed: bool
    checksum_valid: bool
    state_code: str = ""
    state_name: str = ""
    pan: str = ""
    note: str = ""

    @property
    def is_usable(self) -> bool:
        """Well-formed and passing its own check digit."""
        return self.is_well_formed and self.checksum_valid


def _gstin_check_digit(first_fourteen: str) -> str:
    total = 0
    for index, char in enumerate(first_fourteen):
        value = _GSTIN_ALPHABET.index(char)
        product = value * (2 if index % 2 else 1)
        total += product // 36 + product % 36
    return _GSTIN_ALPHABET[(36 - total % 36) % 36]


def read_gstin(raw: str | None) -> GstinReading:
    """Validate a GSTIN without ever correcting it.

    A GSTIN carries its own check digit, so a typo is detectable. It is never
    repaired: a silently corrected GSTIN would attach an invoice to a supplier
    who never issued it. Invalid ones fall through to Tier 4 name matching.
    """
    text = re.sub(r"[\s-]", "", str(raw or "")).upper()
    if not text:
        return GstinReading(
            raw=str(raw or ""),
            normalised="",
            is_well_formed=False,
            checksum_valid=False,
            note="no GSTIN recorded",
        )

    if not _GSTIN_RE.match(text):
        return GstinReading(
            raw=str(raw or ""),
            normalised=text,
            is_well_formed=False,
            checksum_valid=False,
            note=(
                f"{text!r} does not fit the 15-character GSTIN pattern "
                "(2 state digits, 10-character PAN, entity code, Z, check digit)"
            ),
        )

    expected = _gstin_check_digit(text[:14])
    valid = expected == text[14]
    state = text[:2]
    return GstinReading(
        raw=str(raw or ""),
        normalised=text,
        is_well_formed=True,
        checksum_valid=valid,
        state_code=state,
        state_name=STATE_CODES.get(state, "unknown state code"),
        pan=text[2:12],
        note=(
            f"valid GSTIN for {STATE_CODES.get(state, 'unknown state')}"
            if valid
            else (
                f"check digit is {text[14]!r} but should be {expected!r}; the "
                "GSTIN is mistyped. Not corrected - matching falls back to the "
                "supplier name"
            )
        ),
    )


# -- invoice numbers ------------------------------------------------------

_DOC_PREFIXES = (
    "INVOICE", "INVNO", "INV", "BILLNO", "BILL", "GSTINV", "GST", "TAXINV",
    "TI", "NO", "SL", "SRNO",
)
_SEPARATORS = re.compile(r"[\s/\\\-_.,:#()\[\]]+")
_NON_ALNUM = re.compile(r"[^A-Z0-9]")


@dataclass(frozen=True)
class InvoiceNumberReading:
    raw: str
    #: Case and separators removed, prefixes stripped, leading zeros dropped.
    normalised: str
    #: Digits only, the last resort comparison.
    digits: str
    steps: tuple[str, ...] = ()

    def describe_steps(self) -> str:
        return ", ".join(self.steps) if self.steps else "no changes needed"


def normalise_invoice_number(raw: str | None) -> InvoiceNumberReading:
    """Reduce an invoice number to a comparable core.

    ``INV/2026/001`` and ``inv-2026-1`` both reduce to ``20261``. The steps
    taken are recorded so a match can explain itself instead of quoting a
    similarity score with no account of how it was reached.
    """
    text = str(raw or "").strip()
    if not text:
        return InvoiceNumberReading(raw="", normalised="", digits="")

    steps: list[str] = []
    upper = text.upper()
    if upper != text:
        steps.append("upper-cased")

    # Split on separators FIRST. Stripping leading zeros after joining would
    # lose the segment boundaries, so INV/2026/001 and inv-2026-1 would reduce
    # to 2026001 and 20261 and never match.
    segments = [s for s in _SEPARATORS.split(upper) if s]
    if len(segments) > 1:
        steps.append("split on separators")
    segments = [_NON_ALNUM.sub("", s) for s in segments]
    segments = [s for s in segments if s]

    dropped: list[str] = []
    while len(segments) > 1 and segments[0] in _DOC_PREFIXES:
        dropped.append(segments.pop(0))
    if dropped:
        steps.append(f"dropped prefix {'/'.join(dropped)}")

    # A prefix glued to the number, as in INV2026001.
    if segments and segments[0] not in _DOC_PREFIXES:
        for prefix in _DOC_PREFIXES:
            head = segments[0]
            if head.startswith(prefix) and len(head) > len(prefix):
                remainder = head[len(prefix):]
                if any(char.isdigit() for char in remainder):
                    segments[0] = remainder
                    steps.append(f"stripped {prefix} prefix")
                    break

    stripped: list[str] = []
    for segment in segments:
        trimmed = segment.lstrip("0") or "0" if segment.isdigit() else segment
        if trimmed != segment:
            stripped.append(segment)
        segments[segments.index(segment)] = trimmed
    if stripped:
        steps.append("dropped leading zeros")

    working = "".join(segments)
    return InvoiceNumberReading(
        raw=text,
        normalised=working,
        digits=re.sub(r"\D", "", working),
        steps=tuple(steps),
    )


# -- supplier names -------------------------------------------------------

#: Indian business-name conventions, longest first so PRIVATE LIMITED is
#: collapsed before PRIVATE and LIMITED are considered separately.
_NAME_FORMS: tuple[tuple[str, str], ...] = (
    ("PRIVATE LIMITED", "PVTLTD"),
    ("PVT LIMITED", "PVTLTD"),
    ("PRIVATE LTD", "PVTLTD"),
    ("P LIMITED", "PVTLTD"),
    ("PVT LTD", "PVTLTD"),
    ("P LTD", "PVTLTD"),
    ("PRIVATE", "PVT"),
    ("LIMITED", "LTD"),
    ("LLP", "LLP"),
    ("COMPANY", "CO"),
    ("CORPORATION", "CORP"),
    ("INDUSTRIES", "INDS"),
    ("ENTERPRISES", "ENTP"),
    ("ENTERPRISE", "ENTP"),
    ("TRADERS", "TRDR"),
    ("TRADING", "TRDR"),
    ("AND", "&"),
)

#: Honorifics and address noise that carry no identity.
_NAME_NOISE = (
    "M/S", "MS.", "MESSRS", "SHRI", "SHREE", "SRI", "SMT", "THE",
)

_NAME_PUNCT = re.compile(r"[.,'\"`()\[\]{}]+")
_NAME_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class SupplierNameReading:
    raw: str
    normalised: str
    #: Legal-form suffix removed, for comparing the distinctive part alone.
    core: str
    legal_form: str = ""
    steps: tuple[str, ...] = ()

    def describe_steps(self) -> str:
        return ", ".join(self.steps) if self.steps else "no changes needed"


def normalise_supplier_name(raw: str | None) -> SupplierNameReading:
    """Fold Indian business-name conventions to a comparable form.

    "Sharma Traders Pvt Ltd", "SHARMA TRADERS P LTD" and "M/s Sharma Traders"
    all reduce to the same core. The legal form is separated from the
    distinctive part, because "Sharma Traders" and "Sharma Industries" differ in
    the part that identifies the business, while "Pvt Ltd" against "Private
    Limited" does not.
    """
    text = str(raw or "").strip()
    if not text:
        return SupplierNameReading(raw="", normalised="", core="")

    steps: list[str] = []
    working = _NAME_PUNCT.sub(" ", text.upper())
    working = working.replace("&", " AND ")
    working = _NAME_SPACE.sub(" ", working).strip()

    tokens = [t for t in working.split(" ") if t]
    kept = [t for t in tokens if t not in _NAME_NOISE]
    if len(kept) != len(tokens) and kept:
        steps.append("removed honorific")
        tokens = kept
    working = " ".join(tokens)

    for long_form, short_form in _NAME_FORMS:
        if long_form in working:
            working = working.replace(long_form, short_form)
            if long_form != short_form:
                steps.append(f"{long_form} to {short_form}")

    normalised = re.sub(r"[^A-Z0-9&]", "", working)

    core = normalised
    legal_form = ""
    for suffix in ("PVTLTD", "LLP", "LTD", "CORP", "CO", "PVT"):
        if core.endswith(suffix) and len(core) > len(suffix):
            core = core[: -len(suffix)]
            legal_form = suffix
            steps.append(f"separated legal form {suffix}")
            break

    return SupplierNameReading(
        raw=text,
        normalised=normalised,
        core=core,
        legal_form=legal_form,
        steps=tuple(steps),
    )
