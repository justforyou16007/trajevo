---
name: harness-task
description: Build a business-tool environment (MCP servers, state, seeding, export) and write tasks on it - what the agent or a simulated user is told, the reference tool calls and the verifier - for agents that work only through tools.
---

Use this track when the agent should work only through business tools (a CRM, a mailbox, a bank's
back office), with no shell or files, as in tool-calling and customer-service benchmarks. The agent
gets a system prompt, its instruction (or a simulated user to talk to) and the tools; the verifier
judges the state it leaves and what it said.

## What this track trains

Calling one domain's tools well. The harness has nothing else: no shell, no files, no memory
beyond the conversation and no compaction of a long context. So every task here should be hard in
how the tools are used, and fit one conversation:

- **choosing the tool**: among neighbours that look alike (`crm_find_contact` and
  `crm_search_accounts`), and knowing which one the situation calls for;
- **exact arguments**: identifiers, enums, formats and units read from earlier results, never guessed;
- **chains**: one call's result decides the next call's arguments or whether to make it;
- **reading before writing**: checking the record, the policy or the balance before changing it;
- **recovering**: a call that fails with an error the agent can act on (a missing field, a stale
  version, a rate limit, a page that must be fetched next);
- **keeping to rules**: a policy in the data that forbids or requires an action, and refusing what
  the user may not have;
- **conversation**: asking the customer for what is missing, confirming before an irreversible step.

Size tasks for one context: a reference solution of a few to a few dozen calls, tool results kept
short (list tools page and filter; `max_tool_result_chars` cuts the rest). A task that needs a
thousand-row export or hours of steps belongs on the Harbor track.

## The environment

The simulated business world of a direction, in `work/<direction>/environment/`. Build assignments
write it, one at a time, and keep every tool earlier tasks use working; each submission freezes the
version it ran on, so accepted tasks keep theirs. A derive assignment gets a copy to read and try
things in, but its task runs on its parent's environment as it was: it varies the task, not the
world.

```
environment/
  environment.json
  servers/<app>.py      one stdio MCP server per app (scripts/server.py in this skill shows the protocol)
  seed.py               loads a task's seed/ into state/
  export.py             writes the state the verifier judges into the trial's output
  system.md             the agent's system prompt shared by the tasks (a task may have its own)
  provided/             helpers every verifier may import (optional)
  selftest/<case>/      seed/, solution.json, tests/verify.py: checks of the environment itself
```

```json
{"servers": [{"name": "claims", "command": ["python3", "servers/claims.py"], "side": "agent"},
             {"name": "policyholder", "command": ["python3", "servers/policyholder.py"], "side": "user"}],
 "seed": ["python3", "seed.py"], "export": ["python3", "export.py"],
 "modes": ["tool_calling", "conversation"]}
```

- It runs on a shared Linux image with Python 3 and its standard library (sqlite3 and json are
  enough for business state); there is no Dockerfile. Use relative paths and keep all state under
  `state/` in the working directory: several trials run side by side, each on its own copy.
