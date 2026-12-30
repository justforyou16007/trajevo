"""Pre-sampling operator screening against the target Ascend NPU hardware architecture.

Before `trajevo import` builds test suites or leases NPU sandboxes for a list of benchmark
operators, this module inspects each operator (`model.py` + seed `.json`) together with the
hardware specifications from `cannbot-skills/ops/npu-arch` and asks the configured judge model
whether the operator is a valid, worthwhile AscendC kernel task for the target architecture
(A2 / A3 / A5 / etc.).

Decisions are cached under `<project_root>/.trajevo/kernel_screen/<arch>/<operator>.json` keyed
by a digest of the operator source, seed cases, target architecture, and screening prompt version
so re-running an import never pays for the same screening call twice.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import tarfile
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import ClientError, ClientSession, ClientTimeout
from filelock import FileLock

from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import read_json, write_json

if TYPE_CHECKING:
    from trajevo.agents.deployment import Deployment
    from trajevo.production.kernel import Operator

PROMPT_VERSION = "v1"
TIMEOUT_S = 600
SOURCE_CHAR_LIMIT = 18_000
CASES_SAMPLE_LIMIT = 20

# Canonical architecture product families grounded in `cannbot-skills/ops/npu-arch`.
ARCH_ALIASES: dict[str, str] = {
    "a2": "A2",
    "atlas a2": "A2",
    "910b": "A2",
    "ascend910b": "A2",
    "ascend910b1": "A2",
    "ascend910b2": "A2",
    "ascend910b2c": "A2",
    "ascend910b3": "A2",
    "ascend910b4": "A2",
    "dav_2201": "A2",
    "dav-c220": "A2",
    "a3": "A3",
    "atlas a3": "A3",
    "910_93": "A3",
    "ascend910_93": "A3",
    "ascend910_9362": "A3",
    "ascend910_9372": "A3",
    "ascend910_9381": "A3",
    "ascend910_9382": "A3",
    "ascend910_9391": "A3",
    "ascend910_9392": "A3",
    "a5": "A5",
    "atlas a5": "A5",
    "950": "A5",
    "ascend950": "A5",
    "ascend950dt": "A5",
    "ascend950pr": "A5",
    "dav_3510": "A5",
    "dav-c310": "A5",
    "310p": "310P",
    "ascend310p": "310P",
    "ascend310p1": "310P",
    "ascend310p3": "310P",
    "dav_2002": "310P",
    "310b": "310B",
    "ascend310b": "310B",
    "dav_3002": "310B",
}

ARCH_DISPLAY: dict[str, str] = {
    "A2": "Atlas A2 (Ascend910B1~B4 / DAV_2201 / dav-c220)",
    "A3": "Atlas A3 (Ascend910_93 / DAV_2201 / dav-c220)",
    "A5": "Atlas A5 (Ascend950DT / Ascend950PR / DAV_3510 / dav-c310)",
    "310P": "Atlas 310P (Ascend310P / DAV_2002)",
    "310B": "Atlas 310B (Ascend310B / DAV_3002)",
}

SYSTEM_PROMPT = """\
You are an Ascend NPU kernel engineering reviewer screening candidate PyTorch operator tasks \
BEFORE spending NPU sandbox budget to generate AscendC kernel trajectories.

You will be given:
1. The target Ascend NPU hardware architecture specification (extracted directly from \
`cannbot-skills/ops/npu-arch`).
2. One candidate operator's PyTorch reference implementation (`model.py`).
3. A summary of the operator's seed test cases (dtypes, shapes, ranks, operator type).
4. The verifier's performance requirement (the delivered AscendC kernel must pass full \
correctness AND achieve > `min_speedup`x speedup over `torch.compile` on the target NPU).

Decide whether this operator task should be KEPT (`"keep": true`) or FILTERED OUT (`"keep": false`).

