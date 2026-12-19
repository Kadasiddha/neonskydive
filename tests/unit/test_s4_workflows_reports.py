"""S4: typed run reports and approved workflows."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from neonskydive.cli import main
from neonskydive.reports.models import SCHEMA_DIR, ReceiptV1, check_run_dir, schema_text
from neonskydive.workflows import WorkflowError, WorkflowStore, run_workflow

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples"
FORM = (EXAMPLES / "fixture_form.json").read_text(encoding="utf-8")


# Statically refused: navigates outside its own allow-list.
OFFSITE = json.dumps({"task_id": "offsite", "allowed_origins": ["${FIXTURE_ORIGIN}"], "actions": [
    {"action_id": "go", "type": "navigate", "args": {"url": "https://evil.example/steal"}}]})


def risky_plan(task_id="risky"):
    return json.dumps({
        "task_id": task_id, "allowed_origins": ["${FIXTURE_ORIGIN}"], "max_steps": 5,
        "actions": [
            {"action_id": "open", "type": "navigate", "args": {"url": "${FIXTURE_ORIGIN}/index.html"}},
            {"action_id": "del", "type": "click", "target": "#delete-account"},
        ]})


# ---------------------------------------------------------------- typed reports
@pytest.mark.parametrize("kind", ["plan", "receipt", "result"])
def test_committed_schemas_match_models(kind):
    path = SCHEMA_DIR / f"{kind}.v1.schema.json"
    assert path.read_text(encoding="utf-8") == schema_text(kind), f"regenerate {path.name}"


def test_bundle_schema_is_served():
    assert json.loads(schema_text("bundle"))["title"]


@pytest.mark.parametrize("example,code", [("fixture_form.json", 0), ("denied_password.json", 3),
                                          ("denied_external.json", 3), ("granted_request.json", 1)])
def test_engine_output_matches_schemas(tmp_path, monkeypatch, example, code):
    monkeypatch.chdir(tmp_path)
    assert main(["run", str(EXAMPLES / example), "--fixture", "--adapter", "fake", "--out", "r"]) == code
    assert check_run_dir(tmp_path / "r") == []
    first = json.loads((tmp_path / "r" / "receipts.jsonl").read_text().splitlines()[0])
    assert first["schema"] == "neonskydive.receipt" and first["schema_version"] == 1
    result = json.loads((tmp_path / "r" / "result.json").read_text())
    assert result["schema"] == "neonskydive.result" and "workflow" not in result


def test_dry_run_output_matches_schema(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["run", str(EXAMPLES / "fixture_form.json"), "--fixture", "--dry-run", "--out", "d"]) == 0
    assert check_run_dir(tmp_path / "d") == []


def test_legacy_golden_run_still_validates():
    assert check_run_dir(ROOT / "tests/fixtures/neonrea/run_v1") == []


def test_check_run_catches_drift(tmp_path, capsys):
    run = tmp_path / "r"
    run.mkdir()
    good = json.loads((ROOT / "tests/fixtures/neonrea/run_v1/receipts.jsonl").read_text().splitlines()[1])
    bad_value = {**good, "evidence": {**good["evidence"], "value": "hunter2"}}  # a raw value must never appear
    extra = {**good, "surprise": 1}
    (run / "receipts.jsonl").write_text("\n".join(json.dumps(x) for x in (good, bad_value, extra)))
    errors = check_run_dir(run)
    assert any(e.startswith("result.json: missing") for e in errors)
    assert any("receipts.jsonl:2" in e and "value" in e for e in errors)
    assert any("receipts.jsonl:3" in e and "surprise" in e for e in errors)
    assert main(["check-run", str(run)]) == 2
    with pytest.raises(Exception):
        ReceiptV1.model_validate({**good, "status": "exploded"})


def test_cli_schema_prints_json(capsys):
    assert main(["schema", "receipt"]) == 0
    schema = json.loads(capsys.readouterr().out)
    assert schema["$schema"].endswith("2020-12/schema") and schema["additionalProperties"] is False


# ---------------------------------------------------------------- workflows
def test_approve_load_and_run(tmp_path):
    store = WorkflowStore(tmp_path / "wf")
    rec = store.approve(FORM, "form-demo")
    assert store.load("form-demo").plan_sha256 == rec.plan_sha256
    res = run_workflow(store, "form-demo", adapter="fake", fixture=True, base_dir=tmp_path)
    assert res.status == "succeeded"
    result = json.loads((tmp_path / "runs/fixture-form-demo/result.json").read_text())
    assert result["workflow"] == {"name": "form-demo", "plan_sha256": rec.plan_sha256}
    assert check_run_dir(tmp_path / "runs/fixture-form-demo") == []


def test_stored_approvals_are_the_only_approvals(tmp_path):
    store = WorkflowStore(tmp_path / "wf")
    store.approve(risky_plan("a"), "no-approval")
    assert run_workflow(store, "no-approval", adapter="fake", fixture=True, base_dir=tmp_path).status == "denied"
    store.approve(risky_plan("b"), "approved", approved_actions=["del"])
    assert run_workflow(store, "approved", adapter="fake", fixture=True, base_dir=tmp_path).status == "succeeded"


@pytest.mark.parametrize("edit", ["plan", "approvals", "expiry", "name"])
def test_edits_after_approval_are_refused(tmp_path, edit):
    store = WorkflowStore(tmp_path / "wf")
    store.approve(risky_plan(), "wf1", expires_days=30)
    path = tmp_path / "wf" / "wf1.json"
    data = json.loads(path.read_text())
    if edit == "plan":
        data["plan_text"] = data["plan_text"].replace("index.html", "about.html")
    elif edit == "approvals":
        data["approved_actions"] = ["del"]
    elif edit == "expiry":
        data["expires_at"] = None
    else:
        data["name"] = "other"
    path.write_text(json.dumps(data))
    with pytest.raises(WorkflowError):
        store.load("wf1")
    with pytest.raises(WorkflowError):
        run_workflow(store, "wf1", adapter="fake", fixture=True, base_dir=tmp_path)
    assert store.list()[0]["status"] == "invalid"


def test_expiry(tmp_path):
    store = WorkflowStore(tmp_path / "wf")
    now = datetime(2026, 12, 19, tzinfo=timezone.utc)
    store.approve(FORM, "short", expires_days=1, now=now)
    store.load("short", now=now + timedelta(hours=23))
    with pytest.raises(WorkflowError, match="expired"):
        store.load("short", now=now + timedelta(days=1, seconds=1))


@pytest.mark.parametrize("kwargs,match", [
    ({"name": "Bad Name"}, "workflow name"),
    ({"name": "../escape"}, "workflow name"),
    ({"name": "ok", "approved_actions": ["nope"]}, "not in the plan"),
    ({"name": "ok", "approved_actions": ["open"]}, "only click"),
    ({"name": "ok", "expires_days": 0}, "expires_days"),
])
def test_approve_rejects_bad_input(tmp_path, kwargs, match):
    with pytest.raises(WorkflowError, match=match):
        WorkflowStore(tmp_path / "wf").approve(risky_plan(), **kwargs)


def test_approve_refuses_policy_denials_and_bad_plans(tmp_path):
    store = WorkflowStore(tmp_path / "wf")
    with pytest.raises(WorkflowError, match="static policy"):
        store.approve(OFFSITE, "ext")
    with pytest.raises(WorkflowError):
        store.approve('{"task_id": "x", "allowed_origins": ["http://a"], "actions": [{"type": "shell"}]}', "bad")
    assert not (tmp_path / "wf" / "ext.json").exists()


def test_replace_and_revoke_keep_audit_copies(tmp_path):
    store = WorkflowStore(tmp_path / "wf")
    store.approve(FORM, "form")
    with pytest.raises(WorkflowError, match="already exists"):
        store.approve(FORM, "form")
    store.approve(FORM, "form", replace=True, note="second review")
    store.revoke("form")
    archived = sorted(p.name for p in (tmp_path / "wf" / "archive").iterdir())
    assert len(archived) == 2 and any(".replaced." in n for n in archived) and any(".revoked." in n for n in archived)
    with pytest.raises(WorkflowError, match="no approved workflow"):
        store.load("form")


def test_fixture_workflow_needs_fixture_flag(tmp_path):
    store = WorkflowStore(tmp_path / "wf")
    store.approve(FORM, "form")
    with pytest.raises(WorkflowError, match="fixture"):
        run_workflow(store, "form", adapter="fake", base_dir=tmp_path)


def test_cli_workflow_commands(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    plan = tmp_path / "risky.json"
    plan.write_text(risky_plan())
    # Not a terminal and no --yes: refused (an automated caller must opt in explicitly).
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert main(["workflow", "approve", str(plan), "--name", "r"]) == 2
    assert main(["workflow", "approve", str(plan), "--name", "r", "--approve", "del", "--yes"]) == 0
    offsite = tmp_path / "offsite.json"
    offsite.write_text(OFFSITE)
    assert main(["workflow", "approve", str(offsite), "--name", "x", "--yes"]) == 3
    capsys.readouterr()
    assert main(["workflow", "list"]) == 0
    assert "r " in capsys.readouterr().out
    assert main(["workflow", "show", "r"]) == 0
    assert json.loads(capsys.readouterr().out)["approved_actions"] == ["del"]
    assert main(["workflow", "run", "r", "--adapter", "fake", "--fixture", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["workflow"]["name"] == "r"
    assert main(["workflow", "run", "r", "--dry-run", "--fixture"]) == 0
    assert main(["workflow", "revoke", "r"]) == 0
    assert main(["workflow", "run", "r", "--adapter", "fake", "--fixture"]) == 2