- `seed.py` gets `TRAJEVO_TASK` (the task's directory, holding `seed/`); `export.py` gets
  `TRAJEVO_OUT`. Export JSON files, so a verifier reads them with `state("ledger.json")`.
- `side: agent` tools are the agent's; `side: user` tools belong to the simulated user of a
  conversation (confirming something in their own app) and the agent never sees them.
- Model real systems: names like `crm_update_case`, argument names and errors as a real API has
  them, descriptions written for a colleague who has never seen the system. Give list and search
  tools filters and paging. A failing call returns `isError` with a message an agent can act on.
- Offer a catalogue, not a tool per task: the operations a real system has (read, search, create,
  update, cancel, their bulk and admin forms), so a task must pick its tools among others that
  look plausible. The task's `tools` setting offers each task its share of them; some tasks should
  offer most of the catalogue, so the agent must find the right tool among many.
- Let the world teach its own use: tools whose exact use (an argument's allowed values, the order
  of steps, a procedure for a rare case) is written in the world's documents rather than in the
  tool's description, so an agent learns to look it up before calling.
- Fail as a real system does, with an error the agent can act on: a missing or malformed field, a
  record changed since it was read, a page that must be fetched next, an action the account may not
  take, an identifier that does not exist. Tasks then put those situations in the agent's way.
- Rules, policies and exceptions live in the data the tools return (documents, records,
  configuration), so tasks can leave them for the agent to find; offer a document search when the
  work needs a knowledge base. Same state and calls give the same result: no clocks or randomness,
  a business date comes from the seed.
- Design your own schema and tools in the style of the reference, never its tool definitions or data.

`trajevo check --environment environment` lists the tools as the host sees them and runs each
selftest's reference twice.

## A task: `tasks/<name>/`

```
task.json        {"mode": "tool_calling"}  and optional settings, below
instruction.md   what the agent is told (tool_calling), or
persona.md       who the simulated user is and what they want (conversation; never shown to the agent)
system.md        optional: this task's system prompt instead of the environment's
seed/            its initial data, in your seed format
solution.json    {"steps": [{"side": "agent", "tool": "...", "arguments": {...}}], "answer": "..."}
tests/verify.py
```

`task.json` settings, all optional but `mode`: `tools` (the agent tools this task offers, by name: a
large environment should offer each task what its work needs plus a few plausible neighbours, as a
real integration would), `max_tool_calls`, `max_user_turns`, `reasoning` (`on`/`off`), `skills`
(`[{"name", "description", "path"}]`, files of the environment the agent can load), `end_tools`
(tools that end the episode), `difficulty` and `language` (labels for you and the export).

`solution.json` is the reference: the tool calls that solve the task, in order, `side: user` for what
the simulated user does, `answer` for a final answer the verifier reads.

```python
from trajevo_verify import actions, answer, finish, judge, mentions_amount, replies, state

ledger = state("ledger.json")
cleared = ledger["entries"]["EX-7"]["status"] == "CLEARED"
untouched = ledger["entries"]["EX-8"]["status"] == "OPEN"     # a boundary: this entry, not "nothing else"
finish(cleared and untouched, f"cleared={cleared} untouched={untouched}")
```

`trajevo_verify` is on the verifier's path whenever the host runs it (`trajevo check` and
evaluation); there is nothing to find or copy.

Grade the state first: what the agent did is in the exported records, and wording varies where
state does not. Check what it told the user only when the task is about telling: `replies()` is
everything it said in a conversation (`answer()` only its last message, often a goodbye), and
`mentions_amount(text, 17000)` accepts any usual way of writing an amount. Never require one
spelling of a date, amount or phrase. For a semantic answer use `judge(question, criteria)` and pin
its decisive facts with exact checks too. A wrong or missing result fails; a broken verifier raises.

When the way matters and the state cannot show it (identity verified before the card was frozen, a
forbidden tool never called), check the calls: `actions()` lists the agent's calls in order, with
their arguments and whether they failed. Check the one step the rule is about, never the whole
sequence: other orders and extra reads are fine.

## Tasks worth having

- Say what is wanted, not how; rules, thresholds and exceptions stay in the data.
- Real work: several goals in one request, facts carried between apps, records that look in scope
  and are not, a rule that changed. Let the reports tell you whether it is hard enough: a solver
  that finishes in a handful of calls learns little.
- Hard in the tool use (above), not in arithmetic or prose: the difficulty is in what to call, with
  what, in which order, and what to do when a call fails.
- Not every right outcome is doing what was asked. Real requests are sometimes not allowed, not
  possible with what the records hold, or someone else's to decide: the right work is then to find
  that out, change nothing it should not, say why, and offer what can be done or hand it over as
  the rules say. Some requests can be done only in part. Give a share of tasks such an outcome; the
  verifier checks the state left untouched, the hand-over or partial action, and that the reason was
  told (`replies()`).
- Let a task meet trouble on the way: a call that fails for a reason the data sets up (above), and
  the reference recovers from it. The agent should read the error and correct the call, not retry
  blindly or give up.
- Everything the verifier demands follows from the request, the tools and their data.
- Each negative check names its boundary and catches a real mistake.
- A persona gives facts only when asked, may be mistaken or withhold things, and has a goal the
  agent cannot read; the user stops when the goal is met or impossible.
- Each task is its own piece of work, not a variation of another with names and numbers changed.
- Data reads like real business data: plausible organisations and people, consistent records,
  sensible amounts and dates; no placeholders, gibberish or test-style names.

## Check and submit

`trajevo check tasks/<name>` replays the reference and does nothing, as the host will: the reference
must pass and doing nothing must fail. Then `trajevo submit tasks/<name>`, in the background: the
host checks the task against the originals, reviews it, repeats both and has the solver try it, and
prints the report with the solver's transcript.
