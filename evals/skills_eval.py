"""
Skills eval: selection quality, context overhead and enforcement on the shipped
skill library (skills/core + skills/vendor). LLM-free and offline.

* **selection** - ``datasets/skills_selection.yaml``: exact-set accuracy,
  per-skill precision/recall, explicit vs automatic.
* **false activation** - every held-out *routing* query
  (``datasets/routing_heldout.yaml`` + ``routing_e2e.yaml``) is an everyday
  request that should NOT start a skill. Reports the activation rate.
* **context overhead** - characters a skill adds to the prompt (fenced
  instructions after budgeting) vs the raw SKILL.md body.
* **latency** - matcher time per query (the only skill cost on a normal turn).
* **held-out** - ``datasets/skills_selection_heldout2.yaml``: phrasings never
  used for tuning, lexical vs production (lexical + meaning-based classifier).
* **enforcement** - for every skill: tools exposed == tools whose capability
  is granted; sensitive capabilities are never granted by default.

    uv run python -m evals.skills_eval [--json evals/results/skills.json]
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DATASET = Path(__file__).parent / "datasets" / "skills_selection.yaml"
ROUTING = [
    Path(__file__).parent / "datasets" / n for n in ("routing_heldout.yaml", "routing_e2e.yaml")
]


def build_engine(state_dir: Path | None = None) -> Any:
    """Registry + matcher + loader over the repo's skills and the real tool registry."""
    from src.app.services.skills.discovery import SkillMatcher
    from src.app.services.skills.loader import SkillLoader
    from src.app.services.skills.registry import SkillRegistry, SkillRoot
    from src.container import _build_tool_registry
    from src.core.domain.skills import SkillSource
    from src.infra.skills.state_store import SkillStateStore

    state_dir = state_dir or Path(tempfile.mkdtemp(prefix="skills-eval-"))
    registry = SkillRegistry(
        [
            SkillRoot(ROOT / "skills" / "core", SkillSource.BUILTIN),
            SkillRoot(ROOT / "skills" / "vendor", SkillSource.VENDORED),
        ],
        SkillStateStore(state_dir / "skills.lock.json"),
        _build_tool_registry(),
        amadeus_version="6.0.0",
    )
    registry.refresh()
    return registry, SkillMatcher(registry), SkillLoader()


HELDOUT = Path(__file__).parent / "datasets" / "skills_selection_heldout.yaml"  # burned: tuning
HELDOUT2 = Path(__file__).parent / "datasets" / "skills_selection_heldout2.yaml"


def attach_semantic(matcher: Any, **params: float) -> Any:
    """Give *matcher* the production semantic stage (local MiniLM embedder)."""
    from src.app.services.intent_router import load_embedder
    from src.app.services.skills.semantic import SemanticSkillIndex, routing_background_phrases

    embedder = load_embedder(ROOT / "Model")
    matcher.semantic = SemanticSkillIndex(lambda: embedder, routing_background_phrases, **params)
    return matcher.semantic


def selection_metrics(matcher: Any, positives: list[dict], negatives: list[str]) -> dict:
    ok, tp, fp, fn, wrong = 0, 0, 0, 0, []
    for case in positives:
        sel = matcher.select(case["query"])
        got = set(sel.skills) if sel else set()
        want = set(case["expect"])
        alternatives = [set(a) for a in case.get("accept", [])]
        if got in alternatives:
            want = got
        ok += got == want
        tp += len(got & want)
        fp += len(got - want)
        fn += len(want - got)
        if got - want:
            wrong.append({"query": case["query"], "expect": sorted(want), "got": sorted(got)})
    false_acts = [q for q in negatives if matcher.select(q)]
    return {
        "cases": len(positives),
        "exact_set_accuracy": ok / max(1, len(positives)),
        "precision": tp / max(1, tp + fp),
        "recall": tp / max(1, tp + fn),
        "wrong_skill": wrong,
        "negatives": len(negatives),
        "false_activations": false_acts,
    }


def negative_queries() -> list[str]:
    out: list[str] = []
    for path in ROUTING:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        items: list[Any] = []
        if isinstance(data, dict):
            for value in data.values():
                items.extend(value if isinstance(value, list) else [])
        elif isinstance(data, list):
            items = data
        for item in items:
            q = item.get("query") if isinstance(item, dict) else item
            if isinstance(q, str) and q.strip():
                out.append(q.strip())
    return sorted(set(out))