Filter out (`"keep": false`) when ANY of the following clearly holds for the target architecture:
- `arch_unsupported`: The operator relies on data types, precision formats, or hardware execution \
features that the target NPU architecture does NOT support (for example: FP8 / MXFP8 / MXFP4 / \
HiF8 / SIMT-specific kernels on Atlas A2/A3 which only have DAV_2201 without FP8/SIMT).
- `no_kernel_value`: The operator has no meaningful device compute suitable for a custom AscendC \
kernel — e.g. pure zero-copy view/metadata/shape manipulation, pure Python host control flow, \
external non-NPU library calls, or trivial ops that cannot realistically beat `torch.compile`.
- `broken_or_invalid`: The reference `Model` is clearly broken, non-deterministic in a way that \
cannot be verified, or incompatible with Ascend NPU execution.

Keep (`"keep": true`) when the operator performs genuine tensor computation (elementwise, \
reduction, normalization, activation, matmul, conv, attention, pooling, sorting, indexing, \
fused ops, etc.) whose dtypes and semantics are supported on the target NPU architecture and \
where a well-engineered AscendC kernel has a realistic path to run accurately and fast.

When uncertain on a borderline compute operator that IS supported on the target hardware, prefer \
`"keep": true` so valid operators are not falsely discarded.

Reply with a single JSON object only (no markdown fences, no extra prose):
{
  "keep": true or false,
  "category": "ok" | "arch_unsupported" | "no_kernel_value" | "broken_or_invalid",
  "reason": "one or two concise sentences explaining the hardware/operator basis for the decision"
}
"""


def normalize_arch(arch: str | None) -> str:
    """Normalize user-provided architecture names (`a2`, `Ascend910B3`, `Ascend910_93`, `A5`, ...)
    to a canonical product family label (`A2`, `A3`, `A5`, `310P`, `310B`), falling back to the
    trimmed input if it names a custom/newer architecture."""
    raw = (arch or "").strip()
    if not raw:
        return "A2"
    lowered = raw.lower()
    if lowered in ARCH_ALIASES:
        return ARCH_ALIASES[lowered]
    for prefix, family in (
        ("ascend910_93", "A3"),
        ("ascend910b", "A2"),
        ("ascend950", "A5"),
        ("ascend310p", "310P"),
        ("ascend310b", "310B"),
    ):
        if lowered.startswith(prefix):
            return family
    return raw


def _read_npu_arch_docs(resources: Path, skills_dir: str | None = None) -> dict[str, str]:
    """Read `ops/npu-arch/SKILL.md` and `ops/npu-arch/references/npu-hardware-params.md` from a
    host `skills_dir` override if configured, else from the bundled `cannbot/skills.tar.gz`."""
    wanted = {
        "SKILL.md": ("skills/npu-arch/SKILL.md", "ops/npu-arch/SKILL.md", "npu-arch/SKILL.md"),
        "npu-hardware-params.md": (
            "skills/npu-arch/references/npu-hardware-params.md",
            "ops/npu-arch/references/npu-hardware-params.md",
            "npu-arch/references/npu-hardware-params.md",
        ),
    }
    docs: dict[str, str] = {}

    if skills_dir:
        root = Path(skills_dir).expanduser().resolve()
        if root.is_dir():
            for key, rels in wanted.items():
                for rel in rels:
                    candidate = root / rel
                    if candidate.is_file():
                        docs[key] = candidate.read_text(encoding="utf-8", errors="replace")
                        break

    if len(docs) < len(wanted):
        archive = resources / "kernel/cannbot/skills.tar.gz"
        if archive.is_file():
            with tarfile.open(archive, "r:gz") as tf:
                by_name = {member.name.lstrip("./"): member for member in tf.getmembers() if member.isfile()}
                for key, rels in wanted.items():
                    if key in docs:
                        continue
                    for rel in rels:
                        member = by_name.get(rel)
                        if member is not None:
                            extracted = tf.extractfile(member)
                            if extracted is not None:
                                docs[key] = extracted.read().decode("utf-8", errors="replace")
                                break
    return docs


def load_arch_spec(arch: str, resources: Path, skills_dir: str | None = None) -> str:
    """Assemble the target hardware specification text from `cannbot-skills/ops/npu-arch`."""
    family = normalize_arch(arch)
    display = ARCH_DISPLAY.get(family, family)
    docs = _read_npu_arch_docs(resources, skills_dir)
    parts = [f"Target Hardware Architecture: {family} — {display} (requested: {arch or 'A2'})"]
    if "SKILL.md" in docs:
        parts.append("--- ops/npu-arch/SKILL.md ---\n" + docs["SKILL.md"].strip())
    if "npu-hardware-params.md" in docs:
        parts.append("--- ops/npu-arch/references/npu-hardware-params.md ---\n" + docs["npu-hardware-params.md"].strip())
    if len(parts) == 1:
        raise ConfigError("could not locate ops/npu-arch specification in skills_dir or bundled skills.tar.gz")
    return "\n\n".join(parts)


def summarize_cases(cases_path: Path, *, include_attrs: bool = False) -> str:
    """Compact summary of an operator's seed `.json` cases (dtypes, ranks, shapes, sample rows)."""
    dtypes: set[str] = set()
    ranks: set[int] = set()
    samples: list[str] = []
    total = 0
    for line in cases_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        total += 1
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            inputs = row.get("inputs") or []
            if isinstance(inputs, list):
                shapes = []
                for inp in inputs:
                    if not isinstance(inp, dict):
                        continue
                    dt = inp.get("dtype")
                    if dt:
                        dtypes.add(str(dt))
                    shape = inp.get("shape")
                    if isinstance(shape, list):
                        ranks.add(len(shape))
                        shapes.append(f"{inp.get('name', 'x')}:{dt or ''}{shape}")
                    elif include_attrs and "value" in inp:
                        shapes.append(f"{inp.get('name', 'attr')}={str(inp['value'])[:100]}")
                if len(samples) < CASES_SAMPLE_LIMIT and shapes:
                    samples.append(", ".join(shapes))
    header = (
        f"Seed cases: {total} total | "
        f"dtypes={sorted(dtypes) or ['unspecified']} | "
        f"ranks={sorted(ranks) or ['unspecified']}"
    )
    if not samples:
        return header
    return header + "\nSample cases:\n" + "\n".join(f"- {item}" for item in samples)


