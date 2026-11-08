
# Audit the task's acceptance criteria

Work from assignment.md, the task's instructions, reference
solution and verifier, and any host report and solver transcript for this revision.
Choose checks that address the task's actual risks. Preserve the operator's scope,
deliverable, formats and constraints; a lower row count or easier requirement is a
different task, not a repair to a checker.

The host owns Docker, paid evaluation, immutable revisions and reported outcomes.
Use SKILL.md for packaging and submission, rewardkit.md for grading recipes, and the
harness-task skill's server template when the task exposes tools. This skill supplies an audit method;
it does not create an independent reviewer or certify that a task is safe.

## Check the design's origin

Reference benchmark questions must not be used as seeds for generated tasks. Renaming entities,
changing numbers, translating/paraphrasing instructions, reordering steps or varying difficulty
does not make such a task independent. If the available design history shows this derivation,
discard that candidate and design from abstract business needs and capabilities. Do not tune its
wording to evade source checks: the review also compares the task with the originals closest to it.
Lexical source checks alone do not establish semantic independence. Revisions of independently
authored tasks and use of the operator's actual business inputs remain normal work.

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
evidence, or ask the desk with `trajevo blocked` if an operator decision
is needed. Keep legitimate solution choices available.

## Probe both directions

Select useful cases; this is not a mandatory checklist for every task.

- **Wrong work that might pass:** a missing or empty answer; the right schema with
- **Valid work that might fail:** another correct algorithm, an allowed ordering,
- **Stateful tools:** verify the actual resulting state and business invariants,
- **Terminal or rubric answers:** check that the evidence is the solver's actual
- **Private information:** inspect what the solver's image, mounts, MCP responses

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
- A nop pass means the strict completion check can be satisfied without the
- A solver failure can be a genuine capability gap. Repair demonstrated ambiguity
- An infrastructure or judge error is unscored. Use the host diagnostics and the

After a fix, rerun the local probes affected by it and check that the intended
valid result still passes. Submit the revised task with `trajevo submit` when
real evaluation is needed; it prints the report when it finishes. The host
controls retries; an audit does not authorize repeated purchases.

Share concise findings with `trajevo note`: the requirement, concrete counterexample,
expected versus observed behavior, evidence path, and any remaining uncertainty.
Notes record your diagnosis; scores and verdicts come from `trajevo submit`.
