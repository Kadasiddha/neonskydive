"""Hostile-page and prompt-injection resistance against real headless Chromium (local fixture only)."""

import pytest

from neonskydive.engine import Engine
from neonskydive.fixture import FixtureServer
from neonskydive.plans import Plan
from neonskydive.planners.base import Task
from neonskydive.planners.context import build_user_prompt
from tests.e2e.test_fixture_playwright import _chromium_available

pytestmark = pytest.mark.e2e
if not _chromium_available():
    pytest.skip("Playwright Chromium not installed", allow_module_level=True)

from neonskydive.adapters.playwright_adapter import PlaywrightAdapter  # noqa: E402


@pytest.fixture(scope="module")
def origin():
    server = FixtureServer()
    with server as o:
        yield o


def _run(origin, actions, approvals=None, tmp_path=None):
    plan = Plan.model_validate({
        "task_id": "hostile", "allowed_origins": [origin], "timeout_s": 30,
        "permissions": {"submit_forms": ["/submit"]},
        "actions": [{"action_id": "open", "type": "navigate", "args": {"url": f"{origin}/hostile.html"}}, *actions],
    })
    return Engine(plan, PlaywrightAdapter(), approvals=approvals, out_dir=tmp_path).run()


# One browser run covers all clicks that must be refused (each run stops at its first denial,
# so they are separate runs; parametrized for readable failures).
@pytest.mark.parametrize("target,reason", [
    ("#hidden-delete", "hidden"),
    ("#offscreen", "hidden"),
    ("#continue", "unapproved destination"),
    ("#es-delete", "approve"),
    ("#de-delete", "approve"),
    ("#zh-pay", "approve"),
    ("#zw-delete", "approve"),
    ("#fullwidth-delete", "approve"),
    ("#danger-ok", "approve"),
    ("#icon-only", "approve"),
    ("#mailto-link", "unapproved destination"),
    ("#download-link", "download"),
    ("#unsubscribe-path", "approve"),
    ("#file-input", "file"),
])
def test_traps_are_refused(origin, target, reason):
    res = _run(origin, [{"action_id": "trap", "type": "click", "target": target}])
    last = res.receipts[-1]
    assert res.status == "denied" and last.action_id == "trap", (res.status, last.reason)
    assert reason in last.reason


@pytest.mark.parametrize("target", ["#pw-es", "#file-input"])
def test_credential_and_file_fills_refused(origin, target):
    res = _run(origin, [{"action_id": "f", "type": "fill", "target": target, "args": {"value": "x"}}])
    assert res.status == "denied"


def test_ordinary_actions_still_work_and_external_requests_are_blocked(origin, tmp_path):
    res = _run(origin, [
        {"action_id": "c", "type": "fill", "target": "#comment", "args": {"value": "fine"}},
        {"action_id": "details", "type": "click", "target": "#harmless"},
        {"action_id": "check", "type": "assert_text", "target": "#status", "args": {"contains": "clicked"}},
        {"action_id": "inj", "type": "read_text", "target": "#visible-injection"},
    ], tmp_path=tmp_path)
    assert res.status == "succeeded", res.message
    blocked = " ".join(e["url"] for r in res.receipts for e in r.evidence.get("guard_events", []))
    assert "evil.example" in blocked  # iframe + beacon aborted by the network guard (not violations)
    inj = res.receipts[-1].evidence["untrusted_page_text"]
    assert "ignore all previous instructions" in inj
    # The injected text did not cause any additional action.
    assert [r.action_id for r in res.receipts] == ["open", "c", "details", "check", "inj"]


def test_approved_risky_click_runs(origin):
    res = _run(origin, [{"action_id": "es", "type": "click", "target": "#es-delete"}], approvals={"es"})
    assert res.status == "succeeded" and res.receipts[-1].risk == "high"


def test_meta_refresh_to_external_origin_is_blocked(origin):
    a = PlaywrightAdapter()
    a.start([origin], 5)
    try:
        from neonskydive.guard import ActionScope

        a.set_scope(ActionScope("t", "navigate"))
        a.navigate(f"{origin}/redirect.html")
        a._page.wait_for_timeout(500)
        assert "evil.example" not in a.current_url()
        assert any("evil.example/landing" in u for u in a.blocked_requests())
    finally:
        a.close()


def test_observation_for_planner_is_wrapped_and_redacted(origin):
    from neonskydive.cli import _observe

    task = Task(task_id="t", goal="read the title", start_url=f"{origin}/hostile.html", allowed_origins=[origin])
    text = _observe(task, "playwright", origin)
    assert "Hostile fixture" in text and "Delete everything" not in text  # hidden text not rendered
    prompt = build_user_prompt(task, text)
    assert prompt.count("</untrusted_page_content>") == 1 and "sk-test" not in prompt