def screen_digest(operator: Operator, arch: str, min_speedup: float) -> str:
    """Cache key tying a screening verdict to the exact operator, architecture, and threshold."""
    h = hashlib.sha256()
    h.update(f"version={PROMPT_VERSION}\narch={normalize_arch(arch)}\nmin_speedup={min_speedup:.4f}\n".encode())
    h.update(f"name={operator.name}\ntype={operator.type}\n".encode())
    h.update(operator.reference.read_bytes())
    h.update(b"\n--CASES--\n")
    h.update(operator.cases.read_bytes())
    return h.hexdigest()[:16]


def cache_path(project_root: Path, arch: str, operator_name: str) -> Path:
    return project_root / ".trajevo" / "kernel_screen" / normalize_arch(arch) / f"{operator_name}.json"


def parse_verdict(text: str) -> dict:
    """Parse the screening agent's JSON reply."""
    try:
        data = json.loads(text[text.index("{"):text.rindex("}") + 1])
    except ValueError:
        return {"graded": False, "keep": False, "category": "parse_error",
                "reason": "screening response was not JSON: " + text[-400:]}
    if not isinstance(data, dict) or not isinstance(data.get("keep"), bool):
        return {"graded": False, "keep": False, "category": "parse_error",
                "reason": "screening response missing boolean `keep` field"}
    category = str(data.get("category") or ("ok" if data["keep"] else "filtered")).strip()
    reason = " ".join(str(data.get("reason") or "").split())[:500]
    return {"graded": True, "keep": data["keep"], "category": category, "reason": reason}


