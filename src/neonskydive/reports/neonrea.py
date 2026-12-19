"""Export a run as a NeonREA-compatible evidence bundle (file only, no network).

Each item uses the field names of NeonREA's `Evidence` record (id, target,
observation_type, observed_at, source_timestamp, summary, reference, data,
confidence, limitations, source, permissions_scope, redactions) so a NeonREA
importer can consume it without sharing a browser session. NeonSkydive does not
produce findings or suggestions; analysis stays in NeonREA.
Schema: evidence_bundle.schema.json (JSON Schema draft 2020-12, next to this module).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import __version__
from ..evidence import redact_text

BUNDLE_SCHEMA = "neonskydive.evidence_bundle"
BUNDLE_VERSION = 1
EVIDENCE_KEYS = ("id", "target", "observation_type", "observed_at", "source_timestamp", "summary", "reference",
                 "data", "confidence", "limitations", "source", "permissions_scope", "redactions")
LIMITATIONS = [
    "Recorded by an automation executor, not an analyzer; no findings are implied.",
    "Form values were never stored; page text is redacted and truncated.",
    "Only origins approved in the plan were contacted.",
]


def _load_run(run_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    receipts = []
    path = run_dir / "receipts.jsonl"
    if path.exists():
        receipts = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return result, receipts


def build_bundle(run_dir: str | Path, *, now: datetime | None = None) -> dict[str, Any]:
    run_dir = Path(run_dir)
    result, receipts = _load_run(run_dir)
    now = now or datetime.now(timezone.utc)
    scope_id = f"neonskydive:{result['task_id']}:{result.get('metrics', {}).get('plan_hash', 'unknown')}"
    observed_at = now.isoformat()
    evidence, denials = [], []
    for r in receipts:
        ev = r.get("evidence", {})
        target = ev.get("url_after") or ev.get("url") or (r.get("target") or ev.get("target") or "")
        if r["status"] == "denied":
            denials.append({"target": redact_text(str(target), 200), "reason": redact_text(r["reason"], 300),
                            "at": observed_at})
            continue
        data = {k: v for k, v in {
            "action_type": r["type"], "status": r["status"], "attempt": r.get("attempt", 1),
            "duration_ms": r.get("duration_ms"), "risk": r.get("risk"), "selector": ev.get("target"),
            "untrusted_page_text": ev.get("untrusted_page_text"), "guard_events": ev.get("guard_events"),
        }.items() if v is not None}
        evidence.append({
            "id": f"E{len(evidence) + 1:04d}",
            "target": redact_text(str(target), 300),
            "observation_type": "automation_step",
            "observed_at": observed_at,
            "source_timestamp": None,
            "summary": redact_text(f"{r['type']} {r['action_id']}: {r['status']} ({r['reason']})", 300),
            "reference": f"receipts.jsonl#{r['action_id']}@{r.get('attempt', 1)}",
            "data": data,
            # ok steps were observed; failed/uncertain steps say what we could not confirm
            "confidence": "observed" if r["status"] in {"ok", "skipped"} else "unknown",
            "limitations": list(LIMITATIONS),
            "source": f"neonskydive/{result.get('adapter', 'unknown')}",
            "permissions_scope": scope_id,
            "redactions": ["form_values", "secret_patterns"],
        })
    return {
        "schema": BUNDLE_SCHEMA,
        "schema_version": BUNDLE_VERSION,
        "tool": {"name": "neonskydive", "version": __version__},
        "generated_at": now.isoformat(),
        "scope": {"authorization_id": scope_id, "task_id": result["task_id"],
                  "statement": "Plan-scoped automation run; origins limited to the plan's allow-list."},
        "run": {"status": result["status"], "steps_executed": result["steps_executed"],
                "duration_ms": result["duration_ms"], "metrics": result.get("metrics", {})},
        "evidence": evidence,
        "denials": denials,
    }


def validate_bundle(bundle: dict[str, Any]) -> list[str]:
    errors = []
    for key in ("schema", "schema_version", "generated_at", "scope", "run", "evidence", "denials"):
        if key not in bundle:
            errors.append(f"missing top-level key {key!r}")
    if errors:
        return errors
    if bundle["schema"] != BUNDLE_SCHEMA or bundle["schema_version"] != BUNDLE_VERSION:
        errors.append("unexpected schema/schema_version")
    ids = set()
    for ev in bundle["evidence"]:
        for k in EVIDENCE_KEYS:
            if k not in ev:
                errors.append(f"evidence {ev.get('id', '?')} missing {k!r}")
        if ev.get("confidence") not in ("observed", "inferred", "unknown"):
            errors.append(f"evidence {ev.get('id')} has invalid confidence")
        if ev.get("permissions_scope") != bundle["scope"].get("authorization_id"):
            errors.append(f"evidence {ev.get('id')} not bound to bundle scope")
        if ev.get("id") in ids:
            errors.append(f"duplicate evidence id {ev.get('id')}")
        ids.add(ev.get("id"))
    return errors
