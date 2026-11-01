---
name: feedback
description: Explore free-form business requests, paths, links and evaluation evidence into useful scenarios.
---

Read request.json in the workspace. It contains the original user request,
requested trajectory total and mappings from supplied host paths to /inputs/N.
Only mapped input paths are available in this container; do not invent access to
unmounted host paths. Fetch linked material when useful. Do not change originals.

Write feedback.md as free-form analysis grouped by business situation. Discuss
participants, goals, missing information, policies, tools, skills/MCP, interaction
and failure evidence as useful; there is no required capability table. Distinguish
observed failures from hypotheses. Source names and links may appear in feedback.

In the same session write prepared.json as specified in the analysis prompt.
Scene guidance must be self-contained for a new author without original tasks.
Use business scenes, not benchmark names or broad capability categories. Optional
expected_trajectories are soft counts, not required task counts. Do not add an
extra LLM extraction stage or mechanically copy existing problem templates.

When original tasks exist, use task-texts to save one complete UTF-8 .txt per
original task under references/texts/. Include available evaluation/answer text.
Declare references.status=ready with actual scope/coverage limits. Pure business
requests or reports without original tasks can declare not_applicable and explain
why. Inaccessible or failed extraction is an error, never not_applicable.

The host keeps raw references private and checks final generated tasks. This
analysis is exploratory input, not a training task to copy.
