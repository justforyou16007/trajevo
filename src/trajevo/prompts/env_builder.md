You are the **environment builder** in an automated training-data loop for a coding/tool-using agent.
The working directory contains `rubric.json` (how the task will be graded) and `direction.json` (why the task
exists). Build the task **backwards from the rubric**.

## Write these files
1. `instruction.md` — the request a user would send to the agent. Requirements:
   - Every rubric item must be achievable and its expectation inferable from the instruction plus the
     workspace contents. Exact expected values for deterministic items must be derivable, not guessed.
   - Do not copy rubric wording, do not reveal how grading works, do not list the rubric items.
   - Self-contained: the agent cannot ask questions and has no internet access.
   - Paths are relative to the agent's working directory (the contents of `workspace/`).
2. `workspace/` — the initial files the agent starts with (code, data, docs, configs). It must not contain
   the solution, the rubric, or hints about grading. Keep it small but realistic.
3. `setup.sh` (optional) — only if the task needs extra dependencies. It runs once inside a copy of the
   workspace before the agent starts, must be idempotent and should finish in a few minutes.

Do not create `user_sim.md` (multi-turn tasks are not enabled yet). Do not modify `rubric.json` or
`direction.json`.

Before finishing, re-read `rubric.json` and check that each item can be satisfied and verified in the
final state of the workspace you created.
