"""Build the public demo: the real interface over a precomputed result.

    python tools/build_demo.py

The demo is static on purpose, and the purpose is not simplicity.

A hosted reconciler would mean strangers uploading purchase registers to a
server we run - a business's complete buying history, to a tool validated
against one month of one company's data. Precomputing removes the temptation
and the liability together: there is no server, so there is nothing to upload
to, and the promise on the front page stops being a promise and becomes a
fact about the architecture.

What ships is the fabricated fifteen-period sample, reconciled here at build
time by the same pipeline the local application runs. What does *not* ship is
`tests/fixtures/real/` - a genuine export belonging to third parties. Keeping
that on disk for testing is fair use of public data; serving it from a URL
where anyone can read a supplier list is republishing somebody's ledger. The
build refuses to finish if any of it leaks into the output.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from itc_guard import pipeline  # noqa: E402
from itc_guard.parsers.purchase_register import (  # noqa: E402
    infer_schema,
    load_rows,
)
from itc_guard.report import render  # noqa: E402
from itc_guard.report.excel import write_workbook  # noqa: E402
from itc_guard.web import serialise  # noqa: E402
from itc_guard.web.api import (  # noqa: E402
    ALL_FIELDS,
    REQUIRED_FIELDS,
    Session,
    _result_payload,
)

FIXTURES = ROOT / "tests" / "fixtures"
REAL = FIXTURES / "real"
STATIC = ROOT / "src" / "itc_guard" / "web" / "static"
OUT = ROOT / "dist" / "demo"
VIDEO = ROOT / "dist" / "video"

#: A GSTIN, in the only shape a real one takes. Used to sweep the built
#: output for identifiers belonging to the third-party sample.
GSTIN = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9]\b")


def _real_identifiers() -> "set[str]":
    """Every GSTIN in the third-party fixture, so the build can look for them."""
    if not REAL.exists():
        return set()
    found: set[str] = set()
    for path in REAL.glob("*"):
        if path.suffix.lower() in {".json", ".csv", ".md"}:
            found |= set(GSTIN.findall(path.read_text(encoding="utf-8", errors="ignore")))
    return found


#: Served with every response. The page loads no third-party anything - no
#: fonts, no analytics, no CDN - so the policy can be as tight as it reads,
#: and `form-action 'none'` means the demo cannot post anywhere even if a
#: future edit adds a form by mistake.
DEPLOY_CONFIG = {
    "$schema": "https://openapi.vercel.sh/vercel.json",
    "headers": [
        {
            "source": "/(.*)",
            "headers": [
                {"key": "X-Content-Type-Options", "value": "nosniff"},
                {"key": "X-Frame-Options", "value": "DENY"},
                {"key": "Referrer-Policy", "value": "no-referrer"},
                {
                    "key": "Content-Security-Policy",
                    "value": (
                        "default-src 'self'; script-src 'self'; "
                        "style-src 'self'; img-src 'self' data:; "
                        "media-src 'self'; "
                        "connect-src 'self'; form-action 'none'; "
                        "frame-ancestors 'none'; base-uri 'none'"
                    ),
                },
            ],
        }
    ],
}


def find_third_party_data(
    directory: Path, forbidden: "set[str]"
) -> "dict[str, set[str]]":
    """Any file in the build carrying an identifier that is not ours to publish.

    Separated out and tested rather than written inline, because it is the one
    piece of this script whose silent failure would be a disclosure rather
    than a bug. A check nobody has watched fail is not a check.
    """
    leaked: dict[str, set[str]] = {}
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.suffix == ".xlsx":
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        hits = {identifier for identifier in forbidden if identifier in text}
        if hits:
            leaked[path.name] = hits
    return leaked


def build() -> int:
    exports = sorted((FIXTURES / "gstr2b").glob("*.json"))
    register = FIXTURES / "registers" / "synthetic_purchase_register.xlsx"
    if not exports or not register.exists():
        print("run tools/generate_synthetic_gstr2b.py first", file=sys.stderr)
        return 1

    print(f"reconciling {len(exports)} synthetic periods ...")
    result = pipeline.run(
        export_paths=exports,
        register_path=register,
        ims_path=FIXTURES / "synthetic_ims_actions.json",
    )
    if not result.ok:
        print("the pipeline refused; not shipping a demo of a failure", file=sys.stderr)
        return 1

    session = Session(id="demo", directory=OUT, label="Synthetic sample", bundled=True)
    session.export_paths = list(exports)
    session.register_path = register
    session.result = result
    payload = _result_payload(session, result)

    rows, digest, sheet = load_rows(register)
    schema = infer_schema(rows)
    mapping = {
        "file": register.name,
        "digest": digest,
        "sheet": sheet,
        "rows": len(rows),
        "preview": [
            [("" if cell is None else str(cell)) for cell in row[:24]]
            for row in rows[: schema.header_row + 8]
        ],
        "mapping": serialise.mapping(schema, REQUIRED_FIELDS, ALL_FIELDS),
    }

    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)

    for name in ("app.css", "app.js"):
        shutil.copy2(STATIC / name, OUT / name)

    # The walkthrough, if it has been recorded. Optional rather than required:
    # a demo without the video is still a working demo, and failing the build
    # over a missing convenience would be the wrong trade.
    for name in ("itc-guard.mp4", "poster.jpg"):
        source = VIDEO / name
        if source.exists():
            shutil.copy2(source, OUT / name)
            print(f"  including {name} ({source.stat().st_size / 1024:.0f} KB)")
        elif name == "itc-guard.mp4":
            print("  no walkthrough video; run tools/record_demo_video.py")

    # The page is told what it is, rather than working it out from a failed
    # request. The local application serves the same file without this.
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "<body>" in page, "index.html no longer has a plain <body> to stamp"
    (OUT / "index.html").write_text(
        page.replace("<body>", '<body data-mode="demo">', 1), encoding="utf-8"
    )

    (OUT / "demo-result.json").write_text(
        json.dumps(payload, separators=(",", ":")), encoding="utf-8"
    )
    (OUT / "demo-mapping.json").write_text(
        json.dumps(mapping, separators=(",", ":")), encoding="utf-8"
    )
    (OUT / "report.txt").write_text(render(result), encoding="utf-8")
    write_workbook(result, OUT / "itc-guard.xlsx")

    # Deployment config travels with the build, so what gets uploaded is this
    # directory and nothing else. The repository - source, tests, and above
    # all the third-party fixture - never leaves the machine that built it.
    (OUT / "vercel.json").write_text(
        json.dumps(DEPLOY_CONFIG, indent=2) + chr(10), encoding="utf-8"
    )

    # -- the check that matters --------------------------------------------
    forbidden = _real_identifiers()
    leaked = find_third_party_data(OUT, forbidden)
    if leaked:
        print("REFUSING TO BUILD - third-party identifiers reached the output:",
              file=sys.stderr)
        for name, hits in leaked.items():
            print(f"  {name}: {', '.join(sorted(hits))}", file=sys.stderr)
        shutil.rmtree(OUT)
        return 1

    payload_bytes = len(json.dumps(payload))
    print()
    print(f"  wrote {OUT.relative_to(ROOT)}")
    print(f"  reconciliation: {payload['reconciliation']['matched']} matched, "
          f"{len(payload['exception_rows'])} exceptions, "
          f"{payload['reconciliation']['at_risk']} at risk")
    print(f"  result payload: {payload_bytes / 1024:.0f} KB")
    print(f"  checked against {len(forbidden)} third-party GSTIN(s): none present")
    for path in sorted(OUT.iterdir()):
        print(f"    {path.name:22} {path.stat().st_size / 1024:8.1f} KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(build())
