import json

import pytest
from pydantic import ValidationError

from neonskydive.plans import PlanError, load_plan, normalize_origin
from tests.conftest import NAV, ORIGIN, make_plan


def test_valid_plan_roundtrip():
    p = make_plan([NAV, {"action_id": "r", "type": "read_text", "target": "#title"}])
    assert p.allowed_origins == ["http://127.0.0.1:8000"]
    assert p.max_steps == 20 and p.timeout_s == 60


@pytest.mark.parametrize("action", [
    {"action_id": "x", "type": "run_shell", "args": {"cmd": "rm -rf /"}},
    {"action_id": "x", "type": "eval_js", "target": "body"},
    {"action_id": "x", "type": "fill", "target": "#name"},  # missing value
    {"action_id": "x", "type": "click"},  # missing target
    {"action_id": "x", "type": "navigate", "args": {}},
    {"action_id": "x", "type": "click", "target": "#a", "args": {"js": "alert(1)"}},  # unknown arg
    {"action_id": "x y", "type": "click", "target": "#a"},  # bad id
    {"action_id": "x", "type": "click", "target": "#a", "surprise": 1},  # unknown field
])
def test_invalid_actions_rejected(action):
    with pytest.raises(ValidationError):
        make_plan([action])


@pytest.mark.parametrize("origin", ["file:///etc", "javascript:alert(1)", "http://u:p@host", "http://h/path", "ftp://h"])
def test_bad_origins_rejected(origin):
    with pytest.raises(ValidationError):
        make_plan([NAV], allowed_origins=[origin])


def test_limits_are_capped():
    with pytest.raises(ValidationError):
        make_plan([NAV], max_steps=10_000)
    with pytest.raises(ValidationError):
        make_plan([NAV], timeout_s=0)


def test_duplicate_ids_rejected():
    with pytest.raises(ValidationError):
        make_plan([NAV, NAV])


def test_normalize_origin_default_ports():
    assert normalize_origin("https://Example.com/x") == "https://example.com:443"
    assert normalize_origin("http://a:81") == "http://a:81"


def test_load_plan_substitution_and_leftovers(tmp_path):
    f = tmp_path / "p.json"
    f.write_text(json.dumps({"task_id": "t", "allowed_origins": ["${FIXTURE_ORIGIN}"],
                             "actions": [{"action_id": "a", "type": "navigate",
                                          "args": {"url": "${FIXTURE_ORIGIN}/"}}]}))
    assert load_plan(f, {"FIXTURE_ORIGIN": ORIGIN}).actions[0].args["url"] == ORIGIN + "/"
    with pytest.raises(PlanError, match="unresolved"):
        load_plan(f)


def test_plan_cannot_upgrade_click_to_idempotent():
    p = make_plan([{"action_id": "c", "type": "click", "target": "#a", "idempotent": True},
                   {"action_id": "f", "type": "fill", "target": "#n", "args": {"value": "v"}, "idempotent": False}])
    assert p.actions[0].is_idempotent() is False
    assert p.actions[1].is_idempotent() is False
