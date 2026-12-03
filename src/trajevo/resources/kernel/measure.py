#!/usr/bin/env python3
"""Build the delivered kernel and judge it, one case at a time.

Runs in the verifier's environment, on the machine with the device. Four steps:

1. Compile the kernel from the sources the agent delivered and install the wheel.
2. Load the reference (`Model`) and the candidate (`ModelNew`), both on the NPU, both at the
   output's own dtype (synchronised with the upstream benchmark).
3. Materialise the operator's prepared test suite (`prepared_cases.json`), seeded deterministically
   from the operator name, and drop any case the reference itself cannot run (`cases.py`).
4. Judge each case in its own `try` block, applying `postprocess_output` when the reference model
   defines one, and checking that every returned tensor is materialised on the NPU.

A case proves something only if something finite in it was compared. An output with no elements
settles its shape and nothing else, so it is reported and not counted. A kernel every one of whose
cases proved nothing has not been shown to work.

Printed as JSON on the last line, for `verify.py` to read.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import traceback

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import cases as case_builder  # noqa: E402
import compare as gate  # noqa: E402

REFERENCE = "model.py"
CANDIDATE = "model_new_ascendc.py"
PREPARED = "prepared_cases.json"
BUILD_TIMEOUT_S = float(os.environ.get("TRAJEVO_BUILD_TIMEOUT", "3600"))


class Unusable(Exception):
    """Judging could not happen. Nothing about the kernel follows from it."""


def run(argv: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
    done = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def compile_kernel(work: Path, soc: str, clean: bool = True) -> tuple[bool, str]:
    """Configure, build, package and install the delivered AscendC kernel project. A failure here
    is the kernel's — it did not compile — not ours."""
    kernel = work / "kernel"
    if not kernel.is_dir():
        return False, "no kernel/ directory was delivered"
    build = kernel / "build"
    if clean and build.exists():
        subprocess.run(["rm", "-rf", str(build)], check=False)
    build.mkdir(parents=True, exist_ok=True)
    home = os.environ.get("ASCEND_HOME_PATH", "")
    steps = [
        (["cmake", str(kernel), f"-DSOC_VERSION={soc}", f"-DASCEND_CANN_PACKAGE_PATH={home}",
          "-DCMAKE_BUILD_TYPE=Release"], build),
        (["make", f"-j{os.cpu_count() or 4}"], build),
        ([sys.executable, "setup.py", "bdist_wheel"], kernel),
    ]
    log = []
    for argv, where in steps:
        code, output = run(argv, where, BUILD_TIMEOUT_S)
        log.append(f"$ {' '.join(argv)}\n{output}")
        if code != 0:
            return False, "\n".join(log)[-6000:]
    wheels = sorted((kernel / "dist").glob("*.whl"))
    if not wheels:
        return False, "\n".join(log)[-4000:] + "\nthe build produced no wheel"
    code, output = run([sys.executable, "-m", "pip", "install", str(wheels[-1]), "--force-reinstall"],
                       kernel, BUILD_TIMEOUT_S)
    log.append(f"$ pip install {wheels[-1].name}\n{output}")
    return code == 0, "\n".join(log)[-6000:]


