"""S3: action-scoped request guard, authorization/execution race, stall and loop detection."""

import pytest
from pydantic import ValidationError

from neonskydive.adapters.base import ElementInfo
from neonskydive.adapters.fake import FakeAdapter, fixture_like_site
from neonskydive.engine import Engine
from neonskydive.guard import ActionScope, RequestGuard, origin_path
from neonskydive.policy import scope_for
from tests.conftest import NAV, ORIGIN, make_plan

ORG = "http://127.0.0.1:8000"


# ---- pure guard rules --------------------------------------------------
def _g(scope=None):
    g = RequestGuard([ORG])
    g.set_scope(scope)
    return g


@pytest.mark.parametrize("scope,method,url,main_nav,ok,violation", [
    (None, "GET", f"{ORG}/img.png", False, True, False),                       # idle subresource
    (None, "GET", f"{ORG}/about.html", True, False, True),                     # idle navigation
    (None, "POST", f"{ORG}/api/x", False, False, True),                        # idle beacon
    (ActionScope("a", "read"), "GET", "https://evil.example/x", False, False, False),  # off-origin: evidence only
    (ActionScope("a", "ui"), "POST", f"{ORG}/api/delete", False, False, True),  # same-origin side effect
    (ActionScope("a", "ui"), "GET", f"{ORG}/about.html", True, False, True),    # ui click may not navigate
    (ActionScope("a", "link", f"{ORG}/about.html"), "GET", f"{ORG}/about.html?x=1", True, True, False),
    (ActionScope("a", "link", f"{ORG}/about.html"), "GET", f"{ORG}/account/delete", True, False, True),
    (ActionScope("a", "submit", f"{ORG}/submit", frozenset({("POST", f"{ORG}/submit")})), "POST", f"{ORG}/submit",
     True, True, False),
    (ActionScope("a", "submit", f"{ORG}/submit", frozenset({("POST", f"{ORG}/submit")})), "POST", f"{ORG}/delete",
     True, False, True),
    (ActionScope("a", "input"), "GET", f"{ORG}/x", True, False, True),           # typing may not navigate
    (ActionScope("a", "navigate", f"{ORG}/a"), "GET", f"{ORG}/b", True, True, False),  # redirects within origin
    (ActionScope("a", "ui", None, frozenset({("POST", f"{ORG}/api/notes")})), "POST", f"{ORG}/api/notes", False,
     True, False),
    (ActionScope("a", "ui", None, frozenset({("POST", f"{ORG}/api/notes")})), "PUT", f"{ORG}/api/notes", False,
     False, True),
])
def test_guard_rules(scope, method, url, main_nav, ok, violation):
    g = _g(scope)
    allowed, _ = g.check(method, url, main_nav=main_nav, layer="route")
    assert allowed is ok
    if not ok:
        assert g.events[-1].violation is violation


def test_proxy_layer_has_no_navigation_knowledge_but_checks_methods():
    g = _g(ActionScope("a", "ui"))
    assert g.check("GET", f"{ORG}/anything", main_nav=None, layer="proxy")[0]  # e.g. a same-origin redirect hop
    assert not g.check("POST", f"{ORG}/anything", main_nav=None, layer="proxy")[0]  # 307 POST redirect hop


def test_ws_schemes_map_to_http_origins():
    g = _g()
    assert g.origin_allowed("ws://127.0.0.1:8000/socket") and not g.origin_allowed("wss://evil.example/")


# ---- scope derivation is structural, not keyword-based ---------------------
def test_scope_for_actions():
    plan = make_plan([NAV, {"action_id": "c", "type": "click", "target": "#c"},
                      {"action_id": "f", "type": "fill", "target": "#f", "args": {"value": "v"}}])
    nav, click, fill = plan.actions
    assert scope_for(nav, None, "about:blank").kind == "navigate"
    s = scope_for(click, ElementInfo(tag="button", label="Save", form_action=f"{ORG}/submit", form_method="post"),
                  f"{ORG}/index.html")
    assert s.kind == "submit" and s.mutations == frozenset({("POST", f"{ORG}/submit")})
    s = scope_for(click, ElementInfo(tag="button", label="Search", form_action=f"{ORG}/search", form_method="get"),
                  f"{ORG}/index.html")
    assert s.kind == "submit" and not s.mutations and s.nav_target == f"{ORG}/search"
    assert scope_for(click, ElementInfo(tag="a", label="x", href=f"{ORG}/a?q=1"), ORG).nav_target == f"{ORG}/a"
    assert scope_for(click, ElementInfo(tag="button", label="x"), ORG).kind == "ui"
    assert scope_for(fill, ElementInfo(tag="input"), ORG).kind == "input"
    assert origin_path("http://127.0.0.1:8000") == f"{ORG}/"


