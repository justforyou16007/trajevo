---
name: task-texts
description: Write the original tasks of the reference material into a run's private corpus (one text per task), so the host can refuse copies and show the judge the closest originals.
---

Use when the material the operator named holds original tasks (a benchmark, a task set), not for a
plain business request. Explore the files before choosing a parser. Write each original task's
request, goals, important inputs and deliverables, and any answer or evaluation text, into one
UTF-8 .txt under `runs/<run>/references/texts/`. Leave out what every task shares, such as the tool
definitions or the system prompt of the reference's environment: builders may reproduce its
interface, and the corpus is for telling copied tasks. Do not invent tasks; check that the count matches
the source and read a few texts against their originals.

For JSONL with one `{"id": "...", "text": "..."}` per line the helper writes safe file names:

```bash
python .claude/skills/task-texts/scripts/write_texts.py tasks.jsonl runs/<run>/references/texts/
```

Then declare them: `trajevo references <run> --texts runs/<run>/references/texts --reason "<what they are>"`.
When the inputs hold no original tasks: `trajevo references <run> --none --reason "<why>"`. The
corpus is frozen once declared. Very short generic texts cannot support the copy check; keep enough
of each task.
