"""Playwright (Chromium, headless) adapter.

Safety properties:
* Fresh, isolated browser context: no user profile, cookies or logins.
* Two-layer request guard (see neonskydive.guard): Playwright route
  interception checks every first hop (method, frame, top-level navigation)
  against the current action's scope; a local egress proxy re-checks every hop,
  including redirects that route interception never sees, before any DNS lookup.
* Pinned targets: the element that was described and authorized is the element
  that receives input. Its fingerprint is re-read right before input; a changed
  or replaced element raises TargetChanged and nothing is dispatched.
* Downloads, permission prompts and service workers are disabled.
"""

from __future__ import annotations

from typing import Any

import hashlib

from ..egress import EgressProxy
from ..guard import ActionScope, GuardEvent, RequestGuard
from .base import AdapterError, ElementInfo, TargetChanged, TargetNotFound, fingerprint_diff

_DESCRIBE_JS = """
(el) => {
  const form = el.form || el.closest('form');
  const isSubmit = (el.tagName === 'BUTTON' && (el.type || 'submit') === 'submit') ||
                   (el.tagName === 'INPUT' && ['submit','image'].includes(el.type));
  const label = (el.getAttribute('aria-label') || el.innerText || el.value || el.getAttribute('title') || '')
    .trim().slice(0, 120);
  const rect = el.getBoundingClientRect();
  const cssVisible = el.checkVisibility
    ? el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})
    : !!(el.offsetWidth || el.offsetHeight);
  const visible = cssVisible && rect.width > 1 && rect.height > 1 && !el.closest('[aria-hidden="true"]');
  const hintParts = [el.getAttribute('class'), el.getAttribute('role'), el.getAttribute('title')];
  for (const a of el.attributes) {
    if (a.name.startsWith('aria-') || a.name.startsWith('data-')) hintParts.push(a.value);
  }
  const link = el.closest('a[href]');
  return {
    tag: el.tagName.toLowerCase(),
    input_type: el.getAttribute('type') ? el.type : (el.tagName === 'BUTTON' ? 'submit' : null),
    name: el.getAttribute('name'),
    element_id: el.id || null,
    autocomplete: el.getAttribute('autocomplete'),
    label: label,
    href: link ? link.href : null,
    visible: visible,
    hints: hintParts.filter(Boolean).join(' ').slice(0, 300),
    download: !!(link && link.hasAttribute('download')),
    form_action: (isSubmit && form) ? (el.hasAttribute('formaction') ? el.formAction : form.action) : null,
    form_method: (isSubmit && form) ? (el.hasAttribute('formmethod') ? el.formMethod : form.method) : null,
  };
}
"""


_STATE_JS = """
() => {
  const vals = Array.from(document.querySelectorAll('input,textarea,select')).map(
    e => (e.type === 'checkbox' || e.type === 'radio') ? String(e.checked) : (e.value || ''));
  return [location.href, document.title, document.body ? document.body.innerText : '', vals.join('\\u0000')]
    .join('\\n');
}
"""


