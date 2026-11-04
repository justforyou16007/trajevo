---
name: task-audit
description: Audit a Harbor task for grading loopholes, rejection of valid solutions, underspecified requirements, and exposed private state. Use when authoring a task with nontrivial checks or revising one whose evaluation suggests a mismatch between the requested work and its grade.
---

# Audit the task's acceptance criteria

Work from `/workspace/request.json`, `feedback.md`, the task's instructions, reference
solution and verifier, and any host report and solver transcript for this revision.
Choose checks that address the task's actual risks. Preserve the operator's scope,
deliverable, formats and constraints; a lower row count or easier requirement is a
different task, not a repair to a checker.

The host owns Docker, paid evaluation, immutable revisions and reported outcomes.
Use `author-task` for packaging and submission, `rewardkit` for grading recipes, and
`mcp-template` when the task exposes tools. This skill supplies an audit method;
it does not create an independent reviewer or certify that a task is safe.

## Check the design's origin

Reference benchmark questions must not be used as seeds for generated tasks. Renaming entities,
changing numbers, translating/paraphrasing instructions, reordering steps or varying difficulty
does not make such a task independent. If the available design history shows this derivation,
discard that candidate and design from abstract business needs and capabilities. Do not tune its
wording to evade source checks. Inspect handed-over guidance for original examples or one-to-one
reconstruction recipes and report contamination through the existing blocked mechanism.

The host's original-task corpus remains private; do not fetch it to perform this audit. Distinguish
what you can establish from the available evidence from what you cannot check. Lexical source
checks alone do not establish semantic independence. Revisions of independently authored tasks
and use of the operator's actual business inputs remain part of the normal author workflow.

## Connect requirements to evidence

For each important requirement, identify what the solver can learn from public
instructions and inputs, what result or state demonstrates completion, and what
the verifier actually observes. Look for requirements that have no check, checks
with no stated requirement, and artifacts or service state that never reach the
separate verifier.

Derive expected results from the business inputs and rules. Where a shared mistake
is plausible, use an independent calculation or a small hand-checked case rather
than copying the reference solution's implementation into the checker. An oracle
pass and nop failure alone cannot detect a bug shared by the oracle and verifier.

If the request is ambiguous, distinguish a genuinely missing requirement from a
choice the solver is allowed to make. Clarify the instructions from available
evidence, or use the existing blocked/question mechanism if an operator decision
is needed. Keep legitimate solution choices available.

## Probe both directions

Select useful cases; this is not a mandatory checklist for every task.

- **Wrong work that might pass:** a missing or empty answer; the right schema with
  wrong values; plausible but incorrect totals; omitted or duplicated entities;
  only the easy subset completed; fabricated evidence; a claimed tool operation
  without the required state change. Test the failure that matters to this task.
- **Valid work that might fail:** another correct algorithm, an allowed ordering,
  harmless formatting variation, or a different result satisfying the stated
  constraints. Compare semantic results unless exact representation is required.
- **Stateful tools:** verify the actual resulting state and business invariants,
  not just a successful tool response or the solver's assertion. Check how that
  state is exported to the verifier. For example, a transfer can return success
  while leaving one side of an inventory ledger unchanged.
- **Terminal or rubric answers:** check that the evidence is the solver's actual
  output rather than instruction examples, printed code or repeated task text.
  Use the terminal-output recipe in `author-task`. A fluent explanation without
  the requested supporting facts should not satisfy a semantic rubric.
- **Private information:** inspect what the solver's image, mounts, MCP responses
  and collected artifacts expose. Tests, answers, reference solutions, private
  personas and hidden tool state belong on the private side of the Harbor task.
  Use separate Compose services for private MCP state; a skill instruction does
  not hide a file or restrict a tool.

Run focused local checks where the author environment supports them. Pure checker
logic can be exercised against scratch fixtures without launching a solver. Keep
audit fixtures and expected answers out of solver-visible materials. Do not fake
missing services or artifacts and describe that as an end-to-end validation.
Record an unexecuted probe as a hypothesis. Host submission is the way to obtain
real Harbor evidence; do not build another runner or launch paid trials yourself.

## Revise from the observed failure

Read the full report and the relevant verifier output or solver transcript before
changing the task:

- An oracle failure can reveal a broken reference, inconsistent instructions,
  missing artifacts or a checker rejecting valid work; identify which happened.
- A nop pass means the strict completion check can be satisfied without the
  requested work. Inspect initial state, evidence selection and acceptance logic.
- A solver failure can be a genuine capability gap. Repair demonstrated ambiguity
  or grading defects; preserve requirements and avoid tailoring tests to a single
  rollout. A passing solver is evidence for that attempt, not proof of coverage.
- An infrastructure or judge error is unscored. Use the host diagnostics and the
  existing recovery mechanism; do not weaken a valid task to make it look passed.

After a fix, rerun the local probes affected by it and check that the intended
valid result still passes. Submit the revised task through `trajevo-task` when
real evaluation is needed, then continue useful work or end the turn while the
host evaluates it. The host controls budgets and retries; an audit does not
authorize repeated purchases or a new difficulty window.

Keep concise findings through `trajevo-notes`: the requirement, concrete
counterexample, expected versus observed behavior, evidence path, and any remaining
uncertainty. Use `--source other` for your own probes and `--source solver` for
observations from a solver transcript. Notes record your diagnosis; scores,
revision outcomes and acceptance facts continue to come from the host.
