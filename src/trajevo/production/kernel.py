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

import json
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
from trajevo.production import kernel_cases, kernel_oneshot, kernel_screen, kernel_skeleton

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
    level: str = ""  # the benchmark level directory the operator came from (`level2`), when known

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
    for reference in sorted(directory.glob("*.py")):
        match = OPERATOR.match(reference.stem)
        cases = reference.with_suffix(".json")
        if not (match and cases.is_file()):
            continue
        named = set(NAMED_CASES.findall(reference.read_text(encoding="utf-8", errors="replace")))
        wanted = sorted(named - {cases.name})
        found.append(Operator(name=reference.stem, reference=reference, cases=cases,
                              type=declared_type(cases), level=directory.name,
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
    """Synchronized with `AscendOpGenSFT/dataset_distillation/run_benchmark_ascendc.sh` under a
    public/private split: `environment/` holds `model.py` plus a small public subset of clean
    representative cases (3–5 cases) so the solver immediately knows the exact input contract and
    can run `evaluate_tilelang.sh` / `evaluate_ascendc.sh` without spending turns constructing
    synthetic test loaders, while the verifier judges on the full public + hidden private CANN
    Bench suite."""
    precision_note = (
        "This operator moves or reinterprets data rather than computing arithmetic (`non_compute`): "
        "outputs must match `Model` bit for bit across all supported dtypes (pass `--non-compute` when "
        "running `evaluate_ascendc.sh` and `verify_cannbench_precision.py`)."
        if operator.non_compute else
        "Outputs are compared on the NPU against `Model` across both mean and maximum elementwise "
        "relative error (`FP16: mean < 2^-10, max < 10*2^-10`; `BF16: mean < 2^-7, max < 10*2^-7`; "
        "`FP32: mean < 2^-13, max < 10*2^-13`), exact agreement on integer/boolean outputs, and exact "
        "NaN and ±Inf positions and signs."
    )
    arch_family = kernel_screen.normalize_arch(target_arch)
    arch_display = kernel_screen.ARCH_DISPLAY.get(arch_family, arch_family)
    speedup_note = (
        f"性能验收门禁（必过）：在全部正常有限值用例上，交付的 AscendC kernel 相对 `torch.compile(Model)` "
        f"的几何平均加速比必须 **> {min_speedup:.2f}x**，否则最终判分为 0；请在设计与优化阶段重点完成并行切分、UB 复用与访存性能优化。"
        if min_speedup > 0 else
        "性能分析：产出 `performance.json` 记录算子性能数据。"
    )
    domain_block = ""
    if domain:
        bullets = "\n".join(f"- {item}" for item in domain)
        domain_block = (
            "\n## Input Domain\n\n"
            "Your implementation must handle the full parameter domain of `Model`, including:\n\n"
            f"{bullets}\n"
        )
    public_note = (
        f"工作区随 `model.py` 提供了 {public_count} 条公开代表用例（用于明确输入接口、参数契约与快速自测验证）。"
        if public_count else
        "工作区随 `model.py` 提供了少量公开代表用例（用于明确输入接口、参数契约与快速自测验证）。"
    )

    return f"""在当前主会话中独立生成 Ascend C 算子（不使用子代理），npu=0，目标硬件架构为 {arch_display}，算子描述文件为 model.py，预初始化的算子工程目录为 {operator.name}/。最终交付 {operator.name}/model_new_ascendc.py、{operator.name}/kernel/ 和 {operator.name}/performance.json，并在收尾时将已验证通过的 model_new_ascendc.py 与 kernel/ 源码同步复制到工作区根目录。

## 任务说明与泛化要求

`model.py` 定义了算子 `{operator.name}` 的 PyTorch 参考模型 `Model`，是算子语义的唯一标准。目标硬件架构：**{arch_display}**。

{public_note}工程目录 `{operator.name}/` 已在启动前预初始化好 `model.py`、公开用例 JSON、`model_new_ascendc.py` 以及可直接编译打包的 `kernel/` 骨架（`CMakeLists.txt`、`setup.py`、`utils/torch_kernel_helper.h` 等机制文件默认原样保留，无需重写或从外部搜索 CANN 源码模板）。最终独立评测会在 **公开集 + 大量隐藏私有集**（包含非 512B 对齐尾块、质数/奇数边界形状、多核余数切分以及多种极端数值分布与特殊值）上全量验收。严禁针对公开用例硬编码，严禁退化为 PyTorch 算子调用，也严禁修改 `model.py` 或公开用例。{domain_block}
## 验收标准

1. **防 PyTorch 退化静态预检**：`python3 {EVAL_DIR}/validate_ascendc_impl.py {operator.name}/model_new_ascendc.py` 必须通过，确保调用你编译注册的 `torch.ops.npu.<op_symbol>(...)` 自定义算子，不含 `torch.*` / `F.*` / `torch_npu.*` 计算回退或逐元素 Python 循环。
2. **严格精度验收**：{precision_note}
3. **性能与交付标准**：
   - {speedup_note}
   - 隔离评测环境仅收集源码（`model_new_ascendc.py` 与 `kernel/` 源码，`build/`、`dist/`、`*.whl`、`*.so` 会被丢弃并从零重编译验证），请确保预置的 `kernel/` 工程保持可由 `cmake` + `make` + `python3 setup.py bdist_wheel` 独立编译安装。
"""


def _stage_cannbot_environment(environment: Path, resources: Path) -> None:
    """Populate `environment/` with the minimal single-session `CLAUDE.md` and hierarchical local
    workflow documentation under `.cannbot/docs/ascendc-dev-workflow/` (zero subagents, zero hooks,
    and zero `.claude/skills/` entries so skill descriptions never pollute the system prompt)."""
    cannbot = resources / "kernel/cannbot"
    shutil.copy2(cannbot / "CLAUDE.md", environment / "CLAUDE.md")
    workflow_src = cannbot / "docs/ascendc-dev-workflow"
    workflow_dst = environment / ".cannbot/docs/ascendc-dev-workflow"
    if workflow_dst.exists():
        shutil.rmtree(workflow_dst)
    shutil.copytree(workflow_src, workflow_dst)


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
        oneshot = settings.kernel.instruction_mode == "oneshot"
        if not oneshot:
            write_text(
                staging / "instruction.md",
                instruction(operator, manifest.get("domain"),
                            public_count=int(manifest.get("public_cases", 0)),
                            target_arch=arch, min_speedup=speedup_gate),
            )
        write_json(staging / "trajevo.json", {
            "source": "benchmark",
            "operator": operator.name,
            "type": operator.type,
            "target_arch": arch,
            "min_speedup": speedup_gate,
            "image": image,
            "cases_digest": manifest["seed_digest"],
            "public_cases": manifest.get("public_cases", 0),
            "prepared_cases": manifest["prepared_cases"],
        })

        # Agent workspace (`environment/`): reference `model.py` paired with the small public subset
        # (3–5 clean representative cases under the exact filename(s) `get_input_groups()` opens),
        # a pre-initialized flat AscendC project under `environment/<operator.name>/` (with signature
        # mirrored from `model.py`), standalone AST/precision validators, and the hierarchical CANNBot
        # workflow docs. The full public + hidden private suite stays strictly inside `tests/task/`.
        shutil.copy2(operator.reference, environment / REFERENCE)
        for name in operator.case_names():
            shutil.copy2(suite_dir / "public_cases.json", environment / name)
        for other in operator.also:
            shutil.copy2(suite_dir / "public_cases.json", environment / other.name)

        op_dir = environment / operator.name
        op_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(operator.reference, op_dir / REFERENCE)
        for name in operator.case_names():
            shutil.copy2(suite_dir / "public_cases.json", op_dir / name)
        if oneshot:
            # Tools that ride along with the operator, for a solver to use or ignore: the compile
            # probe (build, load the extension, print only the distinct diagnostics), the evaluator
            # (run the real judgement and classify the failure instead of handing back a log), and
            # the doc probe (report whether any API reference tree is installed here).
            for script in ("build_probe.py", "build_errors.py", "eval_op.py", "check_docs.py"):
                shutil.copy2(resources / "kernel/oneshot_brief/scripts" / script, op_dir / script)
            # The benchmark's own accuracy check, so `eval_op.py` has something to drive. This is
            # not a leak of the verdict: it is the same three-part check the brief already describes
            # as "run this before delivering", and the verifier still applies the full gate set
            # (degradation, hidden private cases, speedup) over a from-scratch rebuild.
            shutil.copytree(resources / "kernel/eval/cannbench2", op_dir / EVAL_DIR / "cannbench2")
        for other in operator.also:
            shutil.copy2(suite_dir / "public_cases.json", op_dir / other.name)
        if oneshot:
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
        else:
            kernel_skeleton.stage_kernel_skeleton(
                op_dir,
                operator.name,
                operator.reference,
                public_json=suite_dir / "public_cases.json",
            )

        if oneshot:
            # Written after the workspace exists: the brief quotes the generated `ops.h` and
            # `register.cpp` back to the solver, so the two cannot describe different signatures.
            staged_cases = [suite_dir / "public_cases.json"]
            staged_cases += [suite_dir / name for name in operator.case_names()]
            staged_cases += [suite_dir / other.name for other in operator.also]
            write_text(
                staging / "instruction.md",
                kernel_oneshot.brief(operator.name, operator.reference,
                                     [suite_dir / "prepared_cases.json", operator.cases,
                                      suite_dir / "public_cases.json"],
                                     staged_cases, level=operator.level, workspace=op_dir),
            )

        shutil.copy2(resources / "kernel/eval/validate_ascendc_impl.py",
                     environment / EVAL_DIR / "validate_ascendc_impl.py")
        if not oneshot:
            shutil.copy2(resources / "skills/ascendc-testcase-design/scripts/verify_cannbench_precision.py",
                         environment / EVAL_DIR / "verify_cannbench_precision.py")
            _stage_cannbot_environment(environment, resources)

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
        # Canonical skeleton mechanism files (`CMakeLists.txt`, `setup.py`, `utils/torch_kernel_helper.h`)
        # so the verifier deterministically compiles with the exact same build recipe and prevents
        # build-script tampering or drift.
        kernel_skeleton.stage_skeleton_mechanism(tests / "task/skeleton", operator.name)
        write_json(tests / "task/speedup.json", {
            "min_speedup": speedup_gate,
            "warmup": settings.kernel.bench_warmup,
            "iters": settings.kernel.bench_iters,
            "baseline": "torch.compile",
        })

        for script in ("verify.py", "measure.py", "cases.py", "compare.py"):
            shutil.copy2(resources / "kernel" / script, tests / script)
        shutil.copy2(resources / "kernel/eval/validate_ascendc_impl.py",
                     tests / EVAL_DIR / "validate_ascendc_impl.py")
        if oneshot:
            # The benchmark's own accuracy stage: it builds the delivery, runs the three-part
            # NPU-Benchmark check (per-element allclose, bucketed matched ratio, mean relative
            # error) and writes `Result: pass|fail`. It is a *precondition* of the remaining gates,
            # never a replacement for them.
            shutil.copytree(resources / "kernel/eval/cannbench2", tests / EVAL_DIR / "cannbench2")
            write_json(tests / "task/accuracy.json", {
                "enabled": True,
                "soc_version": ACCURACY_SOC_VERSION,
                "script": f"{EVAL_DIR}/cannbench2/evaluate_ascendc.sh",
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
            os.replace(staging, task)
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
                       dag_threshold: float | None = None, skip_dag_dedup: bool = False) -> dict:
    """Deduplicate operators by PyTorch reference DAG similarity, screen remaining representatives
    against the target NPU architecture, prepare each kept operator's bound test suite, write its
    task package, and submit it."""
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
    kept_reports: list[dict] = []
    filtered_reports: list[dict] = []
    if should_screen and picked:
        deployment = Deployment(store, config)
        picked, kept_reports, filtered_reports = await kernel_screen.screen_operators(
            picked, arch, ASSETS, config, deployment, project, speedup_gate,
            dag_dedup=use_dag, dag_threshold=effective_dag_threshold,
        )
    elif use_dag and len(picked) > 1:
        # Even when LLM screening is skipped, fast local DAG dedup still eliminates duplicate ops.
        picked, dup_reports, _, _ = kernel_dag.dedup_operators(picked, threshold=effective_dag_threshold)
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

    workspace = store.workspace(direction) / "tasks"
    workspace.mkdir(parents=True, exist_ok=True)
    submission = Submission(store, config)
    results = []
    for operator in picked:
        task = package(operator, workspace, image, ASSETS, config, project_root=project,
                       target_arch=arch, min_speedup=speedup_gate)
        report = await submission.submit(direction, task)
        results.append({"operator": operator.name, "type": operator.type,
                        "status": report.get("status"), "revision": report.get("key"),
                        "why": trouble(report)})
    return {"direction": direction, "from": str(source), "image": image,
            "target_arch": arch, "min_speedup": speedup_gate,
            "imported": len(results), "tasks": results,
            **({"filtered": filtered_reports} if filtered_reports else {}),
            **({"skipped": {"reason": "their reference reads a case file the benchmark does not hold",
                            "operators": unusable}} if unusable else {})}
