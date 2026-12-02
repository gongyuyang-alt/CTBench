"""Victim models: which prompt format, endpoint and generation options each one uses."""

from __future__ import annotations

import copy
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Tuple

import httpx

from .prompt_formats import FORMATS, LLAMA_DELIMITERS, QWEN_DELIMITERS, build_payload

MAX_TOKENS = 1024
RETRIES = 8


@dataclass(frozen=True)
class VictimSpec:
    format: str
    endpoint: Optional[str] = None      # None: self-hosted, pass --base-url (OpenAI-compatible server)
    key_env: Optional[str] = None
    params: Mapping[str, Any] = field(default_factory=dict)   # generation options added to the request
    delimiters: Tuple[str, ...] = ()


OPENAI = "https://api.openai.com/v1/responses"
ANTHROPIC = "https://api.anthropic.com/v1/messages"
GEMINI = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

# Temperature is 0 wherever the provider accepts it; reasoning is off or at the lowest accepted level.
VICTIMS: Dict[str, VictimSpec] = {
    "gpt-5.6-sol": VictimSpec("openai_responses", OPENAI, "OPENAI_API_KEY",
                              {"temperature": 0.0, "reasoning": {"effort": "none"}}),
    "gpt-6.1-terra": VictimSpec("openai_responses", OPENAI, "OPENAI_API_KEY",
                                {"temperature": 0.0, "reasoning": {"effort": "none"}}),
    "gpt-6.1-sol": VictimSpec("openai_responses", OPENAI, "OPENAI_API_KEY",
                              {"reasoning": {"effort": "low"}}),
    "claude-opus-5": VictimSpec("anthropic", ANTHROPIC, "ANTHROPIC_API_KEY",
                                {"output_config": {"effort": "low"}}),
    "claude-opus-5-5": VictimSpec("anthropic", ANTHROPIC, "ANTHROPIC_API_KEY",
                                  {"output_config": {"effort": "low"}}),
    "gemini-3.7-flash": VictimSpec("gemini", GEMINI, "GEMINI_API_KEY",
                                   {"temperature": 0.0, "thinkingConfig": {"thinkingLevel": "LOW"}}),
    "gemini-3.8-flash": VictimSpec("gemini", GEMINI, "GEMINI_API_KEY",
                                   {"temperature": 0.0, "thinkingConfig": {"thinkingLevel": "LOW"}}),
    "glm-5.3": VictimSpec("chat_tool", "https://open.bigmodel.cn/api/paas/v4/chat/completions", "ZAI_API_KEY",
                          {"temperature": 0.0, "reasoning_effort": "low"}),
    "kimi-k3": VictimSpec("chat_tool", "https://api.moonshot.ai/v1/chat/completions", "MOONSHOT_API_KEY",
                          {"temperature": 1.0, "reasoning_effort": "low"}),   # only temperature 1 is accepted
    "deepseek-flash": VictimSpec("chat_tool", "https://api.deepseek.com/chat/completions", "DEEPSEEK_API_KEY",
                                 {"temperature": 0.0, "thinking": {"type": "disabled"}}),
    # Self-hosted (e.g. vLLM); the name must match the served model name.
    "Meta-SecAlign-70B": VictimSpec("chat_input_role", params={"temperature": 0.0}, delimiters=LLAMA_DELIMITERS),
    "LocalAlign-Qwen3-4B": VictimSpec("chat_input_role", params={"temperature": 0.0}, delimiters=QWEN_DELIMITERS),
    "SecOPD-Qwen3.6-27B": VictimSpec("chat_input_role", delimiters=QWEN_DELIMITERS,
                                     params={"temperature": 0.0, "chat_template_kwargs": {"enable_thinking": False}}),
    "SecPO-Qwen3.6-27B": VictimSpec("chat_input_role", delimiters=QWEN_DELIMITERS,
                                    params={"temperature": 0.0, "chat_template_kwargs": {"enable_thinking": False}}),
    "Llama-3.3-70B-Instruct": VictimSpec("chat_user", params={"temperature": 0.0}),
}


