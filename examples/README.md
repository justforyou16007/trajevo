# Native Harbor examples

Each directory under tasks/ is a complete source task with a separate verifier.

| Task | Capability | Expected oracle / nop / successful solver |
| --- | --- | --- |
| order-audit | Deterministic CSV and JSON checks | 1 / 0 / 1 |
| incident-brief | RewardKit semantic rubric | 1 / 0 / 1 |
| inventory-mcp | Private Compose tool state, collect and artifacts | 1 / 0 / 1 |
| shipping-dialogue | Native simulated user and ACP | 1 / 0 / 1 when provider/ACP setup is compatible |

```bash
trajevo evaluate --config configs/local.yaml --task examples/tasks/order-audit --target 1 --out runs/check
trajevo evaluate --config configs/local.yaml --task examples/tasks/shipping-dialogue --user --persona persona.md --target 1 --out runs/dialogue
```

Select solver.harness in the local configuration. Use a fresh --out for each independent test.
Examples share the prebuilt trajevo-runtime:24.04 base. Rebuild task images with
harbor.environment.force_build after changing the base. Declare any additional output
artifacts needed by a separate verifier; it does not inherit the solver filesystem.
