---
name: task-texts
description: Extract original tasks into a private source corpus when real original-task material exists.
---

Use for actual original tasks, not pure business requests. Explore the supplied
files/repositories before selecting a parser. Extract each original task's user
request, goals, important inputs and deliverables into one UTF-8 .txt. Include
available answer/evaluation text so copying private content can also be detected.
Do not fabricate tasks or infer extraction coverage from file counts alone.

Write references/texts/ in the analysis workspace. For JSONL input with one
{"id":"...","text":"..."} per line, the helper can write safe filenames:

```bash
python3 .claude/skills/task-texts/scripts/write_texts.py tasks.jsonl references/texts/
```

The host publishes this corpus under <out>/references/texts/, together with its
scope/reason and digest. Authors and solvers do not receive it. In prepared.json,
declare ready only after extraction succeeds. Missing access or failed extraction
must be reported as failed_sources, never silently changed to not_applicable.
Short generic texts cannot support meaningful shingle checks; retain sufficient
task context. Check representative extracted texts against the originals.
