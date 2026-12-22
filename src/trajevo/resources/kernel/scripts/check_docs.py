#!/usr/bin/env python3
"""Check whether the Ascend C local API docs are really reachable in this sandbox.

Why this exists
---------------
The single-shot brief tells the solver to look an unfamiliar API up in the local Ascend C doc tree
before writing it from memory. That advice is only worth anything if the tree is actually there: the
docs live under `$ASC_DEVKIT_DIR`, which is set by the CANN toolkit install and *not* by this repo,
so on an image without a dev-kit the lookup silently finds nothing and the solver falls back to
guessing — the exact failure the advice was meant to prevent.

Rather than let the solver discover that three `find`s deep, this probe answers it in one call and
says what to do about it.

Usage (from inside the sandbox, anywhere in the operator workspace):

    python3 check_docs.py [--json]

Exit codes: 0 docs reachable, 1 not reachable, 2 the probe could not run at all.
The last line of stdout is always `CHECK_DOCS: OK|MISSING|NO_ENV|ERROR` so a caller can read the
verdict without parsing the body — the same contract as `BUILD_PROBE`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# Where the doc tree is looked for, most specific first. `$DOC_DIR/zh/api` is the render of the
# SIMD-API / adv_api / tiling reference; `examples` and `impl` are the fallbacks the skill's own
# lookup order uses when a name is not in the API index.
API_SUBDIR = Path("docs/zh/api")
EXAMPLE_SUBDIRS = (Path("examples"), Path("impl"))

SKILL_CANDIDATES = (
    Path("ops/ascendc-docs-search"),          # group dir the bundle unpacks into
    Path(".cannbot/skills/ascendc-docs-search"),  # symlink `_install_skills` plants beside it
)

TAIL = 1500


def _count_markdown(root: Path) -> int:
    try:
        return sum(1 for _ in root.rglob("*.md"))
    except OSError:
        return 0


def _skill_dir(workspace: Path) -> tuple[str | None, str]:
    """Locate the vendored docs-search skill. Returns (relative path or None, note).

    The bundle places the group under `ops/` and links it into `.cannbot/skills/`; both are tried
    because which one a reader reaches depends on how it follows symlinks, and the probe must not
    depend on either. The operator directory sits one level below the workspace root, so the search
    also walks up a few parents before concluding the skill is absent.
    """
    roots = [workspace] + list(workspace.parents)[:3]
    for root in roots:
        for rel in SKILL_CANDIDATES:
            path = root / rel
            try:
                if (path / "SKILL.md").is_file():
                    return str(path), "found"
            except OSError:
                continue
    return None, "not found under ops/ or .cannbot/skills/ near the workspace"


def _header_dirs() -> list[str]:
    """AscendC interface headers shipped with the runtime, newest CANN first.

    A devkit doc tree is optional; these headers are not, because the compiler needs them. Their
    presence means an API lookup is still possible — a declaration here is the signature the
    compiler will accept, which is exactly what someone guessing at `DataCopyPad` needs.
    """
    roots: list[Path] = []
    for pattern in ("/usr/local/Ascend/cann-*", "/usr/local/Ascend/ascend-toolkit/latest"):
        roots.extend(sorted(Path("/").glob(pattern.lstrip("/")), reverse=True))
    found: list[str] = []
    for root in roots:
        for rel in ("aarch64-linux/tikcpp/tikcfw", "x86_64-linux/tikcpp/tikcfw"):
            candidate = root / rel
            try:
                if (candidate / "interface").is_dir():
                    found.append(str(candidate))
            except OSError:
                continue
        if found:
            break
    return found


def probe(workspace: Path | None = None) -> dict:
    workspace = workspace or Path.cwd()
    devkit = os.environ.get("ASC_DEVKIT_DIR", "").strip()
    result: dict = {
        "devkit_env": devkit or None,
        "verdict": "ERROR",
        "api_docs": None,
        "api_doc_count": 0,
        "examples": None,
        "skill": None,
        "advice": "",
    }

    skill_rel, skill_note = _skill_dir(workspace)
    result["skill"] = skill_rel
    result["skill_note"] = skill_note

    # The headers are a real source of signatures even when no devkit doc tree is installed: the
    # runtime package ships the complete AscendC interface under tikcfw, and a declaration there is
    # exactly what a compiler will accept. It is checked before the doc tree is ruled out, because
    # "no docs" was previously read by the solver as "nothing to look up", which is wrong.
    headers = _header_dirs()
    result["headers"] = headers

    if not devkit:
        result["verdict"] = "HEADERS_ONLY" if headers else "NO_ENV"
        if headers:
            result["advice"] = (
                "没有 devkit 文档树（$ASC_DEVKIT_DIR 未设置），但机器的 CANN 运行包里带完整头文件：\n"
                + "\n".join(f"  {h}" for h in headers)
                + "\n查 API 用法时**直接 grep 这些头文件**，声明即编译器接受的签名：\n"
                "  grep -n 'DataCopyPad' <头文件目录>/interface/kernel_operator_data_copy_intf.h"
                "\n  grep -rn '<API名>' <头文件目录>/interface/ | head\n"
                "头文件找不到时再退回知识库与范例，并在 model_new_ascendc.py 顶部注明。"
            )
        else:
            result["advice"] = (
                "$ASC_DEVKIT_DIR 未设置，也没有找到 CANN 头文件：本次环境没有任何 API 参考。"
                "只能依赖题面里的知识库与范例；遇到不熟悉的 API 用最保守的写法，"
                "并在 model_new_ascendc.py 顶部注明该 API 未经文档核实。"
            )
        return result

    root = Path(devkit)
    if not root.is_dir():
        result["verdict"] = "HEADERS_ONLY" if headers else "NO_ENV"
        result["advice"] = (
            f"$ASC_DEVKIT_DIR={devkit} 指向的目录不存在。"
            + ("改用机器的 CANN 头文件查签名：\n" + "\n".join(f"  {h}" for h in headers)
               if headers else "也没有找到头文件，按保守写法处理。")
        )
        return result

    api = root / API_SUBDIR
    api_ok = api.is_dir() and _count_markdown(api) > 0
    if api.is_dir():
        result["api_docs"] = str(api)
        result["api_doc_count"] = _count_markdown(api)

    for rel in EXAMPLE_SUBDIRS:
        candidate = root / rel
        try:
            if candidate.is_dir():
                result["examples"] = str(candidate)
                break
        except OSError:
            continue

    if api_ok:
        result["verdict"] = "OK"
        results_line = f"{result['api_doc_count']} 篇 API 文档"
        if result["examples"]:
            results_line += f"，示例在 {result['examples']}"
        result["advice"] = (
            f"本地 API 文档可用（{results_line}）。"
            "查 API 时：先读 .cannbot/skills 或 ops/ 下 ascendc-docs-search 的 "
            "references/api-index.md 定位分类，再 find 该目录；注意带数字后缀的同名变体"
            "（Add.md / Add-25.md）功能可能完全不同。"
        )
    else:
        result["verdict"] = "MISSING"
        result["advice"] = (
            f"$ASC_DEVKIT_DIR={devkit} 存在，但 {API_SUBDIR}/ 下没有 .md 文档："
            "文档树不完整，按保守写法处理，不要凭记忆使用生僻 API。"
        )
    return result


def render(result: dict) -> str:
    lines = ["=" * 60, "Ascend C Documentation Probe", "=" * 60]
    lines.append(f"ASC_DEVKIT_DIR : {result['devkit_env'] or '(unset)'}")
    lines.append(f"API docs       : {result['api_docs'] or '(not found)'}"
                 + (f"  ({result['api_doc_count']} .md)" if result["api_doc_count"] else ""))
    lines.append(f"Examples       : {result['examples'] or '(not found)'}")
    lines.append(f"docs-search    : {result['skill'] or '(not found)'} — {result['skill_note']}")
    lines.append("-" * 60)
    lines.append(result["advice"])
    lines.append("-" * 60)
    lines.append(f"CHECK_DOCS: {result['verdict']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the Ascend C local doc tree.")
    parser.add_argument("--workspace", default=".", help="operator workspace root (default: .)")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of a report")
    args = parser.parse_args(argv)

    try:
        result = probe(Path(args.workspace))
    except Exception as exc:  # noqa: BLE001 — a probe must never be the thing that fails a delivery
        payload = {"verdict": "ERROR", "error": f"{type(exc).__name__}: {exc}"}
        print(json.dumps(payload, ensure_ascii=False) if args.json else f"CHECK_DOCS: ERROR\n{exc}")
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render(result))
    return 0 if result["verdict"] == "OK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
