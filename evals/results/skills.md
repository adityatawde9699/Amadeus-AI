# Skills eval - shipped library (baseline 2026-12-09)

`uv run python -m evals.skills_eval --json evals/results/skills.json`

LLM-free and offline: it measures selection, cost and enforcement, not answer
quality. These numbers are a **baseline**, not a claim of improvement.
`tests/skills/evaluation/` sets floors at these values.

| Metric | Value |
|---|---|
| Skills loaded / invalid | 15 / 0 |
| Selection exact-set accuracy (19 cases) | 78.9% |
| Selection precision (a skill chosen was right) | 100.0% |
| Selection recall (an expected skill was chosen) | 80.0% |
| False activation on everyday requests (70 held-out routing queries) | 0.0% |
| Prompt overhead per step: median / max | 1208 / 2455 chars (~302 / ~613 tokens) |
| Matcher latency: median / p95 | 0.050 / 0.064 ms |
| Enforcement violations (tools exposed beyond grants, sensitive default grants) | 0 / 15 |

All 7 end-to-end scenarios select the right skills, including the two-skill
research → report composition.

## Misses

| Query | Expected | Got |
|---|---|---|
| please triage my inbox and tell me what is urgent | email-triage | — |
| what do recent studies say about microplastics in drinking water, cite them | web-research | — |
| look over my python module and point out anything that could break | code-review | — |
| tl;dr this article for me | summarization | — |

- Three of these queries contain no trigger phrase. That is on purpose: the
  matcher only auto-activates on a trigger, which trades recall for 0 false
  activations.
- `email-triage` misses because it is `unavailable` on this install: its tool
  `read_unread_emails` only registers when email credentials are set.

## Per-skill prompt size

| Skill | Raw SKILL.md body (chars) | Fenced block sent per step | Tokens |
|---|---|---|---|
| academic-research | 1284 | 1391 | ~347 |
| code-review | 1172 | 1273 | ~318 |
| data-analysis | 1105 | 1208 | ~302 |
| document-analysis | 1177 | 1284 | ~321 |
| email-triage | 819 | 921 | ~230 |
| fact-checking | 1026 | 1129 | ~282 |
| linux-troubleshooting | 934 | 1045 | ~261 |
| report-writing | 963 | 1067 | ~266 |
| scientific-critical-thinking | 12428 | 2366 | ~591 |
| summarization | 711 | 814 | ~203 |
| system-diagnostics | 478 | 586 | ~146 |
| systematic-debugging | 9365 | 2442 | ~610 |
| task-planning | 896 | 999 | ~249 |
| test-driven-development | 9424 | 2455 | ~613 |
| web-research | 1170 | 1272 | ~318 |

The vendored skills are 6-14k characters upstream. `prompt_sections` plus the
2,400-character budget cut them to whole sections, in document order.

## Not measured here

- Answer quality.
- End-to-end latency with a model.

Both depend on the model. Run the agent eval (`evals/agent_eval.py`) per model
for tool-choice quality. The integration tests in `tests/skills/integration`
check the execution path with a scripted model.
