"""``trajevo audit``: is the judge still right? A locked anchor set answers it every iteration.

Anchors are rollouts a person graded by hand, kept outside run_root (``grading.audit.anchors_dir``):
``<anchors_dir>/<anchor id>/`` holds the judge's four inputs (``workspace/``, ``rubric.json``,
``instruction.md``, ``transcript.md``) and ``expected.json`` (a grade: the human verdicts).
``audit lock`` freezes the set (``anchors.lock.json``: digests of every anchor file); any later
change makes the audit fail until the set is locked again on purpose.

Each iteration the operator runs the judge role on every anchor into
``iter_NNN/audit/<anchor id>/<judge>/`` with exactly the four inputs (never expected.json).
``audit check`` recomputes, from the spawn records, the item-by-item agreement between the
judges' (majority) verdicts and the expected ones, and which judges (endpoint, model, prompt)
were audited. Export applies it according to ``grading.audit.mode`` — ``refuse``: below
``min_agreement`` nothing is exported, and a rollout graded by a judge the audit did not
cover is refused; ``warn``: only recorded. Anchors never become training data: they live
outside run_root and no rollout points at them.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from trajevo.check import check_grade
from trajevo.config import Config, ConfigError
from trajevo.schemas import Grade, majority_grade
from trajevo.storage import RunLayout, file_digest, find_named, read_json, tree_digest, write_json

LOCK = "anchors.lock.json"
EXPECTED = "expected.json"
JUDGE_INPUTS = ("workspace", "rubric.json", "instruction.md", "transcript.md")


def _anchors_dir(config: Config) -> Path:
    path = config.grading.audit.anchors_dir
    if path is None or not path.is_dir():
        raise ConfigError("grading.audit.anchors_dir is not set or missing")
    return path


def _anchor_dirs(root: Path) -> list[Path]:
    return sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith((".", "_")))


def _anchor_digests(anchor: Path) -> dict[str, str]:
    digests = {"workspace": tree_digest(anchor / "workspace")}
    digests.update({name: file_digest(anchor / name) for name in (*JUDGE_INPUTS[1:], EXPECTED)})
    return digests


def lock_anchors(config: Config) -> dict[str, Any]:
    root = _anchors_dir(config)
    anchors: dict[str, dict[str, str]] = {}
    problems = []
    for anchor in _anchor_dirs(root):
        missing = [n for n in (*JUDGE_INPUTS, EXPECTED) if not (anchor / n).exists()]
        problems += [f"{anchor.name}: {n} is missing" for n in missing]
        if not missing:
            problems += [f"{anchor.name}: {p}" for p in check_grade(anchor / EXPECTED, anchor / "rubric.json")]
            harness = find_named(anchor / "workspace", config.harness_files)
            if harness:  # spawn leaves them out of the judge's copy, so the digests could never match
                problems.append(f"{anchor.name}: remove harness files from the workspace {harness[:5]}")
        anchors[anchor.name] = _anchor_digests(anchor)
    if not anchors:
        problems.append("the anchor set is empty")
    if problems:
        return {"ok": False, "problems": problems}
    write_json(root / LOCK, {"anchors": anchors})
    return {"ok": True, "problems": [], "n_anchors": len(anchors)}


def _judged(config: Config, anchor_id: str, locked: dict[str, str], anchor: Path, audit_dir: Path
            ) -> tuple[Grade | None, list[str], set[tuple[str, str, str]]]:
    """(majority grade of the judges on one anchor, problems, judge identities)."""
    from trajevo.export import _input_mismatch, _the_session, judge_identity  # one definition of provenance

    grades = sorted((audit_dir / anchor_id).glob("*/grade.json"))
    if not grades:
        return None, [f"{anchor_id}: not judged in this iteration"], set()
    problems, identities = [], set()
    if len(grades) != config.grading.n_judges:
        problems.append(f"{anchor_id}: {len(grades)} grade(s), expected grading.n_judges={config.grading.n_judges}")
    for grade in grades:
        label = f"{anchor_id}/{grade.parent.name}"
        record, why = _the_session(grade.parent, config.grading.judge_role)
        if record is None:
            problems.append(f"{label}: {why}")
            continue
        identities.add(judge_identity(record))
        if set(record.get("inputs") or {}) != set(JUDGE_INPUTS):
            problems.append(f"{label}: the judge must get exactly {list(JUDGE_INPUTS)}")
        wrong = _input_mismatch(record, {n: locked[n] for n in JUDGE_INPUTS})
        if wrong:
            problems.append(f"{label}: inputs {wrong} are not the anchor's")
        if (record.get("outputs") or {}).get("grade.json") != file_digest(grade):
            problems.append(f"{label}: grade.json is not what the judge produced")
        problems += [f"{label}: {p}" for p in check_grade(grade, anchor / "rubric.json")]
    if problems:
        return None, problems, identities
    return majority_grade([Grade.model_validate(read_json(g)) for g in grades]), [], identities


def audit(config: Config, iteration: int) -> dict[str, Any]:
    """Agreement of this iteration's judges with the locked anchor set (recomputed from files)."""
    root = _anchors_dir(config)
    if not (root / LOCK).is_file():
        return {"passed": False, "problems": ["the anchor set is not locked (run `trajevo audit lock`)"], "judges": []}
    locked = read_json(root / LOCK)["anchors"]
    audit_dir = RunLayout(config.require_run_root(), iteration).iter_dir / "audit"
    problems: list[str] = []
    unlocked = sorted(p.name for p in _anchor_dirs(root) if p.name not in locked)
    if unlocked:
        problems.append(f"anchors {unlocked[:5]} were added after locking (run `trajevo audit lock` again)")
    per_anchor: dict[str, Any] = {}
    judges: set[tuple[str, str, str]] = set()
    agree = total = 0
    for anchor_id, digests in sorted(locked.items()):
        anchor = root / anchor_id
        if not anchor.is_dir() or _anchor_digests(anchor) != digests:
            problems.append(f"{anchor_id}: the anchor changed after the set was locked")
            continue
        grade, why, identities = _judged(config, anchor_id, digests, anchor, audit_dir)
        judges |= identities
        if grade is None:
            problems += why
            continue
        expected = {v.id: v.passed for v in Grade.model_validate(read_json(anchor / EXPECTED)).verdicts}
        got = {v.id: v.passed for v in grade.verdicts}
        disagree = sorted(i for i in expected if got.get(i) != expected[i])
        agree += len(expected) - len(disagree)
        total += len(expected)
        per_anchor[anchor_id] = {"items": len(expected), "disagree": disagree}
    agreement = round(agree / total, 4) if total else 0.0
    if not problems and agreement < config.grading.audit.min_agreement:
        problems.append(f"judge agreement {agreement} < grading.audit.min_agreement={config.grading.audit.min_agreement}")
    return {"passed": not problems, "problems": problems, "agreement": agreement, "n_items": total,
            "anchors": per_anchor, "judges": sorted(judges), "lock_sha256": file_digest(root / LOCK)}


def export_verdict(config: Config, iteration: int
                   ) -> tuple[str | None, dict[str, Any], frozenset[tuple[str, str, str]] | None]:
    """(problem that refuses every item or None, what the export summary records, the judges a
    rollout grade may come from — None when nothing is enforced)."""
    cfg = config.grading.audit
    if cfg.anchors_dir is None:
        return None, {"status": "not configured"}, None
    try:
        result = audit(config, iteration)
    except (ConfigError, OSError, KeyError, ValueError, ValidationError, json.JSONDecodeError) as exc:
        result = {"passed": False, "problems": [f"the audit could not run: {type(exc).__name__}: {exc}"], "judges": []}
    status = {"status": "passed" if result["passed"] else cfg.mode, **result}
    if cfg.mode == "warn":
        return None, status, None
    if not result["passed"]:
        return f"judge audit failed: {result['problems'][:3]}", status, None
    return None, status, frozenset(tuple(j) for j in result["judges"])
