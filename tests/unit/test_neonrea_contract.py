"""NeonREA contract: JSON Schema, a golden bundle, and a read-only check against NeonREA's Evidence record."""

import ast
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from neonskydive.adapters.fake import FakeAdapter, fixture_like_site
from neonskydive.engine import Engine
from neonskydive.reports.neonrea import EVIDENCE_KEYS, build_bundle, validate_bundle
from tests.conftest import NAV, ORIGIN, make_plan

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((ROOT / "src/neonskydive/reports/evidence_bundle.schema.json").read_text())
GOLDEN_RUN = ROOT / "tests/fixtures/neonrea/run_v1"
GOLDEN = ROOT / "tests/fixtures/neonrea/bundle_v1.json"
FIXED_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


# A small JSON Schema subset validator (no new dependency). It covers exactly the keywords the schema uses;
# unknown keywords fail loudly so the schema cannot silently outgrow it. NeonREA can use `jsonschema`.
_KNOWN = {"$schema", "$id", "title", "description", "type", "required", "additionalProperties", "properties",
          "const", "enum", "pattern", "items", "$ref", "$defs", "minimum", "maxLength"}
_TYPES = {"object": dict, "array": list, "string": str, "null": type(None), "boolean": bool}


def _validate(inst, sch, path="$", root=SCHEMA):
    unknown = set(sch) - _KNOWN
    assert not unknown, f"validator does not support {unknown}"
    if "$ref" in sch:
        name = sch["$ref"].removeprefix("#/$defs/")
        return _validate(inst, root["$defs"][name], path, root)
    errs = []
    t = sch.get("type")
    if t == "integer":
        if not (isinstance(inst, int) and not isinstance(inst, bool)):
            return [f"{path}: expected integer"]
    elif t and not isinstance(inst, _TYPES[t]):
        return [f"{path}: expected {t}"]
    if "const" in sch and inst != sch["const"]:
        errs.append(f"{path}: expected {sch['const']!r}")
    if "enum" in sch and inst not in sch["enum"]:
        errs.append(f"{path}: {inst!r} not in enum")
    if "pattern" in sch and not re.search(sch["pattern"], inst):
        errs.append(f"{path}: does not match {sch['pattern']}")
    if "minimum" in sch and inst < sch["minimum"]:
        errs.append(f"{path}: below minimum")
    if "maxLength" in sch and len(inst) > sch["maxLength"]:
        errs.append(f"{path}: longer than {sch['maxLength']}")
    if isinstance(inst, dict):
        for k in sch.get("required", []):
            if k not in inst:
                errs.append(f"{path}: missing {k}")
        props = sch.get("properties", {})
        for k, v in inst.items():
            if k in props:
                errs += _validate(v, props[k], f"{path}.{k}", root)
            elif sch.get("additionalProperties") is False:
                errs.append(f"{path}: unexpected key {k}")
    if isinstance(inst, list) and "items" in sch:
        for i, v in enumerate(inst):
            errs += _validate(v, sch["items"], f"{path}[{i}]", root)
    return errs


def test_golden_bundle_is_reproducible():
    """Same run directory + same clock -> byte-identical bundle (except the tool version)."""
    built = build_bundle(GOLDEN_RUN, now=FIXED_NOW)
    golden = json.loads(GOLDEN.read_text())
    built["tool"]["version"] = golden["tool"]["version"]
    assert built == golden


def test_golden_bundle_matches_schema_and_validator():
    golden = json.loads(GOLDEN.read_text())
    assert _validate(golden, SCHEMA) == []
    assert validate_bundle(golden) == []
    assert golden["denials"] and golden["evidence"]
    text = GOLDEN.read_text()
    assert "Ada" not in text  # the typed value never appears


def test_live_run_bundle_matches_schema(tmp_path):
    plan = make_plan([NAV, {"action_id": "t", "type": "read_text", "target": "#title"},
                      {"action_id": "c", "type": "click", "target": "#swap"}])
    Engine(plan, FakeAdapter(ORIGIN, fixture_like_site(ORIGIN)), out_dir=tmp_path).run()
    assert _validate(build_bundle(tmp_path), SCHEMA) == []


def test_schema_rejects_drift():
    golden = json.loads(GOLDEN.read_text())
    bad = json.loads(json.dumps(golden))
    bad["evidence"][0]["confidence"] = "inferred"  # NeonSkydive never infers
    bad["evidence"][1]["data"]["value"] = "secret"  # form values must never appear
    del bad["evidence"][2]["permissions_scope"]
    errs = _validate(bad, SCHEMA)
    assert any("not in enum" in e for e in errs)
    assert any("unexpected key value" in e for e in errs)
    assert any("missing permissions_scope" in e for e in errs)


def test_schema_and_exporter_agree_on_evidence_fields():
    assert tuple(SCHEMA["$defs"]["evidence"]["required"]) == EVIDENCE_KEYS


def _neonrea_evidence_py() -> Path | None:
    base = Path(os.environ.get("NEONREA_PATH", ROOT.parent / "neonrea"))
    p = base / "src" / "neonrea" / "evidence.py"
    return p if p.is_file() else None


@pytest.mark.skipif(_neonrea_evidence_py() is None, reason="NeonREA checkout not present (set NEONREA_PATH)")
def test_field_names_match_neonrea_evidence_record():
    """Read-only: parse NeonREA's source with ast (never import or execute it) and compare field names."""
    tree = ast.parse(_neonrea_evidence_py().read_text(encoding="utf-8"))
    fields, levels = None, None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "Evidence":
            fields = tuple(s.target.id for s in node.body if isinstance(s, ast.AnnAssign))
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "CONFIDENCE_LEVELS" for t in node.targets):
            levels = tuple(ast.literal_eval(node.value))
    assert fields == EVIDENCE_KEYS, f"NeonREA Evidence fields changed: {fields}"
    allowed = set(SCHEMA["$defs"]["evidence"]["properties"]["confidence"]["enum"])
    assert levels is not None and allowed <= set(levels)
