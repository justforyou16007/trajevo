---
name: feedback
description: Analyse the inputs a request names into fixed findings - structure, distribution, interaction and grading, capabilities, failure evidence and cautions.
---

Read request.json in the workspace: the original request, the invocation cwd, the paths it names
and the project wiki. Read local inputs at their actual paths, resolving relative paths against
request.json.cwd, and only those the request names. Fetch only links the request gives.

Profile each input with one script that prints the facts at once: record count, fields and their
types, value distributions, the shape of a record, how tasks are graded. Keep the script in this
workspace and extend it instead of issuing many one-off commands.

Write feedback.md with the fixed sections from your role (Scope, Structure, Distribution,
Interaction and grading, Capabilities, Failure evidence, Cautions). Give numbers for claims, mark
hypotheses as such, and say plainly what the material does not show. Describe how an agent
interacts with the material and how success is judged, because the desk chooses the task form from
it. Do not design scenes, tasks or materials, and do not suggest counts.

Write prepared.json with `inputs` (exactly what you read, each a reference or business material)
and `references`. When original tasks exist, use task-texts to save one complete UTF-8 .txt per
original task under references/texts/, including available evaluation and answer text. Inaccessible
or failed extraction is an error, never not_applicable.

Original questions are never generation seeds and never appear in feedback.md: no per-question
examples, answers or reconstruction recipes. Record sources, problems and lessons in the project
wiki through `wiki.command`, in your own abstract words.
