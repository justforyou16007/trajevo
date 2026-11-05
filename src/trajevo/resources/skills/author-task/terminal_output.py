"""What an agent printed, for tasks whose deliverable is terminal output.

Copy this file into a task's tests/. A [[verifier.collect]] hook in task.toml copies the agent's
logs to /logs/artifacts/solver, which Harbor hands to the separate verifier (see SKILL.md).
"""
from __future__ import annotations

import json
from pathlib import Path
import re

LOGS = Path("/logs/artifacts/solver")
# Claude Code logs append a labelled copy of a result: "<result>\n\n[stdout]\n<result>\n[metadata] {...}".
_COPY_START = "\n\n[stdout]\n"
_COPY_SECTION_END = re.compile(r"\n\[(?:stderr\]\n|exit_code\] |interrupted\] |is_image\] |metadata\] |error\] )")
_METADATA = re.compile(r"\n\n\[metadata\] \{[^\n]*\}\s*\Z")


def _text(content: object) -> str:
    """ATIF content is a string or a list of parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text") or "" for part in content if isinstance(part, dict))
    return ""


def _without_log_copy(text: str) -> str:
    """Drop the appended copy only where it really repeats the result; output that merely looks
    like those labels is kept."""
    start = text.find(_COPY_START)
    while start != -1:
        copy = text[start + len(_COPY_START):]
        end = _COPY_SECTION_END.search(copy)
        if (copy[:end.start()] if end else copy).strip() in text[:start]:
            return text[:start]
        start = text.find(_COPY_START, start + 1)
    return _METADATA.sub("", text)


def outputs(root: Path | str = LOGS) -> tuple[list[str], list[str]]:
    """The agent's command outputs and its replies, each oldest first. The task instruction and
    the commands themselves are excluded. A trajectory always wins over oracle.txt, which only a
    reference solution should produce."""
    root = Path(root)
    commands, replies = [], []
    trajectory = root / "trajectory.json"
    if trajectory.is_file():
        for step in json.loads(trajectory.read_text(encoding="utf-8")).get("steps", []):
            if step.get("source") == "agent":
                replies.append(_text(step.get("message")))
                for result in (step.get("observation") or {}).get("results") or []:
                    commands.append(_without_log_copy(_text(result.get("content"))))
    elif (root / "oracle.txt").is_file():
        commands.append((root / "oracle.txt").read_text(encoding="utf-8"))
    return commands, replies


def printed_lines(pattern: str, root: Path | str = LOGS) -> list[str]:
    """Stripped lines that wholly match `pattern`, from the newest command output with any, else
    the newest reply with any, else []. Prose and code fences around an answer are ignored."""
    commands, replies = outputs(root)
    for text in [*reversed(commands), *reversed(replies)]:
        lines = [line.strip() for line in text.splitlines()]
        lines = [line for line in lines if re.fullmatch(pattern, line)]
        if lines:
            return lines
    return []


def final_answer(root: Path | str = LOGS) -> str:
    """The agent's last non-empty reply: the answer of a task judged by what the agent says, not by
    what it delivers. A reference solution's answer is its oracle.txt; a nop has none ("")."""
    commands, replies = outputs(root)
    for reply in reversed(replies):
        if reply.strip():
            return reply.strip()
    root = Path(root)
    if not (root / "trajectory.json").is_file() and commands:
        return commands[-1].strip()  # oracle.txt
    return ""
