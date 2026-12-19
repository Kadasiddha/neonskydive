from __future__ import annotations

from typing import Any

import pytest

from neonskydive.adapters.fake import FakeAdapter, fixture_like_site
from neonskydive.plans import Plan

ORIGIN = "http://127.0.0.1:8000"


def make_plan(actions: list[dict[str, Any]], **kw: Any) -> Plan:
    kw.setdefault("permissions", {"submit_forms": ["/submit"]})
    data = {"task_id": "t1", "allowed_origins": [ORIGIN], "actions": actions, **kw}
    return Plan.model_validate(data)


NAV = {"action_id": "open", "type": "navigate", "args": {"url": f"{ORIGIN}/index.html"}}


@pytest.fixture
def fake() -> FakeAdapter:
    return FakeAdapter(ORIGIN, fixture_like_site(ORIGIN))
