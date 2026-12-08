# Agent Skills — architecture

Status: implemented (2026-12-09). The research behind it is in
[`skill_ecosystem_research.md`](skill_ecosystem_research.md), and the threat
model is in [`skill_security.md`](skill_security.md).

## 1. Before: how Amadeus worked

```
Telegram / API / CLI
      │
CommandRouter ── /tasks, /research … (slash commands; Telegram filtered most of them out)
      │
AmadeusService.handle_command
      │
AmadeusGraph (LangGraph)
  orchestrator → supervisor → expert(plan → tool → reflect)* → collect → synthesize
      │
ToolExecutor ── ToolPolicyEngine (profile READ_ONLY < STANDARD < SYSTEM_FULL,
                 confirmation callbacks, taint gate) ── ToolRegistry (≈70 tools, MCP)
```

What it lacked:

- There was no unit of reusable *procedural knowledge*. Expert profiles were
  Python constants, so you couldn't add a "how to write a report" procedure
  without changing code.
- The only way to restrict tools per task was the expert's category list.
- Only the expert profile could be composed.
- There was nothing to import from the wider agent ecosystem.
- Telegram's `/command` filter quietly dropped `/research`.

## 2. After: what was added

```
                ┌───────────── skills/core (builtin)  skills/vendor (vendored)
                │              $DATA/skills/custom (user) SKILLS_ORG_DIRS (org)
                │              $DATA/skills/installed (community)
                ▼
  infra/skills/manifest.py ── parse SKILL.md + amadeus.yaml, validate, hash
  infra/skills/scanner.py  ── advisory static scan
  infra/skills/state_store ── data/skills/skills.lock.json (enabled, grants, pins)
  infra/skills/installer   ── git fetch at pinned commit → quarantine → report → approve
                │
  app/services/skills/
     registry.py    precedence, status, grants, dependency resolution
     discovery.py   SkillMatcher (lexical, LLM-free)
     semantic.py    meaning-based classifier (MiniLM, shared with IntentRouter)
     confirm.py     LLM confirmation of uncertain classifier matches (fails closed)
     loader.py      budgeted, cached, fenced instructions; contained reference reads
     permissions.py tool → capability map; effective tool allowlist
     runtime.py     SkillRuntime: resolve → permission check → run steps → validate → compose
     observability  SkillExecutionRecorder (memory ring + DB row + Prometheus)
     commands.py    /skill … verbs, single-use confirmation tokens
                │
  AmadeusService.handle_command ── runtime.maybe_handle() first, then normal routing
  CommandRouter / Telegram       ── /skill, /skills, inline buttons (skact:<token>)
  AmadeusGraph.ainvoke(skill_step=…) ── same graph; expert gets the skill block
                                       and a hard tool allowlist
```

### Key decisions

