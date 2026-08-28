"""Where the bundled third-party sample came from.

`tests/fixtures/real/` holds a real GSTR-2B and its purchase register that we
did not produce. Its GSTINs, trade names and invoice numbers belong to real
businesses, and they appear throughout the scorecards, the answer key and the
walkthrough - because a scorecard that cannot name the row it is talking about
is not auditable, and this project's whole claim is that every figure traces
back to specific input rows.

Naming somebody else's data without naming where it came from is the part that
would not be all right. The credit is kept here, in one place, so that every
artefact carrying those identifiers carries the attribution with them rather
than leaving it behind in a directory nobody opens.
"""

from __future__ import annotations

REAL_SAMPLE_REPOSITORY = "https://github.com/vkWeb/gstr-reconciliation"
REAL_SAMPLE_COMMIT = "0d89edd92f066cb829d012d0fbcdff9cbf421ed3"
REAL_SAMPLE_PATH = "samples/real-world-data/"

#: One line, for a caption or a sidebar.
SHORT_CREDIT = (
    "Real GSTR-2B and register from a third party: "
    f"{REAL_SAMPLE_REPOSITORY} ({REAL_SAMPLE_PATH})."
)

#: A block, for the head of a generated document.
CREDIT = (
    "The GSTINs, trade names, invoice numbers and amounts below are real "
    "business data belonging to third parties, not ours and not generated.\n"
    f"Source: {REAL_SAMPLE_REPOSITORY}\n"
    f"        {REAL_SAMPLE_PATH}, commit {REAL_SAMPLE_COMMIT}\n"
    "Copied verbatim and used read-only. See tests/fixtures/real/README.md."
)


def credit_lines(prefix: str = "") -> "list[str]":
    """The credit block, each line prefixed - for comments or indented output."""
    return [f"{prefix}{line}".rstrip() for line in CREDIT.split("\n")]
