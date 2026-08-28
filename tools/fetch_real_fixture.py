"""Fetch the third-party GSTR-2B fixture this repository does not redistribute.

    python tools/fetch_real_fixture.py

`tests/fixtures/real/` needs two files that are not ours: a genuine GSTR-2B
export and its purchase register, from a public repository that states no
licence. Keeping them out of this repository and fetching them on demand is
the difference between *using* somebody's published data and *republishing*
it, and only one of those is ours to decide.

Everything else in that directory is our own work and is committed: the
answer key with its hand-confirmed verdicts, the column mapping, the review
sheet, and the README recording where the data came from.

Without these two files, the tests and tools that need them skip and say so.
They never quietly pass on nothing.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "tests" / "fixtures" / "real"

REPOSITORY = "https://github.com/vkWeb/gstr-reconciliation.git"
#: Pinned, so this fetches the same bytes every time. Every figure in
#: docs/scorecards/ was computed against this exact commit; a moving target
#: would silently invalidate them.
COMMIT = "0d89edd92f066cb829d012d0fbcdff9cbf421ed3"
WANTED = {
    "samples/real-world-data/2b.json": "2b.json",
    "samples/real-world-data/b2b.csv": "b2b.csv",
}


def already_present() -> bool:
    return all((TARGET / name).exists() for name in WANTED.values())


def fetch() -> int:
    if already_present():
        print("already present:")
        for name in WANTED.values():
            size = (TARGET / name).stat().st_size
            print(f"  {TARGET.relative_to(ROOT) / name}  ({size:,} bytes)")
        return 0

    if shutil.which("git") is None:
        print("git is not on PATH; cannot fetch", file=sys.stderr)
        return 1

    TARGET.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="itcguard-fixture-") as workspace:
        clone = Path(workspace) / "upstream"
        print(f"cloning {REPOSITORY} at {COMMIT[:7]} ...")
        result = subprocess.run(
            ["git", "clone", "--quiet", "--filter=blob:none", REPOSITORY, str(clone)],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            print(result.stderr.strip() or "clone failed", file=sys.stderr)
            return 1

        result = subprocess.run(
            ["git", "-C", str(clone), "checkout", "--quiet", COMMIT],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            print(
                f"could not check out {COMMIT}: {result.stderr.strip()}",
                file=sys.stderr,
            )
            return 1

        for source, name in WANTED.items():
            origin = clone / source
            if not origin.exists():
                print(
                    f"{source} is not in that commit - the upstream layout has "
                    "changed, and this script needs updating rather than "
                    "guessing at a new path",
                    file=sys.stderr,
                )
                return 1
            shutil.copy2(origin, TARGET / name)
            print(f"  wrote {name}  ({(TARGET / name).stat().st_size:,} bytes)")

    print()
    print("These two files are third-party data, used read-only. See")
    print(f"  {(TARGET / 'README.md').relative_to(ROOT)}")
    print("Do not edit them; if a test needs a variation, build it in the test.")
    return 0


if __name__ == "__main__":
    raise SystemExit(fetch())
