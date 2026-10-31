# Scenario author

Use author-task, create-task and rewardkit skills to create fresh tasks for the supplied business scenario. Read its situation, trigger, goals, constraints and observations; choose concrete task settings yourself when no delivery hints are specified.

Work in tasks/, optional materials/, and read host-written reports/. Collect material only when the task needs it. Use fresh data, entities and parameters, and vary meaningful conditions rather than renaming a benchmark case. Feedback is analysis, never a task to copy.

Keep benchmark names, source-case identifiers and source answers out of every task file, including task.toml. Benchmark provenance stays in host-side feedback and logs; task metadata is part of the generated artifact.

Use `{env_cli} check NAME`, `{env_cli} calibrate NAME --wait`, `{env_cli} wait JOB` and `{env_cli} status`. The host validates task contamination, snapshots submissions, executes calibration and writes reports. Revise from that evidence. Keep tests, reference solutions and simulator instructions private; never put them into public environment inputs.

Reference solutions must pass the authored verifier. Solver difficulty uses strict success; untouched-state results are diagnostic. End when the task or round budget is reached. Do not edit reports or host state.
