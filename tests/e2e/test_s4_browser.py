"""S4 in real headless Chromium: an MCP client runs an approved workflow; approvals come only from the record."""

import io
import json
from pathlib import Path

import pytest

from neonskydive.mcp_server import Server
from neonskydive.reports.models import check_run_dir
from neonskydive.workflows import WorkflowStore
from tests.e2e.test_fixture_playwright import _chromium_available

if not _chromium_available():
    pytest.skip("Playwright Chromium not installed", allow_module_level=True)

pytestmark = pytest.mark.e2e
ROOT = Path(__file__).resolve().parents[2]


def _risky(task_id):
    return json.dumps({"task_id": task_id, "allowed_origins": ["${FIXTURE_ORIGIN}"], "actions": [
        {"action_id": "open", "type": "navigate", "args": {"url": "${FIXTURE_ORIGIN}/index.html"}},
        {"action_id": "del", "type": "click", "target": "#delete-account"}]})


def _run(server, out, name):
    server.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": "run_workflow", "arguments": {"name": name}}}))
    server.wait()
    return json.loads(out.getvalue().splitlines()[-1])["result"]["structuredContent"]


def test_mcp_runs_approved_workflow_in_chromium(tmp_path):
    store = WorkflowStore(tmp_path / "wf")
    store.approve((ROOT / "examples" / "fixture_form.json").read_text(), "form")
    store.approve(_risky("risky-unapproved"), "risky-unapproved")
    out = io.StringIO()
    server = Server(tmp_path / "wf", adapter="playwright", fixture=True, out=out, base_dir=tmp_path)
    res = _run(server, out, "form")
    assert res["status"] == "succeeded" and res["adapter"] == "playwright"
    assert check_run_dir(tmp_path / "runs" / "fixture-form-demo") == []
    # The destructive-looking click was not pre-approved, and the client has no way to approve it.
    res = _run(server, out, "risky-unapproved")
    assert res["status"] == "denied" and "needs approval" in res["receipts"][-1]["reason"]
