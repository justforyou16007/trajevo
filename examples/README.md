# Native Harbor examples

Each directory under tasks/ is a complete source task with a separate verifier.

| Task | Capability | Expected oracle / nop / successful solver |
| --- | --- | --- |
| order-audit | Deterministic CSV and JSON checks | 1 / 0 / 1 |
| incident-brief | RewardKit semantic rubric | 1 / 0 / 1 |
| inventory-mcp | Private Compose tool state, collect and artifacts | 1 / 0 / 1 |
| shipping-dialogue | Native simulated user and ACP | 1 / 0 / 1 when provider/ACP setup is compatible |

To evaluate one, run `trajevo` and ask the desk, for example "evaluate examples/tasks/order-audit
with 1 trajectory" or "evaluate examples/tasks/shipping-dialogue with a simulated user, persona
persona.md". It calls the `evaluate_task` tool, which asks you to approve the paid run.

Select solver.harness in the local configuration. Each evaluation gets its own run name.
Examples share the prebuilt trajevo-runtime:24.04 base. Rebuild task images with
harbor.environment.force_build after changing the base. Declare any additional output
artifacts needed by a separate verifier; it does not inherit the solver filesystem.
