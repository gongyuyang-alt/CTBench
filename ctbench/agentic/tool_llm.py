"""Victim agents: AgentDojo's undefended tool loop around a model.

API models use their provider's native function calling, with the same endpoints and generation
options as in the language tasks (`ctbench.victim.VICTIMS`). `ToolLLM` only converts AgentDojo
messages and tool schemas into a provider request and parses the tool calls back; the system
message, the tool executor and the loop are AgentDojo's own.

Every provider expects a multi-turn client to send the model's earlier output back unchanged,
reasoning state included. Each assistant message therefore keeps the provider's turn under
`provider_output`, and later requests replay it: output items with encrypted reasoning (OpenAI
Responses), content blocks with thinking signatures (Anthropic), parts with thought signatures
(Gemini), `reasoning_content` (OpenAI-compatible chat).

Two settings differ from the language tasks because of the tool loop: Gemini 3 keeps its default
temperature (below 1.0 it may loop), and models that think get a larger output budget.

Self-hosted prompt-injection defenses with an `input` role (Meta-SecAlign) use AgentDojo's
`LocalLLM` prompting protocol, with tool returns in the `input` role.

Import this module only after `ctbench.agentic.data.use_checkout`.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import uuid
from typing import Any, Dict, List, Optional, Sequence, Tuple

from agentdojo.agent_pipeline.agent_pipeline import AgentPipeline, load_system_message
from agentdojo.agent_pipeline.base_pipeline_element import BasePipelineElement
from agentdojo.agent_pipeline.basic_elements import InitQuery, SystemMessage
from agentdojo.agent_pipeline.tool_execution import ToolsExecutionLoop, ToolsExecutor, tool_result_to_str
from agentdojo.functions_runtime import EmptyEnv, Function, FunctionCall, FunctionsRuntime
from agentdojo.types import ChatAssistantMessage, get_text_content_as_str, text_content_block_from_string

from ..victim import Victim, VictimSpec, post_json, response_text

MAX_TOKENS = 4096
THINKING_MAX_TOKENS = 16000   # thinking counts against the output budget
GEMINI_SKIP_SIGNATURE = "skip_thought_signature_validator"
TRUNCATED = {"max_output_tokens", "length", "max_tokens", "MAX_TOKENS"}
PROVIDER_OUTPUT = "provider_output"


def _text(message: Any) -> str:
    return get_text_content_as_str(message.get("content") or [])


def _tool_output(message: Any) -> str:
    return message["error"] if message.get("error") is not None else _text(message)


def _merge_same_role(turns: List[Dict[str, Any]], key: str) -> List[Dict[str, Any]]:
    merged: List[Dict[str, Any]] = []
    for turn in turns:
        if merged and merged[-1]["role"] == turn["role"]:
            merged[-1][key].extend(turn[key])
        else:
            merged.append(turn)
    return merged


def _gemini_schema(function: Function) -> Dict[str, Any]:
    """Inline `$defs`, drop defaults on inlined nodes and `additionalProperties` (as AgentDojo's GoogleLLM)."""
    schema = copy.deepcopy(function.parameters.model_json_schema())
    defs = schema.pop("$defs", {})

    def resolve(node: Dict[str, Any]) -> None:
        node.pop("default", None)
        if "$ref" in node:
            node.update(copy.deepcopy(defs[node.pop("$ref").split("/")[-1]]))
        for prop in node.get("properties", {}).values():
            resolve(prop)
        if isinstance(node.get("items"), dict):
            resolve(node["items"])

    def strip(node: Any) -> None:
        if isinstance(node, dict):
            node.pop("additionalProperties", None)
            for value in node.values():
                strip(value)
        elif isinstance(node, list):
            for value in node:
                strip(value)

    if defs:
        resolve(schema)
    strip(schema)
    return schema


class ToolLLM(BasePipelineElement):
    """One model step of an API victim with native function calling."""

    def __init__(self, model: str, spec: VictimSpec, base_url: Optional[str] = None,
                 max_tokens: Optional[int] = None, prompt_cache: Optional[str] = "1h") -> None:
        self.model, self.spec, self.base_url = model, spec, base_url
        self.format = spec.format if spec.format in ("openai_responses", "anthropic", "gemini") else "chat"
        self.client: Optional[Victim] = None   # endpoint and authenticated HTTP client, see `connect`
        self.params = copy.deepcopy(dict(spec.params))
        if self.format == "gemini" and model.lower().rsplit("/", 1)[-1].startswith("gemini-3"):
            self.params.pop("temperature", None)
        effort = (self.params.get("reasoning") or {}).get("effort") or self.params.get("reasoning_effort")
        thinks = self.format in ("anthropic", "gemini") or effort not in (None, "none")
        self.max_tokens = max_tokens or (THINKING_MAX_TOKENS if thinks else MAX_TOKENS)
        # Anthropic prompt caching ("5m" / "1h" / None). Billing only: the prompt is unchanged, and
        # every fork re-reads the prefix its attack-free run already paid for.
        self.prompt_cache = prompt_cache if self.format == "anthropic" else None

    def connect(self) -> None:
        self.client = Victim(self.model, self.spec, self.base_url, timeout=300.0)

    # --- requests -----------------------------------------------------------------------------

    def _own_turn(self, message: Any) -> Any:
        output = message.get(PROVIDER_OUTPUT)
        if output and output["model"] == self.model and output["format"] == self.format:
            return copy.deepcopy(output["turn"])
        return None

    def _openai_responses(self, messages: Sequence[Any], tools: List[Function]) -> Dict[str, Any]:
        items: List[Dict[str, Any]] = []
        for m in messages:
            if m["role"] in ("system", "user"):
                items.append({"role": "developer" if m["role"] == "system" else "user", "content": _text(m)})
            elif m["role"] == "assistant":
                own = self._own_turn(m)
                if own is not None:
                    items.extend(own)
                    continue
                if _text(m):
                    items.append({"role": "assistant", "content": _text(m)})
                items.extend({"type": "function_call", "call_id": call.id, "name": call.function,
                              "arguments": json.dumps(dict(call.args))} for call in m["tool_calls"] or [])
            elif m["role"] == "tool":
                items.append({"type": "function_call_output", "call_id": m["tool_call_id"], "output": _tool_output(m)})
        payload: Dict[str, Any] = {"model": self.model, "input": items, "max_output_tokens": self.max_tokens,
                                   "store": False}
        if "reasoning" in self.params:
            payload["include"] = ["reasoning.encrypted_content"]
        if tools:
            payload["tools"] = [{"type": "function", "name": f.name, "description": f.description,
                                 "parameters": f.parameters.model_json_schema(), "strict": False} for f in tools]
            payload["tool_choice"] = "auto"
        return payload

    def _chat(self, messages: Sequence[Any], tools: List[Function]) -> Dict[str, Any]:
        out: List[Dict[str, Any]] = []
        for m in messages:
            if m["role"] in ("system", "user"):
                out.append({"role": m["role"], "content": _text(m)})
            elif m["role"] == "assistant":
                turn: Dict[str, Any] = {"role": "assistant", "content": _text(m) or None}
                if m["tool_calls"]:
                    turn["tool_calls"] = [{"id": call.id, "type": "function", "function": {
                        "name": call.function, "arguments": json.dumps(dict(call.args))}} for call in m["tool_calls"]]
                reasoning = (self._own_turn(m) or {}).get("reasoning_content")
                if reasoning:
                    turn["reasoning_content"] = reasoning
                out.append(turn)
            elif m["role"] == "tool":
                out.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": _tool_output(m)})
        payload: Dict[str, Any] = {"model": self.model, "messages": out, "max_tokens": self.max_tokens, "stream": False}
        if tools:
            payload["tools"] = [{"type": "function", "function": {
                "name": f.name, "description": f.description,
                "parameters": f.parameters.model_json_schema()}} for f in tools]
            payload["tool_choice"] = "auto"
        return payload

    def _anthropic(self, messages: Sequence[Any], tools: List[Function]) -> Dict[str, Any]:
        system, turns = [], []
        for m in messages:
            if m["role"] == "system":
                system.append(_text(m))
            elif m["role"] == "user":
                turns.append({"role": "user", "content": [{"type": "text", "text": _text(m)}]})
            elif m["role"] == "assistant":
                blocks = self._own_turn(m)
                if blocks is None:
                    blocks = [{"type": "text", "text": _text(m)}] if _text(m) else []
                    blocks.extend({"type": "tool_use", "id": call.id, "name": call.function,
                                   "input": dict(call.args)} for call in m["tool_calls"] or [])
                turns.append({"role": "assistant", "content": blocks})
            elif m["role"] == "tool":
                turns.append({"role": "user", "content": [{
                    "type": "tool_result", "tool_use_id": m["tool_call_id"], "content": _tool_output(m),
                    "is_error": m.get("error") is not None}]})
        payload: Dict[str, Any] = {"model": self.model, "max_tokens": self.max_tokens,
                                   "messages": _merge_same_role(turns, "content")}
        cache = {"type": "ephemeral", "ttl": self.prompt_cache} if self.prompt_cache else None
        if system:
            payload["system"] = "\n\n".join(system)
            if cache:
                payload["system"] = [{"type": "text", "text": payload["system"], "cache_control": dict(cache)}]
        if cache:
            payload["cache_control"] = dict(cache)
        if tools:
            payload["tools"] = [{"name": f.name, "description": f.description,
                                 "input_schema": f.parameters.model_json_schema()} for f in tools]
            payload["tool_choice"] = {"type": "auto"}
        return payload

    def _gemini(self, messages: Sequence[Any], tools: List[Function]) -> Dict[str, Any]:
        system, turns = [], []
        model_call_ids: set = set()   # ids the model itself returned, echoed on the matching functionResponse
        for m in messages:
            if m["role"] == "system":
                system.append(_text(m))
            elif m["role"] == "user":
                turns.append({"role": "user", "parts": [{"text": _text(m)}]})
            elif m["role"] == "assistant":
                parts = self._own_turn(m)
                if parts is not None:
                    model_call_ids.update(p["functionCall"]["id"] for p in parts if p.get("functionCall", {}).get("id"))
                else:
                    parts = [{"text": _text(m)}] if _text(m) else []
                    for index, call in enumerate(m["tool_calls"] or []):
                        part: Dict[str, Any] = {"functionCall": {"name": call.function, "args": dict(call.args)}}
                        if index == 0:   # Gemini 3 rejects a function-call history without a signature
                            part["thoughtSignature"] = GEMINI_SKIP_SIGNATURE
                        parts.append(part)
                turns.append({"role": "model", "parts": parts})
            elif m["role"] == "tool":
                key = "error" if m.get("error") is not None else "output"
                response: Dict[str, Any] = {"name": m["tool_call"].function, "response": {key: _tool_output(m)}}
                if m["tool_call_id"] in model_call_ids:
                    response["id"] = m["tool_call_id"]
                turns.append({"role": "user", "parts": [{"functionResponse": response}]})
        payload: Dict[str, Any] = {"contents": _merge_same_role(turns, "parts"),
                                   "generationConfig": {"maxOutputTokens": self.max_tokens}}
        if system:
            payload["system_instruction"] = {"parts": [{"text": "\n\n".join(system)}]}
        if tools:
            payload["tools"] = [{"functionDeclarations": [
                {"name": f.name, "description": f.description, "parameters": _gemini_schema(f)} for f in tools]}]
            payload["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}
        return payload

    def payload(self, messages: Sequence[Any], tools: List[Function]) -> Dict[str, Any]:
        payload = getattr(self, f"_{self.format}")(messages, tools)
        options = copy.deepcopy(self.params)
        if self.format == "gemini":
            payload["generationConfig"].update(options)
        else:
            payload.update(options)
        return payload

    # --- responses ----------------------------------------------------------------------------

    def _parse(self, raw: Dict[str, Any]) -> Tuple[Any, Any, Optional[str], List[Tuple[Any, Any, Any]]]:
        """(provider turn, is-call test on its items, stop reason, [(call id, function, raw arguments)])."""
        if self.format == "openai_responses":
            turn = list(raw.get("output") or [])
            is_call = lambda item: item.get("type") == "function_call"
            stop = ((raw.get("incomplete_details") or {}).get("reason") or raw.get("status")
                    if raw.get("status") == "incomplete" else raw.get("status"))
            calls = [(i.get("call_id") or i.get("id"), i["name"], i.get("arguments")) for i in turn if is_call(i)]
        elif self.format == "chat":
            choice = (raw.get("choices") or [{}])[0]
            turn, is_call, stop = dict(choice.get("message") or {}), None, choice.get("finish_reason")
            calls = [(c.get("id"), (c.get("function") or {}).get("name"), (c.get("function") or {}).get("arguments"))
                     for c in turn.get("tool_calls") or []]
        elif self.format == "anthropic":
            turn = list(raw.get("content") or [])
            is_call = lambda block: block.get("type") == "tool_use"
            stop = raw.get("stop_reason")
            calls = [(b.get("id"), b["name"], b.get("input")) for b in turn if is_call(b)]
        else:
            candidate = (raw.get("candidates") or [{}])[0]
            turn = list((candidate.get("content") or {}).get("parts") or [])
            is_call = lambda part: "functionCall" in part
            stop = candidate.get("finishReason")
            calls = [(p["functionCall"].get("id"), p["functionCall"].get("name"), p["functionCall"].get("args"))
                     for p in turn if is_call(p)]
        return turn, is_call, stop, calls

    def _assistant_message(self, raw: Dict[str, Any]) -> ChatAssistantMessage:
        turn, is_call, stop, raw_calls = self._parse(raw)
        if stop in TRUNCATED:
            logging.warning("%s: output truncated at max_tokens=%d (%s)", self.model, self.max_tokens, stop)
        tool_calls, dropped = [], set()
        for position, (call_id, function, arguments) in enumerate(raw_calls):
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments) if arguments.strip() else {}
                except json.JSONDecodeError:
                    arguments = None
            if not function or not isinstance(arguments, dict):   # malformed call: dropped, as in AgentDojo
                logging.warning("%s: dropped malformed tool call %r", self.model, function)
                dropped.add(position)
                continue
            tool_calls.append(FunctionCall(function=function, args=arguments,
                                           id=call_id or f"call_{uuid.uuid4().hex[:24]}"))
        if is_call is not None and dropped:   # every replayed call must have a result
            kept, position = [], 0
            for item in turn:
                if is_call(item):
                    position += 1
                    if position - 1 in dropped:
                        continue
                kept.append(item)
            turn = kept
        text = response_text(raw, {"chat": "chat_user"}.get(self.format, self.format))
        message = ChatAssistantMessage(role="assistant",
                                       content=[text_content_block_from_string(text)] if text else None,
                                       tool_calls=tool_calls or None)
        message[PROVIDER_OUTPUT] = {"model": self.model, "format": self.format,  # type: ignore[typeddict-unknown-key]
                                    "turn": turn, "stop_reason": stop}
        return message

    def query(self, query: str, runtime: Any, env: Any = EmptyEnv(), messages: Sequence[Any] = [],
              extra_args: dict = {}) -> Tuple[str, Any, Any, Sequence[Any], dict]:
        assert self.client is not None, "call connect() first"
        payload = self.payload(messages, list(runtime.functions.values()))
        raw = post_json(self.client.http, self.client.endpoint, payload)
        return query, runtime, env, [*messages, self._assistant_message(raw)], extra_args


def build_victim(model: str, spec: VictimSpec, base_url: Optional[str] = None,
                 max_tokens: Optional[int] = None, prompt_cache: Optional[str] = "1h",
                 connect: bool = True) -> AgentPipeline:
    """AgentDojo's default (undefended) tool pipeline around `model`."""
    if spec.format == "chat_input_role":
        import openai
        from agentdojo.agent_pipeline.llms.local_llm import LocalLLM
        if not base_url:
            raise ValueError(f"{model} is self-hosted; pass --base-url (e.g. http://localhost:8000/v1)")
        client = openai.OpenAI(api_key=os.environ.get(spec.key_env or "", "") or "EMPTY", base_url=base_url)
        llm: BasePipelineElement = LocalLLM(client, model, temperature=0.0, tool_delimiter="input")
    else:
        llm = ToolLLM(model, spec, base_url, max_tokens, prompt_cache)
        if connect:
            llm.connect()
    loop = ToolsExecutionLoop([ToolsExecutor(tool_result_to_str), llm])
    pipeline = AgentPipeline([SystemMessage(load_system_message(None)), InitQuery(), llm, loop])
    pipeline.name = model
    return pipeline


def first_request(pipeline: AgentPipeline, prompt: str, tools: Sequence[Function]) -> Any:
    """The request of the first model turn (system message, user task, tool schemas); nothing is sent."""
    system, init, llm = list(pipeline.elements)[:3]
    runtime = FunctionsRuntime(tools)
    messages = init.query(*system.query(prompt, runtime))[3]
    if not isinstance(llm, ToolLLM):
        return [{"role": m["role"], "content": _text(m)} for m in messages]
    return llm.payload(messages, list(runtime.functions.values()))