def load(path: Path, name: str, wanted: str):
    """The class a module defines, by name."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise Unusable(f"{path} cannot be imported")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    found = getattr(module, wanted, None)
    if found is None:
        raise Unusable(f"{path.name} defines no {wanted}")
    return module, found


def read_prepared(work: Path) -> list[dict] | None:
    """Read the prepared test suite entries (`prepared_cases.json`), or fall back to any `.json`
    case file in `work`."""
    prepared_file = work / PREPARED
    targets = [prepared_file] if prepared_file.is_file() else [
        c for c in sorted(work.glob("*.json"))
        if not c.name.endswith((".bak", "_all_case.json"))
    ]
    for candidate in targets:
        lines = []
        for line in candidate.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip():
                try:
                    lines.append(json.loads(line))
                except ValueError:
                    return None
        if lines:
            return lines
    return None


def unmaterialised_reason(output, expected_device_type: str) -> str | None:
    """Refuse lazy/meta tensors or outputs left off the accelerator when the reference returned
    a tensor on the accelerator."""
    import torch

    for where, item in gate.flatten(output):
        if not isinstance(item, torch.Tensor):
            continue
        if getattr(item, "is_meta", False):
            return f"{where}: returned a meta tensor without materialised storage"
        if item.device.type != expected_device_type:
            return f"{where}: returned on device {item.device.type!r}, expected {expected_device_type!r}"
    return None


def judge(work: Path, operator: str, non_compute: bool = False) -> dict:
    """Load both models, materialise the prepared cases, and judge each one in its own `try`."""
    import torch

    device = torch.device(os.environ.get("TRAJEVO_DEVICE", "npu"))
    sys.path.insert(0, str(work))
    build_dir = work / "kernel" / "build"
    if build_dir.is_dir():
        sys.path.insert(0, str(build_dir))

    reference_module, reference_class = load(work / REFERENCE, "kernel_reference", "Model")
    candidate_module, candidate_class = load(work / CANDIDATE, "kernel_candidate", "ModelNew")

    # Seed PyTorch deterministically per operator before `get_input_groups()` runs so the base
    # tensors match across runs.
    torch.manual_seed(case_builder.seed_of(operator, -1))
    if hasattr(reference_module, "get_input_groups"):
        groups = reference_module.get_input_groups()
    elif hasattr(reference_module, "get_inputs"):
        single = reference_module.get_inputs()
        groups = [list(single) if isinstance(single, (list, tuple)) else [single]]
    else:
        raise Unusable(f"{REFERENCE} has neither get_input_groups() nor get_inputs()")
    if not isinstance(groups, list) or not groups:
        raise Unusable("get_input_groups() returned nothing to judge on")

    if hasattr(candidate_module, "get_init_inputs"):
        raw_init = candidate_module.get_init_inputs() or []
    elif hasattr(reference_module, "get_init_inputs"):
        raw_init = reference_module.get_init_inputs() or []
    else:
        raw_init = []

    prepared_entries = read_prepared(work)
    usable = case_builder.build(reference_class, groups, raw_init, prepared_entries, operator, device)
    if not usable.cases:
        raise Unusable("no case could be run by the reference itself: " + "; ".join(usable.dropped[:5]))

    shared_ref = None
    shared_cand = None
    results, failed, proved = [], 0, 0

    for case in usable.cases:
        # Step 1: run reference in its own try — a reference failure on this case means the case
        # is unusable, not that the candidate failed.
        try:
            with torch.no_grad():
                if case.init_inputs:
                    ref_model = reference_class(*case_builder.on(case_builder.clone(case.init_inputs), device)).to(device).eval()
                else:
                    if shared_ref is None:
                        shared_ref = reference_class().to(device).eval()
                    ref_model = shared_ref
                ref_inputs = case_builder.on(case_builder.clone(case.inputs), device)
                expected = ref_model(*ref_inputs)
                if hasattr(ref_model, "postprocess_output"):
                    expected = ref_model.postprocess_output(expected, case.inputs)
        except Exception as exc:
            results.append({"case": case.index, "origin": case.origin, "status": "unusable",
                            "why": f"reference failed ({type(exc).__name__}: {exc})"})
            continue

        # Step 2: run candidate in its own try — an exception in `ModelNew` is a kernel failure on
        # this case, isolated so remaining cases still run.
        try:
            with torch.no_grad():
                if case.init_inputs:
                    cand_model = candidate_class(*case_builder.on(case_builder.clone(case.init_inputs), device)).to(device).eval()
                else:
                    if shared_cand is None:
                        shared_cand = candidate_class().to(device).eval()
                    cand_model = shared_cand
                cand_inputs = case_builder.on(case_builder.clone(case.inputs), device)
                got = cand_model(*cand_inputs)
                if hasattr(device, "type") and device.type == "npu" and hasattr(torch, "npu"):
                    torch.npu.synchronize()
                if hasattr(ref_model, "postprocess_output"):
                    got = ref_model.postprocess_output(got, case.inputs)
        except Exception as exc:
            failed += 1
            results.append({"case": case.index, "origin": case.origin, "status": "failed",
                            "evidence": True, "why": f"candidate raised {type(exc).__name__}: {exc}"})
            continue

        if bad_device := unmaterialised_reason(got, device.type):
            failed += 1
            results.append({"case": case.index, "origin": case.origin, "status": "failed",
                            "evidence": True, "why": bad_device})
            continue

        outcome = gate.compare(expected, got, non_compute=non_compute)
        if outcome.passed and outcome.evidence:
            proved += 1
        if not outcome.passed:
            failed += 1
        results.append({"case": case.index, "origin": case.origin,
                        "status": "passed" if outcome.passed else "failed",
                        "evidence": outcome.evidence, "why": outcome.why})

    if proved == 0 and failed == 0:
        # Every case was empty or all-non-finite: nothing about the arithmetic was tested.
        return {"passed": False, "cases": len(usable.cases), "proved": 0, "failed": 0,
                "dropped": usable.dropped, "results": results,
                "why": f"0 of {len(usable.cases)} cases compared finite elements (empty or non-finite outputs only)"}
    return {"passed": failed == 0 and proved > 0, "cases": len(usable.cases),
            "proved": proved, "failed": failed, "dropped": usable.dropped, "results": results}


def main() -> int:
    work = Path(os.environ.get("TRAJEVO_WORK_DIR") or (sys.argv[1] if len(sys.argv) > 1 else "."))
    operator = os.environ.get("TRAJEVO_OP", "operator")
    soc = os.environ.get("ASCENDC_SOC_VERSION", "Ascend910B3")
    non_compute = os.environ.get("TRAJEVO_NON_COMPUTE", "") == "1"
    report: dict = {"work": str(work), "operator": operator}
    if os.environ.get("TRAJEVO_SKIP_BUILD", "") == "1":
        built, log = True, "skipped build"
    else:
        built, log = compile_kernel(work, soc)
    report["compiled"] = built
    report["build_log"] = log
    if not built:
        report.update(passed=False, why="the kernel did not compile")
        print(json.dumps(report))
        return 0
    try:
        report.update(judge(work, operator, non_compute=non_compute))
    except Unusable as exc:
        report.update(usable=False, why=str(exc))
        print(json.dumps(report))
        return 2  # our problem, not the kernel's: the task is left unscored
    except Exception as exc:
        report.update(usable=False, why=f"{type(exc).__name__}: {exc}",
                      traceback=traceback.format_exc()[-4000:])
        print(json.dumps(report))
        return 2
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
