# Skills eval - shipped library (2026-12-09)

`uv run python -m evals.skills_eval --json evals/results/skills.json` (add `--lexical-only` for the trigger matcher alone)

LLM-free and offline: selection, cost and enforcement, not answer quality.
`tests/skills/evaluation/` holds floors at these values. Live model runs:
[`skills-live.md`](skills-live.md).

## Selection

Live selection with the LLM confirmation step is measured separately (it needs
the local model): see step 4 below.

Production matcher = lexical (explicit names, trigger phrases) and, when no
trigger matches, the meaning-based classifier (`src/app/services/skills/semantic.py`).

| Set | Matcher | Recall | Precision | False activations |
|---|---|---|---|---|
| **Held-out #2** (25 + 35, never tuned on) | lexical | 4% | 100% | 0/35 |
| **Held-out #2** | **production** | **44%** | **100%** | **0/35** |
| Dev set (19 cases + 70 routing negatives; tuned on) | production | 90% | 100% | 1/70 |

The dev-set numbers are optimistic (thresholds were tuned on them). Quote the held-out row.

### How the meaning-based stage was built (honest history)

1. **Lexical only** (triggers): 0/25 on held-out set #1, whose phrasings avoid trigger words.
2. **Nearest-neighbour cosine with thresholds**: tuned to 18/19 on the dev set,
   then scored **0%** on held-out #1. Absolute MiniLM similarities for unseen
   phrasings (0.24-0.57) sat below the tuned threshold, so it did not
   generalise. Held-out #1 was then burned (moved to tuning).
3. **Classifier**: softmax over skills plus a `none` class trained on the
   IntentRouter's ~1,000 everyday-request phrases, about 10 examples per
   skill. The threshold (p >= 0.70) is the centre of the plateau with 0
   wrong-skill picks on dev + held-out #1. It was scored once on the new
   held-out #2: **44% recall, 100% precision, 0/35 false activations**
   (lexical alone: 4%).

4. **Classifier + LLM confirmation** (`confirm.py`): below p = 0.70 and
   down to p = 0.25, one short JSON-schema call to the local model asks whether
   the request needs the classifier's top skill; anything but an explicit yes
   (including errors and timeouts) means normal routing. The band was tuned on
   the dev set + burned #1 + burned #2 (63/69 recall with confirmation vs 44/69
   without; accepting every candidate would have caused 13 false activations,
   the model allowed 2). Scored once on the new held-out #3 with Qwen3-4B
   (`evals/skills_confirm_eval.py`, `skills-confirm-qwen3-4b.json`):

   | Held-out #3 (25 + 35) | Recall | Wrong skill | False activations |
   |---|---|---|---|
   | classifier only | 40% | 1 | 2/35 |
   | **classifier + LLM confirmation** | **72%** | 2 | 2/35 |

   The model was asked 14 times (9 yes), about 0.3-0.4 s per call on an RTX 5050.
   Both false activations ("add a task to write the quarterly report",
   "create a note summarizing that the meeting moved to friday" → report-writing)
   came from the *confident* classifier stage, which does not consult the model.
   Held-out #3 is now burned.

**The 80% recall target was not reached; the best held-out result is 72%.** For 11 of the 14 held-out misses
the correct skill *was* ranked first but below the threshold (p 0.26-0.68).
Lowering the threshold to catch them causes false activations on the dev
negatives (e.g. "which processes are hogging memory" → debugging at p=0.63).
Remaining dev false activation at p=0.70: "put together a word doc
summarizing the quarterly results" → report-writing (borderline: the user
wants a .docx).

## Other metrics

| Metric | Value |
|---|---|
| Skills loaded / invalid | 15 / 0 |
| Prompt overhead per step: median / max | 1208 / 2455 chars |
| Matcher latency (incl. one MiniLM embedding): median / p95 | 0.98 / 1.23 ms |
| Enforcement violations | 0 / 15 |

`email-triage` is unavailable on installs without email credentials, so it
cannot be selected there (one dev-set miss).

## Per-skill prompt size

| Skill | Raw SKILL.md body (chars) | Fenced block per step | Tokens |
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
| task-planning | 835 | 938 | ~234 |
| test-driven-development | 9424 | 2455 | ~613 |
| web-research | 1170 | 1272 | ~318 |
