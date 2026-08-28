"""Start ITC Guard as a local application.

    python -m itc_guard.web

Binds to loopback only. That is a security decision, not a default: binding to
every interface would put a business's complete purchase register on whatever
network the machine happens to be joined to, which on a shared office wifi is
the whole office. Pass ``--host`` deliberately if you really mean to serve it
to other machines, and read the warning it prints when you do.
"""

from __future__ import annotations

import argparse
import socket
import threading
import webbrowser


def _free_port(preferred: int, host: str) -> int:
    """The preferred port, or the next one the OS will actually give us."""
    for candidate in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind((host, candidate))
                return candidate
            except OSError:
                continue
    return preferred


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="interface to bind (default: loopback, this machine only)",
    )
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--no-browser", action="store_true", help="do not open a browser"
    )
    parser.add_argument("--reload", action="store_true", help="for development")
    args = parser.parse_args()

    import uvicorn

    port = _free_port(args.port, args.host) if not args.reload else args.port
    url = f"http://{'localhost' if args.host == '127.0.0.1' else args.host}:{port}"

    print("ITC Guard", flush=True)
    print(f"  {url}", flush=True)
    if args.host not in ("127.0.0.1", "localhost"):
        print(flush=True)
        print("  WARNING: bound to a public interface. Anyone who can reach this")
        print("  machine on the network can read the purchase register and the")
        print("  GSTR-2B loaded into it. There is no login. Use --host 127.0.0.1")
        print("  unless you have thought about that and meant it.")
    else:
        print("  Your files stay on this computer. Nothing is uploaded.")
    print("  Ctrl+C to stop.", flush=True)
    print(flush=True)

    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    uvicorn.run(
        "itc_guard.web.api:app",
        host=args.host,
        port=port,
        reload=args.reload,
        log_level="warning",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
