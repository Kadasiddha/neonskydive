"""OpenAI-compatible chat-completions provider (stdlib HTTP only).

Covers local servers (NeonCoder `neoncoder serve`, llama.cpp server, Ollama,
LM Studio, vLLM) and any cloud endpoint that speaks the same protocol.
A non-loopback base URL is treated as cloud and must be explicitly allowed.
"""

from __future__ import annotations

import ipaddress
import json
import os
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .base import Completion, PlannerError

NEONCODER_DEFAULT_BASE_URL = "http://127.0.0.1:8080/v1"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def is_loopback_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class OpenAICompatibleProvider:
    def __init__(self, base_url: str, model: str, *, api_key_env: str | None = None, timeout_s: float = 120.0,
                 json_mode: bool = False, name: str = "openai_compatible"):
        parts = urlsplit(base_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise PlannerError(f"invalid base_url: {base_url!r}")
        if parts.username or parts.password:
            raise PlannerError("base_url must not embed credentials; use api_key_env")
        self.is_local = is_loopback_url(base_url)
        if not self.is_local and parts.scheme != "https":
            raise PlannerError("non-local providers must use https")
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key_env = api_key_env
        self.timeout_s = timeout_s
        self.json_mode = json_mode
        self.name = name

    def complete(self, system: str, user: str, *, max_output_tokens: int) -> Completion:
        body: dict = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "max_tokens": max_output_tokens,
            "stream": False,
        }
        if self.json_mode:
            body["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        if self.api_key_env:
            key = os.environ.get(self.api_key_env)
            if not key:
                raise PlannerError(f"environment variable {self.api_key_env} is not set")
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(f"{self.base_url}/chat/completions", data=json.dumps(body).encode(),
                                     headers=headers, method="POST")
        # No redirects to other hosts: build an opener without the redirect handler's cross-host follow.
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(req, timeout=self.timeout_s) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as e:
            raise PlannerError(f"provider HTTP {e.code}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise PlannerError(f"provider unreachable: {type(e).__name__}") from e
        if len(raw) > MAX_RESPONSE_BYTES:
            raise PlannerError("provider response too large")
        try:
            data = json.loads(raw)
            text = data["choices"][0]["message"]["content"] or ""
            usage = data.get("usage") or {}
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise PlannerError("provider response is not an OpenAI-compatible chat completion") from e
        return Completion(
            text=text,
            # Servers that omit usage are charged the whole request budget, conservatively.
            input_tokens=int(usage.get("prompt_tokens", len(system + user) // 3)),
            output_tokens=int(usage.get("completion_tokens", max_output_tokens)),
            model=str(data.get("model", self.model)),
            stop_reason=str(data["choices"][0].get("finish_reason", "")),
        )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        raise urllib.error.HTTPError(req.full_url, code, "redirects are not followed", headers, fp)


def neoncoder_provider(model: str, base_url: str = NEONCODER_DEFAULT_BASE_URL, api_key_env: str | None = None,
                       timeout_s: float = 300.0) -> OpenAICompatibleProvider:
    """NeonCoder's `neoncoder serve` speaks the OpenAI chat API on loopback by default."""
    return OpenAICompatibleProvider(base_url, model, api_key_env=api_key_env, timeout_s=timeout_s,
                                    json_mode=False, name="neoncoder")
