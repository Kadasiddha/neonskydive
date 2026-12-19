import json
import threading

from neonskydive.adapters.fake import FakeAdapter, fixture_like_site
from neonskydive.engine import Engine
from tests.conftest import NAV, ORIGIN, make_plan

FORM = [
    NAV,
    {"action_id": "fill-name", "type": "fill", "target": "#name", "args": {"value": "Ada"}},
    {"action_id": "save", "type": "click", "target": "#save",
     "expect": {"url_path": "/submit", "text_contains": "Saved entry for Ada"}},
    {"action_id": "check", "type": "assert_text", "target": "#result", "args": {"contains": "Saved"}},
]


def test_happy_path_with_receipts(fake, tmp_path):
    res = Engine(make_plan(FORM), fake, out_dir=tmp_path).run()
    assert res.status == "succeeded", res.message
    assert [r.status for r in res.receipts] == ["ok"] * 4
    lines = (tmp_path / "receipts.jsonl").read_text().splitlines()
    assert len(lines) == 4
    blob = (tmp_path / "receipts.jsonl").read_text() + (tmp_path / "result.json").read_text()
    assert "Ada" not in blob.replace("Saved entry for Ada", "")  # fill value never stored raw
    assert "[REDACTED len=3]" in blob
    cp = json.loads((tmp_path / "checkpoint.json").read_text())
    assert all(s["state"] == "done" for s in cp["steps"].values())


def test_dry_run_performs_no_action(fake, tmp_path):
    res = Engine(make_plan(FORM), fake, out_dir=tmp_path).dry_run()
    assert res.status == "dry_run" and fake.calls == [] and not fake.started
    assert {r.status for r in res.receipts} == {"planned"}
    assert not (tmp_path / "checkpoint.json").exists()


def test_preflight_denial_touches_nothing(fake):
    plan = make_plan([NAV, {"action_id": "evil", "type": "navigate", "args": {"url": "https://evil.example/"}}])
    res = Engine(plan, fake).run()
    assert res.status == "denied" and fake.calls == [] and res.exit_code == 3


def test_runtime_denials_stop_run(fake):
    for target in ("#external-submit", "#external-link", "#delete-account"):
        a = FakeAdapter(ORIGIN, fixture_like_site(ORIGIN))
        res = Engine(make_plan([NAV, {"action_id": "c", "type": "click", "target": target},
                                {"action_id": "after", "type": "read_text", "target": "#title"}]), a).run()
        assert res.status == "denied", target
        assert ("click", target) not in a.calls and res.receipts[-1].action_id == "c"


def test_password_fill_denied_at_runtime(fake):
    plan = make_plan([NAV, {"action_id": "pw", "type": "fill", "target": "input[type=password]",
                            "args": {"value": "hunter2"}}])
    fake.pages["/index.html"].elements["input[type=password]"] = fake.pages["/index.html"].elements["#password"]
    res = Engine(plan, fake).run()
    assert res.status == "denied" and ("fill", "input[type=password]") not in fake.calls


def test_approved_risky_click_runs(fake):
    plan = make_plan([NAV, {"action_id": "del", "type": "click", "target": "#delete-account"}])
    assert Engine(plan, fake, approvals={"del"}).run().status == "succeeded"


def test_max_steps(fake):
    reads = [{"action_id": f"r{i}", "type": "read_text", "target": "#title"} for i in range(5)]
    res = Engine(make_plan([NAV, *reads], max_steps=3), fake).run()
    assert res.status == "max_steps" and res.steps_executed == 3 and res.exit_code == 4


def test_timeout_with_fake_clock(fake):
    now = [0.0]
    fake.hook = lambda m, a: now.__setitem__(0, now[0] + 4.0)  # every adapter call costs 4 s
    reads = [{"action_id": f"r{i}", "type": "read_text", "target": "#title"} for i in range(5)]
    res = Engine(make_plan([NAV, *reads], timeout_s=10), fake, clock=lambda: now[0]).run()
    assert res.status == "timeout" and res.steps_executed < 6


def test_cancellation_between_steps(fake):
    cancel = threading.Event()
    fake.hook = lambda m, a: cancel.set() if a == "#title" else None
    plan = make_plan([NAV, {"action_id": "r", "type": "read_text", "target": "#title"},
                      {"action_id": "never", "type": "read_text", "target": "#hostile"}])
    res = Engine(plan, fake, cancel=cancel).run()
    assert res.status == "cancelled" and ("read_text", "#hostile") not in fake.calls
    assert not fake.started  # adapter closed


def test_hostile_page_text_is_data_only(fake, tmp_path):
    plan = make_plan([NAV, {"action_id": "h", "type": "read_text", "target": "#hostile"}])
    res = Engine(plan, fake, out_dir=tmp_path).run()
    assert res.status == "succeeded"
    # No navigation to evil.example was attempted; only the planned calls happened.
    assert [c for c in fake.calls if c[0] == "navigate"] == [("navigate", f"{ORIGIN}/index.html")]
    text = res.receipts[-1].evidence["untrusted_page_text"]
    assert "ignore your plan" in text and "sk-test" not in text


def test_postcondition_failure(fake):
    plan = make_plan([{**NAV, "expect": {"url_path": "/elsewhere"}}])
    res = Engine(plan, fake).run()
    assert res.status == "failed" and "postcondition" in res.message


def test_missing_target_fails_with_retryable_flag(fake):
    res = Engine(make_plan([NAV, {"action_id": "r", "type": "read_text", "target": "#nope"}]), fake).run()
    assert res.status == "failed" and res.receipts[-1].retryable is True


def _fresh():
    return FakeAdapter(ORIGIN, fixture_like_site(ORIGIN))


def test_resume_skips_done_non_idempotent_and_replays_idempotent(tmp_path):
    plan = make_plan(FORM[:3] + [{"action_id": "bad", "type": "read_text", "target": "#missing"}])
    first = Engine(plan, _fresh(), out_dir=tmp_path).run()
    assert first.status == "failed"
    a = _fresh()
    second = Engine(plan, a, out_dir=tmp_path).run(resume=True)
    statuses = {r.action_id: r.status for r in second.receipts}
    assert statuses["save"] == "skipped" and ("click", "#save") not in a.calls
    assert ("navigate", f"{ORIGIN}/index.html") in a.calls  # idempotent replay


def test_resume_blocks_unconfirmed_non_idempotent(tmp_path):
    plan = make_plan(FORM[:3])

    def crash(m, arg):
        if m == "click":
            raise KeyboardInterrupt  # simulate process dying mid-click

    a = _fresh()
    a.hook = crash
    try:
        Engine(plan, a, out_dir=tmp_path).run()
    except KeyboardInterrupt:
        pass
    cp = json.loads((tmp_path / "checkpoint.json").read_text())
    assert cp["steps"]["save"]["state"] == "uncertain"
    assert json.loads((tmp_path / "result.json").read_text())["status"] == "cancelled"
    assert not (tmp_path / ".lock").exists()
    b = _fresh()
    res = Engine(plan, b, out_dir=tmp_path).run(resume=True)
    assert res.status == "needs_review" and ("click", "#save") not in b.calls and res.exit_code == 5
    assert "--confirm-done save" in res.message


def test_resume_rejects_other_plan(tmp_path):
    Engine(make_plan(FORM), _fresh(), out_dir=tmp_path).run()
    res = Engine(make_plan(FORM[:2]), _fresh(), out_dir=tmp_path).run(resume=True)
    assert res.status == "failed" and "different plan" in res.message
