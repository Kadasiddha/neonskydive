"""S4: MCP stdio server. Clients may use approved workflows only; they can never widen access."""

import io
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from neonskydive import mcp_server
from neonskydive.mcp_server import PROTOCOL_VERSIONS, Server
from neonskydive.workflows import WorkflowStore

ROOT = Path(__file__).resolve().parents[2]
FORM = (ROOT / "examples" / "fixture_form.json").read_text(encoding="utf-8")


class Client:
    def __init__(self, tmp_path, **kw):
        self.out = io.StringIO()
        self.server = Server(tmp_path / "wf", adapter="fake", fixture=True, out=self.out, base_dir=tmp_path, **kw)
        self._read = 0

    def send(self, method, params=None, msg_id=1):
        msg = {"jsonrpc": "2.0", "method": method}
        if msg_id is not None:
            msg["id"] = msg_id
        if params is not None:
            msg["params"] = params
        self.server.handle_line(json.dumps(msg))
        self.server.wait()
        return self.replies()

    def call(self, tool, arguments=None, msg_id=1):
        replies = self.send("tools/call", {"name": tool, "arguments": arguments or {}}, msg_id)
        assert len(replies) == 1
        return replies[0]

    def replies(self):
        lines = self.out.getvalue().splitlines()[self._read:]
        self._read += len(lines)
        return [json.loads(x) for x in lines]


@pytest.fixture
def client(tmp_path):
    WorkflowStore(tmp_path / "wf").approve(FORM, "form-demo")
    return Client(tmp_path)


