# Skills

A **skill** is a folder of instructions that teaches Amadeus a procedure, such
as researching with citations, reviewing code or triaging an inbox. Amadeus
uses the open [agentskills.io](https://agentskills.io/specification) format, so
skills written for other agents can be installed too, after review.

## Using skills

Skills activate in two ways:

- **Automatically**, when your message contains one of a built-in or vendored
  skill's trigger phrases or, failing that, when a small local classifier
  (MiniLM, the same model the intent router uses) is confident your request
  means what one skill does ("dig into e-scooter rules and back it up with
  links" → web-research). When the classifier is only fairly sure, one short
  call to your model confirms the choice first (`SKILLS_LLM_CONFIRM`). On
  held-out phrasings this picks the right skill for 72% of skill requests; the
  rest go to normal routing, and naming the skill always works. For example, *"Research the latest developments in
  robotics and prepare a report"* runs `web-research`, then `report-writing`.
  Everyday requests ("open chrome", "what's the weather") never start a skill.
- **By name**, for example *"use the code-review skill on src/app"*, or
  `/skill run code-review src/app`.

When a skill needs a permission it doesn't have, Amadeus asks for it and runs
nothing.

## Commands (Telegram, API and CLI)

| Command | What it does |
|---|---|
| `/skill list` | All skills with their status (🟢 ready, 🟡 needs permission, ⚪ disabled, 🔵 needs review, ⚫ unavailable, 🔴 blocked) |
| `/skill info <name>` | Description, source, capabilities (granted ✅ / not ⬜), tools, problems |
| `/skill search <words>` | Installed skills plus reviewed suggestions from `skills/catalog.yaml` (offline) |
| `/skill enable <name>` / `disable <name>` | Turn a skill on or off. Enabling a user or community skill shows what it will get and asks you to confirm |
| `/skill grant <name> <capability>` / `revoke …` | Sensitive capabilities need a `system_full` session and a confirmation |
| `/skill run <name>[,<name2>] <task>` | Run skills explicitly. The steps are ordered by stage |
| `/skill install <owner/repo[/path][@ref]>` | Fetch, scan and show a security report. Nothing is installed until you approve |
| `/skill approve <id> [force]` / `reject <id>` | Finish or cancel a pending install. `force` is needed for caution or non-permissive-license reports |
| `/skill update <name>` | Fetch the source again and show a new report if it changed |
| `/skill remove <name>` | Uninstall a community skill (asks you to confirm) |
| `/skill history`, `/skill status`, `/skill reload` | Recent runs, runs in progress, rescan skill folders |

On Telegram, confirmations are buttons. Each button works once, expires after
10 minutes, and only works in the chat it was sent to.

## Shipped skills

**Core:**
- web-research
- academic-research
- fact-checking
- report-writing
- document-analysis
- summarization
- task-planning
- email-triage (needs `email.read` and email credentials)
- code-review
- data-analysis (`code.execute` for calculations)
- system-diagnostics (a deterministic workflow that needs no LLM)
- linux-troubleshooting (manual only; needs `shell.execute`)

**Vendored (MIT):**
- systematic-debugging
- test-driven-development
- scientific-critical-thinking

See each skill's `UPSTREAM.md`.

## Writing your own

Put a folder in `$DATA_DIR/skills/custom/<name>/`:

```markdown
<!-- SKILL.md -->
---
name: meeting-notes
description: Turns a raw meeting transcript into decisions, owners and deadlines. Use for meeting notes.
license: MIT
---
# Meeting notes
1. List decisions. 2. List action items as "owner — task — due". 3. Flag open questions.
```

```yaml
# amadeus.yaml (optional; without it the skill is instruction-only, with no tools)
version: 1.0.0
stage: produce              # gather | analyze | produce | general
triggers: [meeting notes from]   # phrases (6+ characters) that auto-activate it
keywords: [meeting, transcript, action]
capabilities: [tasks.write]       # what it may do; see below
tools: [add_task]                 # which registered tools it may call
max_iterations: 3
require_tools: false       # true: the model must call a tool before answering
examples:                   # natural requests, for meaning-based matching
  - turn this meeting transcript into decisions and owners
  - who agreed to do what in this call
validation: {min_chars: 80, must_include: ["—"]}
prompt_sections: [Meeting notes]  # sections to keep when trimming to budget
```

Then run `/skill reload` and `/skill enable meeting-notes`. User skills don't
auto-activate from triggers until you enable them. If a file changes after you
enable the skill, it is blocked until you enable it again.

**Capabilities:**
- Non-sensitive: `web.search`, `web.fetch`, `filesystem.read`,
  `system.monitor`, `tasks.read`, `tasks.write`, `memory.read`,
  `memory.write`, `compute.math`, `time.read`.
- Sensitive (granted only by you): `filesystem.write`, `filesystem.delete`,
  `code.execute`, `shell.execute`, `system.control`, `schedule.write`,
  `email.read`, `email.send`, `plugins.manage`, `external.call`.

**Workflow skills** (`mode: workflow`) list tool steps instead of relying on
the model:

```yaml
mode: workflow
tools: [get_full_system_report, get_disk_usage]
capabilities: [system.monitor]
workflow:
  - {id: report, tool: get_full_system_report}
  - {id: disk, tool: get_disk_usage, args: {path: "/"}, optional: true}
output_template: "{steps.report.output}\n\nDisk: {steps.disk.output}"
```

Arguments can use `{input}`, `{prior}` and `{steps.<id>.output}`.

## Configuration

See [Configuration Reference](Configuration-Reference.md#skills). Set
`ENABLE_SKILLS=false` to turn the whole feature off.