def test_grants_must_be_declared():
    with pytest.raises(ValidationError, match="not in permissions.requests"):
        make_plan([NAV, {"action_id": "c", "type": "click", "target": "#add-note", "grants": ["POST /api/notes"]}])
    with pytest.raises(ValidationError, match="POST\\|PUT"):
        make_plan([NAV], permissions={"requests": ["GET /x"]})
    with pytest.raises(ValidationError, match="only apply"):
        make_plan([{**NAV, "grants": ["POST /api/notes"]}], permissions={"requests": ["POST /api/notes"]})


# ---- engine + fake adapter ----------------------------------------------
def _fake():
    return FakeAdapter(ORIGIN, fixture_like_site(ORIGIN))


def test_same_origin_side_effect_needs_grant():
    a = _fake()
    res = Engine(make_plan([NAV, {"action_id": "note", "type": "click", "target": "#add-note"}]), a).run()
    assert res.status == "denied" and "POST" in res.message
    assert ("POST", f"{ORIGIN}/api/notes") not in a.requests_sent

    a = _fake()
    plan = make_plan([NAV, {"action_id": "note", "type": "click", "target": "#add-note",
                            "grants": ["POST /api/notes"]}],
                     permissions={"submit_forms": [], "requests": ["POST /api/notes"]})
    res = Engine(plan, a).run()
    assert res.status == "succeeded" and ("POST", f"{ORIGIN}/api/notes") in a.requests_sent
    assert res.receipts[-1].evidence["scope"]["mutations"] == [f"POST {ORIGIN}/api/notes"]


def test_target_changed_after_authorization_is_refused():
    a = _fake()
    elements = a.pages["/index.html"].elements

    def swap_after_describe(method, arg):
        if method == "click" and arg == "#details":  # page changes the button between check and input
            elements["#details"].info = ElementInfo(tag="button", input_type="submit", element_id="details",
                                                    label="Show details", form_action=f"{ORIGIN}/delete",
                                                    form_method="post")
    a.hook = swap_after_describe
    res = Engine(make_plan([NAV, {"action_id": "d", "type": "click", "target": "#details"}]), a).run()
    assert res.status == "denied" and "target changed" in res.message and "form_action" in res.message
    assert not any(m == "POST" for m, _ in a.requests_sent)


def test_replaced_element_is_refused():
    a = _fake()
    page = a.pages["/index.html"]

    def replace_node(method, arg):
        if method == "click":
            from dataclasses import replace as dc_replace
            page.elements["#details"] = dc_replace(page.elements["#details"])
    a.hook = replace_node
    res = Engine(make_plan([NAV, {"action_id": "d", "type": "click", "target": "#details"}]), a).run()
    assert res.status == "denied" and "replaced" in res.message


def test_change_during_click_is_blocked_by_scope():
    """The swap happens after the re-check (at pointerdown): the network scope still stops it."""
    a = _fake()
    elements = a.pages["/index.html"].elements

    def pointerdown(method, arg):
        if method == "pointerdown":
            elements["#details"].info = ElementInfo(tag="button", label="Show details",
                                                    form_action=f"{ORIGIN}/delete", form_method="post")
    a.hook = pointerdown
    res = Engine(make_plan([NAV, {"action_id": "d", "type": "click", "target": "#details"}]), a).run()
    assert res.status == "denied" and "/delete" in res.message
    assert ("POST", f"{ORIGIN}/delete") not in a.requests_sent


