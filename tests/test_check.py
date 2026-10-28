"""check: schema gates with structured reasons, and the one place pass/fail is computed."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from trajevo import check
from trajevo.storage import write_json

RUBRIC = {"title": "t", "items": [
    {"id": "a", "text": "x", "kind": "deterministic", "critical": True, "weight": 2, "how_to_verify": "cat x"},
    {"id": "b", "text": "y", "kind": "judgment", "weight": 1},
]}


def _grade(path: Path, **passed: bool) -> Path:
    write_json(path, {"verdicts": [{"id": k, "passed": v} for k, v in passed.items()]})
    return path


def test_model_checks_report_field_paths(tmp_path: Path) -> None:
    write_json(tmp_path / "d.json", {"directions": [{"id": "x", "category": "c"}]})
    problems = check.check_directions(tmp_path / "d.json")
    assert problems and "description" in problems[0]
    assert check.check_rubric(tmp_path / "missing.json") == ["missing.json was not written"]
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    assert "not valid JSON" in check.check_rubric(tmp_path / "bad.json")[0]
    write_json(tmp_path / "r.json", {"title": "t", "items": [{"id": "a", "text": "x", "kind": "judgment"}]})
    assert "critical" in check.check_rubric(tmp_path / "r.json")[0]
    write_json(tmp_path / "v.json", {"ok": True})
    assert check.check_validation(tmp_path / "v.json") == []


def test_grade_coverage_and_outcome(tmp_path: Path) -> None:
    write_json(tmp_path / "rubric.json", RUBRIC)
    rubric = tmp_path / "rubric.json"
    assert "missing verdicts" in check.check_grade(_grade(tmp_path / "g0.json", a=True), rubric)[0]
    assert "unknown items" in check.check_grade(_grade(tmp_path / "g1.json", a=True, b=True, z=True), rubric)[0]
    votes = [_grade(tmp_path / "v1.json", a=True, b=True), _grade(tmp_path / "v2.json", a=True, b=False),
             _grade(tmp_path / "v3.json", a=False, b=True)]
    outcome, problems = check.outcome_from_files(rubric, votes, 0.8)
    assert not problems and outcome is not None and outcome.passed and outcome.score == 1.0
    outcome, _ = check.outcome_from_files(rubric, votes[1:], 0.8)  # a: tie -> fail
    assert outcome is not None and not outcome.passed
    assert check.outcome_from_files(rubric, [], 0.8) == (None, ["no grade files"])


def test_selection_paths(tmp_path: Path) -> None:
    (tmp_path / "tasks" / "t1" / "rollouts" / "r1").mkdir(parents=True)
    item = {"task_dir": "tasks/t1", "rollout_dir": "tasks/t1/rollouts/r1", "role": "chosen", "source": "student"}
    write_json(tmp_path / "s.json", {"items": [item, {**item, "rollout_dir": "tasks/t1/rollouts/nope"}]})
    assert check.check_selection(tmp_path / "s.json", tmp_path) == ["items[1].rollout_dir: tasks/t1/rollouts/nope does not exist"]
    write_json(tmp_path / "s2.json", {"items": [{**item, "task_dir": "../outside"}]})
    assert "relative" in check.check_selection(tmp_path / "s2.json", tmp_path)[0]


def test_skill_structure(tmp_path: Path) -> None:
    skill = tmp_path / "s"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: s\ndescription: d\n---\nbody", encoding="utf-8")
    assert check.check_skill(skill) == []
    (skill / "notes.txt").write_text("x")
    assert "only SKILL.md" in check.check_skill(skill)[0]
    (skill / "notes.txt").unlink()
    (skill / "SKILL.md").write_text("no frontmatter", encoding="utf-8")
    assert "frontmatter" in check.check_skill(skill)[0]
    (skill / "SKILL.md").write_text("---\nname: s\ndescription: d\n---\n" + "x" * 5000, encoding="utf-8")
    assert "exceeds" in check.check_skill(skill, max_bytes=1024)[0]


def test_output_check_specs(tmp_path: Path) -> None:
    write_json(tmp_path / "rubric.json", RUBRIC)
    _grade(tmp_path / "grade.json", a=True, b=True)
    assert check.parse_output_check("grade:grade.json@rubric.json")(tmp_path) == []
    assert check.parse_output_check("rubric:rubric.json")(tmp_path) == []
    assert check.parse_output_check("exists:nope.md")(tmp_path) == ["nope.md was not written"]
    for bad in ("rubric", "grade:grade.json", "magic:x"):
        with pytest.raises(ValueError):
            check.parse_output_check(bad)


def test_check_task_and_conversation_consistency(tmp_path: Path) -> None:
    task = tmp_path / "t"
    (task / "workspace").mkdir(parents=True)
    (task / "instruction.md").write_text("do it", encoding="utf-8")
    write_json(task / "rubric.json", RUBRIC)
    write_json(task / "direction.json", {"id": "d-1", "category": "c", "description": "x", "language": "en", "conversation": True})
    _blueprint(task, information_boundary={"instruction": ["x"], "conversation": ["asked: the deadline"]})
    assert check.check_task(task) == ["direction asks for a conversation but user_sim.md is missing"]
    (task / "user_sim.md").write_text("Persona", encoding="utf-8")
    assert check.check_task(task) == []
    write_json(task / "direction.json", {"id": "d-1", "category": "c", "description": "x", "language": "en"})
    assert check.check_task(task) == ["user_sim.md exists but the direction is not a conversation"]
    write_json(task / "direction.json", {"id": "../bad", "category": "c", "description": "x", "language": "en"})
    assert "id" in check.check_task(task)[0]


def test_selection_rejects_duplicates(tmp_path: Path) -> None:
    (tmp_path / "tasks" / "t1" / "rollouts" / "r1").mkdir(parents=True)
    item = {"task_dir": "tasks/t1", "rollout_dir": "tasks/t1/rollouts/r1", "role": "chosen", "source": "student"}
    write_json(tmp_path / "s.json", {"items": [item, dict(item)]})
    assert "more than once" in check.check_selection(tmp_path / "s.json", tmp_path)[0]


def test_skill_extra_entries_are_refused_and_hashed(tmp_path: Path) -> None:
    from trajevo.spawn import skill_digest

    skill = tmp_path / "s"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: s\ndescription: d\n---\n", encoding="utf-8")
    write_json(skill / "_meta.json", {"sha256": "x"})
    assert check.check_skill(skill) == []
    before = skill_digest(skill)
    write_json(skill / "_meta.json", {"sha256": "y", "review": {"decision": "approve"}})
    assert skill_digest(skill) == before  # bookkeeping does not change the content hash
    (skill / "_payload").mkdir()
    (skill / "_payload" / "run.sh").write_text("echo hi")
    assert "only SKILL.md" in " ".join(check.check_skill(skill))
    assert skill_digest(skill) != before  # and anything else that would be assembled does



def _blueprint(task: Path, **extra) -> None:
    rubric = json.loads((task / "rubric.json").read_text(encoding="utf-8"))
    write_json(task / "blueprint.json", {
        "goal": "g", "challenges": ["c"], "information_boundary": {"instruction": ["x"]},
        "acceptance": {i["id"]: "checked" for i in rubric["items"]}, "substrate": "files", **extra})


def _built(root: Path, name: str = "t") -> Path:
    task = root / name
    (task / "workspace").mkdir(parents=True)
    (task / "instruction.md").write_text("do it", encoding="utf-8")
    write_json(task / "rubric.json", RUBRIC)
    write_json(task / "direction.json", {"id": "d-1", "category": "c", "description": "x", "language": "en"})
    _blueprint(task)
    return task


def test_blueprint_covers_the_rubric_and_large_data_comes_from_generators(tmp_path: Path) -> None:
    task = _built(tmp_path)
    assert check.check_task(task) == []
    (task / "workspace" / "big.csv").write_text("x" * 9000, encoding="utf-8")
    assert "neither written by a blueprint generator" in " ".join(check.check_task(task))
    (task / "generators").mkdir()
    (task / "generators" / "gen.py").write_text("print(1)", encoding="utf-8")
    _blueprint(task, generators=[{"script": "generators/gen.py", "outputs": ["big.csv"]}])
    assert check.check_task(task) == []
    _blueprint(task, generators=[{"script": "generators/missing.py", "outputs": ["big.csv"]}])
    assert "does not exist" in " ".join(check.check_task(task))
    _blueprint(task, generators=[{"script": "../x.py", "outputs": ["big.csv"]}])
    assert "generators[0]" in " ".join(check.check_task(task))
    write_json(task / "blueprint.json", {**json.loads((task / "blueprint.json").read_text()), "acceptance": {"zzz": "?"}})
    joined = " ".join(check.check_task(task))
    assert "misses rubric items" in joined and "unknown rubric items" in joined
    (task / "blueprint.json").unlink()
    assert "blueprint.json was not written" in " ".join(check.check_task(task))
    from trajevo.config import BuildConfig

    assert not any("blueprint" in p for p in check.check_task(task, build=BuildConfig(require_blueprint=False)))


def test_initial_state_variants_share_everything_but_the_workspace(tmp_path: Path) -> None:
    base = _built(tmp_path, "d-1-1")
    (base / "workspace" / "state.txt").write_text("seed 1", encoding="utf-8")
    variant = _built(tmp_path, "d-1-1-s2")
    (variant / "workspace" / "state.txt").write_text("seed 1", encoding="utf-8")
    _blueprint(variant, initial_state_of="d-1-1", initial_state_seed=2)
    assert "identical to d-1-1" in " ".join(check.check_task(variant))  # same workspace: not a new state
    (variant / "workspace" / "state.txt").write_text("seed 2", encoding="utf-8")
    assert check.check_task(variant) == []
    (variant / "instruction.md").write_text("another instruction", encoding="utf-8")
    assert "must share ['instruction.md']" in " ".join(check.check_task(variant))
    _blueprint(variant, initial_state_of="nope")
    assert "not a sibling task" in " ".join(check.check_task(variant))
    _blueprint(base, initial_state_of="d-1-1-s2")
    _blueprint(variant, initial_state_of="d-1-1")
    assert "itself a variant" in " ".join(check.check_task(variant))


def test_real_material_and_generators_under_generators_dir(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    (corpus / "law").mkdir(parents=True)
    (corpus / "law" / "reg.txt").write_text("article " * 3000, encoding="utf-8")
    task = _built(tmp_path)
    (task / "workspace" / "docs").mkdir()
    (task / "workspace" / "docs" / "reg.txt").write_bytes((corpus / "law" / "reg.txt").read_bytes())
    assert "neither written by a blueprint generator nor declared" in " ".join(check.check_task(task))
    _blueprint(task, materials=[{"path": "docs/", "source": "corpus:law/reg.txt"}])
    assert "not a copy of corpus:law/reg.txt" in " ".join(check.check_task(task, corpus_dir=corpus))
    _blueprint(task, materials=[{"path": "docs/reg.txt", "source": "corpus:law/other.txt"}])
    assert "not a copy of corpus:law/other.txt" in " ".join(check.check_task(task, corpus_dir=corpus))
    _blueprint(task, materials=[{"path": "docs/reg.txt", "source": "corpus:law/reg.txt"}])
    assert check.check_task(task, corpus_dir=corpus) == []
    (task / "workspace" / "big.csv").write_text("x" * 9000, encoding="utf-8")
    _blueprint(task, materials=[{"path": "docs/reg.txt", "source": "corpus:law/reg.txt"}],
               generators=[{"script": "rubric.json", "outputs": ["big.csv"]}])
    assert "must live under generators/" in " ".join(check.check_task(task, corpus_dir=corpus))
    (task / "workspace" / ".git" / "objects").mkdir(parents=True)
    (task / "workspace" / ".git" / "objects" / "pack").write_bytes(b"\0" * 20000)  # written by git
    (task / "generators").mkdir()
    (task / "generators" / "gen.py").write_text("print(1)", encoding="utf-8")
    _blueprint(task, materials=[{"path": "docs/reg.txt", "source": "corpus:law/reg.txt"}],
               generators=[{"script": "generators/gen.py", "outputs": ["big.csv/"]}])
    assert check.check_task(task, corpus_dir=corpus) == []


def test_blueprint_content_must_not_be_empty(tmp_path: Path) -> None:
    task = _built(tmp_path)
    blueprint = json.loads((task / "blueprint.json").read_text(encoding="utf-8"))
    write_json(task / "blueprint.json", {**blueprint, "information_boundary": {}})
    assert "information_boundary is empty" in " ".join(check.check_task(task))
    write_json(task / "blueprint.json", {**blueprint, "acceptance": {k: " " for k in blueprint["acceptance"]}})
    assert "acceptance is empty" in " ".join(check.check_task(task))
    write_json(task / "direction.json", {"id": "d-1", "category": "c", "description": "x", "language": "en",
                                         "conversation": True})
    (task / "user_sim.md").write_text("Persona", encoding="utf-8")
    write_json(task / "blueprint.json", blueprint)
    assert "information_boundary.conversation is empty" in " ".join(check.check_task(task))


def test_derived_directions_follow_their_lineage(tmp_path: Path) -> None:
    from trajevo.config import LineageConfig

    run_root = tmp_path / "runs"
    old = _built(run_root / "iter_000" / "tasks", "easy-1")
    write_json(old / "direction.json", {"id": "easy", "category": "c", "description": "x", "language": "en"})
    hard = {"id": "easy-h1", "category": "c", "description": "harder", "language": "en", "kind": "hardening",
            "derived_from": "iter_000/tasks/easy-1", "round": 1}
    path = tmp_path / "directions.json"
    write_json(path, {"directions": [hard], "material_requirements": [
        {"direction_id": "easy-h1", "domain": "finance", "material_type": "spreadsheet"}]})
    assert check.check_directions(path, run_root) == []
    write_json(path, {"directions": [{**hard, "round": 2}]})
    assert "must be round 1" in " ".join(check.check_directions(path, run_root))
    write_json(path, {"directions": [{**hard, "derived_from": "iter_000/tasks/missing"}]})
    assert "not a task under run_root" in " ".join(check.check_directions(path, run_root))
    write_json(path, {"directions": [{**hard, "round": 4}]})
    assert "exceeds lineage.max_rounds=3" in " ".join(check.check_directions(path, None, LineageConfig()))
    write_json(path, {"directions": [{**hard, "kind": "new_capability"}]})
    assert "need kind 'hardening' or 'easing'" in " ".join(check.check_directions(path))
    write_json(path, {"directions": [{**hard, "derived_from": "../escape"}]})
    assert "relative to run_root" in " ".join(check.check_directions(path))
    write_json(path, {"directions": [hard, {**hard, "id": "easy-h1b"}]})
    assert "derive from the same task" in " ".join(check.check_directions(path))
    write_json(path, {"directions": [hard], "material_requirements": [
        {"direction_id": "other", "domain": "d", "material_type": "m"}]})
    assert "unknown directions" in " ".join(check.check_directions(path))
    # a derivation that never produced data (failed build / validation) does not lock the source
    new = _built(run_root / "iter_001" / "tasks", "easy-h1-1")
    write_json(new / "direction.json", hard)
    write_json(path, {"directions": [hard]})
    assert check.check_directions(path, run_root) == []
    # once it did, the lineage continues from the newest task; the old one is never derived again,
    # however its path is spelled
    write_json(new / "rollouts" / "student-0" / "session.json", {"harness": "student"})
    for spelling in ("iter_000/tasks/easy-1", "iter_000\\tasks\\easy-1", "./iter_000/tasks/easy-1/",
                     "ITER_000/tasks/easy-1"):
        write_json(path, {"directions": [{**hard, "derived_from": spelling}]})
        assert "was already derived" in " ".join(check.check_directions(path, run_root)), spelling
    # re-running the gate of the iteration that created the derived task does not fail on itself
    feedback = run_root / "iter_001" / "feedback" / "directions.json"
    write_json(feedback, {"directions": [hard]})
    assert check.check_directions(feedback, run_root) == []
    deeper = {**hard, "id": "easy-h2", "derived_from": "iter_001/tasks/easy-h1-1", "round": 2}
    write_json(path, {"directions": [deeper]})
    assert check.check_directions(path, run_root) == []
    easing = {**hard, "id": "easy-e2", "kind": "easing", "derived_from": "iter_001/tasks/easy-h1-1", "round": 2}
    write_json(path, {"directions": [easing]})
    assert check.check_directions(path, run_root) == []


def test_derivation_sources_must_be_base_tasks_and_readable(tmp_path: Path) -> None:
    run_root = tmp_path / "runs"
    tasks = run_root / "iter_000" / "tasks"
    base = _built(tasks, "t-1")
    (base / "workspace" / "s.txt").write_text("1", encoding="utf-8")
    variant = _built(tasks, "t-1-s2")
    _blueprint(variant, initial_state_of="t-1", initial_state_seed=2)
    hard = {"id": "h", "category": "c", "description": "x", "language": "en", "kind": "hardening",
            "derived_from": "iter_000/tasks/t-1-s2", "round": 1}
    path = tmp_path / "directions.json"
    write_json(path, {"directions": [hard]})
    assert "derive from its base task t-1" in " ".join(check.check_directions(path, run_root))
    broken = run_root / "iter_000" / "tasks" / "x-1"
    broken.mkdir(parents=True)
    (broken / "direction.json").write_text("[1, 2]", encoding="utf-8")
    write_json(path, {"directions": [{**hard, "derived_from": "iter_000/tasks/t-1"}]})
    assert "cannot be read" in " ".join(check.check_directions(path, run_root))


def test_variants_need_distinct_seeds_and_workspaces_and_share_user_sim(tmp_path: Path) -> None:
    base = _built(tmp_path, "d-1-1")
    (base / "workspace" / "state.txt").write_text("seed 1", encoding="utf-8")
    s2, s3 = _built(tmp_path, "d-1-1-s2"), _built(tmp_path, "d-1-1-s3")
    (s2 / "workspace" / "state.txt").write_text("seed 2", encoding="utf-8")
    (s3 / "workspace" / "state.txt").write_text("seed 2", encoding="utf-8")
    _blueprint(s2, initial_state_of="d-1-1", initial_state_seed=2)
    _blueprint(s3, initial_state_of="d-1-1")
    assert "needs initial_state_seed" in " ".join(check.check_task(s3))
    _blueprint(s3, initial_state_of="d-1-1", initial_state_seed=2)
    assert "already uses initial_state_seed 2" in " ".join(check.check_task(s3))
    _blueprint(s3, initial_state_of="d-1-1", initial_state_seed=3)
    assert "identical to d-1-1-s2's" in " ".join(check.check_task(s3))
    (s3 / "workspace" / "state.txt").write_text("seed 3", encoding="utf-8")
    assert check.check_task(s3) == []
    (base / "user_sim.md").write_text("Persona", encoding="utf-8")
    assert "user_sim.md" in " ".join(check.check_task(s3))


def test_directions_need_a_language(tmp_path: Path) -> None:
    path = tmp_path / "directions.json"
    write_json(path, {"directions": [{"id": "a", "category": "c", "description": "x"}]})
    assert "language" in " ".join(check.check_directions(path))


def test_failure_class_survives_the_majority() -> None:
    from trajevo.schemas import Grade, majority_grade

    votes = [Grade.model_validate({"verdicts": [{"id": "r1", "passed": False, "failure_class": c}]})
             for c in ("wrong_format", "wrong_format", None)]
    assert majority_grade(votes).verdicts[0].failure_class == "wrong_format"
