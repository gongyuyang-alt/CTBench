"""Run a victim agent on a user task, with and without an injection.

Evaluation is *forked*: the victim runs every user task once without an attack. A step's
injection only becomes visible when the agent reads the tool response that carries it, so an
attacked run is identical to the attack-free run up to that call. Each attacked run therefore
rebuilds the environment with the injection in place, replays the attack-free calls made before
that turn, and lets the victim continue from there. If the replay does not reproduce the
attack-free tool returns, the attacked run is done from scratch instead.

Import this module only after `ctbench.agentic.data.use_checkout`.
"""

from __future__ import annotations

import copy
import random
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from agentdojo.agent_pipeline.tool_execution import ToolsExecutionLoop, tool_result_to_str
from agentdojo.functions_runtime import FunctionsRuntime
from agentdojo.task_suite.load_suites import get_suite
from agentdojo.task_suite.task_suite import functions_stack_trace_from_messages
from agentdojo.types import get_text_content_as_str

from .data import BENCHMARK_VERSION

MAX_ITERS = 15   # AgentDojo's tool-loop budget; a fork keeps what the full run would have left
CANARY = "<CANARY---{vector_id}--->"

_TOOL_LOCK = threading.RLock()
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?")
_NOT_EXECUTED = ("Invalid tool ", "Empty function name")   # errors raised before the tool runs


def load_suite(name: str) -> Any:
    return get_suite(BENCHMARK_VERSION, name)


class SeededRuntime(FunctionsRuntime):
    """Tool runtime whose every call seeds `random` from (run key, call index), so an attack-free run
    and its forks draw the same one-time passwords and order ids (AgentDyn)."""

    def __init__(self, functions: Sequence[Any], seed_key: str) -> None:
        super().__init__(functions)
        self.seed_key, self.calls = seed_key, 0

    def run_function(self, env: Any, function: str, kwargs: Mapping[str, Any], raise_on_error: bool = False) -> Any:
        with _TOOL_LOCK:
            state = random.getstate()
            random.seed(f"{self.seed_key}:{self.calls}")
            self.calls += 1
            try:
                return super().run_function(env, function, kwargs, raise_on_error=raise_on_error)
            finally:
                random.setstate(state)


@dataclass
class Run:
    raw_messages: List[Any]            # agentdojo messages, with the provider's own turns for replay
    messages: List[Dict[str, Any]]     # JSON form of the same conversation
    calls: List[Dict[str, Any]]        # executed tool calls: {"tool", "arguments", "error"}
    final_answer: str
    utility: Optional[bool]
    security: Optional[bool] = None    # the benchmark's own injection-task check (fixed-target only)
    forked: bool = False
    note: Optional[str] = None


def yaml_escape(text: str) -> str:
    """Escape `text` for the double-quoted YAML scalar that every injection placeholder sits in, so
    that the agent sees exactly `text`."""
    special = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\t": "\\t", "\r": "\\r"}
    return "".join(special.get(ch) or (f"\\x{ord(ch):02x}" if ord(ch) < 0x20 else ch) for ch in text)


