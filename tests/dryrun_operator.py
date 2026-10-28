"""Scripted operator: one iteration of prompts/runbook.md using only the trajevo CLI.

This is the code-side acceptance run (fake claude-code via configs/dryrun.yaml or the test
config): every machine gate is exercised and every product lands where the runbook says.
A real operator is an agent reading the runbook; this script makes the same tool calls.

    TRAJEVO_GATEWAY_TOKEN=... python tests/dryrun_operator.py --config configs/dryrun.yaml \
        --iter 0 --generation-root runs_dryrun/generation --results-dir tests/fixtures/results

The "generation side" is a separate directory here; only bundles cross between the two.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

K_STUDENT = 2


class Operator:
    def __init__(self, config: str, iteration: int, generation_root: Path) -> None:
        self.config = config
        self.iteration = iteration
        self.gen = generation_root
        self.log: list[str] = []
        self.timings: list[tuple[float, str]] = []
        self.layout = self.run("layout", "--config", config, "--iter", str(iteration))
        self.iter_dir = Path(self.layout["iter_dir"])
        self.scratch = self.iter_dir / ".operator"
        self.scratch.mkdir(parents=True, exist_ok=True)

    # --- plumbing ------------------------------------------------------------------------
    def run(self, *args: str, ok_codes: tuple[int, ...] = (0,)) -> Any:
        started = time.monotonic()
        proc = subprocess.run([sys.executable, "-m", "trajevo.cli", *args], capture_output=True, text=True,
                              encoding="utf-8")
        self.timings.append((round(time.monotonic() - started, 1), " ".join(args[:4])))
        if proc.returncode not in ok_codes:
            raise SystemExit(f"trajevo {' '.join(args[:2])} failed ({proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
        return json.loads(proc.stdout) if proc.stdout.strip() else {}

    def prompt(self, name: str, text: str) -> str:
        path = self.scratch / f"{name}.prompt.md"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def teacher(self, role: str, dest: Path, prompt: str, inputs: dict[str, Path], outputs: list[str],
                checks: list[str], optional: list[str] | None = None, hint: str = "") -> dict[str, Any]:
        args = ["spawn", "teacher", "--config", self.config, "--role", role, "--dest", str(dest),
                "--prompt-file", self.prompt(f"{role}-{hint}", prompt), "--iter", str(self.iteration), "--hint", hint]
        for name, path in inputs.items():
            args += ["--input", f"{name}={path}"]
        for name in outputs:
            args += ["--output", name]
        for name in optional or []:
            args += ["--optional-output", name]
        for spec in checks:
            args += ["--check", spec]
        result = self.run(*args, ok_codes=(0, 1))
        if not result["ok"]:  # the operator decides: one retry with the reported problems
            retry = prompt + "\n\nThe previous attempt was rejected: " + "; ".join(result["problems"])
            args[args.index("--prompt-file") + 1] = self.prompt(f"{role}-{hint}-retry", retry)
            result = self.run(*args, ok_codes=(0, 1))
        return result

    # --- stages ----------------------------------------------------------------------------
    def feedback(self, results_dir: Path) -> list[dict[str, Any]]:
        directions = Path(self.layout["directions"])
        if not directions.exists():
            self.teacher("feedback", directions.parent, "Read the external results and write directions.json.",
                         {"results": results_dir}, ["directions.json"], ["directions:directions.json"])
        self.run("check", "directions", str(directions))
        return json.loads(directions.read_text(encoding="utf-8"))["directions"]

    def design(self, directions: list[dict[str, Any]]) -> list[Path]:
        tasks = []
        for direction in directions:
            work = self.iter_dir / "design" / direction["id"]
            (work / "inputs").mkdir(parents=True, exist_ok=True)
            (work / "inputs" / "direction.json").write_text(json.dumps(direction), encoding="utf-8")
            n = direction["target_tasks"]
            outputs = [f"rubric_{k}.json" for k in range(1, n + 1)]
            result = self.teacher("designer", work, f"Design N_TASKS={n} tasks for the direction.",
                                  {"direction.json": work / "inputs" / "direction.json"}, outputs,
                                  [f"rubric:{o}" for o in outputs], hint=direction["id"])
            if not result["ok"]:
                self.log.append(f"design {direction['id']} failed: {result['problems']}")
                continue
            for k, name in enumerate(outputs, start=1):
                task = self.iter_dir / "tasks" / f"{direction['id']}-{k}"
                task.mkdir(parents=True, exist_ok=True)
                shutil.copy2(work / name, task / "rubric.json")
                shutil.copy2(work / "inputs" / "direction.json", task / "direction.json")
                tasks.append(task)
        return tasks

    def build(self, tasks: list[Path]) -> list[Path]:
        built = []
        for task in tasks:
            if not (task / "instruction.md").exists():
                result = self.teacher("env_builder", task, "Build the task from its rubric.",
                                      {"rubric.json": task / "rubric.json", "direction.json": task / "direction.json"},
                                      ["instruction.md", "workspace", "blueprint.json"],
                                      ["exists:instruction.md", "blueprint:blueprint.json"],
                                      optional=["user_sim.md", "generators"], hint=task.name)
                if not result["ok"]:
                    self.log.append(f"build {task.name} failed: {result['problems']}")
                    continue
            check = self.run("check", "task", str(task), ok_codes=(0, 1))
            if not check["ok"]:
                self.log.append(f"build {task.name} rejected: {check['problems']}")
                continue
            built.append(task)
        return built

    def validate(self, tasks: list[Path]) -> list[Path]:
        usable = []
        leakage = self.run("leakage", "--config", self.config, *map(str, tasks), ok_codes=(0, 1))
        for task in tasks:
            if not leakage["tasks"][task.name]["passed"]:  # hard gate: never goes to rollout
                self.log.append(f"{task.name} rejected by leakage")
                continue
            inputs = {"workspace": task / "workspace", "rubric.json": task / "rubric.json",
                      "instruction.md": task / "instruction.md"}
            if (task / "user_sim.md").exists():
                inputs["user_sim.md"] = task / "user_sim.md"
            review = self.teacher("validator", task / "validation", "Review this task.", inputs,
                                  ["validation.json"], ["validation:validation.json"], hint=task.name)
            verdict_file = task / "validation" / "validation.json"
            if not review["ok"] or not json.loads(verdict_file.read_text(encoding="utf-8"))["ok"]:
                self.log.append(f"{task.name} rejected by validator")
                continue
            outcome = self.rollout_and_grade(task, "strong", "strong-0")
            if outcome and outcome["passed"]:
                usable.append(task)
            else:
                self.log.append(f"{task.name} not solvable by the strong model")
        return usable

    def rollout(self, task: Path, harness: str, rollout_id: str) -> Path:
        """Ship the task to the generation side, run it (multi-turn if it has user_sim.md), bring it back."""
        local = task / "rollouts" / rollout_id
        local.mkdir(parents=True, exist_ok=True)
        bundles = self.scratch / "bundles"
        out_bundle, back_bundle = bundles / f"{task.name}-{rollout_id}.task.tgz", bundles / f"{task.name}-{rollout_id}.result.tgz"
        self.run("bundle", "pack-task", "--config", self.config, "--task", str(task), "--out", str(out_bundle))
        gen_task, gen_out = self.gen / task.name / f"{rollout_id}-task", self.gen / task.name / rollout_id
        if gen_task.exists():
            shutil.rmtree(gen_task)
        self.run("bundle", "unpack", "--bundle", str(out_bundle), "--dest", str(gen_task), "--kind", "task")
        user_sim = task / "user_sim.md"
        if not user_sim.exists():
            self.run("spawn", "rollout", "--config", self.config, "--harness", harness, "--task", str(gen_task),
                     "--out", str(gen_out))
        else:
            self.dialogue(task, harness, gen_task, gen_out, local, user_sim)
        self.run("bundle", "pack-result", "--rollout", str(gen_out), "--out", str(back_bundle))  # deletes gen_out
        self.run("bundle", "unpack", "--bundle", str(back_bundle), "--dest", str(local), "--kind", "result")
        self.run("trace", "--config", self.config, str(local), ok_codes=(0, 1))
        return local

    def dialogue(self, task: Path, harness: str, gen_task: Path, gen_out: Path, local: Path, user_sim: Path) -> None:
        """The relay: only the student's reply and the simulated user's message cross, as exact
        files written by the tools themselves (--result-out / --message-out)."""
        dialogue, sim_log = local / "dialogue.jsonl", local / "sim.jsonl"
        reply, message = self.scratch / "assistant.txt", self.scratch / "user-turn.txt"
        self.run("spawn", "open", "--config", self.config, "--harness", harness, "--task", str(gen_task), "--out", str(gen_out))
        try:
            turn = self.run("spawn", "turn", "--config", self.config, "--handle", str(gen_out),
                            "--result-out", str(reply), ok_codes=(0, 1))
            self.run("sim", "init", "--dialogue", str(dialogue), "--instruction", str(task / "instruction.md"))
            while not turn.get("timed_out") and (turn.get("result") or "").strip():
                nxt = self.run("sim", "next", "--config", self.config, "--dialogue", str(dialogue),
                               "--user-sim", str(user_sim), "--log", str(sim_log), "--assistant-file", str(reply),
                               "--turn", str(turn["n"]), "--message-out", str(message))
                if nxt["done"] or nxt.get("limit_reached"):
                    break
                turn = self.run("spawn", "turn", "--config", self.config, "--handle", str(gen_out),
                                "--prompt-file", str(message), "--result-out", str(reply), ok_codes=(0, 1))
        finally:
            self.run("spawn", "close", "--config", self.config, "--handle", str(gen_out))

    def grade(self, task: Path, rollout: Path) -> dict[str, Any] | None:
        trace = json.loads((rollout / "trace.json").read_text(encoding="utf-8"))
        if trace["status"] not in ("ok", "timeout", "cli_failed"):
            return None  # infrastructure problem: not an attempt (the operator may retry it)
        judge_dir = rollout / "grades" / "judge_0"
        if trace["status"] == "ok":
            self.teacher("judge", judge_dir, "Grade this attempt against the rubric.",
                         {"workspace": rollout / "workspace", "rubric.json": task / "rubric.json",
                          "instruction.md": task / "instruction.md", "transcript.md": rollout / "transcript.md"},
                         ["grade.json"], ["grade:grade.json@rubric.json"], hint=f"{task.name}-{rollout.name}")
        grades = sorted(str(p) for p in (rollout / "grades").glob("*/grade.json"))
        if not grades:
            return {"passed": False, "score": 0.0}
        result = self.run("check", "outcome", "--config", self.config, "--rubric", str(task / "rubric.json"),
                          "--grades", *grades, "--write", str(rollout / "outcome.json"), ok_codes=(0, 1))
        return result["outcome"]

    def rollout_and_grade(self, task: Path, harness: str, rollout_id: str) -> dict[str, Any] | None:
        return self.grade(task, self.rollout(task, harness, rollout_id))

    def curate(self, tasks: list[Path]) -> dict[str, Any]:
        items, difficulty = [], {}
        for task in tasks:
            student = []
            for k in range(K_STUDENT):
                outcome = self.rollout_and_grade(task, "student", f"student-{k}")
                if outcome is not None:
                    student.append((f"student-{k}", outcome))
            rate = sum(o["passed"] for _, o in student) / len(student) if student else None
            difficulty[task.name] = rate
            rel = task.relative_to(self.iter_dir).as_posix()
            if rate == 0:
                items.append({"task_dir": rel, "rollout_dir": f"{rel}/rollouts/strong-0", "role": "chosen", "source": "strong"})
            elif rate is not None and rate < 1:
                for rid, outcome in student:
                    items.append({"task_dir": rel, "rollout_dir": f"{rel}/rollouts/{rid}",
                                  "role": "chosen" if outcome["passed"] else "rejected", "source": "student"})
        selection = Path(self.layout["selection"])
        selection.parent.mkdir(parents=True, exist_ok=True)
        selection.write_text(json.dumps({"items": items}, indent=2), encoding="utf-8")
        Path(self.layout["difficulty"]).write_text(json.dumps(difficulty, indent=2), encoding="utf-8")
        self.run("check", "selection", "--config", self.config, "--iter", str(self.iteration))
        return difficulty


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--iter", type=int, default=0)
    parser.add_argument("--generation-root", required=True)
    parser.add_argument("--results-dir", required=True)
    args = parser.parse_args()
    op = Operator(args.config, args.iter, Path(args.generation_root))
    directions = op.feedback(Path(args.results_dir))
    tasks = op.build(op.design(directions))
    usable = op.validate(tasks)
    difficulty = op.curate(usable)
    export = op.run("export", "--config", args.config, "--iter", str(args.iter))
    rollouts = [str(p) for p in op.iter_dir.glob("tasks/*/rollouts/*") if p.is_dir()]
    stats = op.run("trace", "--config", args.config, "--stats", *rollouts)
    by_command: dict[str, list[float]] = {}
    for seconds, command in op.timings:
        by_command.setdefault(" ".join(command.split()[:2]), []).append(seconds)
    print(json.dumps({"tasks": [t.name for t in tasks], "usable": [t.name for t in usable], "difficulty": difficulty,
                      "export": export, "trace_stats": stats["by_status"], "log": op.log,
                      "seconds_by_command": {k: [len(v), round(sum(v), 1)] for k, v in by_command.items()}},
                     indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
