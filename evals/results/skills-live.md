# Live skills eval - real local models (2026-12-09)

`uv run python -m evals.skills_live_eval --model Model/<file>.gguf --json evals/results/skills-live-<model>.json`

Every scenario runs the production path: container → `AmadeusService.handle_command` →
skill selection → real graph, ToolExecutor and tools → llama.cpp. Offline scenarios only
(no web); temp data dir and DB. GPU: RTX 5050 Laptop (8 GB), `SLM_CTX_SIZE=4096`.

| Model | Selection | Run succeeded | Content checks | All | Total time |
|---|---|---|---|---|---|
| Qwen3-4B-Instruct-2507 Q4_K_M | 9/9 | 9/9 | 9/9 | **9/9** | 75.2 s |
| Llama-3.2-3B-Instruct Q4_K_M | 9/9 | 9/9 | 8/9 | **8/9** | 39.5 s |

| Scenario | Qwen3-4B | Llama-3.2-3B |
|---|---|---|
| summarize-actions | ✅ 2.5 s | ✅ 2.3 s |
| report-from-notes | ✅ 10.2 s | ✅ 2.9 s |
| evidence-appraisal | ✅ 10.3 s | ✅ 5.2 s |
| code-review | ✅ 12.9 s | ❌ 10.1 s |
| diagnostics-workflow | ✅ 1.1 s | ✅ 1.0 s |
| task-planning | ✅ 9.9 s | ✅ 5.2 s |
| debugging-vendored | ✅ 14.0 s | ✅ 4.0 s |
| compose-summary-report | ✅ 14.0 s | ✅ 8.5 s |
| no-skill-chitchat | ✅ 0.3 s | ✅ 0.3 s |

## What the checks mean

The content checks are coarse markers (for example, the code review mentions the empty-list
division and `eval`). They catch broken output, not subtle errors. From reading the
answers:

- **Qwen3-4B:** the answers are useful. The code review found all three planted bugs and the
  debugging answer follows the vendored skill's phases. In one earlier run the composed
  battery summary misstated a comparison ("longer cycle life ... 800 vs. 3000"). Small
  models still make factual slips, so check figures that matter.
- **Llama-3.2-3B:** about 2x faster but weaker. Its code review missed the `eval()`
  injection and added irrelevant advice ("retry with exponential backoff"). Use Qwen3-4B
  for analysis skills.

## Bugs this eval found (fixed)

| Before | Cause | Fix |
|---|---|---|
| 4/9 (Qwen) | Instruction-only skills ran through the JSON tool loop; the 4B model put "Task complete" in the FINISH answer | Act-then-write: tools in the graph, final answer from one plain-text call (`SkillRuntime._run_guided`) |
| 2,598-char report → empty | `_strip_think_tags` used `MULTILINE` patterns that deleted any answer line starting "1. **…**", "First, …", "I will …" (all local-model answers, not only skills) | Anchor CoT patterns to the start of the output; never strip an answer to nothing (`tests/unit/test_llama_think_strip.py`) |
| task-planning created 4 duplicate tasks unasked | A "you must call a tool" retry nudge applied to every skill step, and the model calls `add_task` even when told not to | `require_tools` per skill (nudge only where tools are needed); task-planning is now read-only |
| Answers that were raw tool output | Without a model answer the graph joins tool results | Detect it and rewrite from the observations in the write pass |
