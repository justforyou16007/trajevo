"""Business scenarios in feedback. Prose is free; structured delivery hints are optional."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any, Literal

_HEADING = re.compile(r"^(#{2,4})\s*场景\s*(\d+)\s*(.*)$", re.M)


def contains_benchmark_label(text: str, labels: Iterable[str]) -> bool:
    """Match configured literal names, ignoring case, whitespace, hyphens and underscores."""
    normalized = re.sub(r"[\s_-]+", "", text).casefold()
    for label in labels:
        marker = re.sub(r"[\s_-]+", "", label).casefold()
        if marker and marker in normalized:
            return True
    return False


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    text: str
    mode: Literal['single','multi'] | None = None
    with_skills: bool | None = None
    with_mcp: bool | None = None
    data: str = ''
    runtime: str = ''

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def task_type(self) -> dict[str, Any]:
        return {'mode':self.mode,'with_skills':self.with_skills,'with_mcp':self.with_mcp}


def _field(section: str, label: str) -> str:
    match=re.search(rf'^\|\s*{re.escape(label)}\s*\|\s*([^|]*)\|\s*$',section,re.M)
    return match.group(1).replace('*','').replace('_','').strip() if match else ''


def parse_scenarios(feedback: str) -> list[Scenario]:
    headings=list(_HEADING.finditer(feedback))
    scenarios=[]
    for match in headings:
        end=len(feedback)
        for later in re.finditer(r'^(#{1,6})\s',feedback[match.end():],re.M):
            if len(later.group(1)) <= len(match.group(1)):
                end=match.end()+later.start();break
        section=feedback[match.start():end].rstrip()
        title=match.group(3).strip().lstrip('：:').strip()
        # Unspecified/ambiguous hints leave the author free to choose. They are not errors.
        boolean={'是':True,'否':False,'yes':True,'no':False}
        scenarios.append(Scenario(f's{int(match.group(2)):02d}',title,section,
            {'单轮':'single','多轮':'multi'}.get(_field(section,'交互')),
            boolean.get(_field(section,'是否带 skills').lower()),
            boolean.get(_field(section,'是否带 MCP').lower()),
            _field(section,'数据'),_field(section,'运行环境')))
    return scenarios


def scenario_problems(scenarios: list[Scenario], benchmark_labels: Iterable[str] = ()) -> list[str]:
    problems=[]
    if len({s.id for s in scenarios}) != len(scenarios):
        problems.append('scenario numbers must be unique')
    for scene in scenarios:
        if not scene.title:
            problems.append(f'{scene.id}: give the business scenario a title')
        if contains_benchmark_label(scene.title, benchmark_labels):
            problems.append(f'{scene.id}: use a business scenario title rather than a benchmark/style label')
        if not scene.text.split('\n',1)[-1].strip() or '\n' not in scene.text:
            problems.append(f'{scene.id}: describe the situation and goal')
    return problems


def feedback_problems(text: str, benchmark_labels: Iterable[str] = ()) -> list[str]:
    scenes=parse_scenarios(text)
    problems = scenario_problems(scenes, benchmark_labels) if scenes else ['feedback.md has no ### 场景 N：… sections']
    accepted = {match.start() for match in _HEADING.finditer(text)}
    for match in re.finditer(r'^(?:#{1,6}[ \t]*)?场景[ \t]*\d+[ \t]*[:：]', text, re.M):
        if match.start() not in accepted:
            problems.append('scenario title is missing a supported heading: use ### 场景 N：…')
    return problems


def select(scenarios: list[Scenario], only: list[str] | None) -> list[Scenario]:
    if not only:return scenarios
    wanted={f's{int(x):02d}' if x.strip().isdigit() else x.strip() for x in only if x.strip()}
    unknown=wanted-{s.id for s in scenarios}
    if unknown:raise ValueError(f'unknown scenarios {sorted(unknown)}')
    return [s for s in scenarios if s.id in wanted]
