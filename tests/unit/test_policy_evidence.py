import pytest

from neonskydive.adapters.base import ElementInfo
from neonskydive.evidence import redact_text, redact_url, redact_value
from neonskydive.policy import Policy, check_path
from tests.conftest import NAV, ORIGIN, make_plan

PAGE = f"{ORIGIN}/index.html"


def _policy(actions, approvals=None):
    plan = make_plan(actions)
    return plan, Policy.for_plan(plan, approvals)


@pytest.mark.parametrize("url", [
    "https://evil.example/", "http://127.0.0.1:8001/", "file:///etc/passwd",
    "javascript:alert(1)", "http://user:pw@127.0.0.1:8000/", "data:text/html,hi",
])
def test_navigation_outside_origins_denied(url):
    plan, pol = _policy([{"action_id": "n", "type": "navigate", "args": {"url": url}}])
    assert not pol.check_static(plan.actions[0]).allowed


def test_declared_low_risk_is_not_trusted():
    plan, pol = _policy([{"action_id": "d", "type": "click", "target": "#delete-account", "declared_risk": "low"}])
    info = ElementInfo(tag="button", element_id="delete-account", label="Delete account")
    d = pol.check_runtime(plan.actions[0], info, PAGE)
    assert not d.allowed and "--approve d" in d.reason


def test_risky_click_allowed_only_with_approval():
    plan, pol = _policy([{"action_id": "d", "type": "click", "target": "#x"}], approvals={"d"})
    d = pol.check_runtime(plan.actions[0], ElementInfo(tag="button", label="Delete account"), PAGE)
    assert d.allowed and d.risk == "high"


@pytest.mark.parametrize("info", [
    ElementInfo(tag="a", label="Docs", href="https://example.com/"),
    ElementInfo(tag="button", label="Go", form_action="https://evil.example/collect", form_method="post"),
])
def test_click_to_external_destination_denied(info):
    plan, pol = _policy([{"action_id": "c", "type": "click", "target": "#c"}])
    assert not pol.check_runtime(plan.actions[0], info, PAGE).allowed


@pytest.mark.parametrize("target,info", [
    ("#password", ElementInfo(tag="input", input_type="text")),  # selector hint
    ("#f", ElementInfo(tag="input", input_type="password")),  # real type
    ("#f", ElementInfo(tag="input", input_type="text", autocomplete="one-time-code")),
    ("#f", ElementInfo(tag="input", input_type="text", autocomplete="cc-number")),
    ("#f", ElementInfo(tag="input", input_type="text", name="api_key")),
    ("#f", ElementInfo(tag="div")),  # not a form field
])
def test_credential_and_non_field_fills_denied(target, info):
    plan, pol = _policy([{"action_id": "f", "type": "fill", "target": target, "args": {"value": "x"}}])
    assert not pol.check_runtime(plan.actions[0], info, PAGE).allowed


def test_sensitive_flag_denied_statically():
    plan, pol = _policy([{"action_id": "f", "type": "fill", "target": "#name",
                          "args": {"value": "x", "sensitive": True}}])
    assert not pol.check_static(plan.actions[0]).allowed


def test_action_on_page_outside_origins_denied():
    plan, pol = _policy([{"action_id": "r", "type": "read_text", "target": "#t"}])
    assert not pol.check_runtime(plan.actions[0], None, "https://evil.example/").allowed


def test_plain_fill_and_same_origin_submit_allowed():
    plan, pol = _policy([{"action_id": "f", "type": "fill", "target": "#name", "args": {"value": "x"}},
                         {"action_id": "s", "type": "click", "target": "#save"}, NAV])
    assert pol.check_runtime(plan.actions[0], ElementInfo(tag="input", input_type="text", name="name"), PAGE).allowed
    d = pol.check_runtime(plan.actions[1], ElementInfo(tag="button", label="Save",
                                                       form_action=f"{ORIGIN}/submit", form_method="post"), PAGE)
    assert d.allowed and d.side_effect


@pytest.mark.parametrize("p", ["../x", "/etc/passwd", "a/../../x"])
def test_path_escape_rejected(tmp_path, p):
    with pytest.raises(ValueError):
        check_path(p, tmp_path)


@pytest.mark.skipif(__import__("os").name == "nt", reason="symlinks need extra privileges on Windows")
def test_symlink_escape_rejected(tmp_path):
    (tmp_path / "root").mkdir()
    (tmp_path / "root" / "link").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        check_path("link/x", tmp_path / "root")
    assert check_path("runs/a", tmp_path / "root") == (tmp_path / "root" / "runs" / "a").resolve()


def test_redaction():
    t = redact_text("key sk-test-0123456789abcdefABCDEF mail a@b.co password: hunter2 card 4111 1111 1111 1111")
    assert "sk-test" not in t and "a@b.co" not in t and "hunter2" not in t and "4111" not in t
    assert redact_value("hunter2") == "[REDACTED len=7]"
    assert redact_url("http://u:p@h:1/p?token=abc#f") == "http://h:1/p?token=%5BREDACTED%5D"
    assert redact_text("x" * 600).endswith("[truncated 100 chars]")