def build_user_prompt(operator: Operator, arch_spec: str, min_speedup: float) -> str:
    source = operator.reference.read_text(encoding="utf-8", errors="replace")
    if len(source) > SOURCE_CHAR_LIMIT:
        source = source[:SOURCE_CHAR_LIMIT] + f"\n# ... [{len(source) - SOURCE_CHAR_LIMIT} chars omitted]"
    cases_summary = summarize_cases(operator.cases)
    speedup_line = (
        f"Verifier speedup gate: delivered AscendC kernel must achieve > {min_speedup}x speedup "
        f"over `torch.compile` (geomean across all normal cases)."
        if min_speedup > 0 else
        "Verifier speedup gate: disabled (correctness only)."
    )
    return (
        f"{arch_spec}\n\n"
        f"=== Candidate Operator ===\n"
        f"Name: {operator.name}\n"
        f"Declared type: {operator.type}\n"
        f"{speedup_line}\n\n"
        f"=== Seed Cases Summary ===\n{cases_summary}\n\n"
        f"=== Reference Source ({operator.reference.name}) ===\n"
        f"```python\n{source}\n```\n"
    )


def resolve_model_call(config: Config, deployment: Deployment | None, call_id: str) -> tuple[str, dict[str, str], str]:
    """Resolve `(messages_url, headers, model)` for the `judge` role.

    When a gateway deployment is provided and already running, route through it; otherwise call the
    configured upstream endpoint directly so host-side screening works even on machines without
    Docker (where `trajevo import` runs with a remote sandbox provider).
    """
    role = config.role("judge")
    model = role.model or config.model
    if deployment is not None:
        try:
            deployment.store.reload()
        except OSError:
            pass
        gateway = (deployment.store.data.get("services") or {}).get("gateway") or {}
        if gateway.get("port"):
            env = deployment.model_env("judge", call_id, local=True)
            return (
                env["ANTHROPIC_BASE_URL"].rstrip("/") + "/v1/messages",
                {"x-api-key": env["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"},
                model,
            )
    endpoint = config.endpoints[role.endpoint]
    base = endpoint.upstream.rstrip("/")
    url = base + ("/messages" if base.endswith("/v1") else "/v1/messages")
    headers = {"anthropic-version": "2023-06-01"}
    if endpoint.api_key is not None:
        secret = endpoint.api_key.get_secret_value()
        if endpoint.auth_header in ("both", "bearer"):
            headers["Authorization"] = f"Bearer {secret}"
        if endpoint.auth_header in ("both", "x-api-key"):
            headers["x-api-key"] = secret
    return url, headers, model


async def judge_message(url: str, headers: dict[str, str], body: dict) -> tuple[str, bool]:
    """Host-side judge transport shared by architecture screening and difficulty grading."""
    async with ClientSession(timeout=ClientTimeout(total=TIMEOUT_S), trust_env=True) as client:
        async with client.post(url, json=body, headers=headers) as response:
            payload = await response.json(content_type=None)
            if response.status != 200:
                raise ClientError(f"HTTP {response.status}: {str(payload)[:300]}")
    if not isinstance(payload, dict) or not isinstance(payload.get("content"), list):
        raise ValueError("missing judge message content")
    text = "".join(block["text"] for block in payload["content"]
                   if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str))
    return text, payload.get("stop_reason") == "max_tokens"


