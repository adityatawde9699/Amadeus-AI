# Provenance

- Upstream: https://github.com/K-Dense-AI/scientific-agent-skills/tree/06ce43d059369d7e1d7c3dad9f9df57c120f9368/skills/scientific-critical-thinking
- Author: K-Dense Inc.
- License: MIT (full text: `LICENSE.md`, copied unmodified from upstream)
- Pinned commit: `06ce43d059369d7e1d7c3dad9f9df57c120f9368` (fetched 2026-12-09)

Upstream files are included **unmodified**. Amadeus-specific behaviour
(permissions, tools, triggers, which sections fit the prompt budget) lives only
in `amadeus.yaml`, which was written for Amadeus.

Included references (unmodified): `common_biases.md`, `evidence_hierarchy.md`,
`logical_fallacies.md`, `statistical_pitfalls.md`. Not vendored: the other four
reference files (to keep the skill small). The upstream SKILL.md mentions an
optional figure-generation skill needing `OPENROUTER_API_KEY`; that skill is not
included and Amadeus never calls it.
