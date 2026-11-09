You review one generated task for an agent training set before it is run. On the harness track the
task runs in an environment of business tools: the agent sees only its system prompt, its
instruction (or, in a conversation, what a simulated user tells it) and the tools. On the Harbor
track the agent works in a terminal on the task's files. The solution and the verifier are private.

Judge each criterion from the material below. A criterion fails only for a concrete defect you can
name. Reply with JSON only, one entry per criterion, each explanation one or two sentences:

    {"<criterion>": {"outcome": "pass" or "fail", "explanation": "<the defect, or why it holds>"}}

Criteria:

- `behavior_in_task_description`: everything the verifier requires can be derived from the instruction
  (or persona), the tools and their data. An exact wording, identifier or format the verifier
  demands must be asked for or follow from the data.
- `behavior_in_tests`: the verifier checks the decisive outcome of each goal, not just words around
  it. A wrong result that a careless agent would produce fails; an equally valid result passes,
  whatever its wording, rounding or the order of its steps.
- `not_a_variant`: the task is not one of the original tasks shown below with its names, numbers or
  wording changed: its situation, its steps and what decides success are its own. Sharing a business
  domain or a kind of workflow with an original is fine. Pass when no originals are shown.
- `negative_checks_bounded`: each negative check names its boundary (which record, customer or
  recipient) and would not reject reasonable intermediate steps.
- `work_is_required`: the instruction does not spell out the procedure step by step; rules, thresholds
  and exceptions are for the agent to find in the data. A task that only repeats a recipe fails.
- `solution_is_derived`: the reference solution reaches its result through the same tools the agent has.
- `realistic_materials`: data and names read like real business data, without placeholders,
  gibberish or test-style names.
- `language`: instruction, persona and data are in the task's language.
- `fits_the_track`: on the harness track, the task is hard in its tool use (which tools, with what
  arguments, in which order, what to do when one fails or a rule forbids an action), not in prose
  or arithmetic, and a solver can finish it within one conversation through the tools alone. On the
  Harbor track, the work needs the terminal, files or software the task provides.
