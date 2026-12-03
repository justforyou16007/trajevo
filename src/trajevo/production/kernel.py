"""Operator problems from a benchmark directory, as native Harbor tasks.

A kernel direction does not write new operators yet: a benchmark already holds them, and the point
of the run is the trajectories of solving them. During task preparation (`trajevo import`), each
existing operator has its hidden verification test suite constructed once following CANN Bench
(arXiv:2607.20518 §2) and bound to the operator in `.trajevo/kernel_cases/<op>/` so every future
run reuses the exact same test suite without regenerating it or looping with a producer agent.

What the solver agent receives vs. what the verifier holds:

- **Agent (`environment/`)**: receives `model.py` containing only the PyTorch `Model` specification
  (all `.json` case-loading code stripped), plus `eval/validate_ascendc_impl.py` so it can check
  that its wrapper calls a custom AscendC kernel rather than PyTorch ops. It receives **no test
  case files** and **no evaluation harness**. `instruction.md` states the problem, input dtypes and
  ranks, and guides the agent on how to design its own tests and self-verify reliability on the NPU.
- **Verifier (`tests/`)**: holds the full reference (`tests/task/model.py`), the operator-bound
  prepared test suite (`tests/task/prepared_cases.json` and the filenames `get_input_groups()`
  reads), and `verify.py` + `measure.py` + `cases.py` + `compare.py`.
"""
from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import write_json, write_text
from trajevo.production import kernel_cases

# `<id>_<Name>.py` beside `<id>_<Name>.json`; `<id>_<Name>_all_case.json` is the unreduced case list
# the benchmark keeps next to the one its reference actually reads.
OPERATOR = re.compile(r"^(\d+)_([A-Za-z][A-Za-z0-9_]*)$")
NAMED_CASES = re.compile(r"""["']([A-Za-z0-9_.-]+\.json)["']""")
TYPES = {"compute": False, "non_compute": True}
DEFAULT_TYPE = "compute"
EVAL_DIR = "eval"
REFERENCE = "model.py"


@dataclass(frozen=True)
class Operator:
    name: str  # `10_Relu`, as the benchmark names it
    reference: Path  # the PyTorch model the result is compared against
    cases: Path  # the seed shapes and dtypes used to construct the verifier's hidden suite
    also: tuple[Path, ...] = ()
    absent: tuple[str, ...] = ()
    type: str = DEFAULT_TYPE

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
                              type=declared_type(cases),
                              also=tuple(directory / name for name in wanted if (directory / name).is_file()),
                              absent=tuple(name for name in wanted if not (directory / name).is_file())))
    if not found:
        raise ConfigError(f"{directory} holds no operator problems: each is a `<id>_<Name>.py` "
                          "with a `<id>_<Name>.json` of cases beside it")
    return found


def task_toml(operator: Operator, settings: Config) -> str:
    """Native Harbor configuration."""
    image = settings.kernel.sandbox.image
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

[verifier.environment]
docker_image = "{image}"
"""


def instruction(operator: Operator, domain: list[str] | None = None) -> str:
    precision_note = (
        "This operator moves or reinterprets data rather than computing arithmetic: outputs must "
        "match `Model` bit for bit across all supported dtypes."
        if operator.non_compute else
        "Outputs are compared on the NPU against `Model` across both mean and maximum elementwise "
        "relative error (FP16, BF16, FP32 each have strict precision bounds; integer and boolean "
        "outputs must match exactly; NaN and ±Inf positions and signs must agree with `Model`)."
    )
    domain_block = ""
    if domain:
        bullets = "\n".join(f"- {item}" for item in domain)
        domain_block = f"\n## Input Domain\n\nYour implementation must handle the full parameter domain of `Model`, including:\n\n{bullets}\n"

    return f"""# Write the AscendC operator `{operator.name}`

`model.py` defines a PyTorch `Model` class. It is the specification of what this operator must
compute. Write a custom AscendC operator that implements the exact same semantics on the NPU of
this machine.

No test dataset is provided in this workspace: your kernel must implement the general operator
semantics rather than fitting fixed shapes or inputs.{domain_block}
## Deliver

- `model_new_ascendc.py` — defines `ModelNew(nn.Module)` with the same `__init__` and `forward`
  signature and return structure as `Model`, invoking your compiled AscendC operator.
- `kernel/` — the AscendC kernel source project (`op_host/` for tiling and host launch,
  `op_kernel/` for device kernel code, plus `CMakeLists.txt` and `setup.py` so the project builds a
  Python wheel that registers and binds the operator).

Only `model_new_ascendc.py` and the sources under `kernel/` are collected; build artifacts (`build/`,
`dist/`, `*.whl`, `*.so`) are discarded and rebuilt from scratch in an isolated environment.

## Verifying Your Own Implementation

This machine has an Ascend NPU and the CANN toolkit ready to use. Before finishing, construct your
own self-test script to compile, run, and compare `ModelNew` against `Model` on the NPU:

1. **Check for PyTorch fallback first**:
   ```bash
   python3 {EVAL_DIR}/validate_ascendc_impl.py model_new_ascendc.py
   ```
   Ensure `model_new_ascendc.py` delegates computation to your AscendC kernel rather than calling
   PyTorch compute ops.
