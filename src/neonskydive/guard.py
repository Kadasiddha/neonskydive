"""Request guard: action-scoped destination and side-effect enforcement.

Every request the browser makes is checked here, at two layers:
* "route": Playwright's request interception (first hop; knows the method, the
  frame and whether the request is a top-level navigation);
* "proxy": the local egress proxy (every hop, including redirects, which the
  route layer never sees; knows the method and, for plain HTTP, the path).

Rules (fail closed):
1. Any request to an origin outside the plan's allow-list is blocked.
2. A state-changing request (any method other than GET/HEAD/OPTIONS) to an
   allowed origin is blocked unless the *current action* was authorized for
   exactly that method and origin+path (form submission it was approved for, or
   an explicit per-action grant). Same-origin requests are not trusted.
3. A top-level navigation is blocked unless the current action is a navigate
   step, or a link/submit click whose approved destination is that origin+path.
   Between actions, while filling, reading or clicking plain UI controls, the
   page may not navigate the tab at all.
Blocked requests of kinds 2 and 3 are *violations*: the page tried to do
something the action was not authorized for, and the engine stops the run.
Blocked off-origin subresources (kind 1) are recorded as evidence only.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .plans import normalize_origin

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def origin_path(url: str) -> str:
    """scheme://host:port/path (no query, no fragment) for destination matching."""
    p = urlsplit(url)
    return f"{normalize_origin(url)}{p.path or '/'}"


@dataclass(frozen=True)
class ActionScope:
    """What one action is allowed to cause on the network."""

    action_id: str
    kind: str  # navigate | link | submit | ui | input | read
    nav_target: str | None = None  # origin+path a top-level navigation may go to
    mutations: frozenset[tuple[str, str]] = frozenset()  # (METHOD, origin+path)


@dataclass(frozen=True)
class GuardEvent:
    layer: str  # route | proxy
    method: str
    url: str
    reason: str
    violation: bool
    action_id: str | None
    at: float = field(default_factory=time.time)


class RequestGuard:
    """Thread-safe: the proxy runs in its own threads."""

    def __init__(self, allowed_origins: list[str]):
        self.allowed = {normalize_origin(o) for o in allowed_origins}
        self._scope: ActionScope | None = None
        self._lock = threading.Lock()
        self.events: list[GuardEvent] = []

    def set_scope(self, scope: ActionScope | None) -> None:
        with self._lock:
            self._scope = scope

    @property
    def scope(self) -> ActionScope | None:
        with self._lock:
            return self._scope

    def origin_allowed(self, url: str) -> bool:
        try:
            p = urlsplit(url)
            if p.scheme not in {"http", "https", "ws", "wss"} or not p.hostname or p.username or p.password:
                return False
            scheme = {"ws": "http", "wss": "https"}.get(p.scheme, p.scheme)
            return normalize_origin(f"{scheme}://{p.netloc}") in self.allowed
        except ValueError:
            return False

    def check(self, method: str, url: str, *, main_nav: bool | None, layer: str) -> tuple[bool, str]:
        """Return (allowed, reason). main_nav=None means "unknown" (proxy layer)."""
        method = method.upper()
        scope = self.scope
        aid = scope.action_id if scope else None
        if not self.origin_allowed(url):
            return self._block(layer, method, url, "origin not in allow-list", violation=False, action_id=aid)
        if method not in SAFE_METHODS:
            target = (method, origin_path(url))
            if scope is None or target not in scope.mutations:
                return self._block(layer, method, url,
                                   f"{method} not authorized for {'idle page' if scope is None else aid}",
                                   violation=True, action_id=aid)
        if main_nav:
            if scope is None:
                return self._block(layer, method, url, "page navigated while idle", violation=True, action_id=None)
            if scope.kind == "navigate":
                pass  # the plan asked to go here; any allowed origin (redirects are re-checked by the proxy)
            elif scope.kind in {"link", "submit"} and scope.nav_target == origin_path(url):
                pass
            else:
                return self._block(layer, method, url,
                                   f"navigation not authorized for {scope.kind} action {aid}",
                                   violation=True, action_id=aid)
        return True, "allowed"

    def check_websocket(self, url: str) -> tuple[bool, str]:
        """WebSockets are never allowed: their messages cannot be inspected or scoped per action.

        Blocking is recorded as evidence, not a violation: the connection never opens, so nothing was sent.
        """
        scope = self.scope
        aid = scope.action_id if scope else None
        reason = ("origin not in allow-list" if not self.origin_allowed(url)
                  else "WebSocket connections are not permitted (messages cannot be inspected)")
        return self._block("websocket", "WS", url, reason, violation=False, action_id=aid)

    def _block(self, layer: str, method: str, url: str, reason: str, *, violation: bool,
               action_id: str | None) -> tuple[bool, str]:
        with self._lock:
            self.events.append(GuardEvent(layer, method, url, reason, violation, action_id))
        return False, reason
