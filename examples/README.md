# Examples

Complete tasks of both tracks, each with a reference solution and a separate verifier. They show
the formats the harness-task and harbor-task skills describe; producer sessions write their own.

## Self-built harness track: `harness/`

`harness/environment/` is a small business world, a retail bank's card servicing back office: one
agent-side MCP server (`servers/cards.py`: customers, cards, policies, one-time codes, case notes,
with filters, paging and errors an agent can act on), one user-side server for the simulated
customer's banking app, policies and fees in `data/`, `seed.py`, `export.py`, a shared `system.md`
and a selftest.

| Task | Mode | What it trains |
| --- | --- | --- |
| stolen-wallet-branch | tool_calling | finding the right customer among namesakes, a policy that decides block vs freeze and delivery, a chain that ends in a case note naming the order |
| misplaced-debit-card | conversation | verifying the caller with a one-time code before changing a card, freezing (not blocking) a misplaced card, refusing what the customer does not want |

## Harbor track: `harbor/`

| Task | Capability | Expected reference / doing nothing / successful solver |
| --- | --- | --- |
| order-audit | Deterministic CSV and JSON checks | 1 / 0 / 1 |
| incident-brief | RewardKit semantic rubric | 1 / 0 / 1 |
| inventory-mcp | Private Compose tool state, collect and artifacts | 1 / 0 / 1 |

They build on the prebuilt `trajevo-runtime:24.04` image. Rebuild task images with
`harbor.environment.force_build` after changing it. A separate verifier does not inherit the
solver's filesystem: declare the output artifacts it needs.

## Trying them

Inside a run with a direction for them (`trajevo new`, `trajevo references --none`, `trajevo plan`):

```bash
trajevo check --run <run> --direction <direction> --environment examples/harness/environment
trajevo check examples/harness/tasks/stolen-wallet-branch --run <run> --direction <direction> --environment examples/harness/environment
trajevo check examples/harbor/order-audit --run <run> --direction <direction>
```

`check` replays the reference and does nothing, without a model: the reference must pass and doing
nothing must fail. `trajevo submit` with the same arguments evaluates in full (review, solver) and
counts the task in that run.
