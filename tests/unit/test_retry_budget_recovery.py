import json
import os
import subprocess
import sys
import threading

from neonskydive import metrics
from neonskydive.adapters.base import AdapterError
from neonskydive.adapters.fake import FakeAdapter, fixture_like_site
from neonskydive.engine import Engine
from tests.conftest import NAV, ORIGIN, make_plan

READ = {"action_id": "r", "type": "read_text", "target": "#title"}
SAVE = {"action_id": "save", "type": "click", "target": "#save"}
FILL = {"action_id": "fill-name", "type": "fill", "target": "#name", "args": {"value": "Ada"}}


def _fake():
    return FakeAdapter(ORIGIN, fixture_like_site(ORIGIN))


def _fail_n(method: str, target: str, n: int):
    left = {"n": n}

    def hook(m, arg):
        if m == method and arg == target and left["n"] > 0:
            left["n"] -= 1
            raise AdapterError("transient failure")
    return hook


def test_idempotent_transient_failure_is_retried():
    a = _fake()
    a.hook = _fail_n("read_text", "#title", 1)
    res = Engine(make_plan([NAV, READ], retry={"max_attempts": 3, "backoff_s": 0}), a).run()
    assert res.status == "succeeded"
    assert [(r.action_id, r.status, r.attempt) for r in res.receipts][-2:] == [("r", "failed", 1), ("r", "ok", 2)]
    assert res.metrics["retries"] == 1 and res.metrics["attempts_total"] == 3


def test_retries_are_bounded():
    a = _fake()
    a.hook = _fail_n("read_text", "#title", 99)
    res = Engine(make_plan([NAV, READ], retry={"max_attempts": 3, "backoff_s": 0}), a).run()
    assert res.status == "failed"
    assert [r.attempt for r in res.receipts if r.action_id == "r"] == [1, 2, 3]


def test_click_failure_before_dispatch_is_retried():
    a = _fake()
    a.hook = _fail_n("describe", "#save", 1)  # target lookup failed: nothing was clicked
    res = Engine(make_plan([NAV, FILL, SAVE], retry={"max_attempts": 2, "backoff_s": 0}), a).run()
    assert res.status == "succeeded"
    assert a.calls.count(("click", "#save")) == 1


def test_click_failure_during_dispatch_is_uncertain_and_never_retried(tmp_path):
    a = _fake()
    a.hook = _fail_n("click", "#save", 1)
    res = Engine(make_plan([NAV, FILL, SAVE], retry={"max_attempts": 5, "backoff_s": 0}), a, out_dir=tmp_path).run()
    assert res.status == "needs_review" and res.exit_code == 5
    assert a.calls.count(("click", "#save")) == 1
    assert res.receipts[-1].status == "uncertain" and res.receipts[-1].retryable is False
    assert json.loads((tmp_path / "checkpoint.json").read_text())["steps"]["save"]["state"] == "uncertain"


def test_postcondition_failure_after_click_not_retried(tmp_path):
    save = {**SAVE, "expect": {"url_path": "/elsewhere"}}
    a = _fake()
    res = Engine(make_plan([NAV, FILL, save], retry={"max_attempts": 3, "backoff_s": 0}), a, out_dir=tmp_path).run()
    assert res.status == "failed" and a.calls.count(("click", "#save")) == 1
    # Dispatched, so recorded as done: a resume will never replay it.
    assert json.loads((tmp_path / "checkpoint.json").read_text())["steps"]["save"]["state"] == "done"


def test_attempt_budget():
    a = _fake()
    a.hook = _fail_n("read_text", "#title", 99)
    plan = make_plan([NAV, READ], retry={"max_attempts": 5, "backoff_s": 0}, budgets={"max_attempts_total": 3})
    res = Engine(plan, a).run()
    assert res.metrics["attempts_total"] == 3
    assert res.status in {"failed", "budget_exceeded"}


def test_memory_budget_enforced():
    plan = make_plan([NAV, READ, READ | {"action_id": "r2"}], budgets={"max_memory_mb": 64})
    res = Engine(plan, _fake(), memory_sampler=lambda: (5000.0, "test")).run()
    assert res.status == "budget_exceeded" and "memory" in res.message and res.exit_code == 4


def test_memory_budget_requires_measurement(monkeypatch):
    monkeypatch.setattr(metrics, "psutil_available", lambda: False)
    a = _fake()
    res = Engine(make_plan([NAV], budgets={"max_memory_mb": 512}), a).run()
    assert res.status == "failed" and "psutil" in res.message and a.calls == []


def test_peak_memory_recorded():
    res = Engine(make_plan([NAV, READ]), _fake()).run()
    assert res.metrics["peak_rss_mb"] is not None and res.metrics["memory_method"]


def test_cancel_during_backoff():
    cancel = threading.Event()
    a = _fake()

    def hook(m, arg):
        if m == "read_text":
            cancel.set()
            raise AdapterError("flaky")
    a.hook = hook
    res = Engine(make_plan([NAV, READ], retry={"max_attempts": 3, "backoff_s": 5}), a, cancel=cancel).run()
    assert res.status == "cancelled" and res.duration_ms < 4000
    assert a.calls.count(("read_text", "#title")) == 1


def _crash_on_click(tmp_path):
    plan = make_plan([NAV, FILL, SAVE])
    a = _fake()
    a.hook = _fail_n("click", "#save", 1)
    Engine(plan, a, out_dir=tmp_path).run()
    return plan


def test_operator_confirms_done(tmp_path):
    plan = _crash_on_click(tmp_path)
    b = _fake()
    res = Engine(plan, b, out_dir=tmp_path, resolutions={"save": "done"}).run(resume=True)
    assert res.status == "succeeded" and ("click", "#save") not in b.calls
    assert any(r.status == "skipped" and "operator confirmed" in r.reason for r in res.receipts)


def test_operator_confirms_not_done_executes_once(tmp_path):
    plan = _crash_on_click(tmp_path)
    b = _fake()
    res = Engine(plan, b, out_dir=tmp_path, resolutions={"save": "not_done"}).run(resume=True)
    assert res.status == "succeeded" and b.calls.count(("click", "#save")) == 1


def test_lock_blocks_concurrent_run(tmp_path):
    (tmp_path / ".lock").write_text(str(os.getppid()))  # a live process that is not us
    a = _fake()
    res = Engine(make_plan([NAV]), a, out_dir=tmp_path).run()
    assert res.status == "failed" and "another run" in res.message and a.calls == []


def test_stale_lock_is_taken_over(tmp_path):
    if os.name == "nt":
        return  # Windows never assumes a lock is stale (documented)
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    (tmp_path / ".lock").write_text(str(p.pid))
    res = Engine(make_plan([NAV]), _fake(), out_dir=tmp_path).run()
    assert res.status == "succeeded" and not (tmp_path / ".lock").exists()


def test_checkpoint_counts_runs_and_attempts(tmp_path):
    a = _fake()
    a.hook = _fail_n("read_text", "#title", 1)
    Engine(make_plan([NAV, READ], retry={"max_attempts": 2, "backoff_s": 0}), a, out_dir=tmp_path).run()
    cp = json.loads((tmp_path / "checkpoint.json").read_text())
    assert cp["runs"] == 1 and cp["steps"]["r"]["attempts"] == 2 and cp["steps"]["r"]["state"] == "done"
