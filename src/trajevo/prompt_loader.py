"""Load prompt templates (``$name`` placeholders, ``$$`` for a literal dollar)."""

from __future__ import annotations

from importlib import resources
from pathlib import Path
from string import Template


def load_prompt(name: str, prompts_dir: Path | None = None, **variables: object) -> str:
    if prompts_dir is not None:
        text = (prompts_dir / f"{name}.md").read_text(encoding="utf-8")
    else:
        text = resources.files("trajevo").joinpath("prompts", f"{name}.md").read_text(encoding="utf-8")
    return Template(text).substitute({k: str(v) for k, v in variables.items()})