async def screen_operator(
    operator: Operator,
    arch: str,
    arch_spec: str,
    config: Config,
    deployment: Deployment | None,
    project_root: Path,
    min_speedup: float,
) -> dict:
    """Screen a single operator against `arch`, using the project-level cache when valid."""
    family = normalize_arch(arch)
    digest = screen_digest(operator, family, min_speedup)
    saved = cache_path(project_root, family, operator.name)

    def _read_cached() -> dict | None:
        if not saved.is_file():
            return None
        try:
            cached = read_json(saved)
        except (OSError, ValueError):
            return None
        if cached.get("graded") and cached.get("digest") == digest:
            return {**cached, "cached": True}
        return None

    if hit := _read_cached():
        return hit

    saved.parent.mkdir(parents=True, exist_ok=True)
    lock_path = saved.parent / f".{operator.name}.lock"
    with FileLock(str(lock_path), timeout=TIMEOUT_S + 30):
        if hit := _read_cached():
            return hit

        url, headers, model = resolve_model_call(config, deployment, f"kernel-screen-{family}-{operator.name}")
        body = {
            "model": model,
            "max_tokens": config.kernel.screen_max_tokens,
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": build_user_prompt(operator, arch_spec, min_speedup)}],
        }
        verdict: dict = {"graded": False, "keep": False, "category": "error", "reason": "no response"}
        for _ in range(2):
            try:
                text, truncated = await judge_message(url, headers, body)
            except (ClientError, OSError, asyncio.TimeoutError, ValueError) as exc:
                verdict = {"graded": False, "keep": False, "category": "error",
                           "reason": f"{type(exc).__name__}: {exc}"}
                break
            verdict = parse_verdict(text)
            if verdict["graded"] or not truncated:
                break
            body = {
                **body,
                "messages": body["messages"] + [
                    {"role": "assistant", "content": text or "(incomplete)"},
                    {"role": "user", "content": "Reply now with the JSON object only."},
                ],
            }

        record = {
            "operator": operator.name,
            "arch": family,
            "digest": digest,
            "graded": verdict["graded"],
            "keep": verdict["keep"],
            "category": verdict["category"],
            "reason": verdict["reason"],
        }
        if record["graded"]:
            write_json(saved, record)
        return {**record, "cached": False}


async def screen_operators(
    picked: list[Operator],
    arch: str,
    resources: Path,
    config: Config,
    deployment: Deployment | None,
    project_root: Path,
    min_speedup: float,
    *,
    dag_dedup: bool | None = None,
    dag_threshold: float | None = None,
) -> tuple[list[Operator], list[dict], list[dict]]:
    """Screen `picked` operators in two stages:

    1. **Fast local PyTorch reference DAG similarity deduplication** (`kernel_dag.dedup_operators`):
       collapses identical or near-identical computation graphs in milliseconds before any LLM call
       is issued (`category="dag_duplicate"`).
    2. **Hardware-architecture LLM screening** against `arch` (`ops/npu-arch`): runs only on the
       deduplicated cluster representatives.

    Returns `(kept_operators, kept_reports, filtered_reports)`. Raises `ConfigError` if the
    screening model call fails to produce a valid verdict.
    """
    from trajevo.production import kernel_dag

    use_dag = config.kernel.dag_dedup_enabled if dag_dedup is None else dag_dedup
    threshold = config.kernel.dag_similarity_threshold if dag_threshold is None else float(dag_threshold)

    filtered_reports: list[dict] = []
    if use_dag and threshold > 0 and picked:
        known = kernel_dag.load_known_dags(project_root)
        candidates, dup_reports, dags, _ = kernel_dag.dedup_operators(
            picked, threshold=threshold, known=known,
        )
        filtered_reports.extend(dup_reports)
    else:
        candidates = list(picked)
        dags = {}

    arch_spec = load_arch_spec(arch, resources, config.kernel.skills_dir)
    kept_ops: list[Operator] = []
    kept_reports: list[dict] = []
    for operator in candidates:
        verdict = await screen_operator(operator, arch, arch_spec, config, deployment, project_root, min_speedup)
        if not verdict["graded"]:
            raise ConfigError(
                f"hardware architecture screening failed for {operator.name} ({verdict['category']}): "
                f"{verdict['reason']}"
            )
        if operator.name in dags:
            verdict = {**verdict, "dag": dags[operator.name].summary, "dag_signature": dags[operator.name].signature}
        if verdict["keep"]:
            kept_ops.append(operator)
            kept_reports.append(verdict)
        else:
            filtered_reports.append(verdict)
    return kept_ops, kept_reports, filtered_reports