def test_initialize_negotiates_version(client):
    r = client.send("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "t", "version": "0"}})[0]["result"]
    assert r["protocolVersion"] == "2025-06-18" and r["capabilities"] == {"tools": {"listChanged": False}}
    assert "untrusted_page_text" in r["instructions"]
    r = client.send("initialize", {"protocolVersion": "1999-01-01"})[0]["result"]
    assert r["protocolVersion"] == PROTOCOL_VERSIONS[0]
    assert client.send("notifications/initialized", msg_id=None) == []
    assert client.send("ping")[0]["result"] == {}


def test_tool_surface_is_closed(client):
    tools = client.send("tools/list")[0]["result"]["tools"]
    assert {t["name"] for t in tools} == {"list_workflows", "describe_workflow", "validate_plan", "run_workflow"}
    for t in tools:
        assert t["inputSchema"]["additionalProperties"] is False
    # Nothing that approves, edits, runs an arbitrary plan or chooses paths.
    for forbidden in ("approve_workflow", "run_plan", "write_file", "set_permissions"):
        assert client.call(forbidden)["error"]["code"] == -32602


def test_list_and_describe(client):
    r = client.call("list_workflows")["result"]
    assert r["structuredContent"]["workflows"][0]["name"] == "form-demo" and r["isError"] is False
    d = client.call("describe_workflow", {"name": "form-demo"})["result"]["structuredContent"]
    assert d["plan"]["task_id"] == "fixture-form-demo"
    assert "hunter2" not in json.dumps(d) and all("value" not in a for a in d["plan"]["actions"])
    assert client.call("describe_workflow", {"name": "missing"})["result"]["isError"] is True


def test_validate_plan_never_approves(client, tmp_path):
    plan = json.loads(FORM.replace("${FIXTURE_ORIGIN}", "http://127.0.0.1:9"))
    plan["task_id"] = "from-model"
    r = client.call("validate_plan", {"plan": plan})["result"]["structuredContent"]
    assert r["valid"] is True and "approve" in r["next_step"]
    assert [w["name"] for w in WorkflowStore(tmp_path / "wf").list()] == ["form-demo"]
    bad = client.call("validate_plan", {"plan": {"task_id": "x", "actions": []}})["result"]["structuredContent"]
    assert bad["valid"] is False
    denied = {"task_id": "offsite", "allowed_origins": ["http://127.0.0.1:9"], "actions": [
        {"action_id": "go", "type": "navigate", "args": {"url": "https://evil.example/steal"}}]}
    r = client.call("validate_plan", {"plan": denied})["result"]["structuredContent"]
    assert r["valid"] is False and r["denials"]
    huge = {"task_id": "x", "pad": "a" * (300 * 1024)}
    assert client.call("validate_plan", {"plan": huge})["result"]["isError"] is True


def test_run_workflow(client, tmp_path):
    r = client.call("run_workflow", {"name": "form-demo"})["result"]
    s = r["structuredContent"]
    assert r["isError"] is False and s["status"] == "succeeded" and s["workflow"]["name"] == "form-demo"
    assert "untrusted_page_text" in s["notice"]
    # The hostile fixture text comes back as data; it did not change what ran.
    assert len(s["receipts"]) == 7 and all("evil.example" not in json.dumps(x.get("evidence", {}).get("url"))
                                           for x in s["receipts"])
    assert (tmp_path / "runs/fixture-form-demo/result.json").is_file()
    dry = client.call("run_workflow", {"name": "form-demo", "dry_run": True})["result"]["structuredContent"]
    assert dry["status"] == "dry_run"


@pytest.mark.parametrize("arguments", [
    {"name": "form-demo", "approve": ["save"]},
    {"name": "form-demo", "out": "/tmp/x"},
    {"name": "form-demo", "adapter": "playwright"},
    {"name": "form-demo", "dry_run": "yes"},
    {"name": 5},
])
def test_run_rejects_extra_or_bad_arguments(client, arguments):
    assert client.call("run_workflow", arguments)["error"]["code"] == -32602


def test_run_refuses_edited_or_unknown_workflow(client, tmp_path):
    path = tmp_path / "wf" / "form-demo.json"
    data = json.loads(path.read_text())
    data["plan_text"] = data["plan_text"].replace("index.html", "about.html")
    path.write_text(json.dumps(data))
    r = client.call("run_workflow", {"name": "form-demo"})["result"]
    assert r["isError"] is True and "edited after approval" in r["content"][0]["text"]
    assert client.call("run_workflow", {"name": "nope"})["result"]["isError"] is True


def test_one_run_at_a_time_and_cancel(client, monkeypatch):
    started, release = threading.Event(), threading.Event()
    seen = {}

    def slow_run(store, name, **kw):
        seen["cancel"] = kw["cancel"]
        started.set()
        release.wait(5)

        class R:
            exit_code = 4

            def to_dict(self):
                return {"status": "cancelled" if kw["cancel"].is_set() else "succeeded"}
        return R()

    monkeypatch.setattr(mcp_server, "run_workflow", slow_run)
    client.server.handle_line(json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                          "params": {"name": "run_workflow", "arguments": {"name": "form-demo"}}}))
    assert started.wait(5)
    busy = client.server
    busy.handle_line(json.dumps({"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                                 "params": {"name": "run_workflow", "arguments": {"name": "form-demo"}}}))
    busy.handle_line(json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled",
                                 "params": {"requestId": 7}}))
    assert seen["cancel"].is_set()
    release.set()
    client.server.wait()
    replies = {m["id"]: m for m in client.replies()}
    assert "another workflow is running" in replies[8]["result"]["content"][0]["text"]
    assert replies[7]["result"]["structuredContent"]["status"] == "cancelled"


def test_protocol_errors(client):
    s, out = client.server, client
    s.handle_line("{not json")
    s.handle_line(json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "ping"}]))
    s.handle_line(json.dumps({"jsonrpc": "1.0", "id": 2, "method": "ping"}))
    s.handle_line(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "resources/list"}))
    s.handle_line(json.dumps({"jsonrpc": "2.0", "id": 4, "method": "ping", "params": [1]}))
    s.handle_line(json.dumps({"jsonrpc": "2.0", "id": 5, "result": {}}))  # stray response: ignored
    s.handle_line("x" * (1024 * 1024 + 10))
    codes = [m["error"]["code"] for m in out.replies()]
    assert codes == [-32700, -32600, -32600, -32601, -32602, -32600]


def test_stdio_subprocess_keeps_stdout_clean(tmp_path):
    WorkflowStore(tmp_path / "wf").approve(FORM, "form-demo")
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "run_workflow", "arguments": {"name": "form-demo"}}},
    ]
    start = time.monotonic()
    proc = subprocess.run([sys.executable, "-m", "neonskydive", "mcp", "--store", "wf", "--adapter", "fake",
                           "--fixture"], input="\n".join(json.dumps(m) for m in msgs) + "\n",
                          capture_output=True, text=True, cwd=tmp_path, timeout=120)
    assert proc.returncode == 0, proc.stderr
    replies = [json.loads(line) for line in proc.stdout.splitlines()]  # every stdout line is JSON-RPC
    assert [r["id"] for r in replies] == [1, 2]
    assert replies[1]["result"]["structuredContent"]["status"] == "succeeded"
    assert "neonskydive mcp:" in proc.stderr
    assert time.monotonic() - start < 120
