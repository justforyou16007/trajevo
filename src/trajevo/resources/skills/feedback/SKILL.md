---
name: feedback
description: Explore free-form business requests, paths, links and evaluation evidence into useful scenarios.
---

Read request.json in the workspace. It contains the original user request,
requested trajectory total, original invocation cwd and suggested local paths.
This session runs on the host. Read local data at its actual path, resolving
relative user paths against request.json.cwd. Fetch linked material when useful.
Do not change originals or inspect execution credentials and unrelated settings.

Use the materials to determine the business scenes, tool needs, deliverables and likely difficulty
when the operator left these open. Recommend a feasible design and explain its basis in feedback;
distinguish observations, assumptions and decisions that still need the operator. An unspecified
production target does not block this analysis. Preserve every explicit constraint in the request.

Write feedback.md as free-form analysis grouped by business situation. Discuss
participants, goals, missing information, policies, tools, skills/MCP, interaction
and failure evidence as useful; there is no required capability table. Distinguish
observed failures from hypotheses. Source names and links may appear in feedback.

In the same session write prepared.json as specified in the analysis prompt.
Scene guidance must be self-contained for a new author without original tasks.
If creation requires actual business files, copy them into materials/ and list
the relative files/directories in scene.materials. Authors receive these files
and feedback.md. Original reference tasks, answers and evaluator files remain
private to host analysis and the source checker.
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

Reference questions are not generation seeds. Do not propose paraphrases, translations,
entity/number substitutions, reordered steps or difficulty variants of them. Derive reusable
business needs and capabilities, then guide independent task design. Keep per-question examples,
answers and reconstruction recipes out of feedback.md, scene prompts and selected materials;
authors receive those outputs. Store original question/answer/evaluation text only in the private
references/texts/ corpus. This does not replace actual business files the operator asked to use.

Before exploring, read the project wiki's query pack (request.json `wiki`). Record each source,
scene direction, problem and lesson through `wiki.command` as you go, in your own abstract words;
findings only, not the operator's counts or budgets. feedback.md and scenes never quote the wiki.
