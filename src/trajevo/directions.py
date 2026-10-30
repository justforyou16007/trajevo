"""The environment directions of a feedback.md: one ``### 方向 N：title`` section each, with its
task-type table (交互 / 是否带 skills / 是否带 MCP / 数据 / 运行环境; see skills/feedback).

``trajevo data`` gives every direction its own environment; the table fixes what its tasks must
look like (single or multi turn, with or without skills / MCP), the code checks that.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any, Literal

_HEADING = re.compile(r"^(#{2,4})\s*方向\s*(\d+)\s*(.*)$", re.M)
FIELDS = {"interaction": "交互", "skills": "是否带 skills", "mcp": "是否带 MCP", "data": "数据", "runtime": "运行环境"}


@dataclass(frozen=True)
class Direction:
    id: str  # d01, d02 … from the heading number
    title: str
    text: str  # the whole section, heading included
    mode: Literal["single", "multi"] | None  # None: the table does not say
    with_skills: bool | None
    with_mcp: bool | None
    data: str
    runtime: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def task_type(self) -> dict[str, Any]:
        """What a task of this direction must be (for the type check of a built task)."""
        return {"mode": self.mode, "with_skills": self.with_skills, "with_mcp": self.with_mcp, "substrate": "files"}


def _field(section: str, label: str) -> str:
    match = re.search(rf"^\|\s*{re.escape(label)}\s*\|\s*(.*?)\s*\|?\s*$", section, re.M)
    return match.group(1).strip() if match else ""


def _yes_no(value: str) -> bool | None:
    value = value.lstrip("*_ ")
    if value.startswith(("是", "有", "yes", "Yes")):
        return True
    if value.startswith(("否", "无", "不", "no", "No")):
        return False
    return None


def _mode(value: str) -> Literal["single", "multi"] | None:
    value = value.lstrip("*_ ")
    if value.startswith("多轮") or (value and "多轮" in value and "单轮" not in value):
        return "multi"
    if value.startswith("单轮") or (value and "单轮" in value and "多轮" not in value):
        return "single"
    return None


def _title(rest: str) -> str:
    return re.sub(r"^[（(][^）)]*[）)]", "", rest.strip()).lstrip("：:").strip() or rest.strip()


def parse_directions(feedback: str) -> list[Direction]:
    """Every ``方向 N`` section in order; a section ends at the next heading of its level or higher."""
    headings = list(_HEADING.finditer(feedback))
    out: list[Direction] = []
    seen: set[str] = set()
    for k, match in enumerate(headings):
        level = len(match.group(1))
        end = len(feedback)
        for later in re.finditer(r"^(#{1,6})\s", feedback[match.end():], re.M):
            if len(later.group(1)) <= level:
                end = match.end() + later.start()
                break
        if k + 1 < len(headings):
            end = min(end, headings[k + 1].start())
        section = feedback[match.start():end].rstrip()
        did = f"d{int(match.group(2)):02d}"
        if did in seen:
            continue
        seen.add(did)
        out.append(Direction(id=did, title=_title(match.group(3)), text=section,
                             mode=_mode(_field(section, FIELDS["interaction"])),
                             with_skills=_yes_no(_field(section, FIELDS["skills"])),
                             with_mcp=_yes_no(_field(section, FIELDS["mcp"])),
                             data=_field(section, FIELDS["data"]), runtime=_field(section, FIELDS["runtime"])))
    return out


def direction_problems(directions: list[Direction]) -> list[str]:
    """A direction whose table does not say single/multi turn, skills yes/no or MCP yes/no."""
    problems = []
    for d in directions:
        missing = [label for label, value in ((FIELDS["interaction"], d.mode), (FIELDS["skills"], d.with_skills),
                                              (FIELDS["mcp"], d.with_mcp)) if value is None]
        if missing:
            problems.append(f"方向 {d.id[1:].lstrip('0')}（{d.title}）: the task-type table does not state {missing} "
                            "(单轮/多轮, 是/否)")
    return problems


def select(directions: list[Direction], only: list[str] | None) -> list[Direction]:
    """``only``: ids (``d03``) or numbers (``3``); None keeps every direction."""
    if not only:
        return directions
    wanted = {f"d{int(x):02d}" if x.strip().isdigit() else x.strip() for x in only if x.strip()}
    unknown = wanted - {d.id for d in directions}
    if unknown:
        raise ValueError(f"unknown directions {sorted(unknown)}; feedback.md has {[d.id for d in directions]}")
    return [d for d in directions if d.id in wanted]
