# Agent Skills Ecosystem — Research Notes

Date: 2026-12-09. Repository metadata (license, last push) was read from the
GitHub API on that date; file layouts were read from each repository's git tree.
Popularity (stars) is recorded only as context — it is not evidence of quality
or safety.

## 1. Repositories examined

| Repository | License (repo level) | Last push | What it is |
|---|---|---|---|
| [agentskills/agentskills](https://github.com/agentskills/agentskills) (agentskills.io) | Apache-2.0 | 2026-11-04 | The open `SKILL.md` specification + `skills-ref` reference validator |
| [anthropics/skills](https://github.com/anthropics/skills) | none at root; **per-skill** `LICENSE.txt` | 2026-12-04 | 20 skills; document skills (docx/pdf/pptx/xlsx) are source-available, not open source |
| [openai/skills](https://github.com/openai/skills) | none at root; per-skill `LICENSE.txt` | 2026-10-28 | 44 skills under `skills/.curated`, heavy `references/` trees |
| [vercel-labs/agent-skills](https://github.com/vercel-labs/agent-skills) | none at root | 2026-11-20 | 9 React/Vercel skills |
| [github/awesome-copilot](https://github.com/github/awesome-copilot) | MIT | 2026-12-08 | Curated prompts/instructions/skills for Copilot |
| [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) | MIT (GitHub reports NOASSERTION; file is MIT) | 2026-12-08 | Agent framework with skills hub, lock file, static scanner (`tools/skills_guard.py`) |
| [openclaw/openclaw](https://github.com/openclaw/openclaw) | MIT | 2026-12-08 | Gateway agent; multi-root skill precedence, requirement gating, ClawHub registry |
| [obra/superpowers](https://github.com/obra/superpowers) | MIT | 2026-12-08 | 15 software-process skills (debugging, TDD, planning, verification) |
| [mattpocock/skills](https://github.com/mattpocock/skills) | MIT | 2026-12-08 | 40 engineering skills |
| [VoltAgent/awesome-agent-skills](https://github.com/VoltAgent/awesome-agent-skills) | MIT | 2026-12-07 | Link list only |
| [trailofbits/skills](https://github.com/trailofbits/skills) | **CC-BY-SA-4.0** | 2026-12-02 | 99 security-audit skills packaged as Claude plugins |
| [huggingface/skills](https://github.com/huggingface/skills) | Apache-2.0 | 2026-12-07 | 18 HF Hub / training skills |
| [nextlevelbuilder/ui-ux-pro-max-skill](https://github.com/nextlevelbuilder/ui-ux-pro-max-skill) | MIT | 2026-12-08 | One large UI design skill with data files and scripts |
| [K-Dense-AI/scientific-agent-skills](https://github.com/K-Dense-AI/scientific-agent-skills) | MIT | 2026-12-07 | 177 scientific skills; CI validates against the spec |
| [anthropics/claude-code](https://github.com/anthropics/claude-code) | none (proprietary) | 2026-12-08 | Reference client behaviour (progressive disclosure, `allowed-tools`) |

## 2. The format everybody converged on

All the skill collections above use the agentskills.io format:

```
skill-name/
├── SKILL.md        # YAML frontmatter + Markdown body (required)
├── scripts/        # optional executable code
├── references/     # optional docs, loaded on demand
└── assets/         # optional templates/data
```

Frontmatter (spec): `name` (≤64, `[a-z0-9-]`, no leading/trailing/double
hyphen, **must equal the directory name**), `description` (≤1024, says what and
*when*), optional `license`, `compatibility` (≤500), `metadata` (string→string
map), `allowed-tools` (experimental, space separated).

Progressive disclosure is the core idea: ~100 tokens of metadata per skill at
startup, the body (<5k tokens recommended, <500 lines) on activation,
`references/` files only when needed.

Observed deviations in the wild (a parser must tolerate them):

* K-Dense skills nest maps inside `metadata` (`metadata.openclaw.primaryEnv`),
  which the spec forbids.
* `license: MIT license`, `license: Proprietary. LICENSE.txt has complete terms`
  — free text, not SPDX.
* `allowed-tools` names client-specific tools (`Bash(git:*) Read Write`) that do
  not exist in Amadeus.
* Hermes groups skills in category folders with a `DESCRIPTION.md`; OpenClaw
  finds `SKILL.md` up to 6 levels deep.

## 3. What each implementation does well

**agentskills.io spec.** Small, unambiguous, easy to validate. The `skills-ref`
validator states it is "for demonstration purposes only … not meant to be used in
production", so Amadeus implements its own validator against the spec text
rather than depending on it.

**anthropics/skills, openai/skills.** Good examples of progressive disclosure
(short body, deep `references/`). Licensing is per skill: always read the
skill's own `LICENSE.txt`; the repo root is not authoritative.

**Hermes Agent.**
* Trust tiers × scan verdict install matrix (`builtin` / `trusted` /
  `community` / `agent-created` × `safe` / `caution` / `dangerous`).
* A lock file recording source and content hash.
* A large regex scanner covering exfiltration, prompt injection, destructive
  commands, persistence and hidden HTML. Its own header lists known gaps
  (dynamic write destinations).

**OpenClaw.**
* Explicit multi-root precedence with collision reporting; invalid skills are
  skipped while valid siblings still load.
* Load-time gating on environment requirements (binaries, env vars).
* Its public registry (ClawHub) is also the clearest cautionary tale (below).

**obra/superpowers, mattpocock/skills.** High-quality, instruction-only process
skills (no scripts), which makes them easy to review and safe to reuse. They are
written for coding agents with shell and editor tools. Several assume
sub-agents ("spin up a background agent"), which Amadeus does not have.

**K-Dense scientific skills.** Broad coverage. CI validates the spec. Most skills
depend on Python packages, network APIs and sometimes paid keys
(`OPENROUTER_API_KEY`). Only the reasoning-only ones suit an offline-first agent.

**trailofbits/skills.** High-quality security skills, but **CC-BY-SA-4.0**: an
adapted copy must be shared under the same license, so it does not fit an
Apache-2.0 repository without license fragmentation. Not vendored.

## 4. Security findings that shaped the design

* Snyk's *ToxicSkills* audit (Feb 2026) reported 13.4% of 3,984 ClawHub /
  skills.sh skills with at least one critical issue (malware, prompt injection,
  exposed secrets). The ClawHavoc campaign shipped malicious skills in a short
  window in January 2026. Academic measurements report different rates
  depending on the definition of "malicious".
* The same report found prompt-injection *detection* flagged almost nothing in
  popular skills while catching most confirmed-malicious ones only in hindsight.
* Trail of Bits ("The sorry state of skill distribution", June 2026) reported
  bypassing ClawHub's detector, Cisco's skill scanner and every scanner
  integrated into skills.sh.

**Conclusion.** Static scanning, whether regex or LLM-based, is a speed bump,
not a boundary. Amadeus therefore:

1. treats the scanner as **advisory**: it feeds the install report and blocks
   only clear-cut cases;
2. enforces security **structurally**. A skill can only reach tools that are
   (a) declared, (b) mapped to capabilities the *user* granted, (c) allowed by
   the session's permission profile, and (d) confirmed by a human when the tool
   or the taint gate requires it. Points (c) and (d) are the existing
   `ToolPolicyEngine` / `ToolExecutor`, unchanged;
3. never executes downloaded files at install time, and only runs skill scripts
   through the existing sandboxed `execute_python_script` tool (SYSTEM_FULL +
   confirmation).

Sources: [Snyk ToxicSkills](https://snyk.io/blog/toxicskills-malicious-ai-agent-skills-clawhub/),
[Trail of Bits](https://blog.trailofbits.com/2026/06/03/the-sorry-state-of-skill-distribution/),
[OWASP Agentic Skills Top 10 draft](https://owasp.org/www-project-agentic-skills-top-10/docs/OWASP-Agentic-Skills-Top10-v0.5.pdf),
[arXiv 2605.28588](https://arxiv.org/html/2605.28588).

## 5. Patterns adopted

| Pattern | Source | How Amadeus uses it |
|---|---|---|
| `SKILL.md` + frontmatter, directory layout | agentskills.io | Native format; vendored skills keep their upstream file byte-for-byte |
| Progressive disclosure | spec, Anthropic | Catalog (name/description/triggers) → body on activation → `references/` on demand, with char budgets sized for a 4k-context local model |
| Separate client-specific metadata | OpenClaw (`metadata.openclaw`) | Amadeus extensions live in a sidecar `amadeus.yaml`, so upstream files are never edited |
| Trust tier × verdict install matrix | Hermes | `builtin`, `vendored`, `organization`, `user`, `community` tiers |
| Lock file with source + commit + hash | Hermes | `data/skills/skills.lock.json`, also holds the user's permission grants |
| Multi-root precedence, skip-invalid | OpenClaw | Five roots. **Built-ins win collisions** (the reverse of OpenClaw), so an installed skill cannot shadow a core skill |
| Threat categories for scanning | Hermes `skills_guard` | Re-implemented compactly; advisory only |

## 6. Patterns rejected for Amadeus

| Pattern | Why not |
|---|---|
| Honouring `allowed-tools` as pre-approval | It is self-asserted by the skill. In Amadeus it is informational; only user grants matter |
| Auto-running `scripts/` / install hooks / `npm install` | Arbitrary code execution on install |
| Public registry with one-click install | The 2026 incidents above. Installation needs a pinned git source, a security report and explicit approval |
| Embedding search for skill selection | ~15 skills need no vector DB. Lexical scoring with explicit trigger phrases is deterministic, testable and free on a 4 GB host |
| Sub-agent fan-out per skill | Amadeus already has a sequential orchestrator. Skills become orchestrated steps instead |
| Workspace skills overriding bundled ones | Shadowing attack: an installed `code-review` replacing the core one |
| Depending on `skills-ref` | Explicitly not production quality |

## 7. Gaps in Amadeus before this work

1. No unit of reusable *procedure*: the only extension points were tools
   (`plugins/`, MCP) and the 12 hard-coded expert profiles.
2. Experts are routed by tool category. Nothing could carry a "how to do X well"
   method, such as a debugging discipline or a literature-review protocol.
3. The plugin loader imports arbitrary Python (correctly disabled by default).
   There was no safe, data-only extension path.
4. Orchestrated steps could not see earlier steps' results, so chaining
   research → analysis → report lost intermediate output.
5. Telegram's message filter excluded `/commands`, so even the existing
   `/research` prefix never reached the `CommandRouter`.

## 8. Decisions

* Implement the agentskills.io format natively; tolerate the deviations listed
  in §2 with warnings.
* Amadeus-specific fields (permissions, tools, triggers, dependencies, version,
  deterministic workflow, output validation, prompt sections) go in an optional
  `amadeus.yaml` sidecar.
* Skills **compose with**, not replace, the LangGraph graph. A skill activation
  becomes orchestrated `plan_steps` carrying a `skill` key, and the expert nodes
  get a skill-scoped tool list and fenced instruction block. There is no second
  tool registry and no second agent loop.
* Selection is lexical and LLM-free. Explicit invocation always works.
  Automatic activation needs a trigger-phrase hit above a score threshold.
* Permissions are a capability vocabulary (`web.search`, `filesystem.write`,
  `email.send`, …) mapped onto existing tools. Grants are stored outside the
  skill directory and change only through user commands.
* Vendor a small, reviewed set of MIT/Apache instruction-only skills at pinned
  commits. Write original skills where no compatible one exists.
