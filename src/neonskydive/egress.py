"""Local egress proxy (stdlib only) that enforces the RequestGuard on every hop.

Chromium sends all traffic, loopback included, through this proxy. Redirect hops,
which Playwright's route interception never sees, therefore get the same origin
and state-changing-request checks before any DNS lookup or connection happens.
Plain HTTP: method, host and path are checked. HTTPS: the CONNECT host:port is
checked (path and method inside TLS are only checked on the first hop by the
route layer). Responses are passed through unchanged; redirects are never
followed by the proxy itself.
"""

from __future__ import annotations

import http.client
import select
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .guard import RequestGuard

_HOP_BY_HOP = {"connection", "keep-alive", "proxy-connection", "proxy-authorization", "proxy-authenticate",
               "te", "trailers", "transfer-encoding", "upgrade", "content-length"}
MAX_BODY = 32 * 1024 * 1024
TIMEOUT_S = 15


def _handler_for(guard: RequestGuard):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # never log URLs/bodies to stderr
            pass

        def _deny(self, reason: str) -> None:
            body = f"blocked by neonskydive egress policy: {reason}".encode()
            self.send_response(403)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        def do_CONNECT(self) -> None:
            host, _, port = self.path.rpartition(":")
            ok, reason = guard.check("GET", f"https://{host}:{port}/", main_nav=None, layer="proxy")
            if not ok:
                self._deny(reason)
                return
            try:
                upstream = socket.create_connection((host, int(port)), timeout=TIMEOUT_S)
            except (OSError, ValueError):
                self.send_error(502)
                return
            self.send_response(200, "Connection Established")
            self.end_headers()
            self.close_connection = True
            _pump(self.connection, upstream)

        def _forward(self) -> None:
            url = self.path
            parts = urlsplit(url)
            if parts.scheme != "http" or not parts.hostname:
                self._deny("proxy accepts absolute http:// URLs only")
                return
            ok, reason = guard.check(self.command, url, main_nav=None, layer="proxy")
            if not ok:
                self._deny(reason)
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                self._deny("request body too large")
                return
            body = self.rfile.read(length) if length else None
            headers = {k: v for k, v in self.headers.items() if k.lower() not in _HOP_BY_HOP}
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            conn = http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=TIMEOUT_S)
            try:
                conn.request(self.command, path, body=body, headers=headers)
                resp = conn.getresponse()
                data = resp.read(MAX_BODY + 1)
            except (OSError, http.client.HTTPException):
                self.send_error(502)
                return
            finally:
                conn.close()
            if len(data) > MAX_BODY:
                self.send_error(502, "upstream response too large")
                return
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() not in _HOP_BY_HOP:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
            self.close_connection = True

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _forward

    return Handler


def _pump(a: socket.socket, b: socket.socket) -> None:
    sockets = [a, b]
    try:
        while True:
            readable, _, errored = select.select(sockets, [], sockets, TIMEOUT_S)
            if errored or not readable:
                return
            for s in readable:
                data = s.recv(65536)
                if not data:
                    return
                (b if s is a else a).sendall(data)
    except OSError:
        return
    finally:
        b.close()


class EgressProxy:
    def __init__(self, guard: RequestGuard):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(guard))
        self.httpd.daemon_threads = True
        self.httpd.block_on_close = False  # tunnel threads may sit in select(); never block shutdown on them
        self._thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def start(self) -> EgressProxy:
        self._thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
