import json
from pathlib import Path

from neonskydive.cli import main

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def test_cli_fake_adapter_example(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["run", str(EXAMPLES / "fixture_form.json"), "--fixture", "--adapter", "fake", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "succeeded"


def test_cli_denials_and_invalid(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["run", str(EXAMPLES / "denied_password.json"), "--fixture", "--adapter", "fake"]) == 3
    assert main(["run", str(EXAMPLES / "denied_external.json"), "--fixture", "--adapter", "fake"]) == 3
    assert main(["validate", str(EXAMPLES / "fixture_form.json")]) == 2  # unresolved placeholder
    bad = tmp_path / "bad.json"
    bad.write_text('{"task_id": "x", "allowed_origins": ["http://a"], "actions": [{"action_id": "a", "type": "shell"}]}')
    assert main(["validate", str(bad)]) == 2
    assert main(["run", str(EXAMPLES / "fixture_form.json"), "--fixture", "--out", "/tmp/x"]) == 2


def test_cli_resume_fake(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    args = ["run", str(EXAMPLES / "fixture_form.json"), "--fixture", "--fixture-port", "0", "--adapter", "fake"]
    assert main(args) == 0
    # Resume with a random fixture port -> different plan hash -> refused, not silently replayed.
    assert main(args + ["--resume"]) == 1
