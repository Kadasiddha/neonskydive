"""Anthropic provider tested offline with a stand-in SDK module: no network, no paid call."""

import json
import sys
import types
from types import SimpleNamespace as NS

import pytest

from neonskydive.planners import PlannerConfig, PlannerError, Task, make_provider, plan_task
from tests.conftest import ORIGIN


def _install_stub(monkeypatch, response=None, raise_exc=None):
    mod = types.ModuleType("anthropic")
    calls = []

    class APIStatusError(Exception):
        status_code = 500

    class AuthenticationError(APIStatusError):
        pass

    class RateLimitError(APIStatusError):
        pass

    class APIConnectionError(Exception):
        pass

    class _Messages:
        def create(self, **kw):
            calls.append(kw)
            if raise_exc:
                raise raise_exc(mod)
            return response

    class Anthropic:
        def __init__(self, **kw):
            self.init_kwargs = kw
            self.beta = NS(messages=_Messages())

    mod.Anthropic, mod.APIStatusError, mod.AuthenticationError = Anthropic, APIStatusError, AuthenticationError
    mod.RateLimitError, mod.APIConnectionError = RateLimitError, APIConnectionError
    monkeypatch.setitem(sys.modules, "anthropic", mod)
    return calls


ACTIONS = {"actions": [{"action_id": "open", "type": "navigate", "target": None, "url": f"{ORIGIN}/index.html",
                        "value": None, "contains": None}]}
TASK = Task(task_id="t", goal="open", start_url=f"{ORIGIN}/index.html", allowed_origins=[ORIGIN])
CFG = PlannerConfig(provider="anthropic", allow_cloud=True, max_tokens=5000, max_output_tokens=1000)


def _resp(stop="end_turn", text=json.dumps(ACTIONS)):
    return NS(content=[NS(type="thinking", thinking=""), NS(type="text", text=text)], stop_reason=stop,
              usage=NS(input_tokens=400, output_tokens=60), model="claude-opus-5-5")


def test_request_shape_and_usage(monkeypatch):
    calls = _install_stub(monkeypatch, _resp())
    plan, usage = plan_task(TASK, make_provider(CFG, allow_cloud_flag=True), CFG)
    kw = calls[0]
    assert kw["model"] == "claude-opus-5-5" and kw["max_tokens"] == 1000
    assert kw["output_config"]["format"]["type"] == "json_schema" and kw["output_config"]["effort"] == "medium"
    assert kw["fallbacks"] == "default" and kw["betas"] == ["server-side-fallback-2026-07-01"]
    assert usage.input_tokens == 400 and len(plan.actions) == 1


@pytest.mark.parametrize("stop,match", [("refusal", "declined"), ("max_tokens", "max_tokens")])
def test_stop_reasons(monkeypatch, stop, match):
    _install_stub(monkeypatch, _resp(stop=stop))
    with pytest.raises(PlannerError, match=match):
        make_provider(CFG, allow_cloud_flag=True).complete("s", "u", max_output_tokens=10)


def test_auth_error_mapped(monkeypatch):
    _install_stub(monkeypatch, raise_exc=lambda m: m.AuthenticationError("bad"))
    with pytest.raises(PlannerError, match="ant auth login"):
        make_provider(CFG, allow_cloud_flag=True).complete("s", "u", max_output_tokens=10)


def test_missing_sdk_message(monkeypatch):
    monkeypatch.setitem(sys.modules, "anthropic", None)
    with pytest.raises(PlannerError, match=r"neonskydive\[anthropic\]"):
        make_provider(CFG, allow_cloud_flag=True)
