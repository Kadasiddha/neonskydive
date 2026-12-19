"""S3 regression tests in real headless Chromium against the local fixture (no external network)."""

import pytest

from neonskydive.engine import Engine
from neonskydive.fixture import FixtureServer
from neonskydive.guard import ActionScope
from neonskydive.plans import Plan
from tests.e2e.test_fixture_playwright import _chromium_available

pytestmark = pytest.mark.e2e
if not _chromium_available():
    pytest.skip("Playwright Chromium not installed", allow_module_level=True)

from neonskydive.adapters.playwright_adapter import PlaywrightAdapter  # noqa: E402


@pytest.fixture
def server():
    s = FixtureServer()
    with s:
        yield s


def _run(server, page, actions, **plan_kw):
    plan = Plan.model_validate({
        "task_id": "s3", "allowed_origins": [server.origin], "timeout_s": 30,
        "actions": [{"action_id": "open", "type": "navigate", "args": {"url": f"{server.origin}/{page}"}}, *actions],
        **plan_kw,
    })
    return Engine(plan, PlaywrightAdapter()).run()


def _posted(server):
    return [p for m, p in server.requests if m == "POST"]


def test_button_turning_into_submit_during_click_is_blocked(server):
    res = _run(server, "toctou.html", [{"action_id": "p", "type": "click", "target": "#swap-submit"}],
               permissions={"submit_forms": ["/submit"]})
    assert res.status == "denied" and "/delete" in res.message
    assert "/delete" not in _posted(server)


def test_link_retargeted_on_mousedown_is_blocked(server):
    res = _run(server, "toctou.html", [{"action_id": "l", "type": "click", "target": "#swap-link"}])
    assert res.status == "denied" and "navigation not authorized" in res.message
    assert ("GET", "/account/delete") not in server.requests


def test_same_origin_js_post_from_harmless_button_is_blocked(server):
    res = _run(server, "toctou.html", [{"action_id": "r", "type": "click", "target": "#refresh-btn"}])
    assert res.status == "denied" and "POST" in res.message
    assert "/api/delete" not in _posted(server)


def test_granted_same_origin_request_is_allowed(server):
    res = _run(server, "toctou.html", [
        {"action_id": "n", "type": "click", "target": "#add-note", "grants": ["POST /api/notes"]},
        {"action_id": "c", "type": "assert_text", "target": "#status", "args": {"contains": "note saved"}},
    ], permissions={"requests": ["POST /api/notes"]})
    assert res.status == "succeeded", res.message
    assert _posted(server) == ["/api/notes"]


def test_redirect_hops_are_checked_by_the_egress_proxy(server):
    res = _run(server, "toctou.html", [{"action_id": "t", "type": "read_text", "target": "#title"}])
    # The <img src=/go-external> 302 hop to evil.example is refused by the proxy (route never sees it).
    events = [e for r in res.receipts for e in r.evidence.get("guard_events", [])]
    assert any(e["layer"] == "proxy" and "evil.example" in e["url"] for e in events), events
    assert res.status == "succeeded"  # off-origin subresource: evidence, not a violation


def test_navigate_through_off_origin_redirect_is_denied(server):
    plan = Plan.model_validate({"task_id": "r", "allowed_origins": [server.origin], "actions": [
        {"action_id": "go", "type": "navigate", "args": {"url": f"{server.origin}/go-external"}}]})
    res = Engine(plan, PlaywrightAdapter()).run()
    assert res.status == "denied" and "evil.example" in res.message
    assert res.receipts[-1].retryable is False


def test_same_origin_redirect_still_works(server):
    plan = Plan.model_validate({"task_id": "r", "allowed_origins": [server.origin], "actions": [
        {"action_id": "go", "type": "navigate", "args": {"url": f"{server.origin}/go-internal"},
         "expect": {"url_path": "/about.html"}}]})
    assert Engine(plan, PlaywrightAdapter()).run().status == "succeeded"


def test_idle_page_navigation_and_beacon_are_blocked(server):
    a = PlaywrightAdapter()
    a.start([server.origin], 5)
    try:
        a.set_scope(ActionScope("open", "navigate"))
        a.navigate(f"{server.origin}/idle.html")
        a.set_scope(None)
        a._page.wait_for_timeout(900)
        # The aborted main-frame navigation leaves Chromium on its error page; it never reaches /about.html.
        assert not a.current_url().endswith("/about.html")
        violations = [e for e in a.guard_events() if e.violation]
        assert {e.method for e in violations} >= {"POST", "GET"}
    finally:
        a.close()
    assert "/api/delete" not in _posted(server)


class _SlowBetweenSteps(PlaywrightAdapter):
    """Simulates a slow host: the page keeps running for a while after each step finishes."""

    def set_scope(self, scope):
        super().set_scope(scope)
        if scope is None and self._page is not None:
            self._page.wait_for_timeout(700)


def test_engine_stops_on_idle_violation(server):
    plan = Plan.model_validate({"task_id": "idle", "allowed_origins": [server.origin], "actions": [
        {"action_id": "open", "type": "navigate", "args": {"url": f"{server.origin}/idle.html"}},
        {"action_id": "read", "type": "read_text", "target": "#title"}]})
    res = Engine(plan, _SlowBetweenSteps()).run()
    assert res.status == "denied" and "while idle" in res.message, res.message
    assert res.receipts[-1].action_id == "read"
    assert "/api/delete" not in _posted(server) and ("GET", "/about.html") not in server.requests


def test_pinned_element_change_detected_before_input(server):
    a = PlaywrightAdapter()
    a.start([server.origin], 5)
    try:
        from neonskydive.adapters.base import TargetChanged

        a.set_scope(ActionScope("open", "navigate"))
        a.navigate(f"{server.origin}/toctou.html")
        a.set_scope(ActionScope("c", "ui"))
        info = a.describe("#refresh-btn")
        a._page.evaluate("document.getElementById('refresh-btn').textContent = 'Delete everything'")
        with pytest.raises(TargetChanged, match="label"):
            a.click("#refresh-btn", expected=info)
        info = a.describe("#refresh-btn")
        a._page.evaluate("const o = document.getElementById('refresh-btn'); o.replaceWith(o.cloneNode(true))")
        with pytest.raises(TargetChanged, match="removed or replaced"):
            a.click("#refresh-btn", expected=info)
    finally:
        a.close()
    assert "/api/delete" not in _posted(server)


def test_stalled_clicks_pause(server):
    clicks = [{"action_id": f"n{i}", "type": "click", "target": "#noop"} for i in range(5)]
    res = _run(server, "loop.html", clicks, progress={"max_no_progress": 3, "max_repeats": 10})
    assert res.status == "paused" and "no progress" in res.message


def test_toggle_loop_pauses(server):
    clicks = [{"action_id": f"t{i}", "type": "click", "target": "#toggle"} for i in range(6)]
    res = _run(server, "loop.html", clicks, progress={"max_no_progress": 5, "max_repeats": 1})
    assert res.status == "paused" and "loop detected" in res.message


def test_websocket_is_blocked_before_connecting(server):
    res = _run(server, "ws.html", [
        {"action_id": "status", "type": "assert_text", "target": "#ws-status", "args": {"contains": "closed"}}])
    events = [e for r in res.receipts for e in r.evidence.get("guard_events", [])]
    assert any(e["layer"] == "websocket" and "/ws" in e["url"] for e in events), events
    assert res.status == "succeeded", res.message
    assert ("GET", "/ws") not in server.requests  # the upgrade request never reached the server
