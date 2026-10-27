"""``trajevo sim``: the simulated user of multi-turn tasks. Runs on the local side only.

The dialogue so far lives in ``dialogue.jsonl`` (local). ``next`` sends user_sim.md (local,
never shipped) plus a plain-text transcript to the sim endpoint through the local gateway
under a ``sim`` key, so the call is logged next to the rollout and the credential stays
in the gateway. The reply is either the user's next message or the done marker. The
[DONE] contract itself is text in ``rollout.sim_system_file``; this tool only passes it on.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from pathlib import Path
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout

from trajevo.config import Config, ConfigError
from trajevo.gateway import AdminError, GatewayAdmin
from trajevo.spawn import PLACEHOLDER_TOKEN, admin_client, safe_id
from trajevo.storage import append_jsonl, file_lock, iter_jsonl, normalize_text

log = logging.getLogger(__name__)


class SimError(RuntimeError):
    pass


def init_dialogue(dialogue: Path, instruction: str) -> None:
    if dialogue.exists() and dialogue.stat().st_size:
        raise SimError(f"{dialogue} already exists")
    append_jsonl(dialogue, {"role": "user", "content": instruction, "source": "instruction"})


def load_dialogue(dialogue: Path) -> list[dict[str, Any]]:
    if not dialogue.exists():
        raise SimError(f"{dialogue} does not exist; run `trajevo sim init` first")
    return list(iter_jsonl(dialogue))


def render_dialogue(turns: list[dict[str, Any]]) -> str:
    lines = []
    for turn in turns:
        if turn.get("role") in ("user", "assistant"):
            lines.append(f"### {turn['role']}\n{turn.get('content') or ''}")
    return "\n\n".join(lines)


def _system_prompt(config: Config, user_sim: Path) -> str:
    contract_file = config.rollout.sim_system_file
    if contract_file is None or not contract_file.is_file():
        raise ConfigError("rollout.sim_system_file is missing: it holds the simulated user's contract")
    contract = contract_file.read_text(encoding="utf-8").replace("{done_marker}", config.rollout.sim_done_marker)
    return f"{contract}\n\n---\n\n{user_sim.read_text(encoding='utf-8')}"


async def _chat(config: Config, key: str, system: str, transcript: str) -> str:
    endpoint = config.rollout.sim_endpoint
    url = f"{config.gateway.url}/r/{endpoint}/{key}/v1/chat/completions"
    body = {
        "model": config.endpoints[endpoint].model,
        "stream": False,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": transcript}],
    }
    try:
        async with ClientSession(timeout=ClientTimeout(total=config.rollout.sim_timeout_s)) as session:
            async with session.post(url, json=body, headers={"Authorization": f"Bearer {PLACEHOLDER_TOKEN}"}) as resp:
                text = await resp.text()
                if resp.status != 200:
                    raise SimError(f"sim call failed: HTTP {resp.status}: {text[:500]}")
    except (ClientError, asyncio.TimeoutError) as exc:
        raise SimError(f"sim call failed: {type(exc).__name__}: {exc}") from exc
    try:
        return json.loads(text)["choices"][0]["message"]["content"] or ""
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise SimError(f"unexpected sim response: {text[:500]}") from exc


async def next_turn(
    config: Config,
    dialogue: Path,
    user_sim: Path,
    log_path: Path,
    reply: str,
    turn: int,
    admin: GatewayAdmin | None = None,
) -> dict[str, Any]:
    """Record the student's reply to its turn ``turn`` (``n`` in ``spawn turn``'s output), then
    ask the simulated user for the next message.

    ``rollout.max_turns`` bounds the student's turns (calls that had to be repeated, e.g. after
    an empty answer, do not count): the simulated user's answer to turn ``max_turns`` either
    ends the dialogue or reports ``limit_reached`` (never another turn).
    Safe to repeat with the same turn and reply: if the simulated user already answered, the
    answer is returned again (``replayed``) without another call.
    """
    with file_lock(dialogue.with_name(dialogue.name + ".lock"), wait_s=60, stale_s=config.rollout.sim_timeout_s + 120):
        return await _next_locked(config, dialogue, user_sim, log_path, reply, turn, admin)


def _spoken(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [t for t in turns if t.get("role") in ("user", "assistant")]


async def _next_locked(config: Config, dialogue: Path, user_sim: Path, log_path: Path,
                       reply: str, turn: int, admin: GatewayAdmin | None) -> dict[str, Any]:
    turns = load_dialogue(dialogue)
    n_sim = sum(1 for t in turns if t.get("event") == "sim_call")
    if any(t.get("event") == "done" for t in turns):
        return {"done": True, "message": None, "n_sim_calls": n_sim}
    if any(t.get("event") == "limit" for t in turns):
        return {"done": False, "limit_reached": True, "message": None, "n_sim_calls": n_sim}
    spoken = _spoken(turns)
    replies = [t for t in spoken if t["role"] == "assistant"]
    if turn == len(replies) + 1:
        if not reply.strip():
            raise SimError("the student's reply is empty")
        append_jsonl(dialogue, {"role": "assistant", "content": reply, "turn": turn})
        turns = load_dialogue(dialogue)
    elif turn == len(replies) and turn > 0:
        if normalize_text(reply) != normalize_text(replies[-1]["content"]):
            raise SimError(f"turn {turn} is already recorded with a different reply")
        if spoken[-1]["role"] == "user":  # already answered: a repeated call
            return {"done": False, "message": spoken[-1]["content"], "n_sim_calls": n_sim, "replayed": True}
    else:
        raise SimError(f"turn {turn} is out of order: the dialogue has {len(replies)} student replies")
    admin = admin or admin_client(config)
    key = f"s-{safe_id(dialogue.parent.name, 48)}-{secrets.token_hex(8)}"
    sim_model = config.endpoints[config.rollout.sim_endpoint].model
    await admin.register(key, log_path, config.rollout.sim_endpoint, "sim", sim_model)
    try:
        reply = await _chat(config, key, _system_prompt(config, user_sim), render_dialogue(turns))
    finally:
        try:
            await admin.drain(key)
            await admin.unregister(key)
        except AdminError as exc:  # the reply is already logged; losing it here would desync the logs
            log.warning("sim key cleanup failed: %s", exc)
    n_sim += 1
    append_jsonl(dialogue, {"event": "sim_call", "n": n_sim})
    marker = config.rollout.sim_done_marker
    message = reply.replace(marker, "").strip()
    if marker in reply:
        append_jsonl(dialogue, {"event": "done", "n": n_sim, "closing_text": message})
        return {"done": True, "message": None, "n_sim_calls": n_sim}
    if not message:
        raise SimError("the simulated user returned an empty message (retry `sim next`)")
    if turn >= config.rollout.max_turns:  # the student had all its turns: nothing more is delivered
        append_jsonl(dialogue, {"event": "limit", "n": n_sim, "turn": turn, "undelivered": message})
        return {"done": False, "limit_reached": True, "message": None, "n_sim_calls": n_sim}
    append_jsonl(dialogue, {"role": "user", "content": message, "source": "sim"})
    return {"done": False, "message": message, "n_sim_calls": n_sim}
