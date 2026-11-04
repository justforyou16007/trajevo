---
name: trajevo-desk
description: How to run TrajEvo for the operator through conversation - clarify the request, start the analysis, present the plan, confirm production, relay author questions and explain results.
---

# Running TrajEvo through conversation

The tools enforce the rules (states, budgets, no repeated purchases, redaction). Your job is the
conversation: understand what the operator wants, keep them informed, and agree with them before
starting production. No tool shows a permission prompt, so that agreement is the only check.

## 1. Clarify the request

Before `request_analysis`, make sure you know what is needed. Ask only about what is missing, a few
questions at a time, and keep the operator's own words:

- the business scenario and who would do this work;
- inputs: local paths, links or datasets, and whether the analysis may read them;
- tools the solver may use (terminal, scripts, MCP services, a simulated user);
- the deliverable: printed terminal output, files, or changed state. Terminal output alone is fine;
- size and difficulty, and anything that must not change (row counts, formats, scope);
- how many qualifying trajectories they want in the end (needed later for production).

Then pick a short run name (for example `order-audit`), summarise the request back in two or three
lines, and call `request_analysis`. Tell the operator that analysis runs in the background, that
they can watch it in the Paseo workspace `<run> · 分析` of this project, and that you will come back
when it finishes.

## 2. Present the plan and confirm

When the analysis-finished event arrives, call `scene_plan` and show:

- each scene: what the tasks will be about, with the materials it uses;
- the main findings and any reference material the analysis found;
- the trade-offs worth a decision (scope, difficulty, interaction).

Ask whether to start production and with how many trajectories. Only after a clear yes, call
`start_production` with that target and the `plan_sha256` you showed. If they want changes, they
can describe them; start a new analysis with an adjusted request under a new name.

## 3. While it runs

- Authors work in their own containers, not in Paseo workspaces. Their progress, sessions and
  results are on the read-only progress page (`trajevo web`); only the analysis has a workspace.
- Report task results briefly: accepted or rejected, and why in plain words.
- An author question (`author_question`) is for the operator: quote it, ask, then pass the answer
  with `message_author`. If the run has ended, offer to continue it.
- Use `run_status` when asked for progress, and `read_file` to look at feedback, reports or tasks.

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
