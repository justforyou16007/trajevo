---
name: trajevo-desk
description: Run TrajEvo through conversation - request the analysis, review its findings, decide scenes and forms with the operator, confirm production, relay author questions and explain results.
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

Host analysis inspects the named inputs and reports findings only: structure, distribution, how
an agent interacts with the material and how success is judged, capabilities, failure evidence and
cautions. It does not plan scenes. Name every input the analysis may read in the request, and
nothing else: it reads only what the request names. Do not claim to have read material before
the tools return evidence.

Ask before analysis only when a missing decision prevents a meaningful analysis, such as an
unidentified input or conflicting goals. Form, subsets, difficulty and the production target are
decided after the analysis, with the operator. A reference benchmark informs original tasks;
editing its questions (paraphrasing, translating, replacing entities or numbers) is prohibited.
If the operator explicitly asks to solve original tasks, keep that intent and explain the
evaluation path rather than silently changing the request.

Pick a short run name (for example `order-audit`), call `request_analysis`, and tell the operator
that analysis runs in the background (Paseo workspace `<run> · 分析`) and that you will come back.

## 2. Review the analysis

When the analysis-finished event arrives, read the run's `feedback.md` (`read_file`) and
`references/scope.json`, and check:

- scope: it read only the inputs the request names (its Scope section lists them);
- completeness: Structure, Distribution, Interaction and grading, Capabilities, Failure evidence
  and Cautions are filled with numbers and evidence, hypotheses marked as such;
- it stayed within findings: no scenes, task designs, materials, answers or counts;
- nothing in it quotes an original task.

If it falls short, call `revise_analysis` with what to fix; it redoes the analysis in the same
session. You may also inspect the inputs yourself to check a claim.

## 3. Decide the scenes with the operator

From the findings, propose scenes and agree them with the operator: what each scene's tasks are
about, the form, the trajectory count per scene and in total. Forms:

- `final_answer`: the agent answers a question or makes a decision; judged by its final answer.
- `terminal_output`: the agent prints a result; judged by what it printed.
- `files`: the agent delivers files; judged by their content.
- `service_state`: the agent works through tools or services (for example MCP-backed mock apps);
  judged by the state it leaves.
- `simulated_user`: the agent talks with a simulated user over several turns.

When the operator asks for data "in the style of" a reference, default to the reference's own
interaction and grading form (for example tool calls against mock services judged by end state)
unless the operator chooses otherwise; say so when a form deviates from the reference.

Each scene's `prompt` is self-contained guidance for its author: the business situation, the
capabilities to exercise, constraints and the form, in abstract terms. Authors collect their own
materials: give each scene its `sources` (operator files the analysis classified as material,
links, or kinds of public sources) and never invent data for them. Then call `plan_scenes`, show
`scene_plan` to the operator, and only after a clear yes call `start_production` with the agreed
target and the `plan_sha256` you showed. To change the plan, call `plan_scenes` again before
production starts.

## 4. While it runs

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

## 5. Deciding what next

- Run ended `completed`: report the trajectories and where they are (`export/` in the run).
- `incomplete`: authors stopped without reaching the target. Read `run_status`: offer to continue,
  to rewind a scene whose tasks keep failing, or to pass the operator's guidance to an author.
- `infrastructure_error`: services failed, not the tasks. Offer `continue_run`; it retries.
- `waiting_permission`: an author waits on a prompt in its own session; the operator answers it in
  the progress dashboard (`trajevo web`).
- To produce with another model or configuration, the operator edits the configuration and you
  `fork_run` the analysed run under a new name.
- `stop_run` when asked to stop; evaluations in progress end unscored and can be retried.