| Decision | Why |
|---|---|
| **No second agent loop.** Guided skills run one `AmadeusGraph.ainvoke` per step with `skill_step=`. | This keeps LangGraph, the checkpointer, the ToolExecutor, the policy engine, HITL and the metrics. The graph's orchestrator passes the request through, and the supervisor routes it to the skill's expert. |
| **No second tool registry.** Skills name existing tools. | The allowlist is the skill's `tools` ∩ the tools whose capability is granted ∩ the registered tools. The expert's tool node rejects anything else. |
| **The SKILL.md format is unchanged.** Amadeus-only fields go in a sidecar file, `amadeus.yaml`. | Upstream skills stay byte-for-byte. A skill without a sidecar is instruction-only, and its tools are never inferred from text. |
| **Discovery: triggers, then a meaning-based classifier, then LLM confirmation.** Lexical, trigger-gated matching (~0.05 ms) runs first. If it finds nothing, a softmax over MiniLM embeddings (shared with the intent router, ~1 ms) chooses between skills and a `none` class. Matches with p >= 0.70 run directly. For 0.25 <= p < 0.70, one schema-constrained LLM call (`confirm.py`, fails closed) decides. | Cheap where it can be: the model is only consulted for uncertain messages (14 of 60 on held-out #3, ~0.3 s each). Cosine thresholds scored 0% held-out; classifier 44%/40%; with confirmation 72% (`evals/results/skills.md`). |
| **Instruction budget defaults to 2,400 characters** and uses `prompt_sections` to pick sections. | The local model's context is 4,096 tokens. Section-aware trimming keeps whole sections in document order. |
| **Act, then write.** Guided steps use the graph for tools and one plain-text call for the answer. | Measured on real 3-4B models (`evals/results/skills-live.md`). |
| **Workflow mode** runs deterministic tool steps from YAML, with no LLM. | Diagnostics-style skills then work with no model loaded and give the same output every run. |
| **Composition** runs steps in stage order (gather → analyze → produce). Results go forward as fenced `untrusted_data`. | Each step is small enough for a small model. Taint carries forward. A final produce step's output becomes the answer. |
| **Skill state lives in a JSON lock file, not the database.** Run history goes to the DB. | State must survive a database reset and be reviewable. History is append-only telemetry. |
| **Code layout follows the repo's layers** (`core/domain`, `infra`, `app/services`). | The spec suggested a top-level `skills/` package. Only skill *content* lives in `skills/`. |

### Status model

`READY`, `NEEDS_PERMISSION` (a requested capability isn't granted yet),
`DISABLED`, `NEEDS_REVIEW` (not yet enabled by the user), `UNAVAILABLE` (the
tools or Amadeus version are missing), `BLOCKED` (the content hash changed or
the scan verdict is dangerous) and `INVALID` (failed validation; never loaded).
Only `READY` skills appear in the catalog and can be selected.

### Precedence

builtin > vendored > organization > user > community. If two skills share a
name, the higher tier wins and the other is logged as shadowed. An installed
skill therefore can't replace `web-research`. The installer refuses such a name
before it stages anything.

### Runtime sequence (guided step)

1. `registry.resolve(names)` adds dependencies, checks for cycles, sorts by
   stage, and refuses to let a lower-trust skill depend on a skill that holds
   sensitive grants.
2. Missing grants stop the run with `permission_required`. The reply lists the
   `/skill grant` commands and buttons. Nothing has executed at this point.
3. `loader.render()` builds a `<skill_instructions name version trust>` block
   that is neutralised, fenced, budgeted and cached by (name, hash, budget).
4. **Act.** This runs only if the step has tools.

   `graph.ainvoke(task, skill_step={name, tools, block, expert,
   max_iterations, require_tools}, prior_results, thread_id=<session>:skill:<run>:<i>,
   untrusted_context=<taint so far>)`.

   - In the expert's plan and reflect nodes, the tool menu is the allowlist,
     and the skill block comes after the untrusted-data notice.
   - The tool node rejects any tool outside the allowlist before the
     executor sees it. The executor still applies the profile, confirmation
     and taint gate.
   - The "pick a tool" retry nudge is only used for skills that declare
     `require_tools: true`.
   - The step's answer is kept if the model wrote it and it passes the
     skill's output checks.
5. **Write.** This runs for instruction-only steps, and when the act phase
   produced nothing usable: an empty or placeholder answer such as "Task
   complete", the graph's joined raw tool output, or an answer that fails
   the checks.

   - One plain-text LLM call gets the skill block, the policy notice, the
     earlier step results and the tool observations (both fenced as
     `untrusted_data`), and the task inside `user_task`.
   - Small models handle tool selection fine in the JSON loop, but write
     poor long answers inside a JSON string. The live eval showed this,
     going from 4/9 to 9/9 on Qwen3-4B.
6. `validate_output` checks min/max characters, must-include and
   must-not-include, and whether the output reports failure. A failed
   check gets one rewrite with the failures named; after that the result is
   `validation_failed`.
7. The recorder logs the run and its steps. Text is redacted and only
   previews are kept.

## 3. Migration plan (as executed)

| Phase | Change | Compatibility |
|---|---|---|
| 1 | Domain types, manifest parser, scanner, state store | New modules only |
| 2 | Registry, matcher, loader, permissions | New modules only |
| 3 | Graph hooks: `active_skill`, `skill_tools`, `skill_block`, `skill_prior` state keys; supervisor skill branch; allowlist in the expert | With no `skill_step` the graph behaves exactly as before. The 47 existing graph tests passed unchanged |
| 4 | Runtime and recorder; DB table `skill_executions` (alembic `b7c8d9e0f1a2`) | Additive migration |
| 5 | `AmadeusService` tries skills first. If the engine raises, the request falls back to normal routing | `ENABLE_SKILLS=false` restores the old path |
| 6 | `/skill` commands, CommandRouter, Telegram handler and buttons | Also fixes `/research` being unreachable on Telegram |
| 7 | Installer with quarantine and approval | `SKILLS_ALLOW_INSTALL=false` disables it |
| 8 | 12 core skills, 3 vendored skills, catalog | Content only |

Rollback: set `ENABLE_SKILLS=false`. The DB table is unused when skills are
off, and the downgrade migration drops it.

## 4. Files

**New:**
- `src/core/domain/skills.py`
- `src/infra/skills/{manifest,scanner,state_store,installer}.py`
- `src/app/services/skills/{__init__,registry,discovery,loader,permissions,runtime,observability,commands}.py`
- `alembic/versions/2026_12_09_1200_add_skill_executions.py`
- `skills/**`
- `evals/skills_eval.py`
- `evals/datasets/skills_selection.yaml`
- `tests/skills/**`
- the docs in this folder
- `wiki/Skills.md`

**Modified:**
- `src/core/config.py` (the `SKILLS_*` settings)
- `src/core/prompt_safety.py` (fence name)
- `src/app/services/agent_graph/{state,orchestration,expert}.py`
- `src/app/services/agent_loop.py`
- `src/app/services/amadeus_service.py`
- `src/app/services/command_router.py`
- `src/transports/telegram_transport.py`
- `src/container.py`
- `src/infra/metrics.py`
- `src/infra/persistence/orm_models.py`
