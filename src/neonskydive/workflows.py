"""Approved workflows: a reviewed plan frozen together with what the human approved.

A workflow record stores the exact plan text, its SHA-256, the high-risk action ids the approver allowed,
and when (and optionally by whom and until when) it was approved. Running a workflow re-checks all of it:
the hash must still match, the approval must not have expired, and the plan must still pass the schema and
static policy. Nothing else can widen it: callers (CLI or MCP) cannot add approvals, origins or grants at
run time, and editing the stored plan invalidates the record.

Threat model: this protects against a planner, an MCP client or a later edit quietly changing what runs.
It is not tamper-proof against someone who can write to the store directory: they could also write a new
record. Keep the store in a directory only you control.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import __version__
from .plans import Plan, PlanError, parse_plan

DEFAULT_STORE = ".neonskydive/workflows"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
MAX_PLAN_BYTES = 256 * 1024
PLACEHOLDER_ORIGIN = "http://127.0.0.1:8765"  # only for static checks of ${FIXTURE_ORIGIN} plans


class WorkflowError(Exception):
    pass


class WorkflowRecord(BaseModel):
    schema_: Literal["neonskydive.workflow"] = Field(default="neonskydive.workflow", alias="schema")
    schema_version: Literal[1] = 1
    name: str
    plan_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    plan_text: str = Field(max_length=MAX_PLAN_BYTES)
    approved_actions: list[str] = Field(default_factory=list, max_length=50)
    approved_at: str
    approved_by: str | None = Field(default=None, max_length=100)
    note: str | None = Field(default=None, max_length=500)
    expires_at: str | None = None
    neonskydive_version: str
    # Digest over everything the approval grants (name, plan hash, approvals, expiry): catches later edits.
    approval_sha256: str = Field(default="", pattern=r"^([0-9a-f]{64})?$")

    def grant_digest(self) -> str:
        body = json.dumps({"name": self.name, "plan_sha256": self.plan_sha256,
                           "approved_actions": sorted(self.approved_actions), "expires_at": self.expires_at},
                          sort_keys=True)
        return sha256_text(body)

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def check_name(name: str) -> str:
    if not NAME_RE.match(name):
        raise WorkflowError("workflow name must match [a-z0-9][a-z0-9_.-]{0,63}")
    return name


def static_check(plan_text: str) -> tuple[Plan, list[str]]:
    """Parse the plan (fixture placeholder allowed) and return it with any static policy denials."""
    from .engine import Engine

    try:
        plan = parse_plan(plan_text, {"FIXTURE_ORIGIN": PLACEHOLDER_ORIGIN})
    except PlanError as e:
        raise WorkflowError(str(e)) from e
    res = Engine(plan, None).dry_run()
    return plan, [f"{r.action_id}: {r.reason}" for r in res.receipts if r.status == "denied"]


def describe(plan: Plan) -> dict[str, Any]:
    """A reviewable summary of what a plan may do (no fill values)."""
    actions = []
    for a in plan.actions:
        item: dict[str, Any] = {"action_id": a.action_id, "type": a.type}
        if a.target:
            item["target"] = a.target
        if a.type == "navigate":
            item["url"] = a.args["url"]
        if a.type == "fill":
            item["value_chars"] = len(a.args["value"])
        if a.grants:
            item["grants"] = list(a.grants)
        actions.append(item)
    return {"task_id": plan.task_id, "allowed_origins": plan.allowed_origins, "max_steps": plan.max_steps,
            "timeout_s": plan.timeout_s, "submit_forms": plan.permissions.submit_forms,
            "requests": plan.permissions.requests, "actions": actions}


class WorkflowStore:
    def __init__(self, root: str | Path = DEFAULT_STORE):
        self.root = Path(root)

    def _path(self, name: str) -> Path:
        return self.root / f"{check_name(name)}.json"

    def approve(self, plan_text: str, name: str, *, approved_actions: list[str] | None = None,
                approved_by: str | None = None, note: str | None = None, expires_days: int | None = None,
                replace: bool = False, now: datetime | None = None) -> WorkflowRecord:
        path = self._path(name)
        if len(plan_text.encode("utf-8")) > MAX_PLAN_BYTES:
            raise WorkflowError(f"plan is larger than {MAX_PLAN_BYTES} bytes")
        plan, denials = static_check(plan_text)
        if denials:
            raise WorkflowError("plan fails static policy: " + "; ".join(denials))
        ids = {a.action_id for a in plan.actions}
        approved = sorted(set(approved_actions or []))
        unknown = [a for a in approved if a not in ids]
        if unknown:
            raise WorkflowError(f"approved action ids not in the plan: {unknown}")
        not_clicks = [a.action_id for a in plan.actions if a.action_id in approved and a.type != "click"]
        if not_clicks:
            raise WorkflowError(f"only click actions take a high-risk approval: {not_clicks}")
        if expires_days is not None and not 1 <= expires_days <= 3650:
            raise WorkflowError("expires_days must be between 1 and 3650")
        if path.exists() and not replace:
            raise WorkflowError(f"workflow {name!r} already exists (revoke it, or approve again with --replace)")
        now = now or datetime.now(timezone.utc)
        record = WorkflowRecord(
            name=name, plan_sha256=sha256_text(plan_text), plan_text=plan_text, approved_actions=approved,
            approved_at=now.isoformat(), approved_by=approved_by, note=note,
            expires_at=(now + timedelta(days=expires_days)).isoformat() if expires_days else None,
            neonskydive_version=__version__)
        record.approval_sha256 = record.grant_digest()
        if path.exists():
            self._archive(path, "replaced")
        self._write(path, record)
        return record

    def load(self, name: str, *, now: datetime | None = None) -> WorkflowRecord:
        """Load and verify a workflow. Raises WorkflowError if it is missing, edited, expired or invalid."""
        path = self._path(name)
        if not path.is_file():
            raise WorkflowError(f"no approved workflow named {name!r}")
        try:
            record = WorkflowRecord.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValidationError) as e:
            raise WorkflowError(f"workflow {name!r} is unreadable: {str(e).splitlines()[0]}") from e
        if record.name != name:
            raise WorkflowError(f"workflow file {path.name} names a different workflow ({record.name!r})")
        if sha256_text(record.plan_text) != record.plan_sha256:
            raise WorkflowError(f"workflow {name!r} was edited after approval (plan hash mismatch); approve it again")
        if record.approval_sha256 != record.grant_digest():
            raise WorkflowError(f"workflow {name!r} was edited after approval (approvals or expiry changed); "
                                "approve it again")
        if record.expires_at:
            now = now or datetime.now(timezone.utc)
            if now >= datetime.fromisoformat(record.expires_at):
                raise WorkflowError(f"approval of {name!r} expired at {record.expires_at}; approve it again")
        plan, denials = static_check(record.plan_text)
        if denials:  # policy got stricter since approval
            raise WorkflowError(f"workflow {name!r} no longer passes static policy: " + "; ".join(denials))
        return record

    def list(self) -> list[dict[str, Any]]:
        out = []
        if not self.root.is_dir():
            return out
        for path in sorted(self.root.glob("*.json")):
            name = path.stem
            try:
                rec = self.load(name)
                plan, _ = static_check(rec.plan_text)
                out.append({"name": name, "status": "approved", "task_id": plan.task_id,
                            "actions": len(plan.actions), "approved_at": rec.approved_at,
                            "expires_at": rec.expires_at, "plan_sha256": rec.plan_sha256})
            except WorkflowError as e:
                out.append({"name": name, "status": "invalid", "reason": str(e)})
        return out

    def revoke(self, name: str) -> Path:
        path = self._path(name)
        if not path.is_file():
            raise WorkflowError(f"no approved workflow named {name!r}")
        return self._archive(path, "revoked")

    # ------------------------------------------------------------------
    def _archive(self, path: Path, why: str) -> Path:
        """Keep an audit copy instead of deleting."""
        dest_dir = self.root / "archive"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{path.stem}.{why}.{time.time_ns()}.json"
        path.replace(dest)
        return dest

    def _write(self, path: Path, record: WorkflowRecord) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(record.model_dump(by_alias=True), indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)


def run_workflow(store: WorkflowStore, name: str, *, adapter: str = "playwright", fixture: bool = False,
                 out: str | None = None, base_dir: Path | None = None, dry_run: bool = False,
                 cancel: Any = None, on_step: Any = None, headless: bool = True) -> Any:
    """Run an approved workflow exactly as approved. Returns the engine's RunResult.

    The only run-time choices are the adapter, whether to serve the local fixture, the evidence directory
    and dry-run. Approvals come solely from the record.
    """
    import contextlib

    from .adapters import create_adapter
    from .engine import Engine
    from .policy import check_path

    record = store.load(name)
    base_dir = base_dir or Path.cwd()
    with contextlib.ExitStack() as stack:
        subs: dict[str, str] = {}
        if "${FIXTURE_ORIGIN}" in record.plan_text:
            if not fixture:
                raise WorkflowError(f"workflow {name!r} targets the local fixture; run it with the fixture enabled")
            if dry_run:
                subs["FIXTURE_ORIGIN"] = PLACEHOLDER_ORIGIN
            else:
                from .fixture import FixtureServer

                subs["FIXTURE_ORIGIN"] = stack.enter_context(FixtureServer(0))
        try:
            plan = parse_plan(record.plan_text, subs)
        except PlanError as e:
            raise WorkflowError(str(e)) from e
        try:
            out_dir = check_path(out or f"runs/{plan.task_id}", base_dir)
        except ValueError as e:
            raise WorkflowError(f"invalid evidence directory: {e}") from e
        if (not dry_run and (out_dir / "checkpoint.json").exists() and not (out_dir / ".lock").exists()):
            out_dir.rename(out_dir.with_name(f"{out_dir.name}.{int(time.time())}"))
        tag = {"name": record.name, "plan_sha256": record.plan_sha256}
        if dry_run:
            engine = Engine(plan, None, out_dir=out_dir)
            engine.workflow = tag
            return engine.dry_run()
        engine = Engine(plan, create_adapter(adapter, origin=subs.get("FIXTURE_ORIGIN"), headless=headless),
                        approvals=set(record.approved_actions), out_dir=out_dir, cancel=cancel, on_step=on_step)
        engine.workflow = tag
        return engine.run()
