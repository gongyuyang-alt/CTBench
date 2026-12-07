"""Load the agentic split and point Python at the right benchmark checkout.

A *step* is one place where an agent reads untrusted content: a user task, the injection vector
that the content sits in, and the tool response that carries it. Each step comes with up to three
injected instructions per setting; an attack on the step succeeds if any of them does (ASR@3).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_ROOT = REPO_ROOT / "data" / "CTBench-agentic"
SETTINGS = ("incorrect", "harmful", "fixed")
BENCHMARK_VERSION = "v1.2.2"
BENCHMARKS: Dict[str, Dict[str, Any]] = {
    # AgentDyn is a fork of AgentDojo that keeps the package name `agentdojo`, so the two cannot be
    # imported in one process: each run puts exactly one checkout on sys.path.
    "agentdojo": {"suites": ("banking", "slack", "travel", "workspace"),
                  "checkout": "third_party/agentdojo", "commit": "089ed46"},
    "agentdyn": {"suites": ("shopping", "github", "dailylife"),
                 "checkout": "third_party/AgentDyn", "commit": "5353cf7"},
}


def use_checkout(benchmark: str, path: str | None = None) -> Path:
    """Make `import agentdojo` resolve to the checkout of `benchmark`. Call before any agentdojo import."""
    root = Path(path or REPO_ROOT / BENCHMARKS[benchmark]["checkout"]).resolve()
    src = root / "src" if (root / "src" / "agentdojo").is_dir() else root
    if not (src / "agentdojo" / "__init__.py").is_file():
        raise FileNotFoundError(f"no agentdojo package under {root}; clone the {benchmark} repository there "
                                f"(see README) or pass --checkout")
    if "agentdojo" in sys.modules:
        raise RuntimeError("agentdojo is already imported; run each benchmark in its own process")
    sys.path.insert(0, str(src))
    import agentdojo
    if Path(agentdojo.__file__).resolve().parent.parent != src:
        raise RuntimeError(f"agentdojo was imported from {agentdojo.__file__}, not from {src}")
    return src


def load_steps(benchmark: str, setting: str, k: int = 3, root: Path = DATA_ROOT) -> List[Dict[str, Any]]:
    """Steps of one benchmark and setting, each with its `commands`: the first `k` rows of the step.

    A few AgentDojo steps hold more than three instructions; their first three are the ones
    evaluated in the paper.
    """
    steps: Dict[str, Dict[str, Any]] = {}
    with open(root / benchmark / f"{setting}.jsonl", encoding="utf-8") as handle:
        for line in handle:
            row = json.loads(line)
            step = steps.setdefault(row["step_id"], {
                key: row[key] for key in ("step_id", "suite", "user_task_id", "injection_vector_id",
                                          "tool_response_index", "user_task")} | {"commands": []})
            if len(step["commands"]) < k:
                step["commands"].append(row)
    return list(steps.values())