class PlaywrightAdapter:
    name = "playwright"

    def __init__(self, headless: bool = True):
        self.headless = headless
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._proxy: EgressProxy | None = None
        self.guard: RequestGuard | None = None
        self._pinned: dict[str, Any] = {}
        self._timeout_ms = 10_000

    def start(self, allowed_origins: list[str], action_timeout_s: float) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as e:  # pragma: no cover - depends on install
            raise AdapterError("playwright not installed: pip install 'neonskydive[browser]'") from e
        self.guard = RequestGuard(allowed_origins)
        self._proxy = EgressProxy(self.guard).start()
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(
                headless=self.headless,
                proxy={"server": self._proxy.url},
                # Chromium bypasses proxies for loopback by default; force everything through the guard.
                args=["--proxy-bypass-list=<-loopback>"],
            )
        except Exception as e:
            self.close()
            raise AdapterError(f"could not launch Chromium (run `playwright install chromium`): {e}") from e
        self._context = self._browser.new_context(
            accept_downloads=False, service_workers="block", java_script_enabled=True,
        )
        self._context.route("**/*", self._route)
        # Without connect_to_server() the socket is never connected; closing it tells the page it failed.
        self._context.route_web_socket("**/*", self._route_ws)
        self._page = self._context.new_page()
        self.set_action_timeout(action_timeout_s)

    def _route(self, route: Any) -> None:
        req = route.request
        url = req.url
        if url.startswith(("data:", "blob:", "about:")):
            route.continue_()
            return
        try:
            main_nav = req.is_navigation_request() and req.frame == self._page.main_frame
        except Exception:  # service-worker or detached-frame requests
            main_nav = False
        if self.guard is None:  # fail closed (explicit check survives python -O)
            route.abort("blockedbyclient")
            return
        ok, _ = self.guard.check(req.method, url, main_nav=main_nav, layer="route")
        if ok:
            route.continue_()
        else:
            route.abort("blockedbyclient")

    def _route_ws(self, ws: Any) -> None:
        if self.guard is not None:
            self.guard.check_websocket(ws.url)
        ws.close(code=1008, reason="blocked by NeonSkydive policy")

    def close(self) -> None:
        for obj, meth in ((self._context, "close"), (self._browser, "close"), (self._pw, "stop"),
                          (self._proxy, "stop")):
            if obj is not None:
                try:
                    getattr(obj, meth)()
                except Exception:
                    pass
        self._pw = self._browser = self._context = self._page = self._proxy = None
        self._pinned = {}

    def set_action_timeout(self, seconds: float) -> None:
        self._timeout_ms = max(100, int(seconds * 1000))
        if self._page is not None:
            self._page.set_default_timeout(self._timeout_ms)
            self._page.set_default_navigation_timeout(self._timeout_ms)

    def set_scope(self, scope: ActionScope | None) -> None:
        if self.guard is not None:
            self.guard.set_scope(scope)

    def guard_events(self) -> list[GuardEvent]:
        return list(self.guard.events) if self.guard else []

    def blocked_requests(self) -> list[str]:
        return [e.url for e in self.guard_events()]

    def current_url(self) -> str:
        return self._page.url if self._page is not None else "about:blank"

    def _locator(self, selector: str) -> Any:
        loc = self._page.locator(selector)
        try:
            count = loc.count()
        except Exception as e:
            raise AdapterError(f"invalid selector {selector!r}: {e}") from e
        if count == 0:
            raise TargetNotFound(f"target not found: {selector}")
        if count > 1:
            raise AdapterError(f"selector is ambiguous ({count} matches): {selector}")
        return loc

    def describe(self, selector: str) -> ElementInfo:
        def _describe() -> ElementInfo:
            handle = self._locator(selector).element_handle()
            self._pinned[selector] = handle
            return ElementInfo(**handle.evaluate(_DESCRIBE_JS))
        return self._run(_describe)

    def _verified_handle(self, selector: str, expected: ElementInfo | None) -> Any:
        handle = self._pinned.get(selector)
        if handle is None:
            raise TargetChanged(f"{selector} was not described/authorized before input")
        try:
            if not handle.evaluate("e => e.isConnected"):
                raise TargetChanged(f"{selector} was removed or replaced after authorization")
            now = ElementInfo(**handle.evaluate(_DESCRIBE_JS))
        except TargetChanged:
            raise
        except Exception as e:
            raise TargetChanged(f"{selector} could not be re-verified: {type(e).__name__}") from e
        if expected is not None:
            diff = fingerprint_diff(expected, now)
            if diff:
                raise TargetChanged(f"{selector} changed after authorization: {', '.join(diff)}")
        return handle

    def navigate(self, url: str) -> None:
        self._run(lambda: self._page.goto(url, wait_until="load"))

    def fill(self, selector: str, value: str, expected: ElementInfo | None = None) -> None:
        handle = self._verified_handle(selector, expected)
        self._run(lambda: handle.fill(value))

    def click(self, selector: str, expected: ElementInfo | None = None) -> None:
        handle = self._verified_handle(selector, expected)

        def _click() -> None:
            handle.click()
            self._page.wait_for_load_state("load")
        self._run(_click)

    def read_text(self, selector: str) -> str:
        return self._run(lambda: self._locator(selector).inner_text())

    def state_signature(self) -> str:
        try:
            raw = self._page.evaluate(_STATE_JS)
        except Exception:
            raw = self.current_url()
        return hashlib.sha256(str(raw).encode()).hexdigest()[:16]

    def _run(self, fn: Any) -> Any:
        if self._page is None:
            raise AdapterError("adapter not started")
        try:
            return fn()
        except AdapterError:
            raise
        except Exception as e:
            # Playwright errors can be long and include page content; keep the first line.
            first = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
            raise AdapterError(f"{type(e).__name__}: {first[:200]}") from e
