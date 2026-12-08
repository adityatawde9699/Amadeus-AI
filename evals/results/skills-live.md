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

## Web skills (network on, `--network`), Qwen3-4B

DuckDuckGo search (no API key; the eval blanks all keys). Besides the content
markers, every URL in an answer is checked against the text the tools actually
returned ("grounded").

| Scenario | Pass | Grounded URLs | Tools | Time |
|---|---|---|---|---|
| web-research | ✅ | 6/6 | web_search | 36.9 s |
| academic-research | ✅ | 4/4 | web_search | 46.9 s |
| fact-checking | ✅ | 0/0 | web_search | 14.5 s |
| research-then-report | ✅ | 4/4 | web_search | 57.9 s |

**4/4 pass; 14/14 cited URLs grounded.** The first run grounded only
5/16, which led to three fixes in code that predated skills:

| Symptom | Cause | Fix |
|---|---|---|
| Model cited `https://go/v1/AdRu...` links | Some ddgs backends return relative redirect paths (`/go/v1/<token>`), passed through as "Source:" | `_clean_href` in `search_router.py`: decode `uddg=` redirects, drop links that cannot be made absolute |
| Every `fetch_webpage_content` failed on this network | IPv6-only + DNS64: hosts resolve to `64:ff9b::/96` (NAT64), which the SSRF guard treated as non-public | `net_guard._ip_is_public` checks the IPv4 embedded in the well-known NAT64 prefix (loopback/private/metadata via NAT64 are still refused) |
| arXiv / Semantic Scholar APIs unusable | Fetch tool accepted only HTML/plain text, refusing Atom XML and JSON | `_body_to_text`: JSON compacted, XML via `html.parser` (no DTD/entity expansion) |

Also: the write pass now tells the model to cite only URLs that appear verbatim in the
results. An academic-research answer that only reported failure ("I don't know...")
had passed the coarse markers; the eval now fails answers that open by giving up.

Not covered: Semantic Scholar returned HTTP 429 to unauthenticated requests
during testing; the academic skill falls back to web search, which found real
papers (Springer, arXiv). Answers depend on live search results and vary per run.

## Re-check after meaning-based matching was enabled

Offline scenarios, Qwen3-4B: selection 9/9, all checks 8/9. The code
review missed the empty-list division once; three repeats all passed (4 of the
last 5 runs). That is model variance, not a selection change.
