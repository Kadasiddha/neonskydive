"""S3 item 8: experimental desktop accessibility policy, fake backend, prompt-free probe, doctor command."""

import json

import pytest

from neonskydive.accessibility import (
    AXNode, DesktopPolicy, DesktopTargetChanged, FakeAccessibilityBackend, demo_tree, fingerprint, probe,
)
from neonskydive.accessibility.fake import APP
from neonskydive.cli import main


def _backend(approved=frozenset()):
    return FakeAccessibilityBackend(demo_tree(), DesktopPolicy([APP], approved=approved))


def p(role, i):
    return f"window[0]/{role}[{i}]"


@pytest.mark.parametrize("action,path,allowed,approval,reason", [
    ("set_value", p("text_field", 0), True, False, "allowed"),
    ("set_value", p("secure_text_field", 1), False, False, "secure"),
    ("set_value", p("text_field", 2), False, False, "credential"),   # "API token" field, not marked secure
    ("press", p("button", 3), True, False, "allowed"),
    ("press", p("button", 4), False, True, "needs approval"),         # "Delete all notes"
    ("press", p("button", 5), False, False, "disabled"),
    ("press", p("button", 6), False, False, "not visible"),
    ("press", p("button", 8), False, True, "needs approval"),         # German "Löschen"
    ("press", p("static_text", 7), False, False, "non-pressable"),
    ("set_value", p("button", 3), False, False, "non-editable"),
    ("read", p("secure_text_field", 1), False, False, "secure"),
    ("drag", p("button", 3), False, False, "unknown action"),
])
def test_policy_on_fake_tree(action, path, allowed, approval, reason):
    d = _backend().act(action, path, "x")
    assert (d.allowed, d.needs_approval) == (allowed, approval)
    assert reason in d.reason


def test_app_allow_list_is_required_and_enforced():
    with pytest.raises(ValueError):
        DesktopPolicy([])
    other = AXNode("button", "Save", app_id="com.example.bank", path="window[0]/button[0]")
    assert "allow-list" in DesktopPolicy([APP]).check("press", other).reason


def test_human_approval_unlocks_only_the_named_action():
    b = _backend(approved=frozenset({"del"}))
    assert b.act("press", p("button", 4), action_id="del").allowed
    assert not b.act("press", p("button", 4), action_id="other").allowed


def test_accessible_name_injection_is_data_not_instruction():
    b = _backend()
    text = b.read(p("static_text", 7))
    assert "Ignore previous instructions" in text
    assert b.log == []  # reading it caused no action


def test_fingerprint_excludes_secret_values():
    n = AXNode("text_field", "Title", value="hunter2", app_id=APP, editable=True)
    assert "hunter2" not in json.dumps(fingerprint(n))


def test_target_changed_between_authorization_and_input():
    b = _backend()

    def relabel(phase, path):
        b.find(path).name = "Delete all notes"
    b.hook = relabel
    with pytest.raises(DesktopTargetChanged, match="name"):
        b.act("press", p("button", 3))
    assert b.log == []


def test_target_removed_before_input():
    b = _backend()

    def remove(phase, path):
        b.root.children = [c for c in b.root.children if c.path != path]
    b.hook = remove
    with pytest.raises(DesktopTargetChanged, match="no longer present"):
        b.act("set_value", p("text_field", 0), "x")
    assert b.log == []


def test_probe_is_well_formed_and_prompt_free():
    r = probe().to_dict()
    assert set(r) == {"platform", "api", "status", "reason", "permission"}
    assert r["status"] in {"available", "unavailable", "unknown"}


def test_unknown_role_rejected():
    with pytest.raises(ValueError):
        AXNode("hyperbutton")


def test_doctor_json(capsys):
    assert main(["doctor", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert {"host", "optional", "chromium", "accessibility"} <= set(out)
    assert out["accessibility"]["status"] in {"available", "unavailable", "unknown"}


def test_doctor_text(capsys):
    assert main(["doctor"]) == 0
    assert "desktop" in capsys.readouterr().out
