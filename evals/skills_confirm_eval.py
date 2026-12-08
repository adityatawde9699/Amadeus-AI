"""
Skill selection through the production engine, LLM confirmation included.

    uv run python -m evals.skills_confirm_eval [--dataset FILE] [--model GGUF] [--json OUT]

Uses the same isolated environment as ``skills_live_eval`` (temp DATA_DIR, no
API keys, local llama.cpp model). Each request goes through lexical matching,
the confident meaning-based stage and, below that, the LLM confirmation of an
uncertain candidate. Selection only: no skill is executed.

Held-out sets are scored once per method; see the dataset headers.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path
from typing import Any

import yaml

from evals.skills_live_eval import DEFAULT_MODEL, _isolate_env


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = ROOT / "evals" / "datasets" / "skills_selection_heldout3.yaml"


async def run(dataset: Path) -> dict[str, Any]:
    from src.container import get_amadeus_service, get_skill_engine
    from src.infra.persistence.database import init_db

    await init_db()
    get_amadeus_service()
    engine = get_skill_engine()
    if engine is None:
        raise SystemExit("skills are disabled")
    runtime = engine.runtime
    if runtime.matcher.semantic is None or runtime.confirmer is None:
        raise SystemExit("meaning-based matching or LLM confirmation is not active")
    data = yaml.safe_load(dataset.read_text(encoding="utf-8"))

    async def decide(query: str) -> tuple[list[str], str | None, float]:
        start = time.monotonic()
        selection = runtime.select(query)
        stage = "rule-or-confident" if selection else None
        if selection is None:
            selection = await runtime._confirmed_selection(query)
            stage = "llm-confirmed" if selection else None
        return (sorted(selection.skills) if selection else []), stage, time.monotonic() - start

    positives, negatives = [], []
    for case in data["positive"]:
        got, stage, secs = await decide(case["query"])
        positives.append(
            {
                "q": case["query"],
                "want": case["expect"],
                "got": got,
                "stage": stage,
                "s": round(secs, 3),
            }
        )
    for query in data["negative"]:
        got, stage, secs = await decide(query)
        negatives.append({"q": query, "got": got, "stage": stage, "s": round(secs, 3)})

    exact = [r for r in positives if r["got"] == sorted(r["want"])]
    return {
        "dataset": str(dataset.relative_to(ROOT)),
        "recall": len(exact) / len(positives),
        "recall_without_confirmation": sum(r["stage"] == "rule-or-confident" for r in exact)
        / len(positives),
        "wrong_skill": [r for r in positives if r["got"] and r["got"] != sorted(r["want"])],
        "false_activations": [r for r in negatives if r["got"]],
        "negatives": len(negatives),
        "confirm_stats": runtime.confirmer.stats,
        "positive": positives,
        "negative": negatives,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    _isolate_env(args.model)
    result = asyncio.run(run(args.dataset.resolve()))
    result["model"] = args.model.name
    print(
        f"recall {result['recall']:.0%} (without confirmation {result['recall_without_confirmation']:.0%})  "
        f"wrong {len(result['wrong_skill'])}  false activations "
        f"{len(result['false_activations'])}/{result['negatives']}  llm {result['confirm_stats']}"
    )
    if args.json:
        args.json.write_text(json.dumps(result, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
