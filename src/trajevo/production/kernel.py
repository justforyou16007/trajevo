"""Operator problems from a benchmark directory, as native Harbor tasks.

A kernel direction does not write its own tasks: a benchmark already holds them, and the point of
the run is the trajectories of solving them, not the problems themselves. So each problem is turned
into a task package mechanically, and `trajevo import` hands them in.

A problem is two files beside each other: `<id>_<Name>.py`, a PyTorch reference whose `Model` and
`get_input_groups()` define what the operator must do, and `<id>_<Name>.json`, the cases it must do
it for. The agent is given both and must deliver an AscendC implementation; judging compiles that
implementation and compares its numbers against the same reference.

The reference is placed twice on purpose. The agent's copy is the problem statement, which it may
read and must not need to change. The verifier's copy, under `tests/`, is what its numbers are
compared against, and the agent never touches it: a reference it could edit would decide its own
verdict.

`trajevo.json` marks a package as one of these. What it changes is only what cannot apply: there is
no reference solution to run (nobody has a correct AscendC kernel for a thousand operators, and the
run exists to get them), and problems from one benchmark resemble each other by construction, so
the check that refuses an assignment for repeating another's request would refuse the benchmark
after its first task. Doing nothing must still fail, and the solver must still pass with a clean
recording: those are what an accepted task means here.
"""
from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import write_json, write_text

# `<id>_<Name>.py` beside `<id>_<Name>.json`; `<id>_<Name>_all_case.json` is the unreduced case list
# the benchmark keeps next to the one its reference actually reads.
OPERATOR = re.compile(r"^(\d+)_([A-Za-z][A-Za-z0-9_]*)$")
WORKDIR = "/app"
EVAL_DIR = "/opt/trajevo/ascend-eval"
GPUCTL = "/opt/trajevo/gpuctl.py"
# Operators that move bits rather than compute with them; the benchmark compares those exactly.
NON_COMPUTE = ("cast", "memcpy", "copy")


@dataclass(frozen=True)
class Operator:
    name: str  # `10_Relu`, as the benchmark names it
    reference: Path  # the PyTorch model the result is compared against
    cases: Path  # the shapes and dtypes it must handle

    @property
    def non_compute(self) -> bool:
        return any(word in self.name.lower() for word in NON_COMPUTE)


def operators(directory: Path) -> list[Operator]:
    """The problems in a seed directory, in the benchmark's own order."""
    if not directory.is_dir():
        raise ConfigError(f"{directory} is not a directory of operator problems")
    found = []
    for reference in sorted(directory.glob("*.py")):
        match = OPERATOR.match(reference.stem)
        cases = reference.with_suffix(".json")
        if match and cases.is_file():
            found.append(Operator(name=reference.stem, reference=reference, cases=cases))
    if not found:
        raise ConfigError(f"{directory} holds no operator problems: each is a `<id>_<Name>.py` "
                          "with a `<id>_<Name>.json` of cases beside it")
    return found


def dockerfile(base: str, lines: list[str]) -> str:
    return "\n".join([f"FROM {base}", *lines, ""])


def task_toml(operator: Operator, settings: Config) -> str:
    """Native Harbor configuration. The broker's address reaches both the agent and the verifier
    from the host, because each borrows a device of its own; neither is given one."""
    broker = ('env = { GPUD_URL = "${TRAJEVO_GPUD_URL}", GPUD_TOKEN = "${TRAJEVO_GPUD_TOKEN}", '
              'GPUD_KIND = "${TRAJEVO_GPUD_KIND}" }')
    work = f"{WORKDIR}/{operator.name}"
    return f"""schema_version = "1.4"
artifacts = [
    "{work}/model_new_ascendc.py",
    # Sources only: the verifier builds the kernel again, so a build left here is never measured.
    {{ source = "{work}/kernel", exclude = ["build", "dist", "*.so", "*.whl", "*.egg-info"] }},
]

[agent]
timeout_sec = {settings.kernel.agent_timeout_s:.0f}

[environment]
{broker}

[verifier]
environment_mode = "separate"
timeout_sec = {settings.kernel.verifier_timeout_s:.0f}
{broker}
"""


