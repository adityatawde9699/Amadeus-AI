"""
Prometheus metrics for Amadeus AI.

All application-level metrics are defined here so that both the
infrastructure layer (tools, services) and the API layer (server.py)
can import from a single source without creating circular dependencies.

Usage
-----
    from src.infra.metrics import (
        amadeus_llm_calls_total,
        amadeus_tool_calls_total,
        amadeus_cache_hit_rate,
        amadeus_llm_cost_usd,
    )
    amadeus_llm_calls_total.labels(provider="gemini").inc()
"""

from prometheus_client import Counter, Gauge, Histogram


# ---------------------------------------------------------------------------
# LLM Metrics
# ---------------------------------------------------------------------------

try:
    amadeus_llm_calls_total: Counter = Counter(
        "amadeus_llm_calls_total",
        "Total number of LLM API calls made by provider",
        ["provider"],
    )
except ValueError:
    # Already registered — happens on uvicorn auto-reload
    from prometheus_client import REGISTRY

    amadeus_llm_calls_total = REGISTRY._names_to_collectors.get(  # type: ignore[assignment]
        "amadeus_llm_calls_total"
    )

try:
    amadeus_llm_cost_usd: Gauge = Gauge(
        "amadeus_llm_cost_usd",
        "Estimated cumulative LLM cost in USD",
    )
except ValueError:
    from prometheus_client import REGISTRY

    amadeus_llm_cost_usd = REGISTRY._names_to_collectors.get(  # type: ignore[assignment]
        "amadeus_llm_cost_usd"
    )


# ---------------------------------------------------------------------------
# Tool Metrics
# ---------------------------------------------------------------------------

try:
    amadeus_tool_calls_total: Counter = Counter(
        "amadeus_tool_calls_total",
        "Total number of tool invocations by tool name",
        ["tool_name"],
    )
except ValueError:
    from prometheus_client import REGISTRY

    amadeus_tool_calls_total = REGISTRY._names_to_collectors.get(  # type: ignore[assignment]
        "amadeus_tool_calls_total"
    )


# ---------------------------------------------------------------------------
# Cache Metrics
# ---------------------------------------------------------------------------

try:
    amadeus_cache_hit_rate: Gauge = Gauge(
        "amadeus_cache_hit_rate",
        "Current LLM/tool result cache hit rate as a percentage (0-100)",
    )
except ValueError:
    from prometheus_client import REGISTRY

    amadeus_cache_hit_rate = REGISTRY._names_to_collectors.get(  # type: ignore[assignment]
        "amadeus_cache_hit_rate"
    )


# ---------------------------------------------------------------------------
# Memory Metrics
# ---------------------------------------------------------------------------

try:
    amadeus_memory_errors_total: Counter = Counter(
        "amadeus_memory_errors_total",
        "Total number of Qdrant memory operation failures by operation type",
        ["operation"],  # 'upsert' | 'search'
    )
except ValueError:
    from prometheus_client import REGISTRY

    amadeus_memory_errors_total = REGISTRY._names_to_collectors.get(  # type: ignore[assignment]
        "amadeus_memory_errors_total"
    )


# ---------------------------------------------------------------------------
# Tool Execution Metrics  (Phase 12 — audit recommendation)
# ---------------------------------------------------------------------------

try:
    amadeus_tool_duration_seconds: Histogram = Histogram(
        "amadeus_tool_duration_seconds",
        "Per-tool execution latency in seconds",
        ["tool_name", "success"],  # labels: tool name + 'true'/'false'
        buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0),
    )
except ValueError:
    from prometheus_client import REGISTRY

    amadeus_tool_duration_seconds = REGISTRY._names_to_collectors.get(  # type: ignore[assignment]
        "amadeus_tool_duration_seconds"
    )

try:
    amadeus_tool_executions_total: Counter = Counter(
        "amadeus_tool_executions_total",
        "Total tool executions by tool name and result",
        ["tool_name", "result"],  # result: 'success' | 'failure' | 'timeout' | 'denied'
    )
except ValueError:
    from prometheus_client import REGISTRY

    amadeus_tool_executions_total = REGISTRY._names_to_collectors.get(  # type: ignore[assignment]
        "amadeus_tool_executions_total"
    )


# ---------------------------------------------------------------------------
# Skill Metrics
# ---------------------------------------------------------------------------

try:
    amadeus_skill_runs_total: Counter = Counter(
        "amadeus_skill_runs_total",
        "Skill executions by skill and outcome",
        ["skill", "status"],
    )
except ValueError:
    from prometheus_client import REGISTRY

    amadeus_skill_runs_total = REGISTRY._names_to_collectors.get(  # type: ignore[assignment]
        "amadeus_skill_runs_total"
    )

try:
    amadeus_skill_duration_seconds: Histogram = Histogram(
        "amadeus_skill_duration_seconds",
        "Skill step latency in seconds",
        ["skill", "mode"],
        buckets=(0.05, 0.25, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0),
    )
except ValueError:
    from prometheus_client import REGISTRY

    amadeus_skill_duration_seconds = REGISTRY._names_to_collectors.get(  # type: ignore[assignment]
        "amadeus_skill_duration_seconds"
    )
