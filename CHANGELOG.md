# Changelog

## [1.1.0] - 2026-11-02
### Features
- Run `harbor lint` (default rules, `harbor.lint_ignore`) on every submitted revision; findings make the package invalid without using submission budget.
- Review each revision with `harbor check` before any paid trial, using the judge role through the gateway (`harbor.review`, `review_rubric`, `review_ignore`); a failed review rejects the revision and reports each failed criterion to the author.
- Write every graded solver rollout, redacted, to the author workspace (`.trajevo/rollouts/<revision>/solver-NNN.md`) and link it from the report; author prompts ask for revisions that follow the real failure.
- Return 409 instead of 400 when a dashboard launch races another launch of the same run.
- Run analysis as an isolated native Paseo session on the host through the public Paseo CLI and the user's existing daemon; read local input paths directly and allow feedback recovery without Harbor preflight or a production target.
- Explicitly hand selected business materials and feedback to persistent author workspaces, while keeping reference originals private; preserve authored edits across resumes.
- Default analysis, author, host Harbor command and overall production time limits to unlimited; allow changing time limits when resuming an existing run.
- Add a localhost web dashboard for creating, resuming and stopping production, inspecting progress, artifacts and logs, and viewing Paseo sessions; it connects to container authors automatically, keeps connection passwords out of URLs and run metadata, and production workers outlive it.
### Design Rationale
- AutoEnvScaling (arXiv 2610.14163) reports that removing solver rollouts from the task author's workspace erases most of the curriculum gain, and uses Harbor's task review to catch errors shared by reference solutions and tests that oracle/nop checks cannot see.
- Harbor already enforces task layout, separate verifiers, privileged/capability Compose settings and escaping or writable binds; those hand-written rules were removed. TrajEvo keeps only its own policy: reference solution, approved images, host paths/devices/namespaces, external volumes/configs/secrets, interpolation and build contexts (coverage verified against Harbor 0.25).
- Unscored reviews follow the trial rules: reuse completed evidence, never repurchase implicitly, retry only on explicit resume after the previous executor has ended, and keep the previous evidence; unreadable reports count as unscored.
- The review agent runs in the prebuilt `trajevo-runtime:24.04` through a Compose overlay, so Harbor's installer finds the pinned Claude Code instead of installing Node and the harness over the network for every review.
- Transcripts are published into a workspace the author controls: link-containing folders are refused and the file is replaced atomically, never written through an author-planted link. Publication failures are reported beside the verdict instead of hiding it.
- `harbor.lint_ignore` cannot skip the lint rules that replaced TrajEvo's own isolation checks.
### Removed
- Old executor constants, unused leakage/file helpers (`index_for`, `screen_materials`, `find_named`, `unparsed_pattern`) and the unreachable host branch of the author connection.
- Compatibility with runs that used a managed private Paseo daemon, the no-op Paseo context manager and the SDK-shaped `poll()` result.
### Notes & Caveats
- `run.json` schema is now 2: output directories from 1.0 cannot be resumed and are hidden from the dashboard; start a new `--out`.
- Lint is stricter than the removed rules: writable relative bind mounts are rejected.
- Reviews are paid agent runs in Harbor's `python:3.13-slim` check container, which `trajevo setup` now pulls up front; disable with `harbor.review: false`. Judge models whose names contain a provider prefix may need a Claude Code compatible endpoint.

## 1.0.0

- Replace custom execution, session services and CLI argument templates with Paseo author sessions and native Harbor 0.25 jobs, ACP, MCP and separate verifiers.
- Ship reusable author/runtime/gateway images and versioned skills in the Python package.
- Replace legacy configuration with local.example.yaml; keep output directories and complete-trajectory targets in CLI arguments.
- Preserve immutable task sources, native trial artifacts and full model context; require oracle pass, nop failure and a strict solver pass before training export.
- Report complete trajectories separately from SFT segments; preserve raw per-role usage and unknown monetary cost explicitly.
- Support native regrade without solving again, explicit recovery of definite infrastructure failures, and reuse completed evidence.
- Rewrite Chinese/English READMEs and operational documentation for the new architecture. Old code and configuration are not compatible.

## Pre-1.0 development history

- Let one feedback agent interpret free --prompt requests containing business goals, paths and URLs; remove input-type flags and implicit prompt reuse.
- Permit business-only production with explicitly recorded reference-check scope; preserve strict errors for missing or changed declared corpora.
- Default to one solver attempt with no difficulty window; require a valid reference and a successful solver trajectory, with optional pass-rate bounds.
- Let agents propose scenario distributions, choose mixed task types and use configured approved images; remove table-driven type gates and bootstrap instructions.
- Remove obsolete results_dir/runtime/bootstrap configuration and old input flags without migration; previous output directories require fresh preparation.

- Select one output directory with CLI --out, containing feedback, reference texts, logs, scenarios and exports; remove output paths from YAML and validate both input artifacts before publication.

- Build backend and Claude Code arguments in code; prepare MCP only for tasks with servers and resume only existing sessions.
- Divide the SFT goal into soft scenario expectations, report retained counts and gaps, and balance capped exports across scenarios.

- Configure independent endpoint api_key values directly in the local execution config; keep credentials masked in model representations and out of agent settings.
- Document the public CLI pipeline from a fresh checkout with explicit terminal credential setup.
- Retain feedback generation timing/cost under feedback_run when data continues through task export.

- Remove batch iteration IDs: one output directory holds one job, with explicit --resume and no iteration metadata.

- Resolve configured host paths from the invocation directory, retaining that base in execution workers.
- Use input-defined benchmark scope and configurable provenance labels instead of built-in dataset names.
- Set the default model to deepseek-v4.1-flash-1017; document all main configuration fields.
- Add a global target for qualifying SFT records, progress reporting, budget shortfalls and bounded export.
- Keep default.yaml directly usable and exec.example.yaml as the local execution configuration template.
- Replace development plans and machine-specific trial reports with maintained user documentation.

## 0.9.0

- Organize feedback by business scenarios in one exploratory session; keep delivery hints optional.
- Author native Harbor tasks through pinned create-task and rewardkit skills.
- Share the authored verifier across oracle, diagnostic untouched baseline, solvers and exported tasks.
- Prebuild approved shared runtime images and reuse isolated execution infrastructure.
- Retain task snapshots and clean training trajectories; remove the legacy generation pipeline.
- Provide Chinese and English project READMEs.
