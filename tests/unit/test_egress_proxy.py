"""Direct tests of the egress proxy (no browser): every hop is checked before any connection is made."""

import http.client
import socket
import time

import pytest

from neonskydive import egress
from neonskydive.egress import EgressProxy
from neonskydive.fixture import FixtureServer
from neonskydive.guard import ActionScope, RequestGuard


@pytest.fixture
def env():
    server = FixtureServer()
    with server as origin:
        port = int(origin.rsplit(":", 1)[1])
        # Also allow https on the fixture port so CONNECT tunnelling can be exercised with plain HTTP inside.
        guard = RequestGuard([origin, f"https://127.0.0.1:{port}"])
        proxy = EgressProxy(guard).start()
        try:
            yield server, origin, port, guard, proxy
        finally:
            proxy.stop()


def _via_proxy(proxy, method, url, body=None, headers=None):
    pport = int(proxy.url.rsplit(":", 1)[1])
    conn = http.client.HTTPConnection("127.0.0.1", pport, timeout=10)
    try:
        conn.request(method, url, body=body, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def test_allowed_get_is_forwarded_with_hop_by_hop_headers_replaced(env):
    server, origin, _, guard, proxy = env
    guard.set_scope(ActionScope("a", "read"))
    status, headers, body = _via_proxy(proxy, "GET", f"{origin}/about.html", headers={"Proxy-Connection": "keep-alive"})
    assert status == 200 and b"<html" in body.lower()
    assert headers["Connection"] == "close" and int(headers["Content-Length"]) == len(body)
    assert ("GET", "/about.html") in server.requests and not guard.events


def test_off_origin_is_refused_before_any_connection(env, monkeypatch):
    _, _, _, guard, proxy = env
    real, hosts = egress.http.client.HTTPConnection, []

    def recording(host, *a, **k):  # http.client is shared with the test client: record, don't block
        hosts.append(host)
        return real(host, *a, **k)
    monkeypatch.setattr(egress.http.client, "HTTPConnection", recording)
    status, _, body = _via_proxy(proxy, "GET", "http://evil.example/x")
    assert status == 403 and b"origin not in allow-list" in body
    assert "evil.example" not in hosts  # refused before any connection (or DNS lookup) was attempted
    assert guard.events[-1].layer == "proxy" and guard.events[-1].violation is False


def test_state_changing_request_needs_scope_grant(env):
    server, origin, _, guard, proxy = env
    guard.set_scope(ActionScope("click", "ui"))
    status, _, _ = _via_proxy(proxy, "POST", f"{origin}/api/delete", body=b"x")
    assert status == 403 and guard.events[-1].violation is True
    assert ("POST", "/api/delete") not in server.requests

    guard.set_scope(ActionScope("note", "ui", None, frozenset({("POST", f"{origin}/api/notes")})))
    status, _, body = _via_proxy(proxy, "POST", f"{origin}/api/notes", body=b"hello",
                                 headers={"Content-Type": "text/plain"})
    assert status == 200 and b"note saved" in body and ("POST", "/api/notes") in server.requests


def test_redirects_are_passed_through_not_followed(env):
    server, origin, _, guard, proxy = env
    guard.set_scope(ActionScope("go", "navigate"))
    status, headers, _ = _via_proxy(proxy, "GET", f"{origin}/go-external")
    assert status == 302 and headers["Location"] == "https://evil.example/landing"
    assert not guard.events  # the next hop is the browser's request, checked separately


def test_relative_or_non_http_targets_are_refused(env):
    _, _, _, guard, proxy = env
    status, _, body = _via_proxy(proxy, "GET", "/index.html")
    assert status == 403 and b"absolute http:// URLs only" in body


def test_oversized_body_is_refused(env):
    _, origin, _, guard, proxy = env
    guard.set_scope(ActionScope("n", "ui", None, frozenset({("POST", f"{origin}/api/notes")})))
    pport = int(proxy.url.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", pport), timeout=10) as s:
        s.sendall(f"POST {origin}/api/notes HTTP/1.1\r\nHost: x\r\nContent-Length: {egress.MAX_BODY + 1}\r\n\r\n"
                  .encode())
        assert b"403" in s.recv(4096).split(b"\r\n")[0]


def test_unreachable_upstream_is_502(env):
    _, _, _, _, proxy = env
    with socket.socket() as s:  # find a closed port
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]
    guard = RequestGuard([f"http://127.0.0.1:{closed}"])
    p2 = EgressProxy(guard).start()
    try:
        guard.set_scope(ActionScope("a", "read"))
        status, _, _ = _via_proxy(p2, "GET", f"http://127.0.0.1:{closed}/")
        assert status == 502
    finally:
        p2.stop()


def test_connect_refused_for_unlisted_host_and_tunnels_for_listed(env):
    server, _, port, guard, proxy = env
    pport = int(proxy.url.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", pport), timeout=10) as s:
        s.sendall(b"CONNECT evil.example:443 HTTP/1.1\r\nHost: evil.example:443\r\n\r\n")
        assert b"403" in s.recv(4096).split(b"\r\n")[0]
    with socket.create_connection(("127.0.0.1", pport), timeout=10) as s:
        s.sendall(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
        assert b"200" in s.recv(4096).split(b"\r\n")[0]
        s.sendall(b"GET /about.html HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        data = b""
        while chunk := s.recv(65536):
            data += chunk
        assert data.startswith(b"HTTP/1.") and b" 200 " in data.split(b"\r\n")[0]


def test_stop_is_fast_even_with_an_open_tunnel(env):
    _, _, port, _, proxy = env
    pport = int(proxy.url.rsplit(":", 1)[1])
    s = socket.create_connection(("127.0.0.1", pport), timeout=10)
    s.sendall(f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n".encode())
    s.recv(4096)
    t0 = time.monotonic()
    proxy.stop()
    assert time.monotonic() - t0 < 2
    s.close()
