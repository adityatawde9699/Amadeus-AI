# Provenance

- Upstream: https://github.com/obra/superpowers/tree/22f0b463e7a5e579904dd6211a520321035526f7/skills/systematic-debugging
- Author: Jesse Vincent (obra) and contributors
- License: MIT (full text: `LICENSE`, copied unmodified from upstream)
- Pinned commit: `22f0b463e7a5e579904dd6211a520321035526f7` (fetched 2026-12-09)

Upstream files are included **unmodified**. Amadeus-specific behaviour
(permissions, tools, triggers, which sections fit the prompt budget) lives only
in `amadeus.yaml`, which was written for Amadeus.

Not vendored: `find-polluter.sh` and `condition-based-waiting-example.ts`
(executable helpers for other agents; Amadeus does not run skill shell scripts).
Supporting `.md` files remain at the skill root as upstream ships them; they are
not loaded into prompts (Amadeus only exposes `references/` and `assets/`).
