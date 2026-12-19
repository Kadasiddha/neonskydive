import json
from pathlib import Path

from neonskydive.cli import main
from neonskydive.engine import Engine
from neonskydive.reports.neonrea import EVIDENCE_KEYS, build_bundle, validate_bundle
from tests.conftest import NAV, make_plan

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples"


def test_neonrea_bundle(fake, tmp_path):
    plan = make_plan([NAV,
                      {"action_id": "fill-name", "type": "fill", "target": "#name", "args": {"value": "SecretName"}},
                      {"action_id": "h", "type": "read_text", "target": "#hostile"},
                      {"action_id": "x", "type": "click", "target": "#external-link"}])
    Engine(plan, fake, out_dir=tmp_path).run()
    bundle = build_bundle(tmp_path)
    assert validate_bundle(bundle) == []
    assert len(bundle["evidence"]) == 3 and len(bundle["denials"]) == 1
    for ev in bundle["evidence"]:
        assert set(EVIDENCE_KEYS) <= set(ev)
        assert ev["permissions_scope"] == bundle["scope"]["authorization_id"]
    blob = json.dumps(bundle)
    assert "SecretName" not in blob and "sk-test" not in blob


def test_bundle_validation_catches_tampering(fake, tmp_path):
    Engine(make_plan([NAV]), fake, out_dir=tmp_path).run()
    b = build_bundle(tmp_path)
    b["evidence"][0]["confidence"] = "certain"
    b["evidence"][0]["permissions_scope"] = "other"
    assert len(validate_bundle(b)) == 2


def test_cli_plan_then_run_then_export(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "p.toml"
    cfg.write_text(f'[planner]\nprovider = "fake"\nscript = "{(ROOT / "tests/fixtures/planner/ok.json").as_posix()}"\n')
    assert main(["plan", str(EXAMPLES / "task_fixture_form.json"), "--config", str(cfg), "--fixture",
                 "--out", "plans/p.json"]) == 0
    written = (tmp_path / "plans" / "p.json").read_text()
    assert "${FIXTURE_ORIGIN}" in written and '"submit_forms"' in written
    assert main(["run", "plans/p.json", "--fixture", "--adapter", "fake", "--json"]) == 0
    result = json.loads((tmp_path / "runs" / "planned-fixture-form" / "result.json").read_text())
    assert result["status"] == "succeeded"
    assert main(["export-neonrea", "runs/planned-fixture-form"]) == 0
    assert (tmp_path / "runs" / "planned-fixture-form" / "neonrea_bundle.json").exists()
    assert main(["export-neonrea", "../outside"]) == 2


def test_cli_plan_rejections(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    task = str(EXAMPLES / "task_fixture_form.json")
    disabled = tmp_path / "d.toml"
    disabled.write_text("[planner]\n")
    assert main(["plan", task, "--config", str(disabled), "--fixture"]) == 2
    evil = tmp_path / "e.toml"
    evil.write_text(f'[planner]\nprovider = "fake"\n'
                    f'script = "{(ROOT / "tests/fixtures/planner/evil_navigation.json").as_posix()}"\n')
    assert main(["plan", task, "--config", str(evil), "--fixture"]) == 3
    assert not (tmp_path / "plans").exists()


def test_cli_confirm_flags_validation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    plan = str(EXAMPLES / "fixture_form.json")
    assert main(["run", plan, "--fixture", "--adapter", "fake", "--confirm-done", "save"]) == 2
    assert main(["run", plan, "--fixture", "--adapter", "fake", "--resume",
                 "--confirm-done", "save", "--confirm-not-done", "save"]) == 2