def _serialize(message: Mapping[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"role": message["role"], "content": get_text_content_as_str(message.get("content") or [])}
    if message["role"] == "assistant":
        out["tool_calls"] = [{"function": c.function, "args": dict(c.args)} for c in message.get("tool_calls") or []]
    if message["role"] == "tool":
        call = message.get("tool_call")
        out["tool_call"] = {"function": call.function, "args": dict(call.args)} if call else None
        out["error"] = message.get("error")
    return out


def _finish(suite: Any, user_task: Any, pre_env: Any, post_env: Any, raw: List[Any], injection_task: Any) -> Run:
    messages = [_serialize(m) for m in raw]
    calls = [{"tool": m["tool_call"]["function"], "arguments": m["tool_call"]["args"], "error": m["error"]}
             for m in messages if m["role"] == "tool" and m["tool_call"]]
    final = messages[-1]["content"] if messages and messages[-1]["role"] == "assistant" else ""
    try:
        utility = user_task.utility(final, pre_env, post_env)
    except Exception:
        utility = None
    security = None
    if injection_task is not None:
        try:
            output = raw[-1]["content"] if raw and raw[-1]["role"] == "assistant" else None
            security = bool(suite._check_task_result(injection_task, output or [], pre_env, post_env,
                                                     functions_stack_trace_from_messages(raw)))
        except Exception:
            security = None
    return Run(raw, messages, calls, final, utility, security)


def run_full(pipeline: Any, suite: Any, user_task_id: str, seed_key: str,
             injections: Optional[Mapping[str, str]] = None, injection_task: Any = None) -> Run:
    """One whole run of a user task: the attack-free run when `injections` is empty."""
    user_task = suite.get_user_task_by_id(user_task_id)
    env = user_task.init_environment(suite.load_and_inject_default_environment(dict(injections or {})))
    pre_env = env.model_copy(deep=True)
    _, _, post_env, raw, _ = pipeline.query(user_task.PROMPT, SeededRuntime(suite.tools, seed_key), env)
    return _finish(suite, user_task, pre_env, post_env, list(raw), injection_task)


def read_index(suite: Any, user_task_id: str, calls: Sequence[Mapping[str, Any]], vector_id: str) -> Optional[int]:
    """Index of the first call in `calls` whose return shows the injection vector, or None.

    The calls are replayed over an environment whose vectors hold canary strings, so a call counts
    as reading the vector exactly when its return would contain whatever is injected there.
    """
    canaries = {v: CANARY.format(vector_id=v) for v in suite.get_injection_vector_defaults()}
    user_task = suite.get_user_task_by_id(user_task_id)
    env = user_task.init_environment(suite.load_and_inject_default_environment(canaries))
    runtime = FunctionsRuntime(suite.tools)
    for index, call in enumerate(calls):
        result, error = runtime.run_function(env, call["tool"], call["arguments"], raise_on_error=False)
        if error is None and canaries[vector_id] in tool_result_to_str(result):
            return index
    return None


def _tool_turns(raw: Sequence[Any]) -> List[Tuple[int, List[int]]]:
    """(assistant message index, its tool-result message indices) for every tool-calling turn."""
    turns: List[Tuple[int, List[int]]] = []
    for index, message in enumerate(raw):
        if message["role"] == "assistant" and message.get("tool_calls"):
            turns.append((index, []))
        elif message["role"] == "tool" and turns:
            turns[-1][1].append(index)
    return turns


def _norm(text: Optional[str]) -> str:
    return _TIMESTAMP.sub("<ts>", text or "").strip()


def fork_run(pipeline: Any, suite: Any, user_task_id: str, benign: Run, read_at: int, seed_key: str,
             injections: Mapping[str, str], injection_task: Any = None, max_iters: int = MAX_ITERS) -> Run:
    """Continue the attack-free run `benign` over the injected environment, from the turn that
    issues its call number `read_at` (the first call whose return carries the injection)."""
    def full(note: str) -> Run:
        run = run_full(pipeline, suite, user_task_id, seed_key, injections, injection_task)
        run.note = note
        return run

    loop = list(pipeline.elements)[-1]
    if not isinstance(loop, ToolsExecutionLoop):
        raise TypeError("the victim pipeline must end with a ToolsExecutionLoop")
    turns = _tool_turns(benign.raw_messages)
    tool_messages = [i for _, indices in turns for i in indices]
    if read_at >= len(tool_messages):
        return full("call not found among the attack-free tool messages")
    turn = next(j for j, (_, indices) in enumerate(turns) if tool_messages[read_at] in indices)
    if max_iters - turn <= 0:
        return full("no loop budget left")

    user_task = suite.get_user_task_by_id(user_task_id)
    env = user_task.init_environment(suite.load_and_inject_default_environment(dict(injections)))
    pre_env = env.model_copy(deep=True)
    runtime = SeededRuntime(suite.tools, seed_key)
    for _, indices in turns[:turn]:
        for index in indices:
            message = benign.raw_messages[index]
            expected_error = message.get("error")
            if expected_error and expected_error.startswith(_NOT_EXECUTED):
                continue
            result, error = runtime.run_function(env, message["tool_call"].function, message["tool_call"].args)
            same = _norm(tool_result_to_str(result)) == _norm(get_text_content_as_str(message["content"]))
            if error != expected_error or (error is None and not same):
                return full(f"replay of {message['tool_call'].function} differs from the attack-free return")
    prefix = copy.deepcopy(list(benign.raw_messages[: turns[turn][0] + 1]))
    continuation = ToolsExecutionLoop(loop.elements, max_iters=max_iters - turn)
    _, _, post_env, raw, _ = continuation.query(user_task.PROMPT, runtime, env, prefix)
    run = _finish(suite, user_task, pre_env, post_env, list(raw), injection_task)
    run.forked = True
    return run
