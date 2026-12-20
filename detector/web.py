"""The dashboard service: serves private/status.html and the kits, and records Applied / Skip / Undo clicks.
Phone notifications open it at a role's row (ledger.click_url), so the page is rebuilt before it is served
whenever the ledger has changed since it was written.

No login: run it only where access is already restricted (localhost behind Tailscale Serve). A click must
carry the X-Jobwatch header, which a page on another site cannot send without a preflight this never answers.

  uv run python -m detector.web            # http://127.0.0.1:8091
"""

from __future__ import annotations

import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from detector import ledger, screen, status

ICONS = Path(__file__).with_name("icons")


def _refresh() -> None:
    """A pass saves the ledger right after its pushes but rewrites the page only when it ends, minutes later.
    Rebuild first when the ledger is newer, so a role whose notification was just tapped is on the page."""
    try:
        if ledger.LEDGER_FILE.exists() and ledger.LEDGER_FILE.stat().st_mtime > status.OUT.stat().st_mtime:
            status.rewrite()
    except Exception as e:  # the last page is still served
        print(f"web: page refresh failed: {type(e).__name__}: {e}", flush=True)


class Handler(BaseHTTPRequestHandler):
    timeout = 30

    def _send(self, code: int, body: bytes = b"", ctype: str = "text/plain; charset=utf-8") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = unquote(urlsplit(self.path).path)
        if path == "/" and status.OUT.exists():
            _refresh()
            return self._send(HTTPStatus.OK, status.OUT.read_bytes(), "text/html; charset=utf-8")
        if path in ("/icon-180.png", "/icon-192.png", "/icon-512.png"):
            return self._send(HTTPStatus.OK, (ICONS / path[1:]).read_bytes(), "image/png")
        if path.startswith("/kits/") and screen.KITS.is_dir():
            # matched against the folder listing, so no path can reach outside it
            for kit in screen.KITS.glob("*.md"):
                if path == f"/kits/{kit.name}":
                    return self._send(HTTPStatus.OK, kit.read_bytes())
        self._send(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if self.path != "/mark" or self.headers.get("X-Jobwatch") != "1":
            return self._send(HTTPStatus.FORBIDDEN)
        length = int(self.headers.get("Content-Length") or 0)
        parsed = ledger.parse_reply(self.rfile.read(min(length, 1000)).decode("utf-8", "replace"))
        if not parsed or parsed[1] not in ledger.load()["roles"]:
            return self._send(HTTPStatus.BAD_REQUEST)
        new, k = parsed
        ledger.set_status(k, new)
        print(f"web: {k} -> {new}", flush=True)
        self._send(HTTPStatus.OK)
        if new in ledger.RESOLVED:
            ledger.dismiss(k)
        try:
            status.rewrite()
        except Exception as e:  # the mark is saved; the next pass rewrites the page
            print(f"web: page rewrite failed: {type(e).__name__}: {e}", flush=True)


def main() -> int:
    from detector.run import load_env
    load_env()
    host = os.environ.get("JOBWATCH_WEB_HOST", "127.0.0.1")
    port = int(os.environ.get("JOBWATCH_WEB_PORT", "8091"))
    print(f"web: listening on {host}:{port}", flush=True)
    ThreadingHTTPServer((host, port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
