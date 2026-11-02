# Changelog

## Unreleased

- Discover existing Paseo installations on PATH with their matching SDK/server dependencies before falling back to the managed cache; report missing components accurately and keep automatic login assets out of global installations.
- Move analysis to an isolated native Paseo session on the host; read local input paths directly and allow feedback recovery without Harbor preflight or a production target.
- Explicitly hand selected business materials and feedback to persistent author workspaces, while keeping reference originals private; preserve authored edits across resumes.
- Default analysis, author, host Harbor command and overall production time limits to unlimited; allow changing time limits when resuming an existing run.
- Automatically connect the dashboard to native Paseo conversations using the daemon's own browser storage; keep connection passwords out of HTTP URLs and public run metadata.
- Add a localhost web dashboard for creating, resuming and stopping production, inspecting progress, artifacts and logs, and viewing Paseo author sessions.
- Keep production workers independent of the dashboard lifecycle and resolve web form paths from the server's launch directory.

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
