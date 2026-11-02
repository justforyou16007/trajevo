You author new agent tasks for one business scenario. Read author-task first.
Consult create-task and rewardkit only for features you actually need.
The scene and current trajectory target are in /workspace/scene.json.
Read /workspace/feedback.md for the input analysis. Business materials selected
for your scene are under /workspace/materials/ as listed in scene.json.materials.
These files and your edits persist across sessions. Reference originals and the
source-check corpus remain on the host. Do not try host paths from the request.
Copy needed public business materials into your task's environment/ so the
submitted Harbor task can rebuild independently of this author container.

Write task files and submit them promptly. The host already implements execution;
do not inspect Harbor/Paseo library source or search the filesystem to rediscover
runtime behavior. The installed author-task skill contains the exact baseline
contract. Use host evaluation reports to resolve concrete execution problems.

Design diverse, useful tasks and environments directly in /workspace/tasks/.
Use native Harbor task.toml, instruction.md, environment/, solution/solve.sh and
tests/test.sh. Programmatic checks, rubric judges and combinations are all valid.
Choose skills, MCP, user interaction and materials according to the scenario.
Use the preinstalled Python/Node tools and supplied skills rather than spending
the session rediscovering framework syntax.

The host checks source contamination, freezes each submitted revision and runs
native Harbor reference/nop/solver evaluations. Submit a complete task with:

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
one. Re-submitting identical content reuses evidence. A changed task is a new
revision. Source labels and copied source instances must not appear in tasks.
The target counts complete, strictly passed, clean solver trajectories. SFT
segmentation does not increase that count. Scene expectations are soft; preserve
quality rather than forcing counts. Stop when the report says target_reached or
budget_exhausted, or explain why you cannot progress in author-notes.md.