def instruction(operator: Operator) -> str:
    work = f"{WORKDIR}/{operator.name}"
    exact = ("Its output is compared bit for bit: this operator moves data rather than computing "
             "with it." if operator.non_compute else
             "Its output is compared against the reference with the benchmark's tolerances, which "
             "differ by dtype; FP16 and BF16 are looser than FP32, but none of them forgive a wrong "
             "algorithm.")
    return f"""# Write the AscendC operator `{operator.name}`

`{work}/model.py` holds a PyTorch model. It is the definition of what this operator must do, for
every case in `{work}/{operator.cases.name}`. Write an AscendC implementation that does the same
thing on the NPU.

## Deliver

- `{work}/model_new_ascendc.py` — a `ModelNew` module whose `forward` takes the same arguments as
  `Model.forward` and returns the same thing, by calling your own kernel.
- `{work}/kernel/` — the kernel project: `op_host/` for tiling and launch, `op_kernel/` for the
  device code, and whatever build files they need, registered so that `torch.ops.npu.<op>` reaches
  it.

Nothing else is collected. Build output is not: the kernel is compiled again from these sources
when it is judged.

## This container has no NPU

It has a client for one. Borrow a device, send your work to it, build and run there, read the
results back:

```bash
gpuctl acquire                                   # take a device
gpuctl run {work} --cwd {work} -- bash {EVAL_DIR}/evaluate_ascendc.sh {work}
gpuctl release                                   # when you are done with it
```

`gpuctl run` sends the directory, runs the command on the device and brings the files back, so you
edit here and build there. Its exit code is the command's own, and its output is the command's own.
Someone else is waiting for the device: release it when you stop needing it.

## How it is judged

1. `{EVAL_DIR}/validate_ascendc_impl.py` reads `model_new_ascendc.py` and refuses an implementation
   that computes with torch instead of your kernel. Run it yourself before you measure anything.
2. `{EVAL_DIR}/evaluate_ascendc.sh` compiles the kernel, installs it and compares every case against
   `model.py` on the device. {exact}

Both must pass. The judging runs on a device of its own, from these sources, so what you leave
installed on yours changes nothing.

## Rules

- `model_new_ascendc.py` must not compute with torch. Creating tensors, reshaping and calling your
  own operator are what it is for; `torch.add`, `torch.exp` and the like are the implementation it
  is supposed to replace.
- Fuse the work into one operator rather than several.
- No element-at-a-time Python loops: use block and vector operations.
- Do not change `model.py` or the case file. They are the problem, not your working copy.
"""