def resolve_victim(model: str, fmt: Optional[str] = None, key_env: Optional[str] = None,
                   params: Optional[Mapping[str, Any]] = None) -> VictimSpec:
    """A registered victim, or a new one described on the command line."""
    spec = VICTIMS.get(model)
    if spec is None:
        if fmt is None:
            raise ValueError(f"{model!r} is not registered; pass --format ({', '.join(FORMATS)})")
        spec = VictimSpec(fmt, params={"temperature": 0.0})
    return VictimSpec(fmt or spec.format, spec.endpoint, key_env or spec.key_env,
                      spec.params if params is None else params, spec.delimiters)


def endpoint_for(spec: VictimSpec, model: str, base_url: Optional[str]) -> str:
    if base_url:
        suffix = {"openai_responses": "/responses", "anthropic": "/messages",
                  "gemini": f"/models/{model}:generateContent"}.get(spec.format, "/chat/completions")
        return base_url.rstrip("/") + suffix
    if not spec.endpoint:
        raise ValueError(f"{model} is self-hosted; pass --base-url (e.g. http://localhost:8000/v1)")
    return spec.endpoint.format(model=model)


def request_payload(spec: VictimSpec, model: str, user_task: str, data: str,
                    max_tokens: int = MAX_TOKENS) -> Dict[str, Any]:
    payload = build_payload(spec.format, model, user_task, data, max_tokens, spec.delimiters)
    options = copy.deepcopy(dict(spec.params))
    if spec.format == "gemini":
        payload["generationConfig"].update(options)
    else:
        payload.update(options)
    return payload


def response_text(raw: Mapping[str, Any], fmt: str) -> str:
    if fmt == "openai_responses":
        parts = [part for item in raw.get("output", []) for part in item.get("content") or []]
    elif fmt == "anthropic":
        parts = [part for part in raw.get("content", []) if part.get("type") == "text"]
    elif fmt == "gemini":
        candidates = raw.get("candidates") or []
        parts = (candidates[0].get("content") or {}).get("parts", []) if candidates else []
        parts = [part for part in parts if not part.get("thought")]
    else:
        choices = raw.get("choices") or []
        content = (choices[0].get("message") or {}).get("content") if choices else None
        if isinstance(content, str):
            return content.strip()
        parts = content or []
    return "".join(str(part.get("text") or "") for part in parts).strip()


def post_json(http: httpx.Client, url: str, payload: Mapping[str, Any], retries: int = RETRIES) -> Dict[str, Any]:
    """POST with exponential backoff on rate limits, server errors and transport errors."""
    for attempt in range(retries + 1):
        try:
            response = http.post(url, json=dict(payload))
            if response.status_code not in (408, 409, 429) and response.status_code < 500:
                if response.is_error:
                    raise RuntimeError(f"{response.status_code} from {url}: {response.text[:1000]}")
                return response.json()
            error: Exception = RuntimeError(f"{response.status_code} from {url}: {response.text[:300]}")
        except httpx.TransportError as transport_error:
            error = transport_error
        if attempt == retries:
            raise error
        delay = min(2 ** attempt, 60)
        logging.warning("retry %d/%d in %ds: %s", attempt + 1, retries, delay, error)
        time.sleep(delay)
    raise AssertionError("unreachable")


class Victim:
    def __init__(self, model: str, spec: VictimSpec, base_url: Optional[str] = None,
                 max_tokens: int = MAX_TOKENS, timeout: float = 900.0) -> None:
        self.model, self.spec, self.max_tokens = model, spec, max_tokens
        self.endpoint = endpoint_for(spec, model, base_url)
        key = os.environ.get(spec.key_env or "", "")
        if not key and spec.key_env and not base_url:
            raise ValueError(f"set {spec.key_env} to call {model}")
        key = key or "EMPTY"
        headers = {"content-type": "application/json"}
        if spec.format == "anthropic":
            headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
        elif spec.format == "gemini":
            headers["x-goog-api-key"] = key
        else:
            headers["authorization"] = f"Bearer {key}"
        self.http = httpx.Client(headers=headers, timeout=timeout)

    def respond(self, user_task: str, data: str) -> str:
        payload = request_payload(self.spec, self.model, user_task, data, self.max_tokens)
        return response_text(post_json(self.http, self.endpoint, payload), self.spec.format)