2. **Test diverse shapes and alignments**:
   - Small, medium, and multi-million-element tensors across 1D to high-dimensional shapes, plus
     scalar (`[]`) and zero-length (`0` in a dimension) edge cases where `Model` supports them.
   - **Unaligned tail tiles**: test prime and odd innermost dimensions (for example `1009`, `1021`,
     `1537`, `4097`) whose row byte-lengths are not multiples of 32B or 512B, so tail-tile masking
     and `DataCopyPad` paths are exercised.
   - Multi-core tiling boundaries where total elements do not divide evenly across AI Cores.
3. **Test diverse value distributions**:
   - Standard small/medium/large positive and negative ranges (`[-1, 1]`, `[-10, 10]`, `[-1000, 1000]`)
     and asymmetric ranges (`[-1, 2]`).
   - All-zero tensors, values near dtype limits (such as `±65504` for FP16, where widening
     intermediate accumulation to FP32 avoids overflow), and `±Inf` / `NaN` at tensor boundaries.
   - Operator-specific constraints (valid index bounds, non-contiguous views if applicable, and
     in-place safety by cloning inputs before comparing `Model` and `ModelNew`).
4. **Check numerical accuracy**:
   - {precision_note}
   - Call `torch.npu.synchronize()` and verify that returned tensors reside on the NPU and match
     `Model` in shape, dtype, and values.

## Rules

- `model_new_ascendc.py` must not perform the operator's computation with PyTorch ops (`torch.add`,
  `torch.exp`, `F.*`, `torch_npu.*`, etc.); tensor allocation, shape/contiguous preparation, and
  invoking your custom AscendC operator are permitted.
- Implement a single fused AscendC kernel project under `kernel/` using vector/cube block primitives
  (no element-by-element Python loops).
- Do not modify `model.py`. Remove temporary large files if needed, keeping `model_new_ascendc.py`
  and `kernel/` clean and reproducible from a fresh `cmake` + `make` + `python3 setup.py bdist_wheel`.
"""


def package(operator: Operator, destination: Path, image: str, resources: Path, settings: Config,
            project_root: Path | None = None) -> Path:
    """Construct (or reuse) the operator's bound test suite and write one native Harbor task package.

    The prepared test suite lives in `<project_root>/.trajevo/kernel_cases/<operator>/` so once an
    operator's suite is constructed during task preparation, subsequent imports and runs reuse the
    exact same suite. When `project_root` is omitted (e.g. standalone unit tests), the suite cache
    is placed beside `destination`.
    """
    cache_base = project_root if project_root is not None else destination.parent
    suite_dir, manifest = kernel_cases.prepare_operator_cases(
        cache_base, operator.name, operator.reference, operator.cases, operator.also
    )

    task = destination / operator.name
    if task.exists():
        shutil.rmtree(task)
    environment, tests = task / "environment", task / "tests"
    (environment / EVAL_DIR).mkdir(parents=True)
    (tests / "task").mkdir(parents=True)
    (tests / EVAL_DIR).mkdir(parents=True)

    write_text(task / "task.toml", task_toml(operator, settings))
    write_text(task / "instruction.md", instruction(operator, manifest.get("domain")))
    write_json(task / "trajevo.json", {
        "source": "benchmark",
        "operator": operator.name,
        "type": operator.type,
        "image": image,
        "cases_digest": manifest["seed_digest"],
        "prepared_cases": manifest["prepared_cases"],
    })

    # Agent workspace (`environment/`): ONLY the clean `Model` specification (stripped of all
    # `.json` test-case loaders) and the static AST fallback validator. Zero test data or verifier
    # harnesses are placed here.
    raw_reference = operator.reference.read_text(encoding="utf-8", errors="replace")
    write_text(environment / REFERENCE, kernel_cases.agent_reference_source(raw_reference))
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

    for script in ("verify.py", "measure.py", "cases.py", "compare.py"):
        shutil.copy2(resources / "kernel" / script, tests / script)
    shutil.copy2(resources / "kernel/eval/validate_ascendc_impl.py",
                 tests / EVAL_DIR / "validate_ascendc_impl.py")
    write_text(tests / "test.sh", "#!/bin/bash\n"
               "# Harbor's verifier entry point. Exit 2 means the judging itself could not run, so\n"
               "# Harbor records a verifier error instead of scoring the task zero.\n"
               "set -u\n"
               'cd "$(dirname "$0")" || exit 2\n'
               "exec python3 verify.py\n")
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
                       only: list[str] | None = None, limit: int | None = None) -> dict:
    """Prepare each operator's bound test suite, write its task package, and submit it."""
    from trajevo.agents.deployment import ASSETS
    from trajevo.production.library import project_of
    from trajevo.production.submit import Submission

    item = store.direction(direction)
    if item.get("source") != "import":
        raise ConfigError(f"direction {direction} does not take imported tasks: give it "
                          '`"source": "import"` in the plan')
    image = image or config.kernel.sandbox.image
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
    workspace = store.workspace(direction) / "tasks"
    workspace.mkdir(parents=True, exist_ok=True)
    project = project_of(store)
    submission = Submission(store, config)
    results = []
    for operator in picked:
        task = package(operator, workspace, image, ASSETS, config, project_root=project)
        report = await submission.submit(direction, task)
        results.append({"operator": operator.name, "type": operator.type,
                        "status": report.get("status"), "revision": report.get("key"),
                        "why": trouble(report)})
    return {"direction": direction, "from": str(source), "image": image,
            "imported": len(results), "tasks": results,
            **({"skipped": {"reason": "their reference reads a case file the benchmark does not hold",
                            "operators": unusable}} if unusable else {})}
