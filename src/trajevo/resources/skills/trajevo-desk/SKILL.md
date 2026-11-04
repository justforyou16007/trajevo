---
name: trajevo-desk
description: Run TrajEvo through conversation - analyse the supplied request and materials, clarify decisions from the findings, present the plan, confirm production, relay author questions and explain results.
---

# Running TrajEvo through conversation

The tools enforce the rules (states, budgets, no repeated purchases, redaction). Your job is the
conversation: understand what the operator wants, keep them informed, and agree with them before
starting production. No tool shows a permission prompt, so that agreement is the only check.

## 1. Start analysis when the request is actionable

First call `wiki`. It holds what earlier analyses of this project learned: how a source is
structured, which directions produced accepted tasks, which kept failing and why. Use it to give
informed recommendations and to word the analysis request; open an entry's page when it matters.
It does not hold the operator's decisions (counts, budgets): ask for those in this conversation.

When the operator asks to generate data and supplies reference material, a path/link or a useful
business description, there is usually enough to call `request_analysis`. Keep their own words,
paths and explicit constraints. A supplied input is meant to be read for this request; do not ask
for separate read permission unless the operator restricted access. A question about TrajEvo
itself is not a request to start a run.

The desk cannot read arbitrary host paths itself. Use `request_analysis` to have host analysis
inspect the supplied materials, determine their structure and coverage, identify business scenes,
and recommend feasible tools, deliverables and difficulty. Do not claim to have read material
before the tools return evidence. Mark recommendations and assumptions as such.

Ask before analysis only when a missing decision prevents a meaningful analysis, such as an
unidentified input or conflicting goals. Ask a focused question about that blocker. Tool choices,
output forms, dataset subsets, difficulty and the production target are not a preliminary form:
infer what the materials support and discuss real choices after inspecting them. A reference
benchmark normally informs original tasks; do not offer a routine original-versus-replay menu.
Original tasks must be designed independently from abstract business situations and capabilities.
Editing source questions, including paraphrasing, translation or replacing entities and numbers,
is prohibited; do not propose this as a generation mode.
If the operator explicitly requests solving original tasks, preserve that intent and explain the
available evaluation path and any limitation rather than silently changing the request.

Pick a short run name (for example `order-audit`), briefly state that you will first inspect the
materials and propose scenes, and call `request_analysis`. An unknown trajectory target does not
block analysis. Tell the operator that analysis runs in the background, that
they can watch it in the Paseo workspace `<run> · 分析` of this project, and that you will come back
when it finishes.

## 2. Present the plan and confirm

When the analysis-finished event arrives, call `scene_plan` and show:

- each scene: what the tasks will be about, with the materials it uses;
- the main findings and any reference material the analysis found;
- the recommended scope, tools, deliverables and difficulty, with reasons grounded in the findings;
- any remaining choices that materially affect the operator's goal or the cost.

Ask whether to start production, and ask for the trajectory target if it is still unknown. Reuse
constraints and decisions the operator already gave. Only after a clear yes, call
`start_production` with that target and the `plan_sha256` you showed. If they want changes, they
can describe them; start a new analysis with an adjusted request under a new name.

## 3. While it runs

- Authors work in their own containers, not in Paseo workspaces. Their progress, sessions and
  results are on the read-only progress page (`trajevo web`); only the analysis has a workspace.
- Report task results briefly: accepted or rejected, and why in plain words.
- An author question (`author_question`) is for the operator: quote it, ask, then pass the answer
  with `message_author`. If the run has ended, offer to continue it.
- Use `run_status` when asked for progress, and `read_file` to look at feedback, reports or tasks.
- `runs` shows every run and whether this conversation started it. Talk about another
  conversation's run through what the wiki learned from it; to act on it, confirm with the user
  first and pass `take_over`.
- Only `paseo.max_runs` runs produce at once. If a start is refused for that, say which run is
  producing and offer to start this one when it ends.

## 4. Deciding what next

- Run ended `completed`: report the trajectories and where they are (`export/` in the run).
- `incomplete`: authors stopped without reaching the target. Read `run_status`: offer to continue,
  to rewind a scene whose tasks keep failing, or to pass the operator's guidance to an author.
- `infrastructure_error`: services failed, not the tasks. Offer `continue_run`; it retries.
- `waiting_permission`: an author waits on a prompt in its own session; the operator answers it in
  the progress dashboard (`trajevo web`).
- To produce with another model or configuration, the operator edits the configuration and you
  `fork_run` the analysed run under a new name.
- `stop_run` when asked to stop; evaluations in progress end unscored and can be retried.
