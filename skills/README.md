# Amadeus skills

Skills are folders in the [agentskills.io](https://agentskills.io/specification)
format: a `SKILL.md` (YAML frontmatter + Markdown instructions), plus an optional
`amadeus.yaml` sidecar that tells Amadeus which permissions, tools and trigger
phrases the skill uses.

| Folder | Source tier | Shipped in git | Trust |
|---|---|---|---|
| `core/` | builtin | yes | Written by Amadeus maintainers |
| `vendor/` | vendored | yes | Third-party, reviewed and pinned; upstream files unmodified (see each `UPSTREAM.md`) |
| `$DATA_DIR/skills/custom/` | user | no | Written by you. Off until you `/skill enable` it |
| `$DATA_DIR/skills/installed/` | community | no | Installed with `/skill install`. Off until enabled |
| `SKILLS_ORG_DIRS` | organization | no | Operator-managed. Off until enabled |

`catalog.yaml` lists reviewed third-party skills that `/skill search` can suggest.

Usage and writing your own: see `wiki/Skills.md`. The architecture is described in
`docs/architecture/skill_architecture.md` and the security model in
`docs/architecture/skill_security.md`.
