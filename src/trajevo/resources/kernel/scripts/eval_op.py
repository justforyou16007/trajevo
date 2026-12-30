#!/usr/bin/env python3
"""Run the real evaluation and hand back a verdict a solver can act on.

Why this exists
---------------
`evaluate_ascendc.sh` already runs the exact judgements the verifier grades with, but it answers in
a few hundred lines of build chatter and a cann-bench MERE/MARE comparison per case. A solver reading that
has to re-derive "which case failed and what usually causes it" every
round — and the rounds are where a session's budget goes. The classification is mechanical, so it
belongs in a tool rather than in the model's context.

This is the part of the pilot's structured-failure feedback that transfers to a solver with its own
terminal: the analysis, not the orchestration. The solver still decides what to change; it no longer
has to spend a round deciding what went wrong.

The solver-side verification delegates to the verifier's `measure.py`, so its correctness, trial-2
and speedup gate match final judging (only the public case scope differs). Speedup failures are
reported as their own `SPEEDUP` kind rather than being mixed into precision failures.

Usage (from inside the sandbox, with the operator's directory beside you):

    python3 eval_op.py [--dir <op_dir>] [--non-compute] [--json] [--timeout <s>]

Exit codes: 0 the verdict is PASS, 1 it did not pass, 2 the evaluation could not run at all.
The last line of stdout is always `EVAL_OP: PASS|FAIL|<KIND>|ERROR` so a caller can read the
verdict without parsing the body — the same contract as `BUILD_PROBE` and `CHECK_DOCS`.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TAIL = 3000          # raw log kept for the failure path, in characters
RUN_TIMEOUT = 1800   # one full evaluation; the verifier allows 7200 for its own run

# Ordered: the first pattern that matches names the failure. A build error is checked before the
# precision ones because a failed build produces no comparison at all and would otherwise be read
# as "no case passed".
BUILD_ERROR = re.compile(r"(?m)^\s*(?:[^\s:]+\.(?:cpp|h|cc|cxx):\d+:\d*:?\s*(?:error|错误))")
# The human-readable per-case lines `_comparison_line` writes. The verdict is the leading word
# (`matched` / `mismatch`), not a trailing `passed=...` field — reading the wrong end made every
# passing case look like a runtime failure, because no case line matched at all.
# `allclose_ok` appears as a bare word when it holds, and as `allclose_ok=False` when it does not,
# so the value half is optional. `matched`/`mismatch` is the case verdict; `matched_ratio` and
# `MERE` follow it on the same line.
CMP_NUMERIC = re.compile(
    r"case\[(?P<case>\d+)\]:.*?(?P<ok>mismatch|matched)\b.*?allclose_ok(?:=(?P<ac>\w+))?"
    r".*?matched_ratio=(?P<mr>[0-9.]+).*?MERE=(?P<mere>[0-9.eE+-]+|n/a)"
)
# Integer and bool outputs are compared exactly and reported in their own shape: no
# `matched_ratio`/`MERE`, but an element-mismatch count. Without this pattern an int case that is
# 99% wrong reads as "no case line matched", which classify() then calls a runtime failure.
CMP_INT = re.compile(
    r"case\[(?P<case>\d+)\]:.*?unequal_elements=(?P<unequal>\d+).*?mismatch_ratio=(?P<mr>[0-9.]+)%"
)
# A NaN mask disagreement is reported in its own shape as well: how many elements were NaN on each
# side. Reading only the ratios above made such a case look like "no case line at all", which
# classify() reports as a runtime failure even though the kernel ran and returned numbers.
CMP_NAN = re.compile(
    r"case\[(?P<case>\d+)\]:.*?NaN mask mismatch: ref=(?P<ref>\d+)/(?P<total>\d+), cand=(?P<cand>\d+)/"
)
MAX_ABS = re.compile(r"max_abs_diff=(?P<v>[0-9.eE+-]+)")
RESULT_LINE = re.compile(r"^Result:\s*(?P<v>pass|fail)\s*$", re.MULTILINE)

# What each failure pattern usually means, phrased as the change to make. Kept generic on purpose:
# a suggestion that is wrong for the operator is worse than none, so each one names the *check* the
# solver should perform, not a patch.
ADVICE = {
    "tiny": ("误差集中在接近 0 的值上", [
        "检查小值域精度：累加器是否停在 fp16（应升 fp32 再 Cast 回）",
        "检查是否用绝对误差比较接近 0 的结果而没有先 Cast 到 fp32",
        "检查 x*x / 1/x / exp 一类运算是否在 fp16 下先做再升精度",
    ]),
    "ratio": ("cann-bench 正常域 MARE/MERE 仍超阈值", [
        "多半是尾部/非对齐块算错：DataCopyPad 的 blockLen 单位是字节，不是元素",
        "检查最后一个 tile 的边界：取 min(tileSize, remaining) 后是否仍按满 tile 处理",
        "检查多核切分时每核负责的元素区间是否有重叠或遗漏",
    ]),
    "allclose": ("cann-bench 精度判定未通过", [
        "对比失败 case 的 dtype 分支：fp16/bf16/fp8 的阈值是否走对",
        "检查归约（sum/max/argmax）的初值和跨核合并是否正确",
        "检查输出写入位置：是否所有核都写到了自己的那一段，没有互相覆盖",
    ]),
    "speedup": ("精度通过但加速比低于阈值", [
        "先确认 correctness 已全部通过；再优化 kernel 的核数切分、tile 大小与双缓冲",
        "对照 torch.compile 基线，重点排查单核运行、未开双缓冲、重复搬运和过多同步",
        "检查分组 msprof 计时是否真的包含 NPU 任务（0 NPU task 会被判失败）",
    ]),
    "compile": ("编译失败", [
        "先跑 build_probe.py 看精简后的 文件:行: 错误",
        "检查 CMakeLists/setup.py 被覆盖的安装包名与符号是否一致",
        "确认 SOC_VERSION/ASCEND_HOME_PATH 环境与头文件路径正确",
    ]),
    "stub": ("op_kernel 里没有真实计算", [
        "计算主体必须在 op_kernel 的 device 侧完成（TQue/LocalTensor 向量指令/DataCopy）",
        "op_host 只做 shape 校验、tiling 和 EXEC_KERNEL_CMD，不要在里面调 ATen 算子",
        "对照题面的 worked example 补齐 device 侧实现（照它的 TQue/DataCopy 结构写）",
    ]),
    "timeout": ("评测超时", [
        "检查是否存在没有出口的循环，或者 tile 尺寸大到单次迭代跑不完",
        "检查核数切分：只用了单核时把数据按 GetBlockIdx()/GetBlockNum() 分给全部 AIV",
    ]),
}


def _find_eval_script(op_dir: Path) -> Path | None:
    """Locate `evaluate_ascendc.sh`. The packaging step copies the benchmark's evaluation resources
    to `<op>/eval/`; a `cannbench2/` subdirectory or a sibling placement is also accepted, so the
    tool keeps working whichever layout the packaging happens to use."""
    candidates = [
        op_dir / "eval" / "evaluate_ascendc.sh",
        op_dir / "eval" / "cannbench2" / "evaluate_ascendc.sh",
        op_dir.parent / "eval" / "evaluate_ascendc.sh",
        op_dir.parent / "eval" / "cannbench2" / "evaluate_ascendc.sh",
        Path.cwd() / "eval" / "evaluate_ascendc.sh",
    ]
    env = os.environ.get("EVAL_ASCENDC_SCRIPT", "").strip()
    if env:
        candidates.insert(0, Path(env))
    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def _run_eval(script: Path, op_dir: Path, non_compute: bool, timeout: float) -> tuple[int, str]:
    """Run the evaluation, keeping the JSON report the verifier writes rather than its stdout.

    `verification_ascendc.py --json-file` is used when the script under test exposes it; the batched
    stdout is the fallback. Either way the return value is (exit code, combined output).
    """
    argv = ["bash", str(script), str(op_dir)]
    if non_compute:
        argv.append("--non-compute")
    env = dict(os.environ)
    env.setdefault("WORKDIR", str(op_dir.parent))
    env.setdefault("ASCENDC_SOC_VERSION", soc_version())
    # `evaluate_ascendc.sh` calls a bare `python`, so whichever comes first on PATH decides whether
    # `import torch` works at all. Prefer an interpreter that can actually import torch_npu; fall
    # back to this process's own interpreter when nothing proves usable.
    usable = _python_with_torch()
    if usable:
        env["PATH"] = os.path.dirname(usable) + os.pathsep + env.get("PATH", "")
        env["PYTHON"] = usable
    try:
        done = subprocess.run(argv, cwd=str(op_dir.parent), capture_output=True, text=True,
                              timeout=timeout, env=env)
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        err = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
        return 124, out + err + f"\n(evaluation timed out after {timeout:.0f}s)"
    except FileNotFoundError as exc:
        return 127, f"{exc}"
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def _python_with_torch() -> str | None:
    """The first interpreter on PATH that can import torch and torch_npu.

    A sandbox often carries several Pythons (the image's, a conda env's, CANN's), and only some have
    the NPU runtime installed. The evaluation script calls a bare `python`, so this is what decides
    whether the run gets as far as comparing numbers or dies on `No module named 'torch'`.
    """
    seen: set[str] = set()
    for candidate in (sys.executable, "python3", "python"):
        for directory in os.environ.get("PATH", "").split(os.pathsep):
            path = os.path.join(directory, os.path.basename(candidate))
            if not path or path in seen or not os.access(path, os.X_OK):
                continue
            seen.add(path)
            try:
                probe = subprocess.run([path, "-c", "import torch, torch_npu"], capture_output=True,
                                       timeout=60)
                if probe.returncode == 0:
                    return path
            except (OSError, subprocess.SubprocessError):
                continue
    return None


def soc_version() -> str:
    """The SoC name the AscendC compiler expects: the card's model, lowercased.

    `evaluate_ascendc.sh` defaults to `Ascend910B2`, but `ascendc.cmake` matches `SOC_VERSION`
    against a lowercase list (`ascend910b2`, `ascend910b1`, …) and fails with a wall of valid names
    when it does not match. Asking the card beats guessing, and a lookup failure falls back to the
    lowercase spelling of the usual default rather than to the script's wrong-case one.
    """
    try:
        out = subprocess.run(["npu-smi", "info"], capture_output=True, text=True, timeout=20).stdout
        # The card reports `910B2`; the compiler wants `ascend910b2`, so the prefix is added here
        # rather than read from the string.
        model = re.search(r"\b(910[A-Za-z0-9]*)\b", out)
        if model:
            return "ascend" + model.group(1).lower()
    except (FileNotFoundError, subprocess.SubprocessError):
        pass
    return "ascend910b2"


def _measure_report(log: str) -> dict | None:
    """Last JSON report from the measure-delegating solver verification script."""
    for line in reversed(log.strip().splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            found = json.loads(line)
        except ValueError:
            continue
        if isinstance(found, dict) and "passed" in found and any(
            key in found for key in ("results", "failures", "compiled", "degraded", "reason", "why", "usable")
        ):
            return found
    return None


def _classify_report(report: dict, returncode: int = 0) -> tuple[str, list[str]]:
    if report.get("usable") is False or returncode == 2:
        reason = report.get("reason") or report.get("why") or (report.get("failures") or ["evaluation could not run"])[0]
        return "error", [f"评测无法运行（基础设施/配置问题）：{str(reason)[:600]}"]
    if report.get("degraded"):
        reason = str((report.get("failures") or ["degradation check failed"])[0])
        return "stub", [f"退化检测未通过：{reason[:500]}"] + list(ADVICE["stub"][1])
    if report.get("compiled") is False:
        build_log = str(report.get("build_log") or "")
        errors = BUILD_ERROR.findall(build_log)
        if errors:
            return "compile", [f"编译错误：{e.strip()}" for e in errors[:5]] + list(ADVICE["compile"][1])
        lines = [line.strip() for line in build_log.splitlines() if line.strip()]
        return "compile", ["编译失败：" + " | ".join(lines[-5:])[:800]] + list(ADVICE["compile"][1])
    if report.get("passed"):
        return "pass", []
    failures = [str(x) for x in (report.get("failures") or []) if str(x).strip()]
    results = report.get("results") or []
    if not failures:
        failures = [f"case {r.get('case')} ({r.get('origin', 'default')}): {r.get('why', 'failed')}"
                    for r in results if isinstance(r, dict) and r.get("status") != "passed"]
    if not failures and report.get("reason"):
        failures = [str(report["reason"])]
    if not failures and report.get("why"):
        failures = [str(report["why"])]
    if failures and any(text in failures[0] for text in ("NPU device is not available", "task directory not found",
                                                         "case metadata file not found")):
        return "error", [f"评测无法运行：{failures[0][:600]}"]
    perf = report.get("performance")
    if isinstance(perf, dict) and not perf.get("passed", True):
        return "speedup", [
            f"（加速比不足）{perf.get('why') or perf.get('geomean_speedup')}"
        ] + list(ADVICE["speedup"][1])
    if not failures:
        return "precision", ["验证未通过，但报告没有给出具体 case 原因"]
    first = failures[0]
    if "candidate raised" in first or "Error:" in first:
        return "runtime", failures[:4]
    if "NaN" in first:
        return "precision", [
            f"（NaN 掩码不一致）{first[:400]}",
            "检查除零、0/0、log(0)、未初始化读取；饱和/掩码边界是否与参考一致",
        ]
    if "small-value" in first or "小值域" in first:
        return "precision", [f"（小值域精度）{first[:400]}"] + list(ADVICE["tiny"][1])
    if "trial-2" in first or "anti-cache" in first:
        return "precision", [f"（防缓存检查）{first[:400]}"] + list(ADVICE["ratio"][1])
    return "precision", [f"（精度判定未通过）{first[:500]}"] + list(ADVICE["allclose"][1])


def classify(log: str, returncode: int) -> tuple[str, list[str]]:
    """Name the failure and say what to check. Returns (kind, must_fix)."""
    if returncode == 124:
        return "timeout", list(ADVICE["timeout"][1])

    report = _measure_report(log)
    if report is not None:
        return _classify_report(report, returncode)
    if returncode == 2:
        return "error", _runtime_advice(log)

    if BUILD_ERROR.search(log):
        errors = BUILD_ERROR.findall(log)
        return "compile", [f"编译错误：{e.strip()}" for e in errors[:5]]

    if re.search(r"stub_kernel|空 kernel|kernel 入口为空", log, re.IGNORECASE):
        return "stub", list(ADVICE["stub"][1])

    # An integer output that differs at all is a precision failure, not a crash: the verifier
    # compares those bit-for-bit and reports a mismatch ratio.
    int_failures = [m for m in CMP_INT.finditer(log) if float(m.group("mr")) > 0]
    nan_failures = [m for m in CMP_NAN.finditer(log) if m.group("ref") != m.group("cand")]
    failures = [m for m in CMP_NUMERIC.finditer(log) if m.group("ok") == "mismatch"]
    if nan_failures:
        first = nan_failures[0]
        return "precision", [
            f"（NaN 掩码不一致）case[{first.group('case')}] 参考侧 "
            f"{first.group('ref')} 个 NaN，候选侧 {first.group('cand')} 个——多产生或漏产生了 NaN",
            "检查除零、0/0、log(0)、未初始化读取；饱和/掩码边界是否与参考一致",
            "参考侧为 0 个 NaN 时，任何 NaN 都是实现引入的：优先看该 case 的 dtype 与边界值分支",
        ]
    if int_failures and not failures:
        worst = max(float(m.group("mr")) for m in int_failures)
        case = int_failures[0].group("case")
        return "precision", [
            f"（整数/bool 输出逐位不匹配）case[{case}] 有 {worst:.1f}% 元素与参考不同",
            "整型输出必须逐位复现参考的 fp32 运算序列：求值顺序、round 语义（round-half-even）、",
            "不得引入 fp16/重排/融合等改变末位的中间步骤",
            "检查该 case 的 dtype 分支是否真的走到了（int64 不走向量原语，用 Cast/标量方案）",
        ]

    if not failures:
        # The verifier prints its own one-word verdict; trust it over the absence of case lines,
        # which is what a passing run looks like too.
        verdict = RESULT_LINE.search(log)
        if verdict and verdict.group("v") == "pass":
            return "pass", []
        if returncode != 0:
            return "runtime", _runtime_advice(log)
        return "pass", []

    # The three precision syndromes want different fixes, and handing the solver all of them would
    # dilute the one that matters. Rank by what the numbers say and return a single group: a small
    # worst-case error is the fp16-accumulator signature and outranks the rest; otherwise a low match
    # ratio means the tail/block boundary is wrong; otherwise it is a plain elementwise mismatch.
    worst = 0.0
    for m in failures:
        mex = MAX_ABS.search(log[max(0, m.start() - 400):m.end()])
        value = safe_float(mex.group("v")) if mex else None
        worst = max(worst, value or 0.0)
    ratio_bad = any(float(m.group("mr")) < 0.9 for m in failures)

    if 0 < worst < 1e-2:
        return "precision", ["（最可能是小值域精度）" + ADVICE["tiny"][0]] + list(ADVICE["tiny"][1])
    if ratio_bad:
        return "precision", ["（最可能是尾部/块边界）" + ADVICE["ratio"][0]] + list(ADVICE["ratio"][1])
    return "precision", ["（逐元素容差违例）" + ADVICE["allclose"][0]] + list(ADVICE["allclose"][1])


def _runtime_advice(log: str) -> list[str]:
    """The concrete exception first, then where to look next.

    A runtime failure carries no case-level comparison, so the only useful thing to hand back is the
    exception itself — quoting it saves the solver from re-reading the log to find the one line that
    matters, which is the whole point of this tool.
    """
    advice: list[str] = []
    # A Python exception's last line is `Type: message`; the verifier also reports `ValueError: ...`
    # and similar directly inside its report body.
    error = re.search(r"(?m)^\s*((?:[A-Za-z_][\w.]*(?:Error|Exception)|AssertionError|RuntimeError|"
                      r"ValueError|TypeError|ImportError|AttributeError|KeyError))\s*:\s*(.+)$", log)
    if error:
        advice.append(f"评测报错：{error.group(1)}: {error.group(2).strip()[:300]}")
    fatal = re.search(r"(?m)^\s*(Segmentation fault|core dumped|Killed|signal \d+)", log)
    if fatal:
        advice.append(f"进程异常终止（{fatal.group(1)}）：多半是 kernel 越界写 UB 或访问了未分配内存，"
                      "检查对 LocalTensor 的偏移计算和 tile 边界")
    advice += [
        "先跑 build_probe.py 确认 .so 能 load_library（schema 不匹配、undefined symbol 只有加载才报）",
        "再看 model_new_ascendc.py 的 forward：参数顺序、dtype、是否真的调用了 torch.ops.npu.<op>",
    ]
    return advice[:4]


def safe_float(text: str | None) -> float | None:
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _save_log(log: str) -> str:
    """Keep the raw evaluation output beside the verdict.

    The classified `must_fix` is what a person reads, but a repair round needs the uncondensed
    evidence: the failing case lines, the compiler diagnostics, the per-region summaries. Writing
    the log next to the report lets that round quote it without running the evaluation again.
    """
    path = Path(".eval_log.txt")
    try:
        path.write_text(log, encoding="utf-8", errors="replace")
        return str(path.resolve())
    except OSError:
        return ""


def summarize(log: str, returncode: int) -> dict:
    kind, must_fix = classify(log, returncode)
    log_file = _save_log(log)
    failed = []
    report = _measure_report(log)
    if report is not None:
        for item in report.get("results") or []:
            if not isinstance(item, dict) or item.get("status") == "passed":
                continue
            failed.append({
                "case": item.get("case"),
                "origin": item.get("origin"),
                "why": str(item.get("why") or item.get("status") or "")[:500],
            })
        if not failed:
            for text in (report.get("failures") or [])[:10]:
                failed.append({"why": str(text)[:500]})
        speedup = None
        perf = report.get("performance")
        if isinstance(perf, dict):
            speedup = safe_float(str(perf.get("geomean_speedup")))
        return {
            "verdict": "PASS" if kind == "pass" else kind.upper(),
            "kind": kind,
            "returncode": returncode,
            "failed_cases": failed[:10],
            "must_fix": must_fix,
            "speedup": speedup,
            "log_file": log_file,
            "next": ("交付即可。" if kind == "pass" else
                     "按 must_fix 逐条改，改完重跑本工具；同一条建议连续两轮还失败就换思路，"
                     "并回读知识库对应小节。"),
        }
    for m in CMP_NUMERIC.finditer(log):
        if m.group("ok") != "mismatch":
            continue
        mex = MAX_ABS.search(log[max(0, m.start() - 400):m.end()])
        failed.append({
            "case": int(m.group("case")),
            "matched_ratio": safe_float(m.group("mr")),
            "MERE": safe_float(m.group("mere")),
            "allclose_ok": (m.group("ac") or "true").lower() == "true",
            "max_abs_diff": safe_float(mex.group("v")) if mex else None,
        })
    for m in CMP_INT.finditer(log):
        if float(m.group("mr")) <= 0:
            continue
        mex = MAX_ABS.search(log[max(0, m.start() - 400):m.end()])
        failed.append({
            "case": int(m.group("case")),
            "integer_mismatch_pct": safe_float(m.group("mr")),
            "unequal_elements": int(m.group("unequal")),
            "max_abs_diff": safe_float(mex.group("v")) if mex else None,
        })
    for m in CMP_NAN.finditer(log):
        if m.group("ref") == m.group("cand"):
            continue
        failed.append({
            "case": int(m.group("case")),
            "nan_ref": int(m.group("ref")),
            "nan_cand": int(m.group("cand")),
            "total": int(m.group("total")),
        })
    speedup = None
    match = re.search(r"speedup[=: ]+(?P<v>[0-9.]+)", log)
    if match:
        speedup = safe_float(match.group("v"))
    return {
        "verdict": "PASS" if kind == "pass" else kind.upper(),
        "kind": kind,
        "returncode": returncode,
        "failed_cases": failed[:10],
        "must_fix": must_fix,
        "speedup": speedup,
        "log_file": log_file,
        "next": ("交付即可。" if kind == "pass" else
                 "按 must_fix 逐条改，改完重跑本工具；同一条建议连续两轮还失败就换思路，"
                 "并回读知识库对应小节。"),
    }


def render(result: dict, log: str) -> str:
    lines = ["=" * 60, "Operator Evaluation", "=" * 60]
    lines.append(f"Verdict    : {result['verdict']}")
    if result["failed_cases"]:
        lines.append(f"Failed     : {len(result['failed_cases'])} case(s)")
        for i, case in enumerate(result["failed_cases"][:5], 1):
            detail = ", ".join(f"{k}={v}" for k, v in case.items() if v is not None)
            lines.append(f"  [{i}] {detail}")
    if result["speedup"] is not None:
        lines.append(f"Speedup    : {result['speedup']}x")
    if result["must_fix"]:
        lines.append("-" * 60)
        lines.append("What to check:")
        for i, item in enumerate(result["must_fix"], 1):
            lines.append(f"  {i}. {item}")
    if result["kind"] not in ("pass",):
        lines.append("-" * 60)
        lines.append("Log tail:")
        lines.append(log[-TAIL:])
    lines.append("-" * 60)
    lines.append(result["next"])
    lines.append(f"EVAL_OP: {result['verdict']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate the operator and classify the failure.")
    parser.add_argument("--dir", default=".", help="operator directory (default: .)")
    parser.add_argument("--non-compute", action="store_true", help="bit-exact comparison")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of a report")
    parser.add_argument("--timeout", type=float, default=RUN_TIMEOUT, help="evaluation timeout, s")
    args = parser.parse_args(argv)

    op_dir = Path(args.dir).resolve()
    script = _find_eval_script(op_dir)
    if script is None:
        payload = {"verdict": "ERROR", "kind": "error",
                   "error": "evaluate_ascendc.sh not found beside this operator"}
        print(json.dumps(payload, ensure_ascii=False) if args.json else
              "找不到 evaluate_ascendc.sh：确认它在算子的 eval/ 目录下，或用 EVAL_ASCENDC_SCRIPT 指定。\n"
              "EVAL_OP: ERROR")
        return 2

    returncode, log = _run_eval(script, op_dir, args.non_compute, args.timeout)
    result = summarize(log, returncode)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render(result, log))
    return 0 if result["kind"] == "pass" else (2 if result["kind"] in ("error", "timeout") else 1)


if __name__ == "__main__":
    raise SystemExit(main())
