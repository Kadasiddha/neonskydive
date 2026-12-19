"""Bounded executor: plan -> policy -> adapter -> receipts/checkpoint.

Guarantees:
* Dry run validates and prints decisions; it never starts an adapter.
* Stops at max_steps, the plan deadline, any budget (attempts, memory), or when
  `cancel` is set. A hard interrupt (KeyboardInterrupt) still closes the adapter
  and writes the result.
* Any policy denial or unknown action stops the run (fail closed).
* Bounded retry (plan.retry) only where a retry cannot repeat a side effect:
  failures before dispatch (target lookup, policy inputs) and failures of
  idempotent actions. A non-idempotent action that fails *during* dispatch has
  an unknown outcome: the step is marked "uncertain", never retried, and the
  run ends with needs_review.
* Checkpoint is written before and after every attempt. On resume, completed
  idempotent steps are replayed to rebuild browser state, completed
  non-idempotent steps are skipped, and an uncertain step blocks the run until
  the operator resolves it (confirm done / confirm not done).
* One run per evidence directory at a time (lock file).
* Page text is recorded as redacted, untrusted data only; it never becomes an action.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from . import metrics
from .adapters.base import Adapter, AdapterError, ElementInfo, TargetChanged
from .evidence import EvidenceWriter, redact_text, redact_url, redact_value
from .plans import KNOWN_ACTIONS, Action, Plan
from .policy import Decision, Policy, scope_for

MAX_ACTION_TIMEOUT_S = 10.0

# Run statuses -> CLI exit codes
EXIT_CODES = {
    "succeeded": 0,
    "dry_run": 0,
    "failed": 1,
    "denied": 3,
    "max_steps": 4,
    "timeout": 4,
    "cancelled": 4,
    "budget_exceeded": 4,
    "needs_review": 5,
    "paused": 5,
}

STATE_CHANGING = frozenset({"navigate", "fill", "click"})


@dataclass
class StepReceipt:
    action_id: str
    type: str
    status: str  # ok | denied | failed | uncertain | skipped | planned | cancelled
    risk: str
    reason: str
    duration_ms: int = 0
    retryable: bool = False
    idempotent: bool = True
    attempt: int = 1
    phase: str = ""  # pre | dispatch | post: where a failure happened
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class RunResult:
    task_id: str
    status: str
    adapter: str
    dry_run: bool
    steps_executed: int
    duration_ms: int
    receipts: list[StepReceipt]
    message: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)
    workflow: dict[str, str] | None = None  # name + plan_sha256 when run from an approved workflow

    @property
    def exit_code(self) -> int:
        return EXIT_CODES.get(self.status, 1)

    def to_dict(self) -> dict[str, Any]:
        d = {"schema": "neonskydive.result", "schema_version": 1, **asdict(self)}
        d["exit_code"] = self.exit_code
        if d["workflow"] is None:
            del d["workflow"]
        return d


def plan_hash(plan: Plan) -> str:
    return hashlib.sha256(plan.model_dump_json().encode()).hexdigest()[:16]


class CheckpointError(Exception):
    pass


class RunLockError(Exception):
    pass


class Checkpoint:
    """JSON checkpoint: per-action state started | done | uncertain. Stores no input values."""

    def __init__(self, path: Path | None, plan: Plan):
        self.path = path
        self.data: dict[str, Any] = {
            "task_id": plan.task_id, "plan_hash": plan_hash(plan), "runs": 0, "steps": {},
        }

    def load(self, plan: Plan) -> None:
        if self.path is None or not self.path.exists():
            raise CheckpointError("no checkpoint to resume from")
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            raise CheckpointError(f"checkpoint unreadable: {e}") from e
        if data.get("plan_hash") != plan_hash(plan) or data.get("task_id") != plan.task_id:
            raise CheckpointError("checkpoint belongs to a different plan; refusing to resume")
        self.data = data

    def state(self, action_id: str) -> str | None:
        return self.data["steps"].get(action_id, {}).get("state")

    def mark(self, action: Action, state: str, attempt: int | None = None, **extra: Any) -> None:
        prev = self.data["steps"].get(action.action_id, {})
        self.data["steps"][action.action_id] = {
            **prev,
            "state": state,
            "idempotent": action.is_idempotent(),
            "attempts": attempt if attempt is not None else prev.get("attempts", 0),
            "at": time.time(),
            **extra,
        }
        self.save()

    def bump_runs(self) -> None:
        self.data["runs"] = int(self.data.get("runs", 0)) + 1
        self.save()

    def save(self) -> None:
        if self.path is not None:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
            tmp.replace(self.path)  # atomic rename on POSIX and NTFS


class RunLock:
    """Exclusive lock file in the evidence dir so two runs never share a checkpoint."""

    def __init__(self, out_dir: Path | None):
        self.path = out_dir / ".lock" if out_dir else None
        self.held = False

    def acquire(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if not self._stale():
                raise RunLockError(f"another run holds {self.path} (delete it only if no run is active)") from None
            self.path.unlink(missing_ok=True)
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w") as f:
            f.write(str(os.getpid()))
        self.held = True

    def _stale(self) -> bool:
        """True only if the owning PID is provably gone (POSIX). Windows: never assume stale."""
        if os.name == "nt":  # os.kill on Windows terminates processes; do not probe
            return False
        try:
            pid = int(self.path.read_text().strip())  # type: ignore[union-attr]
        except (OSError, ValueError):
            return False
        if pid == os.getpid():
            return True
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False

    def release(self) -> None:
        if self.held and self.path is not None:
            self.path.unlink(missing_ok=True)
            self.held = False


class Engine:
    def __init__(
        self,
        plan: Plan,
        adapter: Adapter | None,
        *,
        approvals: set[str] | None = None,
        out_dir: Path | None = None,
        cancel: threading.Event | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_step: Callable[[StepReceipt], None] | None = None,
        resolutions: dict[str, str] | None = None,
        memory_sampler: Callable[[], tuple[float | None, str]] = metrics.sample_rss_mb,
    ):
        self.plan = plan
        self.adapter = adapter
        self.policy = Policy.for_plan(plan, approvals)
        self.evidence = EvidenceWriter(out_dir)
        self.checkpoint = Checkpoint(out_dir / "checkpoint.json" if out_dir else None, plan)
        self.lock = RunLock(out_dir)
        self.cancel = cancel or threading.Event()
        self.clock = clock
        self.on_step = on_step
        # Operator answers for uncertain steps: action_id -> "done" | "not_done"
        self.resolutions = dict(resolutions or {})
        bad = {v for v in self.resolutions.values()} - {"done", "not_done"}
        if bad:
            raise ValueError(f"invalid resolution values: {sorted(bad)}")
        self.memory_sampler = memory_sampler
        self._peak_mb: float | None = None
        self._mem_method = ""
        self._attempts_total = 0
        self._retries = 0
        self._guard_seen = 0
        self._last_progress: tuple[str, str] | None = None
        self._seen_steps: dict[tuple[str, str, str, str], int] = {}
        self._no_progress = 0
        self.workflow: dict[str, str] | None = None  # set by workflows.run_workflow; recorded in result.json

    # ------------------------------------------------------------------
    def dry_run(self) -> RunResult:
        receipts = []
        status = "dry_run"
        for action in self.plan.actions[: self.plan.max_steps]:
            d = self.policy.check_static(action)
            receipts.append(
                StepReceipt(action.action_id, action.type, "planned" if d.allowed else "denied", d.risk,
                            d.reason, idempotent=action.is_idempotent(), evidence=_describe_action(action))
            )
            if not d.allowed:
                status = "denied"
        result = RunResult(self.plan.task_id, status, "none", True, 0, 0, receipts,
                           "dry run: no adapter started, no action performed")
        result.workflow = self.workflow
        self.evidence.result(result.to_dict())
        return result

    # ------------------------------------------------------------------
    def run(self, *, resume: bool = False) -> RunResult:
        if self.adapter is None:
            raise ValueError("run() needs an adapter; use dry_run() otherwise")
        start = self.clock()
        receipts: list[StepReceipt] = []

        # Static pre-flight over the whole plan: fail before touching anything.
        for action in self.plan.actions:
            d = self.policy.check_static(action)
            if not d.allowed:
                self._record(receipts, StepReceipt(action.action_id, action.type, "denied", d.risk, d.reason,
                                                   idempotent=action.is_idempotent()))
                return self._finish(start, "denied", receipts, 0, f"pre-flight denied {action.action_id}")

        budgets = self.plan.budgets
        if budgets.max_memory_mb is not None and not metrics.psutil_available():
            return self._finish(start, "failed", receipts, 0,
                                "memory budget set but process-tree measurement is unavailable; "
                                "install neonskydive[metrics] (psutil)")

        try:
            self.lock.acquire()
        except RunLockError as e:
            return RunResult(self.plan.task_id, "failed", getattr(self.adapter, "name", "none"), False, 0, 0,
                             receipts, str(e))
        try:
            if resume:
                try:
                    self.checkpoint.load(self.plan)
                except CheckpointError as e:
                    return self._finish(start, "failed", receipts, 0, str(e))
            self.checkpoint.bump_runs()
            return self._run_loop(start, receipts, resume)
        finally:
            self.lock.release()

    def _run_loop(self, start: float, receipts: list[StepReceipt], resume: bool) -> RunResult:
        assert self.adapter is not None
        deadline = start + self.plan.timeout_s
        executed = 0
        status, message = "succeeded", "all steps completed"
        max_attempts_total = self.plan.budgets.max_attempts_total or self.plan.max_steps * self.plan.retry.max_attempts
        current: Action | None = None
        self.adapter.start(self.policy.allowed_origins, min(MAX_ACTION_TIMEOUT_S, self.plan.timeout_s))
        self._guard_seen = 0
        self._sample_memory()
        try:
            for action in self.plan.actions:
                current = action
                if self.cancel.is_set():
                    status, message = "cancelled", f"cancelled before {action.action_id}"
                    break
                if deadline - self.clock() <= 0:
                    status, message = "timeout", f"plan timeout ({self.plan.timeout_s}s) before {action.action_id}"
                    break

                gate = self._resume_gate(action, resume)
                if gate is not None:
                    self._record(receipts, gate)
                    if gate.status == "skipped":
                        continue
                    status, message = "needs_review", gate.reason
                    break

                if executed >= self.plan.max_steps:
                    status, message = "max_steps", f"max_steps={self.plan.max_steps} reached"
                    break

                receipt, stop = self._attempt_loop(action, deadline, max_attempts_total, receipts)
                executed += 1
                if stop is not None:
                    status, message = stop
                    break
                assert receipt is not None
                if receipt.status != "ok":
                    status = {"denied": "denied", "uncertain": "needs_review"}.get(receipt.status, "failed")
                    message = f"{action.action_id}: {receipt.reason}"
                    break
                if self.clock() > deadline:
                    status, message = "timeout", f"plan timeout ({self.plan.timeout_s}s) after {action.action_id}"
                    break
                over = self._memory_over_budget()
                if over:
                    status, message = "budget_exceeded", over
                    break
                stalled = self._progress_check(action)
                if stalled:
                    status, message = "paused", stalled + "; paused for review (nothing further was executed)"
                    self.checkpoint.data["paused"] = {"after": action.action_id, "reason": stalled}
                    self.checkpoint.save()
                    break
        except KeyboardInterrupt:
            # Hard cancel (second Ctrl-C): outcome of the in-flight step is unknown.
            status = "cancelled"
            message = "hard cancel"
            if current is not None:
                message += f" during {current.action_id}"
                if self.checkpoint.state(current.action_id) == "started" and not current.is_idempotent():
                    self.checkpoint.mark(current, "uncertain")
                    message += " (non-idempotent: marked uncertain, resolve before resume)"
                self._record(receipts, StepReceipt(current.action_id, current.type, "cancelled", "n/a", message,
                                                   idempotent=current.is_idempotent()))
        finally:
            self.adapter.close()
        return self._finish(start, status, receipts, executed, message)

    def _resume_gate(self, action: Action, resume: bool) -> StepReceipt | None:
        """Decide what to do with a step that a previous run touched. None = execute it."""
        if not resume or action.is_idempotent():
            return None
        prior = self.checkpoint.state(action.action_id)
        if prior is None:
            return None
        if prior == "done":
            return StepReceipt(action.action_id, action.type, "skipped", "n/a",
                               "completed in previous run; non-idempotent, not replayed", idempotent=False)
        if prior in {"aborted", "not_done"}:
            return None  # provably nothing was dispatched (or the operator confirmed so)
        resolution = self.resolutions.get(action.action_id)
        if resolution == "done":
            self.checkpoint.mark(action, "done", resolved_by="operator")
            return StepReceipt(action.action_id, action.type, "skipped", "n/a",
                               "operator confirmed it completed; not replayed", idempotent=False)
        if resolution == "not_done":
            self.checkpoint.mark(action, "not_done", resolved_by="operator")
            return None  # operator confirmed no effect happened: safe to execute once
        return StepReceipt(
            action.action_id, action.type, "failed", "high",
            f"{action.action_id} has an unknown outcome from a previous run (state={prior}); "
            f"non-idempotent, not replayed. Check the target, then resume with "
            f"--confirm-done {action.action_id} or --confirm-not-done {action.action_id}",
            idempotent=False,
        )

    def _attempt_loop(self, action: Action, deadline: float, max_attempts_total: int,
                      receipts: list[StepReceipt]) -> tuple[StepReceipt | None, tuple[str, str] | None]:
        assert self.adapter is not None
        retry = self.plan.retry
        attempt = 0
        while True:
            attempt += 1
            if self._attempts_total >= max_attempts_total:
                return None, ("budget_exceeded", f"attempt budget ({max_attempts_total}) exhausted "
                                                 f"before {action.action_id}")
            self._attempts_total += 1
            remaining = deadline - self.clock()
            self.adapter.set_action_timeout(max(0.1, min(MAX_ACTION_TIMEOUT_S, remaining)))
            receipt = self._execute(action, attempt)
            self._sample_memory()
            can_retry = (
                receipt.status == "failed"
                and receipt.retryable
                and attempt < retry.max_attempts
                and self._attempts_total < max_attempts_total
            )
            if not can_retry:
                self._record(receipts, receipt)
                return receipt, None
            backoff = retry.backoff_s * (2 ** (attempt - 1))
            if deadline - self.clock() <= backoff:
                receipt.reason += "; no time left to retry"
                self._record(receipts, receipt)
                return receipt, None
            receipt.reason += f"; retrying in {backoff:.2f}s"
            self._record(receipts, receipt)
            self._retries += 1
            if self.cancel.wait(backoff):
                return None, ("cancelled", f"cancelled while waiting to retry {action.action_id}")

    # ------------------------------------------------------------------
    def _execute(self, action: Action, attempt: int) -> StepReceipt:
        assert self.adapter is not None
        t0 = self.clock()
        idem = action.is_idempotent()

        def receipt(status: str, d: Decision, reason: str | None = None, phase: str = "",
                    **ev: Any) -> StepReceipt:
            # Safe to retry: failures before dispatch, or anything idempotent.
            retryable = status == "failed" and (phase == "pre" or idem)
            return StepReceipt(action.action_id, action.type, status, d.risk, reason or d.reason,
                               duration_ms=int((self.clock() - t0) * 1000), retryable=retryable,
                               idempotent=idem, attempt=attempt, phase=phase,
                               evidence={**_describe_action(action), **ev})

        if action.type not in KNOWN_ACTIONS:  # defence in depth; schema already rejects
            return receipt("denied", Decision.deny(f"unknown action {action.type!r}"))

        # Anything the page tried while no action was running (timers, beacons)?
        idle = self._new_guard_events()
        idle_violations = [e for e in idle if e.violation]
        if idle_violations:
            e = idle_violations[0]
            return receipt("denied", Decision.deny(f"page attempted {e.method} {redact_url(e.url)} while idle "
                                                   f"({e.reason}); blocked"),
                           guard_events=_events_evidence(idle))

        # Phase "pre": no side effect has been dispatched yet.
        try:
            info: ElementInfo | None = None
            if action.type in {"fill", "click"}:
                info = self.adapter.describe(action.target or "")
            current = self.adapter.current_url()
            decision = self.policy.check_runtime(action, info, current)
        except AdapterError as e:
            return receipt("failed", Decision(False, "n/a", ""), f"adapter error: {redact_text(str(e), 200)}",
                           phase="pre")
        if not decision.allowed:
            return receipt("denied", decision)
        scope = scope_for(action, info, current)
        sig_before = self.adapter.state_signature() if action.type in STATE_CHANGING else ""

        # Phase "dispatch": the action may have taken effect from here on.
        self.checkpoint.mark(action, "started", attempt)
        ev: dict[str, Any] = {"scope": _scope_evidence(scope)}
        self.adapter.set_scope(scope)
        try:
            try:
                if action.type == "navigate":
                    self.adapter.navigate(action.args["url"])
                elif action.type == "fill":
                    self.adapter.fill(action.target or "", action.args["value"], expected=info)
                elif action.type == "click":
                    self.adapter.click(action.target or "", expected=info)
                elif action.type == "read_text":
                    ev["untrusted_page_text"] = redact_text(self.adapter.read_text(action.target or ""))
                elif action.type == "assert_text":
                    text = self.adapter.read_text(action.target or "")
                    if action.args["contains"] not in text:
                        self.checkpoint.mark(action, "failed")
                        return receipt("failed", decision, "assert_text: expected text not found", phase="post",
                                       untrusted_page_text=redact_text(text))
            except TargetChanged as e:
                # Raised before any input was sent: nothing happened, but the page is not what was approved.
                self.checkpoint.mark(action, "aborted")
                return receipt("denied", Decision.deny(f"target changed between authorization and execution: "
                                                       f"{redact_text(str(e), 200)}"), phase="pre")
            except AdapterError as e:
                events = self._new_guard_events()
                if events:
                    # The failure is the guard refusing the request (e.g. a redirect off-origin): not retryable.
                    self.checkpoint.mark(action, "done" if not idem else "failed")
                    return receipt("denied", Decision.deny(f"request blocked by guard: {events[0].reason} "
                                                           f"({redact_url(events[0].url)})"),
                                   guard_events=_events_evidence(events), **ev)
                err = f"adapter error: {redact_text(str(e), 200)}"
                if idem:
                    self.checkpoint.mark(action, "failed")
                    return receipt("failed", decision, err, phase="dispatch")
                self.checkpoint.mark(action, "uncertain")
                return receipt("uncertain", decision, f"{err}; side effect may have happened, not retried",
                               phase="dispatch")

            # Phase "post": did the page try anything this action was not authorized for?
            events = self._new_guard_events()
            if events:
                ev["guard_events"] = _events_evidence(events)
            violations = [e for e in events if e.violation]
            if violations:
                self.checkpoint.mark(action, "done" if not idem else "failed")
                e = violations[0]
                return receipt("denied", Decision.deny(f"page attempted {e.method} {redact_url(e.url)} during "
                                                       f"{action.action_id} ({e.reason}); blocked"), **ev)
            try:
                url = self.adapter.current_url()
                ev["url_after"] = redact_url(url)
                if not self.policy.origin_allowed(url):
                    self.checkpoint.mark(action, "done" if not idem else "failed")
                    return receipt("denied", Decision.deny("page left approved origins after action"), **ev)
                failure = self._check_postcondition(action, url)
            except AdapterError as e:
                failure = f"postcondition check error: {redact_text(str(e), 200)}"
            if failure:
                # A non-idempotent action did dispatch; record it as done so it is never replayed.
                self.checkpoint.mark(action, "done" if not idem else "failed")
                return receipt("failed", decision, failure, phase="post", **ev)
            if action.type in STATE_CHANGING:
                self._last_progress = (sig_before, self.adapter.state_signature())
            self.checkpoint.mark(action, "done")
            return receipt("ok", decision, **ev)
        finally:
            # Consume this step's events *before* dropping the scope: anything the page does after the scope
            # is cleared must stay unseen so the next step reports it as an idle violation.
            self._guard_seen = len(self.adapter.guard_events())
            self.adapter.set_scope(None)

    def _check_postcondition(self, action: Action, url: str) -> str | None:
        exp = action.expect
        if exp is None:
            return None
        assert self.adapter is not None
        if exp.url_path is not None and urlsplit(url).path != exp.url_path:
            return f"postcondition: expected path {exp.url_path!r}, got {urlsplit(url).path!r}"
        if exp.text_contains is not None:
            text = self.adapter.read_text(exp.target or "body")
            if exp.text_contains not in text:
                return "postcondition: expected text not found"
        return None

    def _new_guard_events(self) -> list[Any]:
        assert self.adapter is not None
        events = self.adapter.guard_events()
        new, self._guard_seen = events[self._guard_seen:], len(events)
        return new

    def _progress_check(self, action: Action) -> str | None:
        """Pause when state-changing actions stop changing anything, or repeat from the same state."""
        if action.type not in STATE_CHANGING or self._last_progress is None:
            return None
        before, after = self._last_progress
        self._last_progress = None
        pol = self.plan.progress
        key = (before, action.type, action.target or "", json.dumps(action.args, sort_keys=True))
        self._seen_steps[key] = self._seen_steps.get(key, 0) + 1
        if self._seen_steps[key] > pol.max_repeats + 1:
            return (f"loop detected: {action.action_id} repeated {self._seen_steps[key]} times from the same page "
                    f"state (max_repeats={pol.max_repeats})")
        self._no_progress = self._no_progress + 1 if after == before else 0
        if self._no_progress >= pol.max_no_progress:
            return (f"no progress: {self._no_progress} consecutive state-changing actions left the page unchanged "
                    f"(last: {action.action_id}; max_no_progress={pol.max_no_progress})")
        return None

    # ------------------------------------------------------------------
    def _sample_memory(self) -> None:
        mb, method = self.memory_sampler()
        self._mem_method = method
        if mb is not None and (self._peak_mb is None or mb > self._peak_mb):
            self._peak_mb = mb

    def _memory_over_budget(self) -> str | None:
        limit = self.plan.budgets.max_memory_mb
        if limit is not None and self._peak_mb is not None and self._peak_mb > limit:
            return f"memory budget exceeded: {self._peak_mb:.0f} MiB > {limit} MiB"
        return None

    def _record(self, receipts: list[StepReceipt], r: StepReceipt) -> None:
        receipts.append(r)
        self.evidence.receipt({"schema": "neonskydive.receipt", "schema_version": 1,
                               "task_id": self.plan.task_id, **asdict(r)})
        if self.on_step:
            self.on_step(r)

    def _finish(self, start: float, status: str, receipts: list[StepReceipt], executed: int,
                message: str) -> RunResult:
        duration = int((self.clock() - start) * 1000)
        m = {
            "attempts_total": self._attempts_total,
            "retries": self._retries,
            "peak_rss_mb": round(self._peak_mb, 1) if self._peak_mb is not None else None,
            "memory_method": self._mem_method or None,
            "plan_hash": plan_hash(self.plan),
        }
        result = RunResult(self.plan.task_id, status, getattr(self.adapter, "name", "none"), False,
                           executed, duration, receipts, message, m)
        result.workflow = self.workflow
        self.evidence.result(result.to_dict())
        return result


def _describe_action(action: Action) -> dict[str, Any]:
    """Evidence-safe description of an action: no raw fill values."""
    d: dict[str, Any] = {"target": action.target}
    if action.type == "navigate":
        d["url"] = redact_url(action.args["url"])
    elif action.type == "fill":
        d["value"] = redact_value(action.args["value"])
    elif action.type == "assert_text":
        d["contains"] = redact_text(action.args["contains"], 100)
    if action.declared_risk:
        d["declared_risk_ignored"] = action.declared_risk
    return d


def _scope_evidence(scope: Any) -> dict[str, Any]:
    return {"kind": scope.kind, "nav_target": redact_url(scope.nav_target) if scope.nav_target else None,
            "mutations": sorted(f"{m} {redact_url(u)}" for m, u in scope.mutations)}


def _events_evidence(events: list[Any]) -> list[dict[str, Any]]:
    return [{"layer": e.layer, "method": e.method, "url": redact_url(e.url), "reason": e.reason,
             "violation": e.violation} for e in events[-10:]]
