"""Business scenarios in feedback. Prose is free; structured delivery hints are optional."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any

_HEADING = re.compile(r'^(#{2,4})[ \t]+(.+?)[ \t]*$', re.M)
_NUMBERED = re.compile(r'^(?:场景|scenario)\s*(\d+)(?:\s*[:：]\s*|\s+[-–—]\s+|\s*(?=[（(]))(.*)$', re.I)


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
    expected_trajectories: int | None = None
    context: str = ''

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

def parse_scenarios(feedback: str) -> list[Scenario]:
    # Ignore fenced examples. Only the outermost scene headings split sessions;
    # nested headings and tables remain ordinary instructions for the author.
    visible = re.sub(r'(?ms)^```[^\n]*\n.*?^```[^\n]*$', lambda m: ' ' * len(m[0]), feedback)
    all_headings=list(_HEADING.finditer(visible))
    marked = [m for m in all_headings if _NUMBERED.fullmatch(m[2])]
    level = min((len(m[1]) for m in all_headings), default=2)
    headings = marked or [m for m in all_headings if len(m[1]) == level]
    scenarios=[]
    common = feedback[:headings[0].start()].strip() if headings else ''
    if marked:
        starts = {m.start() for m in marked}
        level = min(len(m[1]) for m in marked)
        shared = []
        for match in all_headings:
            if match.start() <= marked[0].start() or match.start() in starts or len(match[1]) > level:
                continue
            end = next((m.start() for m in all_headings if m.start() > match.start()
                        and (m.start() in starts or len(m[1]) <= len(match[1]))), len(feedback))
            shared.append(feedback[match.start():end].strip())
        common = '\n\n'.join(part for part in (common, *shared) if part)
    for i, match in enumerate(headings):
        end = next((m.start() for m in all_headings if m.start() > match.start()
                    and len(m[1]) <= len(match[1])), len(feedback))
        section=feedback[match.start():end].rstrip()
        numbered = _NUMBERED.fullmatch(match[2])
        number, title = (int(numbered[1]), numbered[2]) if numbered else (i + 1, match[2])
        expected = re.search(r'^expected_trajectories:[ \t]*(\d+)[ \t]*$', visible[match.start():end], re.M)
        scenarios.append(Scenario(f's{number:02d}', title.strip(), section,
                                  int(expected[1]) if expected else None, context=common))
    if not headings and feedback.strip():
        scenarios.append(Scenario('s01', feedback.strip().splitlines()[0].lstrip('# ').strip(), feedback.strip()))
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
        if not re.sub(r'^#{1,6}[^\n]*$', '', scene.text, flags=re.M).strip():
            problems.append(f'{scene.id}: describe the situation and goal')
    return problems


def feedback_problems(text: str, benchmark_labels: Iterable[str] = ()) -> list[str]:
    scenes=parse_scenarios(text)
    return scenario_problems(scenes, benchmark_labels) if scenes else ['feedback.md is empty']


def select(scenarios: list[Scenario], only: list[str] | None) -> list[Scenario]:
    if not only:return scenarios
    wanted={f's{int(x):02d}' if x.strip().isdigit() else x.strip() for x in only if x.strip()}
    unknown=wanted-{s.id for s in scenarios}
    if unknown:raise ValueError(f'unknown scenarios {sorted(unknown)}')
    return [s for s in scenarios if s.id in wanted]
