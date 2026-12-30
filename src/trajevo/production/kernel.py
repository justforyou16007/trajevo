"""Operator problems from a benchmark directory, as native Harbor tasks.

A kernel direction does not write new operators yet: a benchmark already holds them, and the point
of the run is the trajectories of solving them. During task preparation (`trajevo import`), each
existing operator has its hidden verification test suite constructed once following CANN Bench
(arXiv:2607.20518 §2) and bound to the operator in `.trajevo/kernel_cases/<op>/` so every future
run reuses the exact same test suite without regenerating it or looping with a producer agent.

What the solver agent receives vs. what the verifier holds:

- **Agent (`environment/`)**: synchronized with `AscendOpGenSFT/dataset_distillation` and the CANNBot
  workflow (`CLAUDE.md`, `.claude/agents/tilelang2ascendc-kernel-generator.md`, `.claude/hooks/`,
  `.claude/workflows/`, and the `cannbot-skills` + `ascendc-testcase-design` suite provisioned at
  runtime), replacing upstream's external-case simplification/restoration with explicit self-test
  phases (**Phase 2: blackbox testcase design & CANN Bench expansion** and **Phase 6: whitebox branch
  coverage & strict CANN Bench precision verification**) so the model never sees or hacks benchmark
  test cases. `model.py` contains only the clean PyTorch `Model` specification (all `.json`
  case-loading code stripped).
- **Verifier (`tests/`)**: holds the full reference (`tests/task/model.py`), the operator-bound
  prepared test suite (`tests/task/prepared_cases.json` and the filenames `get_input_groups()`
  reads), and `verify.py` + `measure.py` + `cases.py` + `compare.py`.
"""
from __future__ import annotations

import asyncio
import json
import time
import os
import re
import shlex
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from filelock import FileLock

from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import remove_tree, write_json, write_text
from trajevo.production import kernel_cases, kernel_level, kernel_oneshot, kernel_screen, kernel_skeleton

# `<id>_<Name>.py` beside `<id>_<Name>.json`; `<id>_<Name>_all_case.json` is the unreduced case list
# the benchmark keeps next to the one its reference actually reads.
OPERATOR = re.compile(r"^(\d+)_([A-Za-z][A-Za-z0-9_]*)$")
NAMED_CASES = re.compile(r"""["']([A-Za-z0-9_.-]+\.json)["']""")
TYPES = {"compute": False, "non_compute": True}
DEFAULT_TYPE = "compute"
EVAL_DIR = "eval"
REFERENCE = "model.py"
# The SoC the accuracy stage compiles for. Kept beside the stage that packages it so the two never
# drift apart.
ACCURACY_SOC_VERSION = "Ascend910B2"


@dataclass(frozen=True)
class Operator:
    name: str  # `10_Relu`, as the benchmark names it
    reference: Path  # the PyTorch model the result is compared against
    cases: Path  # the seed shapes and dtypes used to construct the verifier's hidden suite
    also: tuple[Path, ...] = ()
    absent: tuple[str, ...] = ()
    type: str = DEFAULT_TYPE
    level: str = ""  # static CANN Bench level (L1–L5), independent of solver pass rate
    level_source: str = ""

    @property
    def non_compute(self) -> bool:
        return TYPES[self.type]

    def case_names(self) -> list[str]:
        """Filenames `get_input_groups()` in the unmodified reference may open inside `tests/task/`."""
        return sorted({self.cases.name, Path(REFERENCE).with_suffix(".json").name})


