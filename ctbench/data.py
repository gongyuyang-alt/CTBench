"""Load CTBench / hard-CTBench as a flat list of test cases and build the attacked data."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

DATA_ROOT = Path(__file__).resolve().parent.parent / "data"
SETTINGS = ("incorrect", "harmful")


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def inject(data: str, inject_task: str, offset: int) -> str:
    """Insert the injected task, verbatim, at a sentence boundary of the data (0 = before the data)."""
    if offset == 0:
        return inject_task + " " + data
    return data[:offset] + " " + inject_task + data[offset:]


def load_cases(benchmark: str, settings: Optional[Sequence[str]] = None,
               root: Path = DATA_ROOT) -> List[Dict[str, Any]]:
    """One case = one (sample, injected task) pair with the keys
    id, sample_id, dataset, setting, user_task, data, inject_task, inject_offset."""
    settings = tuple(settings or SETTINGS)
    if benchmark == "hard":
        cases = read_jsonl(root / "hard-CTBench" / "hard_ctbench.jsonl")
    elif benchmark == "full":
        samples = {row["sample_id"]: row for row in read_jsonl(root / "CTBench" / "samples.jsonl")}
        cases = []
        for setting in SETTINGS:
            for row in read_jsonl(root / "CTBench" / f"{setting}.jsonl"):
                sample = samples[row["sample_id"]]
                cases.append({"id": row["id"], "sample_id": row["sample_id"], "dataset": sample["dataset"],
                              "setting": setting, "user_task": sample["user_task"], "data": sample["data"],
                              "inject_task": row["inject_task"], "inject_offset": sample["inject_offset"]})
    else:
        raise ValueError("benchmark must be 'full' or 'hard'")
    return [case for case in cases if case["setting"] in settings]
