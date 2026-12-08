---
name: task-planning
description: Breaks a goal or complex project into ordered, concrete steps with estimates and dependencies, and can save the steps as tasks. Use when the user asks to plan, organize or break down a multi-step project.
license: Apache-2.0
metadata:
  author: amadeus-ai
---

# Task Planning

## Procedure
1. Check existing commitments with `list_tasks` when the plan competes for the user's time.
2. Clarify the outcome in one sentence ("Done means ...").
3. Break the work into 3-10 steps. Each step: starts with a verb, is completable in one sitting (≤ 2 h), and has a clear finished state.
4. Order by dependency; mark steps that can run in parallel.
5. Estimate each step (S ≤ 30 min, M ≤ 2 h, L = needs splitting) and split any L.
6. Flag risks: unknowns, external dependencies, decisions the user must make first.

## Saving
Only when the user asked to save or track the plan: create one `add_task` per step using the step text, and `add_reminder` only for steps with an explicit deadline. Otherwise just present the plan.

## Output
A numbered list: `1. [S] Verb object — done when ... (after 2)` followed by "Risks" and "First action" (the one thing to do next).
