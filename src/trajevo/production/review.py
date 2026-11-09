"""The judge's review of a submitted task, before anything is bought: one model call through the
run's gateway. Only the criteria in `review.required` reject a task; the rest come back as
feedback. The judge also sees the originals closest to the task, to tell a renamed variant."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout

from trajevo.agents.deployment import ASSETS, Deployment
from trajevo.core.config import Config
from trajevo.core.fsutil import FILE, read_json, walk_tree, write_json
from trajevo.core.state import Store
from trajevo.production import ledger, references

CRITERIA = ("behavior_in_task_description", "behavior_in_tests", "not_a_variant", "negative_checks_bounded",
            "work_is_required", "solution_is_derived", "realistic_materials", "language", "fits_the_track")
MATERIAL_LIMIT = 60_000
ORIGINAL_LIMIT = 6_000
TIMEOUT_S = 1800  # a judge reasoning through its whole budget takes longer than aiohttp's five-minute default


def task_files(task: Path, skip: tuple[str, ...] = ()) -> str:
    parts = []
    for relative, path, kind in walk_tree(task):
        if kind == FILE and not relative.startswith(skip):
            parts.append(f"--- {relative} ---\n{path.read_text(encoding='utf-8', errors='replace')}")
    return "\n\n".join(parts)


def material(store: Store, config: Config, task: Path, track: str, tools: dict | None, settings: dict | None) -> str:
    """What the judge reads. The closest originals keep their room: the task's own files are cut
    first when everything does not fit."""
    own = task_files(task)
    head = [f"Track: {track}"]
    if settings:
        head.append(f"Mode: {settings.get('mode')}. System prompt:\n{settings.get('system_prompt', '')}")
    if tools:
        head.append("Tools:\n" + "\n".join(f"- ({side}) {tool['name']}: {tool.get('description', '')}"
                                          for side, items in tools.items() for tool in items))
    closest = references.nearest(store, own, config.review.nearest_originals)
    tail = ("Original tasks closest to this one (the task must not be a variant of any):\n" + "\n\n".join(
        f"=== original {name} (similarity {score}) ===\n{text[:ORIGINAL_LIMIT]}" for name, score, text in closest)) if closest else ""
    room = max(MATERIAL_LIMIT - len("\n\n".join(head)) - len(tail) - 200, 0)
    if len(own) > room:
        own = own[:room] + f"\n…[{len(own) - room} characters of the task's files omitted]"
    return "\n\n".join([*head, "Task files:\n" + own, *([tail] if tail else [])])


def parse_review(text: str, required: list[str]) -> dict:
    try:
        checks = json.loads(text[text.index("{"):text.rindex("}") + 1])
    except ValueError:
        return {"graded": False, "passed": False, "problem": "the review was not JSON: " + text[-500:]}
    if not isinstance(checks, dict) or not all(
            isinstance(checks.get(name), dict) and checks[name].get("outcome") in ("pass", "fail") for name in CRITERIA):
        return {"graded": False, "passed": False, "problem": "the review did not answer every criterion with pass or fail"}
    failed = [{"criterion": name, "explanation": str(checks[name].get("explanation", ""))}
              for name in CRITERIA if checks[name]["outcome"] == "fail"]
    blocking = [item for item in failed if item["criterion"] in required]
    return {"graded": True, "passed": not blocking, "failed": blocking,
            "feedback": [item for item in failed if item["criterion"] not in required],
            "outcomes": {name: checks[name]["outcome"] for name in CRITERIA}}


async def review(store: Store, config: Config, deployment: Deployment, key: str, task: Path, track: str,
                 tools: dict | None = None, settings: dict | None = None, required: list[str] | None = None) -> dict:
    """The review of one frozen task, kept: a graded review is never bought again."""
    saved = store.root / "evaluations" / key / "review.json"
    if saved.is_file() and read_json(saved).get("graded"):
        ledger.ensure(store, key, "review", saved)
        return read_json(saved)
    env = deployment.model_env("judge", f"{key}-review", local=True)
    body = {"model": config.role("judge").model, "max_tokens": config.review.max_tokens,
            "system": (ASSETS / "harness/review.md").read_text(encoding="utf-8"),
            "messages": [{"role": "user", "content": material(store, config, task, track, tools, settings)}]}
    result = {"graded": False, "passed": False, "problem": "no review"}
    for _ in range(2):
        try:
            async with ClientSession(timeout=ClientTimeout(total=TIMEOUT_S)) as client:
                async with client.post(env["ANTHROPIC_BASE_URL"] + "/v1/messages", json=body,
                                       headers={"x-api-key": env["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"}) as response:
                    payload = await response.json(content_type=None)
                    if response.status != 200:
                        raise ClientError(f"HTTP {response.status}: {str(payload)[:300]}")
        except (ClientError, OSError, asyncio.TimeoutError, ValueError) as exc:
            result = {"graded": False, "passed": False, "problem": f"{type(exc).__name__}: {exc}"}
            break
        text = "".join(block.get("text", "") for block in payload.get("content", []) if block.get("type") == "text")
        result = parse_review(text, config.review.required if required is None else required)
        if result["graded"] or payload.get("stop_reason") != "max_tokens":
            break
        # The judge ran out before its verdict: once more, asking only for the verdict.
        body = {**body, "messages": body["messages"] + [
            {"role": "assistant", "content": text or "(no verdict)"},
            {"role": "user", "content": "You ran out of room before the verdict. Reply now with the JSON only, one short sentence per explanation."}]}
        result = {"graded": False, "passed": False, "problem": (
            "the reviewer ran out of room before its verdict twice; a shorter task with plainer checks reviews more easily")}
    write_json(saved, result)
    if result["graded"]:
        ledger.record(store, key, "review", saved)
    return result


def skipped() -> dict:
    return {"graded": True, "passed": True, "failed": [], "feedback": [], "skipped": True}