def test_aborted_step_runs_on_resume(tmp_path):
    a = _fake()
    elements = a.pages["/index.html"].elements
    orig = elements["#details"].info

    def once(method, arg):
        if method == "click":
            elements["#details"].info = ElementInfo(tag="button", label="Changed")
    a.hook = once
    plan = make_plan([NAV, {"action_id": "d", "type": "click", "target": "#details"}])
    assert Engine(plan, a, out_dir=tmp_path).run().status == "denied"
    b = _fake()
    b.pages["/index.html"].elements["#details"].info = orig
    res = Engine(plan, b, out_dir=tmp_path).run(resume=True)
    assert res.status == "succeeded" and b.calls.count(("click", "#details")) == 1  # provably not dispatched before


def test_no_progress_pauses():
    clicks = [{"action_id": f"n{i}", "type": "click", "target": "#noop"} for i in range(5)]
    a = _fake()
    res = Engine(make_plan([NAV, *clicks], progress={"max_no_progress": 3, "max_repeats": 10}), a).run()
    assert res.status == "paused" and res.exit_code == 5 and "no progress" in res.message
    assert a.calls.count(("click", "#noop")) == 3


def test_loop_detected_even_when_page_changes():
    toggles = [{"action_id": f"t{i}", "type": "click", "target": "#details"} for i in range(8)]
    a = _fake()
    res = Engine(make_plan([NAV, *toggles], progress={"max_no_progress": 5, "max_repeats": 1}), a).run()
    assert res.status == "paused" and "loop detected" in res.message
    # Toggle alternates states A/B: clicks 1, 3, 5 start from A; with max_repeats=1 the third one pauses.
    assert a.calls.count(("click", "#details")) == 5


def test_progress_resets_and_reads_do_not_count(tmp_path):
    plan = make_plan([NAV, {"action_id": "n1", "type": "click", "target": "#noop"},
                      {"action_id": "r", "type": "read_text", "target": "#title"},
                      {"action_id": "d", "type": "click", "target": "#details"},
                      {"action_id": "n2", "type": "click", "target": "#noop"}],
                     progress={"max_no_progress": 2, "max_repeats": 1})
    res = Engine(plan, _fake(), out_dir=tmp_path).run()
    assert res.status == "succeeded", res.message


def test_pause_recorded_in_checkpoint(tmp_path):
    import json
    clicks = [{"action_id": f"n{i}", "type": "click", "target": "#noop"} for i in range(4)]
    Engine(make_plan([NAV, *clicks], progress={"max_no_progress": 2, "max_repeats": 10}), _fake(),
           out_dir=tmp_path).run()
    cp = json.loads((tmp_path / "checkpoint.json").read_text())
    assert cp["paused"]["after"] == "n1" and "no progress" in cp["paused"]["reason"]


def test_events_after_scope_cleared_are_reported_as_idle():
    """Regression: the engine must not mark events from the idle window as already seen."""
    class Leaky(FakeAdapter):
        def set_scope(self, scope):
            super().set_scope(scope)
            if scope is None and self.url.endswith("/index.html"):
                self.guard.check("POST", f"{ORIGIN}/api/delete", main_nav=False, layer="route")  # timer beacon

    a = Leaky(ORIGIN, fixture_like_site(ORIGIN))
    res = Engine(make_plan([NAV, {"action_id": "r", "type": "read_text", "target": "#title"}]), a).run()
    assert res.status == "denied" and "while idle" in res.message and res.receipts[-1].action_id == "r"


def test_missing_element_info_fails_closed():
    plan = make_plan([NAV, {"action_id": "c", "type": "click", "target": "#c"}])
    click = plan.actions[1]
    from neonskydive.policy import Policy

    assert not Policy.for_plan(plan).check_runtime(click, None, f"{ORG}/index.html").allowed
    s = scope_for(click, None, f"{ORG}/index.html")
    assert s.kind == "ui" and s.nav_target is None and not s.mutations


def test_websockets_are_always_blocked_as_evidence():
    g = _g(ActionScope("a", "navigate", f"{ORG}/ws.html"))
    ok, reason = g.check_websocket("ws://127.0.0.1:8000/ws")
    assert not ok and "not permitted" in reason
    assert not g.check_websocket("wss://evil.example/ws")[0]
    assert [e.layer for e in g.events] == ["websocket", "websocket"] and not any(e.violation for e in g.events)
