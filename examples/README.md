# Native Harbor examples

Each directory under tasks/ is a complete source task with a separate verifier.

| Task | Capability | Expected oracle / nop / successful solver |
| --- | --- | --- |
| order-audit | Deterministic CSV and JSON checks | 1 / 0 / 1 |
| incident-brief | RewardKit semantic rubric | 1 / 0 / 1 |
| inventory-mcp | Private Compose tool state, collect and artifacts | 1 / 0 / 1 |

To evaluate one, put it in a run's workspace and submit it, for example
`trajevo submit examples/tasks/order-audit --run <run> --direction <direction>`, or ask the desk to.
Conversations with a simulated user are on the self-built harness track, not here.

Select solver.harness in the local configuration. Each evaluation gets its own run name.
Examples share the prebuilt trajevo-runtime:24.04 base. Rebuild task images with
harbor.environment.force_build after changing the base. Declare any additional output
artifacts needed by a separate verifier; it does not inherit the solver filesystem.
