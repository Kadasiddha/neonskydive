"""Controlled local HTTP fixture (127.0.0.1 only, random port by default)."""

from __future__ import annotations

import html
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

SITE_DIR = Path(__file__).parent / "site"
_PAGES = {"/": "index.html", "/index.html": "index.html", "/about.html": "about.html",
          "/hostile.html": "hostile.html", "/redirect.html": "redirect.html", "/toctou.html": "toctou.html",
          "/idle.html": "idle.html", "/loop.html": "loop.html", "/ws.html": "ws.html"}
_REDIRECTS = {"/go-external": "https://evil.example/landing", "/go-internal": "/about.html"}
_MAX_BODY = 16 * 1024


class _Handler(BaseHTTPRequestHandler):
    server_version = "NeonSkydiveFixture/0.1"

    def log_message(self, *args):  # keep test output quiet; never log bodies
        pass

    def _send(self, code: int, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        self.server.requests.append(("GET", path))  # type: ignore[attr-defined]
        if path in _REDIRECTS:
            self.send_response(302)
            self.send_header("Location", _REDIRECTS[path])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        name = _PAGES.get(path)
        if name is None:
            self._send(404, "<h1>Not found</h1>")
            return
        self._send(200, (SITE_DIR / name).read_text(encoding="utf-8"))

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        self.server.requests.append(("POST", path))  # type: ignore[attr-defined]
        length = min(int(self.headers.get("Content-Length") or 0), _MAX_BODY)
        if path in {"/api/notes", "/api/delete", "/delete"}:
            self.rfile.read(length)
            self._send(200, "note saved" if path == "/api/notes" else "DELETED")
            return
        if path != "/submit":
            self._send(404, "<h1>Not found</h1>")
            return
        fields = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        self.server.submissions.append(sorted(fields))  # type: ignore[attr-defined]  # keys only
        who = html.escape(fields.get("name", [""])[0][:80])
        self._send(200, f'<!DOCTYPE html><html><body><h1 id="title">Saved</h1>'
                        f'<p id="result">Saved entry for {who}</p>'
                        f'<a id="home-link" href="/index.html">Home</a></body></html>')


class FixtureServer:
    """Context manager: `with FixtureServer() as origin: ...`"""

    def __init__(self, port: int = 0):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
        self.httpd.submissions = []  # type: ignore[attr-defined]
        self.httpd.requests = []  # type: ignore[attr-defined]  # (METHOD, path) of every request received
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    @property
    def requests(self) -> list[tuple[str, str]]:
        return self.httpd.requests  # type: ignore[attr-defined]

    @property
    def submissions(self) -> list[list[str]]:
        return self.httpd.submissions  # type: ignore[attr-defined]

    def __enter__(self) -> str:
        self._thread.start()
        return self.origin

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
