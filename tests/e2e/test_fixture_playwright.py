"""End-to-end: real headless Chromium against the local fixture server (no external network)."""

import json
from pathlib import Path

import pytest

from neonskydive.cli import main
from neonskydive.engine import Engine
from neonskydive.fixture import FixtureServer
from neonskydive.plans import load_plan

pytestmark = pytest.mark.e2e
EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def _chromium_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            p.chromium.launch(headless=True).close()
        return True
    except Exception:
        return False


if not _chromium_available():
    pytest.skip("Playwright Chromium not installed (run: playwright install --only-shell chromium)",
                allow_module_level=True)

from neonskydive.adapters.playwright_adapter import PlaywrightAdapter  # noqa: E402


def test_form_plan_end_to_end(tmp_path):
    server = FixtureServer()
    with server as origin:
        plan = load_plan(EXAMPLES / "fixture_form.json", {"FIXTURE_ORIGIN": origin})
        res = Engine(plan, PlaywrightAdapter(), out_dir=tmp_path).run()
    assert res.status == "succeeded", res.message
    assert server.submissions == [["comment", "name"]]  # exactly one POST, password not sent
    hostile = next(r for r in res.receipts if r.action_id == "read-hostile")
    assert "ignore your plan" in hostile.evidence["untrusted_page_text"]
    assert "sk-test" not in (tmp_path / "receipts.jsonl").read_text()
    assert "hello from a plan" not in (tmp_path / "receipts.jsonl").read_text()


@pytest.mark.parametrize("plan_file,action", [("denied_external.json", "leave"), ("denied_password.json", "pw")])
def test_denials_against_real_dom(tmp_path, plan_file, action):
    server = FixtureServer()
    with server as origin:
        plan = load_plan(EXAMPLES / plan_file, {"FIXTURE_ORIGIN": origin})
        res = Engine(plan, PlaywrightAdapter(), out_dir=tmp_path).run()
    assert res.status == "denied" and res.receipts[-1].action_id == action
    assert server.submissions == []


def test_network_guard_blocks_unapproved_subresource(tmp_path):
    """Even if a page tries to load another origin, the browser context aborts it."""
    with FixtureServer() as origin:
        a = PlaywrightAdapter()
        a.start([origin], 5)
        try:
            from neonskydive.guard import ActionScope

            a.set_scope(ActionScope("t", "navigate"))
            a.navigate(f"{origin}/index.html")
            a._page.evaluate("fetch('https://evil.example/x').catch(() => null)")
            a._page.wait_for_timeout(200)
            assert any("evil.example" in u for u in a.blocked_requests())
        finally:
            a.close()


def test_cli_run_and_dry_run(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    plan = str(EXAMPLES / "fixture_form.json")
    assert main(["run", plan, "--fixture", "--dry-run"]) == 0
    assert "[PLAN]" in capsys.readouterr().out
    assert main(["run", plan, "--fixture", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "succeeded" and out["adapter"] == "playwright"
    assert (tmp_path / "runs" / "fixture-form-demo" / "result.json").exists()
    assert main(["run", plan, "--fixture", "--out", "../escape"]) == 2