def package(operator: Operator, destination: Path, base: str, resources: Path, settings: Config) -> Path:
    """Write one task package, native Harbor plus the marker that says where it came from."""
    task = destination / operator.name
    if task.exists():
        shutil.rmtree(task)
    environment, tests = task / "environment", task / "tests"
    (environment).mkdir(parents=True)
    (tests / "task").mkdir(parents=True)
    work = f"{WORKDIR}/{operator.name}"

    write_text(task / "task.toml", task_toml(operator, settings))
    write_text(task / "instruction.md", instruction(operator))
    write_json(task / "trajevo.json", {"source": "benchmark", "operator": operator.name,
                                       "non_compute": operator.non_compute})

    shutil.copy2(operator.reference, environment / "model.py")
    shutil.copy2(operator.cases, environment / operator.cases.name)
    # The agent's side carries its own tooling, so the base image needs nothing prepared in it: a
    # requirement that can only be checked on the machine that has the accelerators is one that
    # fails late and reads as the agent's fault.
    shutil.copy2(resources / "devices/gpuctl.py", environment / "gpuctl.py")
    shutil.copytree(resources / "kernel/eval", environment / "eval")
    user = settings.kernel.user
    write_text(environment / "Dockerfile", dockerfile(base, [
        "USER root",
        f"RUN mkdir -p {work} /opt/trajevo",
        f"COPY model.py {work}/model.py",
        f"COPY {operator.cases.name} {work}/{operator.cases.name}",
        f"COPY eval {EVAL_DIR}",
        f"COPY gpuctl.py {GPUCTL}",
        f"RUN printf '#!/bin/sh\\nexec python3 {GPUCTL} \"$@\"\\n' > /usr/local/bin/gpuctl"
        " && chmod +x /usr/local/bin/gpuctl",
        f"RUN chown -R {user}:{user} {WORKDIR}",
        f"USER {user}",
        f"WORKDIR {work}",
    ]))

    # The verifier's own copy of the problem: what the agent delivered is compared against this,
    # not against anything the agent could have edited.
    shutil.copy2(operator.reference, tests / "task/model.py")
    shutil.copy2(operator.cases, tests / "task" / operator.cases.name)
    write_text(tests / "task/operator", operator.name + "\n")
    if operator.non_compute:
        write_text(tests / "task/non-compute", "")
    shutil.copy2(resources / "kernel/verify.py", tests / "verify.py")
    shutil.copytree(resources / "kernel/eval", tests / "eval")
    shutil.copy2(resources / "devices/gpuctl.py", tests / "gpuctl.py")
    write_text(tests / "test.sh", "#!/bin/bash\n"
               "# Harbor's verifier entry point. Exit 2 means the judging itself could not run, so\n"
               "# Harbor records a verifier error instead of scoring the task zero.\n"
               "set -u\n"
               f"export TRAJEVO_EVAL=/tests/eval TRAJEVO_GPUCTL=/tests/gpuctl.py TRAJEVO_TASK=/tests/task\n"
               "exec python3 /tests/verify.py\n")
    write_text(tests / "Dockerfile", dockerfile(base, [
        "USER root",
        "COPY . /tests/",
        "RUN chmod +x /tests/test.sh",
        f"WORKDIR {WORKDIR}",
    ]))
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
    if only:
        by_name = {operator.name: operator for operator in found}
        if missing := [name for name in only if name not in by_name]:
            raise ConfigError(f"no such operator in the seed directory: {', '.join(missing)}; "
                              f"it holds {len(found)}, starting {', '.join(o.name for o in found[:5])}")
        return [by_name[name] for name in only]
    return found[:limit] if limit else found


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


async def import_tasks(store, config: Config, direction: str, source: Path, base: str,
                       only: list[str] | None = None, limit: int | None = None) -> dict:
    """Write a package per problem and hand each in. Each is evaluated on its own, so one that the
    solver cannot do leaves the rest alone, and the run's report reads the same as any other."""
    from trajevo.agents.deployment import ASSETS
    from trajevo.production.submit import Submission

    item = store.direction(direction)
    if item.get("source") != "import":
        raise ConfigError(f"direction {direction} does not take imported tasks: give it "
                          '`"source": "import"` in the plan')
    approved = set(config.harbor.approved_images)
    if base not in approved:
        raise ConfigError(f"the base image {base} is not approved; add it to harbor.approved_images "
                          f"(now: {', '.join(sorted(approved))})")
    picked = chosen(operators(source), only, limit)
    workspace = store.workspace(direction) / "tasks"
    workspace.mkdir(parents=True, exist_ok=True)
    submission = Submission(store, config)
    results = []
    for operator in picked:
        task = package(operator, workspace, base, ASSETS, config)
        report = await submission.submit(direction, task)
        results.append({"operator": operator.name, "status": report.get("status"),
                        "revision": report.get("key"), "why": trouble(report)})
    return {"direction": direction, "from": str(source), "base": base,
            "imported": len(results), "tasks": results}

