"""A valid host-analysis output for tests: findings only, with the fixed feedback.md sections."""
from __future__ import annotations

import json
from pathlib import Path

SECTIONS = ("Scope", "Structure", "Distribution", "Interaction and grading", "Capabilities", "Failure evidence", "Cautions")


def feedback_text(body: str = "Finding.") -> str:
    return "# Analysis\n\n" + "\n\n".join(f"## {name}\n\n{body}" for name in SECTIONS) + "\n"


def write_analysis(work: Path, *, inputs: list[dict] | None = None, references: dict | None = None,
                   feedback: str | None = None, **extra) -> dict:
    """prepared.json and feedback.md as the analysis writes them; returns prepared.json's content."""
    work.mkdir(parents=True, exist_ok=True)
    data = {"inputs": inputs if inputs is not None else [{"url": "https://example.invalid/request", "role": "reference"}],
            "references": references or {"status": "not_applicable", "reason": "business request"}, **extra}
    (work / "prepared.json").write_text(json.dumps(data), encoding="utf-8")
    (work / "feedback.md").write_text(feedback if feedback is not None else feedback_text(), encoding="utf-8")
    return data
