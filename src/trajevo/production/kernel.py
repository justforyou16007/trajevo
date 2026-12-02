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
# A reference names its case file in its own source, or derives it from its own filename. The
# literals are what can be read without running it, and running it needs torch and a device.
NAMED_CASES = re.compile(r"""["']([A-Za-z0-9_.-]+\.json)["']""")
# How an operator's output is compared, declared by its case file in a top-level `type`. The two
# are the comparison methods the benchmark's verifier has: within tolerances that depend on the
# dtype, or bit for bit. A case file that says nothing is compared within tolerances, which is the
# forgiving direction: judging a computing operator bit for bit would reject every correct kernel,
# while comparing a data-moving one within tolerances only accepts a kernel that is already exact.
TYPES = {"compute": False, "non_compute": True}
DEFAULT_TYPE = "compute"
WORKDIR = "/app"
EVAL_DIR = "/opt/trajevo/ascend-eval"
GPUCTL = "/opt/trajevo/gpuctl.py"
# The verifier reads the reference from this name, whatever the benchmark called the file.
REFERENCE = "model.py"


@dataclass(frozen=True)
class Operator:
    name: str  # `10_Relu`, as the benchmark names it
    reference: Path  # the PyTorch model the result is compared against
    cases: Path  # the shapes and dtypes it must handle
    # Case files this reference names besides its own, which exist in the seed directory. Some of
    # the benchmark's references read a differently named file holding a different set of cases;
    # copying our own file under that name would judge the operator on cases it never asked for.
    also: tuple[Path, ...] = ()
    # Case files it names that are nowhere in the seed directory. Such a problem cannot run at all,
    # here or in the benchmark it came from.
    absent: tuple[str, ...] = ()
    # What its case file says it is, which decides how its output is compared. Never read from the
    # operator's name: an `AddRmsNormCast` computes, and a `broadcast_tensors` holds `cast` by
    # accident.
    type: str = DEFAULT_TYPE

    @property
    def non_compute(self) -> bool:
        return TYPES[self.type]

    def case_names(self) -> list[str]:
        """What to call this operator's own case file. A reference that names it asks for
        `<id>_<Name>.json`; one that derives it from its own filename asks for `model.json`, because
        the verifier requires the reference to be called `model.py`. Writing the one file under both
        names serves either without editing a reference we keep verbatim."""
        return sorted({self.cases.name, Path(REFERENCE).with_suffix(".json").name})


def declared_type(cases: Path) -> str:
    """What the case file says this operator is. Every case must say the same thing, or nothing:
    the comparison is chosen once for the whole run of them, so two answers have no meaning and
    picking one of them would be the guess this field exists to remove."""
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

It has a client for one. Write and read your files here; build and run them on a device:

```bash
gpuctl run {work} --cwd {work} -- bash {EVAL_DIR}/evaluate_ascendc.sh {work}
```

`gpuctl run` borrows a device, sends the directory to it, runs the command there and brings the
files back, then hands the device straight back. Its exit code is the command's own and its output
is the command's own, so read it as you would read a build. You need not take or return anything
yourself: a device is held while something runs on it, and there are only so many of them.

The device starts empty each time, which costs nothing here — the benchmark's script does a clean
build anyway, and everything it needs is sent with it. If a sequence of commands must share state
on one device, `gpuctl acquire` holds one until `gpuctl release`, and `run` then uses that one.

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
                                       "type": operator.type})

    shutil.copy2(operator.reference, environment / REFERENCE)
    for name in operator.case_names():
        shutil.copy2(operator.cases, environment / name)
    for other in operator.also:
        shutil.copy2(other, environment / other.name)
    # The agent's side carries its own tooling, so the base image needs nothing prepared in it: a
    # requirement that can only be checked on the machine that has the accelerators is one that
    # fails late and reads as the agent's fault.
    shutil.copy2(resources / "devices/gpuctl.py", environment / "gpuctl.py")
    shutil.copytree(resources / "kernel/eval", environment / "eval")
    user = settings.kernel.user
    write_text(environment / "Dockerfile", dockerfile(base, [
        "USER root",
        f"RUN mkdir -p {work} /opt/trajevo",
        f"COPY {REFERENCE} {work}/{REFERENCE}",
        *[f"COPY {name} {work}/{name}" for name in (*operator.case_names(), *(o.name for o in operator.also))],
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
    shutil.copy2(operator.reference, tests / "task" / REFERENCE)
    for name in operator.case_names():
        shutil.copy2(operator.cases, tests / "task" / name)
    for other in operator.also:
        shutil.copy2(other, tests / "task" / other.name)
    write_text(tests / "task/operator", operator.name + "\n")
    # The verifier reads what the operator is, rather than a flag someone set for it.
    write_text(tests / "task/type", operator.type + "\n")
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
    every = operators(source)
    picked = chosen(every, only, limit)
    unusable = [op.name for op in every if op.absent and op not in picked]
    workspace = store.workspace(direction) / "tasks"
    workspace.mkdir(parents=True, exist_ok=True)
    submission = Submission(store, config)
    results = []
    for operator in picked:
        task = package(operator, workspace, base, ASSETS, config)
        report = await submission.submit(direction, task)
        results.append({"operator": operator.name, "type": operator.type,
                        "status": report.get("status"), "revision": report.get("key"),
                        "why": trouble(report)})
    return {"direction": direction, "from": str(source), "base": base,
            "imported": len(results), "tasks": results,
            # Named rather than quietly dropped: judged as tasks they would read as the solver
            # being unable to write a kernel, which is not what went wrong.
            **({"skipped": {"reason": "their reference reads a case file the benchmark does not hold",
                            "operators": unusable}} if unusable else {})}