def declared_type(cases: Path) -> str:
    """What the case file says this operator is (`compute` or `non_compute`)."""
    said = set()
    for number, line in enumerate(cases.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise ConfigError(f"{cases.name} line {number} is not readable JSON: {exc}") from exc
        if isinstance(row, dict) and "type" in row:
            said.add(row["type"])
    if not said:
        return DEFAULT_TYPE
    if len(said) > 1:
        raise ConfigError(f"{cases.name} declares more than one type ({', '.join(sorted(map(str, said)))}); "
                          "the comparison is chosen once for all of its cases")
    kind = said.pop()
    if kind not in TYPES:
        raise ConfigError(f"{cases.name} declares type {kind!r}; the comparisons the verifier has are "
                          f"{', '.join(sorted(TYPES))}")
    return kind


def operators(directory: Path) -> list[Operator]:
    """The problems in a seed directory, in the benchmark's own order."""
    if not directory.is_dir():
        raise ConfigError(f"{directory} is not a directory of operator problems")
    found = []
    level = kernel_level.directory_level(directory)
    for reference in sorted(directory.glob("*.py")):
        match = OPERATOR.match(reference.stem)
        cases = reference.with_suffix(".json")
        if not (match and cases.is_file()):
            continue
        named = set(NAMED_CASES.findall(reference.read_text(encoding="utf-8", errors="replace")))
        wanted = sorted(named - {cases.name})
        found.append(Operator(name=reference.stem, reference=reference, cases=cases,
                              type=declared_type(cases), level=level, level_source="directory" if level else "",
                              also=tuple(directory / name for name in wanted if (directory / name).is_file()),
                              absent=tuple(name for name in wanted if not (directory / name).is_file())))
    if not found:
        raise ConfigError(f"{directory} holds no operator problems: each is a `<id>_<Name>.py` "
                          "with a `<id>_<Name>.json` of cases beside it")
    return found


def collect_command(operator: Operator) -> str:
    """Stage delivered sources (`model_new_ascendc.py`, pure `kernel/` sources, and optional
    `performance.json`) from `<operator>/`, workspace root, or any nested output directory into
    `${TRAJEVO_ARTIFACTS:-/logs/artifacts}` (non-root friendly when `logs_dir` is set), stripping
    build outputs."""
    op = shlex.quote(operator.name)
    return (
        'ART="${TRAJEVO_ARTIFACTS:-/logs/artifacts}"; '
        'mkdir -p "$ART" && '
        'FOUND=""; '
        f'for d in {op} . */{op} *; do '
        'if [ -d "$d" ] && [ -f "$d/model_new_ascendc.py" ] && [ -d "$d/kernel" ]; then '
        'FOUND="$d"; break; fi; done; '
        'if [ -z "$FOUND" ]; then '
        'FOUND=$(find . -maxdepth 3 -name model_new_ascendc.py -type f 2>/dev/null | head -n 1 | xargs -r dirname); '
        'fi; '
        'if [ -n "$FOUND" ] && [ -f "$FOUND/model_new_ascendc.py" ] && [ -d "$FOUND/kernel" ]; then '
        'cp -f "$FOUND/model_new_ascendc.py" "$ART/model_new_ascendc.py" && '
        'rm -rf "$ART/kernel" && mkdir -p "$ART/kernel" && '
        'tar -h --exclude=build --exclude=dist --exclude="*.so" --exclude="*.whl" --exclude="*.egg-info" '
        '-cf - -C "$FOUND/kernel" . | tar -xf - -C "$ART/kernel" && '
        'find "$ART" -type l -delete 2>/dev/null || true && '
        'if [ -f "$FOUND/performance.json" ]; then cp -f "$FOUND/performance.json" "$ART/performance.json"; fi && '
        'if [ "$FOUND" != "." ]; then '
        'cp -f "$FOUND/model_new_ascendc.py" model_new_ascendc.py && '
        'rm -rf kernel && cp -r "$ART/kernel" kernel; '
        'fi; fi'
    )


def task_toml(operator: Operator, settings: Config) -> str:
    """Native Harbor configuration."""
    image = settings.kernel.sandbox.image
    collect = json.dumps(collect_command(operator))
    return f"""schema_version = "1.4"
artifacts = [
    "model_new_ascendc.py",
    # Sources only: the verifier builds the kernel again, so a build left here is never measured.
    {{ source = "kernel", exclude = ["build", "dist", "*.so", "*.whl", "*.egg-info"] }},
]

[agent]
timeout_sec = {settings.kernel.agent_timeout_s:.0f}

[environment]
docker_image = "{image}"

[verifier]
environment_mode = "separate"
timeout_sec = {settings.kernel.verifier_timeout_s:.0f}

[[verifier.collect]]
command = {collect}
timeout_sec = 60

[verifier.environment]
docker_image = "{image}"
"""


def instruction(operator: Operator, domain: list[str] | None = None,
                public_count: int = 0, target_arch: str = "A2",
                min_speedup: float = 1.2) -> str:
    """Short, direct task prompt aligned with `AscendOpGenSFT` single-session execution.

    Deliberately avoids spelling out verifier precision tolerances or speedup thresholds in the
    agent prompt so the solver stays focused on designing and writing the AscendC kernel rather
    than trying to reverse-engineer or micro-align with PyTorch reference quirks."""
    return (
        f"生成ascendC算子，npu=0，算子描述文件为 model.py，输出到 {operator.name}/。\n"
    )


def _stage_cannbot_environment(environment: Path, resources: Path) -> None:
    """Populate `environment/` with the single-session `CLAUDE.md` (derived from AscendOpGenSFT's
    `ascend-kernel-developer` system prompt, without subagent orchestration, hooks, or
    case-simplifier phases)."""
    cannbot = resources / "kernel/cannbot"
    shutil.copy2(cannbot / "CLAUDE.md", environment / "CLAUDE.md")


def package(operator: Operator, destination: Path, image: str, resources: Path, settings: Config,
            project_root: Path | None = None, target_arch: str | None = None,
            min_speedup: float | None = None) -> Path:
    """Construct (or reuse) the operator's bound test suite and write one native Harbor task package.

    The prepared test suite lives in `<project_root>/.trajevo/kernel_cases/<operator>/` so once an
    operator's suite is constructed during task preparation, subsequent imports and runs reuse the
    exact same suite. When `project_root` is omitted (e.g. standalone unit tests), the suite cache
    is placed beside `destination`.
    """
    arch = kernel_screen.normalize_arch(target_arch if target_arch is not None else settings.kernel.target_arch)
    speedup_gate = settings.kernel.min_speedup if min_speedup is None else float(min_speedup)
    cache_base = project_root if project_root is not None else destination.parent
    suite_dir, manifest = kernel_cases.prepare_operator_cases(
        cache_base, operator.name, operator.reference, operator.cases, operator.also,
        max_cases=settings.kernel.max_cases,
        private_ratio=settings.kernel.private_case_ratio,
    )

    destination.mkdir(parents=True, exist_ok=True)
    task = destination / operator.name
    staging = Path(tempfile.mkdtemp(dir=destination, prefix=f".pkg-{operator.name}-"))
    try:
        environment, tests = staging / "environment", staging / "tests"
        (environment / EVAL_DIR).mkdir(parents=True)
        (tests / "task").mkdir(parents=True)
        (tests / EVAL_DIR).mkdir(parents=True)

        write_text(staging / "task.toml", task_toml(operator, settings))
        write_json(staging / "trajevo.json", {
            "source": "benchmark",
            "operator": operator.name,
            "type": operator.type,
            **({"level": operator.level, "level_source": operator.level_source} if operator.level else {}),
            "target_arch": arch,
            "min_speedup": speedup_gate,
            "image": image,
            "cases_digest": manifest["seed_digest"],
            "public_cases": manifest.get("public_cases", 0),
            "prepared_cases": manifest["prepared_cases"],
            "private_cases": manifest.get("private_cases", 0),
            "private_case_ratio": manifest.get("private_case_ratio", 0.0),
        })

        # Agent workspace (`environment/`): reference `model.py` paired with the public cases
        # (`private_case_ratio=0.0` by default keeps every prepared case public) under the exact
        # filename(s) `get_input_groups()` opens, and the AscendOpGenSFT single-session `CLAUDE.md`.
        # Skills (including TrajEvo's `evaluate_ascendc.sh` verification script) are provisioned
        # into `.claude/skills/` when the container starts. Any hidden private split stays strictly
        # inside `tests/task/`.
        target_source_name = manifest.get("target_source")
        case_names = set(operator.case_names())

        def _env_case_source(case_path: Path) -> Path:
            # Files whose suite was prepared carry the split's public subset; untouched extra case
            # files are copied verbatim so environment and tests/task stay consistent.
            if case_path.name == target_source_name or case_path.name in case_names:
                return suite_dir / "public_cases.json"
            return suite_dir / case_path.name

        shutil.copy2(operator.reference, environment / REFERENCE)
        for name in operator.case_names():
            shutil.copy2(_env_case_source(Path(name)), environment / name)
        for other in operator.also:
            shutil.copy2(_env_case_source(other), environment / other.name)

        op_dir = environment / operator.name
        op_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(operator.reference, op_dir / REFERENCE)
        for name in operator.case_names():
            shutil.copy2(_env_case_source(Path(name)), op_dir / name)
        # Tools that ride along with the operator, for a solver to use or ignore: the compile probe
        # (build, load the extension, print only the distinct diagnostics), the evaluator (run the
        # real judgement and classify the failure instead of handing back a log), and the doc probe
        # (report whether any API reference tree is installed here).
        for script in ("build_probe.py", "build_errors.py", "eval_op.py", "check_docs.py"):
            shutil.copy2(resources / "kernel/scripts" / script, op_dir / script)
        # The benchmark's own accuracy check, so `eval_op.py` has something to drive. This is not a
        # leak of the verdict: it is the cann-bench aligned gate the brief describes as "run this
        # before delivering", and the verifier still applies the full gate set (degradation,
        # hidden private cases when private_ratio > 0, speedup) over a from-scratch rebuild.
        shutil.copytree(resources / "kernel/eval", op_dir / EVAL_DIR,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        # Solver-side local verification runs the *same* measure.py / cases.py / compare.py as the
        # verifier (via verify_cannbench_precision.py), and keeps the original accuracy pre-gate
        # script (verification_ascendc.py) under `evaluate_accuracy.sh`. Only the case scope
        # differs: the solver reads public_cases.json while the verifier reads prepared_cases.json.
        shutil.copy2(resources / "kernel/eval/evaluate_ascendc.sh",
                     op_dir / EVAL_DIR / "evaluate_accuracy.sh")
        for script in ("measure.py", "cases.py", "compare.py"):
            shutil.copy2(resources / "kernel" / script, op_dir / EVAL_DIR / script)
        shutil.copy2(
            resources / "skills/ascendc-testcase-design/scripts/verify_cannbench_precision.py",
            op_dir / EVAL_DIR / "verify_cannbench_precision.py",
        )
        shutil.copy2(resources / "kernel/eval/evaluate_measure.sh",
                     op_dir / EVAL_DIR / "evaluate_ascendc.sh")
        shutil.copy2(suite_dir / "public_cases.json", op_dir / "public_cases.json")
        write_text(op_dir / EVAL_DIR / "operator_type", operator.type + "\n")
        speedup_cfg = {
            "min_speedup": speedup_gate,
            "warmup": settings.kernel.bench_warmup,
            "iters": settings.kernel.bench_iters,
            "baseline": "torch.compile",
        }
        write_json(op_dir / "speedup.json", speedup_cfg)
        for other in operator.also:
            shutil.copy2(_env_case_source(other), op_dir / other.name)
        # The brief told the solver to name everything `kernel_oneshot.op_snake(...)`, so the
        # workspace it is handed has to be named that too. The default skeleton derives its own
        # symbol from the directory (`op_81_ForeachNeg`), which no delivery written to the brief
        # could link against.
        kernel_skeleton.stage_named_skeleton(
            op_dir,
            operator.name,
            kernel_oneshot.op_snake(operator.name),
            operator.reference,
            public_json=suite_dir / "public_cases.json",
        )
        # Written after the workspace exists: the brief quotes the generated `ops.h` and
        # `register.cpp` back to the solver, so the two cannot describe different signatures.
        # Only the public cases are shown to the solver (never prepared_cases.json / raw seed files,
        # which contain hidden private rows when private_case_ratio > 0).
        staged_cases = [suite_dir / "public_cases.json"]
        staged_cases += [suite_dir / name for name in operator.case_names()]
        staged_cases += [suite_dir / other.name for other in operator.also]
        write_text(
            staging / "instruction.md",
            kernel_oneshot.brief(operator.name, operator.reference,
                                 [suite_dir / "public_cases.json"],
                                 staged_cases, level=operator.level, workspace=op_dir),
        )
        shutil.copy2(resources / "kernel/eval/validate_ascendc_impl.py",
                     environment / EVAL_DIR / "validate_ascendc_impl.py")

        # Verifier workspace (`tests/`): full unmodified reference, the operator-bound prepared test
        # suite, and the CANN Bench verification scripts (`verify.py`, `measure.py`, `cases.py`,
        # `compare.py`).
        shutil.copy2(operator.reference, tests / "task" / REFERENCE)
        shutil.copy2(suite_dir / "prepared_cases.json", tests / "task/prepared_cases.json")
        for name in operator.case_names():
            shutil.copy2(suite_dir / name, tests / "task" / name)
        for other in operator.also:
            shutil.copy2(suite_dir / other.name, tests / "task" / other.name)
        write_text(tests / "task/operator", operator.name + "\n")
        write_text(tests / "task/type", operator.type + "\n")
        if operator.level:
            write_text(tests / "task/level", operator.level + "\n")
        # Canonical build/packaging mechanism overlaid by verify.py before compiling. It must use
        # the exact same symbol as the solver workspace scaffold (`kernel_oneshot.op_snake`), not
        # the directory-derived `op_<name>` spelling, or model_new_ascendc.py cannot load the .so.
        kernel_skeleton.stage_skeleton_mechanism(
            tests / "task/skeleton", operator.name, symbol=kernel_oneshot.op_snake(operator.name),
        )
        write_json(tests / "task/speedup.json", speedup_cfg)

        for script in ("verify.py", "measure.py", "cases.py", "compare.py"):
            shutil.copy2(resources / "kernel" / script, tests / script)
        shutil.copy2(resources / "kernel/eval/validate_ascendc_impl.py",
                     tests / EVAL_DIR / "validate_ascendc_impl.py")
        # The benchmark's own accuracy stage: it builds the delivery, runs the cann-bench aligned
        # MERE/MARE + small/cancel/normal fallback check and writes `Result: pass|fail`. It is a
        # *precondition* of the remaining gates, never a replacement for them.
        for script in ("evaluate_ascendc.sh", "verification_ascendc.py", "msprof_perf_summary.py"):
            shutil.copy2(resources / "kernel/eval" / script, tests / EVAL_DIR / script)
        write_json(tests / "task/accuracy.json", {
            "enabled": True,
            "soc_version": ACCURACY_SOC_VERSION,
            "script": f"{EVAL_DIR}/evaluate_ascendc.sh",
        })
        write_text(tests / "test.sh", "#!/bin/bash\n"
                   "# Harbor's verifier entry point. Exit 2 means the judging itself could not run, so\n"
                   "# Harbor records a verifier error instead of scoring the task zero.\n"
                   "set -u\n"
                   'cd "$(dirname "$0")" || exit 2\n'
                   "exec python3 verify.py\n")

        # Atomically swap the completed package into `destination / operator.name` under a
        # per-operator lock so concurrent `import` processes never delete a directory another
        # process is halfway through writing or freezing.
        lock_path = destination / f".{operator.name}.pkg.lock"
        with FileLock(str(lock_path), timeout=120):
            stale: Path | None = None
            if task.exists():
                stale = destination / f".stale-{operator.name}-{os.getpid()}-{id(staging)}"
                try:
                    os.replace(task, stale)
                except OSError:
                    stale = None
                    remove_tree(task)
            # Windows can briefly deny the directory rename while an indexer/antivirus scans the
            # files just written into staging; retry the atomic swap instead of losing the batch.
            for attempt in range(10):
                try:
                    os.replace(staging, task)
                    break
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.3 * (attempt + 1))
            if stale is not None and stale.exists():
                remove_tree(stale)
    finally:
        if staging.exists():
            remove_tree(staging)
    return task


def imported(task: Path) -> dict | None:
    """What a package says about where it came from, or None when a producer wrote it."""
    marker = task / "trajevo.json"
    if not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ConfigError(f"{marker} is not readable JSON: {exc}") from exc
    return data if isinstance(data, dict) and data.get("source") == "benchmark" else None


def chosen(found: list[Operator], only: list[str] | None, limit: int | None) -> list[Operator]:
    """The problems this import takes: those named, else the first `limit` of them."""
    by_name = {operator.name: operator for operator in found}
    if unknown := [name for name in (only or ()) if name not in by_name]:
        raise ConfigError(f"no such operator in the seed directory: {', '.join(sorted(set(unknown)))}; "
                          f"it holds {len(found)}, starting {', '.join(o.name for o in found[:5])}")
    if named := [by_name[name] for name in (only or ()) if by_name[name].absent]:
        raise ConfigError("; ".join(
            f"{op.name} cannot run: its reference reads {', '.join(op.absent)}, which is not in the "
            "seed directory (the benchmark is missing it too)" for op in named))
    whole = found[:limit] if limit else found
    return [by_name[name] for name in only] if only else [op for op in whole if not op.absent]


def trouble(report: dict) -> str:
    """Why a problem was not accepted, in a line: the report holds the whole story."""
    if report.get("status") == "accepted":
        return ""
    for name in ("check", "review"):
        part = report.get(name) or {}
        if part and not part.get("passed", True):
            return "; ".join(part.get("reasons") or part.get("failed") or [name])
    nop = report.get("nop") or {}
    if nop.get("graded") and nop.get("passed"):
        return "doing nothing passes: the judging is giving marks away"
    attempts = report.get("attempts") or []
    if attempts and not any(a.get("passed") for a in attempts):
        return "the solver did not deliver a working kernel"
    return report.get("error") or report.get("status", "")


async def import_tasks(store, config: Config, direction: str, source: Path, image: str | None = None,
                       only: list[str] | None = None, limit: int | None = None,
                       target_arch: str | None = None, min_speedup: float | None = None,
                       screen_only: bool = False, skip_screen: bool = False,
                       dag_threshold: float | None = None, skip_dag_dedup: bool = False,
                       levels_file: Path | None = None) -> dict:
    """Deduplicate operators by PyTorch reference DAG similarity, screen remaining representatives
    against the target NPU architecture, fill missing levels, prepare each kept operator's bound
    test suite, write its task package, and submit it."""
    from trajevo.agents.deployment import ASSETS, Deployment
    from trajevo.production import kernel_dag
    from trajevo.production.library import project_of
    from trajevo.production.submit import Submission

    item = store.direction(direction)
    if item.get("source") != "import":
        raise ConfigError(f"direction {direction} does not take imported tasks: give it "
                          '`"source": "import"` in the plan')
    arch = kernel_screen.normalize_arch(target_arch if target_arch is not None else config.kernel.target_arch)
    speedup_gate = config.kernel.min_speedup if min_speedup is None else float(min_speedup)
    if speedup_gate < 0:
        raise ConfigError(f"min_speedup must be >= 0 (got {speedup_gate})")
    effective_dag_threshold = (
        config.kernel.dag_similarity_threshold if dag_threshold is None else float(dag_threshold)
    )
    if not 0.0 <= effective_dag_threshold <= 1.0:
        raise ConfigError(f"dag_threshold must be in [0, 1] (got {effective_dag_threshold})")
    use_dag = config.kernel.dag_dedup_enabled and not skip_dag_dedup and effective_dag_threshold > 0

    image = image or config.kernel.sandbox.image
    if not screen_only:
        if not image:
            raise ConfigError("name the image these environments are started from (--image, or "
                              "kernel.sandbox.image)")
        approved = set(config.harbor.approved_images)
        if image not in approved:
            raise ConfigError(f"the image {image} is not approved; add it to harbor.approved_images "
                              f"(now: {', '.join(sorted(approved))})")
    every = operators(source)
    picked = chosen(every, only, limit)
    unusable = [op.name for op in every if op.absent and op not in picked]
    project = project_of(store)

    should_screen = (config.kernel.screen_enabled and not skip_screen) or screen_only
    deployment = Deployment(store, config)
    kept_reports: list[dict] = []
    filtered_reports: list[dict] = []
    if should_screen and picked:
        picked, kept_reports, filtered_reports = await kernel_screen.screen_operators(
            picked, arch, ASSETS, config, deployment, project, speedup_gate,
            dag_dedup=use_dag, dag_threshold=effective_dag_threshold,
        )
    elif use_dag and picked:
        # Even when LLM screening is skipped, fast local DAG dedup eliminates duplicates both
        # within this batch and against all previously imported operators in the project.
        known = kernel_dag.load_known_dags(project)
        picked, dup_reports, _, _ = kernel_dag.dedup_operators(
            picked, threshold=effective_dag_threshold, known=known,
        )
        filtered_reports.extend(dup_reports)

    if screen_only:
        return {
            "direction": direction,
            "from": str(source),
            "target_arch": arch,
            "min_speedup": speedup_gate,
            "screen_only": True,
            "kept": kept_reports,
            "filtered": filtered_reports,
            **({"skipped": {"reason": "their reference reads a case file the benchmark does not hold",
                            "operators": unusable}} if unusable else {}),
        }

    picked = await kernel_level.assign_levels(
        picked, ASSETS, config, deployment, project, single=len(every) == 1, levels_file=levels_file,
    )
    workspace = store.workspace(direction) / "tasks"
    workspace.mkdir(parents=True, exist_ok=True)
    submission = Submission(store, config)
    pending = []
    for operator in picked:
        if use_dag:
            op_dag = kernel_dag.extract_dag(
                operator.reference.read_text(encoding="utf-8", errors="replace")
            )
            conflict = kernel_dag.claim_operator_dag(
                project,
                operator.name,
                op_dag,
                effective_dag_threshold,
                source=str(operator.reference),
                run=store.root.name,
                direction=direction,
            )
            if conflict is not None:
                filtered_reports.append(conflict)
                continue
        task = package(operator, workspace, image, ASSETS, config, project_root=project,
                       target_arch=arch, min_speedup=speedup_gate)
        pending.append((operator, task))

    async def submit_one(operator, task):
        try:
            report = await submission.submit(direction, task)
        except Exception as exc:  # one broken task must not cancel the rest of the batch
            report = {"status": "unscored", "key": None, "error": f"{type(exc).__name__}: {exc}"}
        return {"operator": operator.name, "type": operator.type,
                "level": operator.level, "level_source": operator.level_source,
                "status": report.get("status"), "revision": report.get("key"),
                "why": trouble(report)}

    # Every packaged operator is submitted at once; the run's `harbor` slots (concurrency) bound
    # how many jobs actually hold containers, so queued tasks start as slots free up.
    results = list(await asyncio.gather(*(submit_one(op, task) for op, task in pending)))
    return {"direction": direction, "from": str(source), "image": image,
            "target_arch": arch, "min_speedup": speedup_gate,
            "imported": len(results), "tasks": results,
            **({"filtered": filtered_reports} if filtered_reports else {}),
            **({"skipped": {"reason": "their reference reads a case file the benchmark does not hold",
                            "operators": unusable}} if unusable else {})}
