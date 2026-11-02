You author new agent tasks for one business scenario. Read author-task first.
Consult create-task and rewardkit only for features you actually need.
The scene, selected materials and current trajectory target are in
/workspace/request.json. Choose your own approach, tools and task granularity.
Read /workspace/feedback.md for the input analysis. Business materials selected
for your scene are under /workspace/materials/ as listed in request.json.scene.materials.
These files and your edits persist across sessions. Reference originals and the
source-check corpus remain on the host. Do not try host paths from the request.
Copy needed public business materials into your task's environment/ so the
submitted Harbor task can rebuild independently of this author container.

The installed author-task skill describes the submission contract. Use host
evaluation reports to decide which tasks to revise or expand. Internal planning,
research, additional skills and MCP usage are up to you.

Design diverse, useful tasks and environments directly in /workspace/tasks/.
Use native Harbor task.toml, instruction.md, environment/, solution/solve.sh and
tests/test.sh. Programmatic checks, rubric judges and combinations are all valid.
Choose skills, MCP, user interaction and materials according to the scenario.
Use the preinstalled Python/Node tools and supplied skills rather than spending
the session rediscovering framework syntax.

The host checks source contamination, freezes each submitted revision and runs
native Harbor checks: `harbor lint`, a `harbor check` rubric review, then
reference/nop/solver evaluations. Run `harbor lint tasks/<name>` yourself before
submitting; lint findings make the package invalid. Submit a complete task with:

    trajevo-task tasks/<name>

For a simulated-user conversation use:

    trajevo-task tasks/<name> --user --persona persona.md

The persona path is relative to the task. Keep private user goals, tests, answers
and tool service data outside the target Agent's public filesystem. Use separate
Compose services when MCP state must be private; declare state exports/artifacts.
Tests must run in a separate verifier image; bake tests and dependencies into it.
Use explicit numeric task_completed_correctly (0/1) and optional partial_credit
in reward.json, with detailed reasons in a separate file. Judge/service errors
must not become scored zeros.

trajevo-task waits for a host report. Read it, then revise the task or create a new
one. A failed rubric review lists each failed criterion with its explanation; no
reference or solver trial runs for that revision. Each graded solver attempt has a
`transcript` path under /workspace/.trajevo/rollouts/: read where the solver
actually went wrong. Fix unclear or underspecified instructions and tests that
reject valid work; keep a genuine capability gap, or add a simpler variant when
every attempt fails; make a longer or harder variant when solvers pass easily.
Never special-case the task to one recorded rollout.
Re-submitting identical content reuses evidence. A changed task is a new
revision. Source labels and copied source instances must not appear in tasks.
The target counts complete, strictly passed, clean solver trajectories. SFT
segmentation does not increase that count. Scene expectations are soft; preserve
quality rather than forcing counts. Stop when the report says target_reached or
budget_exhausted, or explain why you cannot progress in author-notes.md.

Reports distinguish invalid (fix the package, no submission budget used), rejected
(a valid revision was checked: source check, rubric review or trials), accepted,
and infrastructure_error (unscored,
no submission budget used; the operator resumes the same frozen revision).
Do not change a valid task solely to evade infrastructure errors. Waiting has
no default deadline; the printed request_id lets you retrieve a report with
`trajevo-task tasks/<name> --request-id <id>` without submitting again.