def evaluate(semantic: bool = True) -> dict[str, Any]:
    """Score the production matcher (lexical + meaning-based when *semantic*)."""
    from src.app.services.skills.discovery import SkillMatcher
    from src.app.services.skills.permissions import effective_tools
    from src.core.domain.skills import is_sensitive

    registry, matcher, loader = build_engine()
    lexical = SkillMatcher(registry)
    if semantic:
        attach_semantic(matcher)
    cases = yaml.safe_load(DATASET.read_text(encoding="utf-8"))["positive"]

    # --- selection ----------------------------------------------------------
    rows, latencies = [], []
    tp: dict[str, int] = {}
    fp: dict[str, int] = {}
    fn: dict[str, int] = {}
    for case in cases:
        t0 = time.perf_counter()
        sel = matcher.select(case["query"])
        latencies.append((time.perf_counter() - t0) * 1000)
        got = set(sel.skills) if sel else set()
        want = set(case["expect"])
        if got in [set(a) for a in case.get("accept", [])]:
            want = got
        for s in got & want:
            tp[s] = tp.get(s, 0) + 1
        for s in got - want:
            fp[s] = fp.get(s, 0) + 1
        for s in want - got:
            fn[s] = fn.get(s, 0) + 1
        rows.append(
            {
                "query": case["query"],
                "expect": sorted(want),
                "got": sorted(got),
                "ok": got == want,
                "explicit": bool(sel and sel.explicit),
            }
        )
    total_tp, total_fp, total_fn = sum(tp.values()), sum(fp.values()), sum(fn.values())

    # --- false activation on everyday requests ----------------------------
    negatives = negative_queries()
    activations = []
    for q in negatives:
        t0 = time.perf_counter()
        sel = matcher.select(q)
        latencies.append((time.perf_counter() - t0) * 1000)
        if sel:
            activations.append({"query": q, "skills": list(sel.skills)})

    # --- context overhead + enforcement -------------------------------------
    overhead, enforcement = [], []
    for record in registry.list():
        m = record.manifest
        block = loader.render(m)
        overhead.append(
            {
                "skill": m.name,
                "raw_body_chars": m.body_chars,
                "prompt_chars": len(block),
                "est_tokens": len(block) // 4,
            }
        )
        exposed = set(registry.tools_for(m.name))
        allowed = set(effective_tools(m, record.granted, registry.tool_registry))
        enforcement.append(
            {
                "skill": m.name,
                "exposed_within_grants": exposed <= allowed,
                "no_default_sensitive": not any(is_sensitive(c) for c in record.granted),
            }
        )

    prompt_sizes = [o["prompt_chars"] for o in overhead]
    return {
        "skills_loaded": len(registry.list()),
        "invalid": registry.last_report.invalid,
        "selection": {
            "cases": len(rows),
            "exact_set_accuracy": sum(r["ok"] for r in rows) / len(rows),
            "precision": total_tp / max(1, total_tp + total_fp),
            "recall": total_tp / max(1, total_tp + total_fn),
            "misses": [r for r in rows if not r["ok"]],
        },
        "heldout": _heldout(lexical, matcher),
        "false_activation": {
            "queries": len(negatives),
            "rate": len(activations) / max(1, len(negatives)),
            "activations": activations,
        },
        "context": {
            "max_prompt_chars": max(prompt_sizes),
            "median_prompt_chars": statistics.median(prompt_sizes),
            "per_skill": overhead,
        },
        "latency_ms": {
            "median": statistics.median(latencies),
            "p95": sorted(latencies)[int(0.95 * (len(latencies) - 1))],
        },
        "enforcement": {
            "skills": len(enforcement),
            "violations": [
                e
                for e in enforcement
                if not (e["exposed_within_grants"] and e["no_default_sensitive"])
            ],
        },
    }


def _heldout(lexical: Any, production: Any) -> dict[str, Any]:
    """Held-out set #2: never used for tuning (see the dataset header)."""
    data = yaml.safe_load(HELDOUT2.read_text(encoding="utf-8"))
    return {
        "lexical": selection_metrics(lexical, data["positive"], data["negative"]),
        "production": selection_metrics(production, data["positive"], data["negative"]),
    }


def main() -> None:
    import logging

    logging.disable(logging.WARNING)
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", type=Path)
    parser.add_argument("--lexical-only", action="store_true")
    args = parser.parse_args()
    r = evaluate(semantic=not args.lexical_only)
    s, f, c, lat = r["selection"], r["false_activation"], r["context"], r["latency_ms"]
    print(f"skills loaded: {r['skills_loaded']}  invalid: {len(r['invalid'])}")
    print(
        f"selection: {s['cases']} cases  exact-set acc {s['exact_set_accuracy']:.1%}  "
        f"precision {s['precision']:.1%}  recall {s['recall']:.1%}"
    )
    for miss in s["misses"]:
        print(f"  miss: {miss['query']!r} expected {miss['expect']} got {miss['got']}")
    print(f"false activation: {len(f['activations'])}/{f['queries']} ({f['rate']:.1%})")
    for a in f["activations"]:
        print(f"  activated: {a['query']!r} -> {a['skills']}")
    for label, h in r["heldout"].items():
        print(
            f"held-out #2 {label:10}: recall {h['recall']:.0%}  precision {h['precision']:.0%}  "
            f"false activations {len(h['false_activations'])}/{h['negatives']}"
        )
    print(
        f"context: median {c['median_prompt_chars']:.0f} chars, max {c['max_prompt_chars']} chars"
    )
    print(f"matcher latency: median {lat['median']:.3f} ms, p95 {lat['p95']:.3f} ms")
    print(
        f"enforcement violations: {len(r['enforcement']['violations'])}/{r['enforcement']['skills']}"
    )
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(r, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
