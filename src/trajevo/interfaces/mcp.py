"""The desk agent's tools: a stdio MCP server over the run operations in `runs`.

Deterministic work lives here (validation, state transitions, launching, redaction); the desk agent
decides what to do and talks to the operator. Tools run without a permission prompt; production
starts only with the plan the operator was shown (`plan_sha256`), and budgets bound what it spends.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time

from trajevo.interfaces import runs
from trajevo.core.config import ConfigError, load_config
from trajevo.core.fsutil import read_json
from trajevo.core.process import live_processes
from trajevo.core.secrets import run_secrets, scrub
from trajevo.core.state import Store

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
TEXT_LIMIT = 64 * 1024
INSTRUCTIONS = (
    "TrajEvo turns a business request into original agent tasks and verified solver trajectories. "
    "Call request_analysis for the user's request. When an event says the analysis finished, review "
    "feedback.md against the request (revise_analysis if needed), decide the scenes with the user, "
    "plan_scenes, show scene_plan and start_production only after they agree. Call events when the host tells you "
    "there are new events or the user comes back, and report what matters in plain language.")


# Runs belong to the desk conversation that started them; another one acts on them only when asked.
TAKE_OVER = {"type": "boolean", "default": False,
             "description": "Act on a run another desk conversation started. Only when the user explicitly asked for that run."}


def _run(name: str) -> dict:
    return {"type": "string", "description": f"Run name{name}: lowercase letters, digits, '.', '_' or '-'."}


TOOLS = [
    {"name": "runs", "description": "List the runs in this project with status, progress, whether a process works on them and whether this conversation started them.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "wiki", "description": "The project's analysis knowledge base: what analyses found about sources, which task directions worked and which did not, recurring problems and lessons, with every run's results. Without node: the query pack to read before planning a request. With node (for example idea:inbox-triage or run:order-audit): that entry's page.",
     "inputSchema": {"type": "object", "properties": {"node": {"type": "string"}}, "additionalProperties": False}},
    {"name": "run_status", "description": "One run in detail: status, progress, budget left, scenes, every task revision with why it was accepted or rejected, author questions and background evaluations.",
     "inputSchema": {"type": "object", "properties": {"run": _run("")}, "required": ["run"], "additionalProperties": False}},
    {"name": "scene_plan", "description": "A run's planned scenes with the analysis feedback, and plan_sha256. Show this to the user before start_production, which needs the same plan_sha256.",
     "inputSchema": {"type": "object", "properties": {"run": _run("")}, "required": ["run"], "additionalProperties": False}},
    {"name": "read_file", "description": "Read a text file inside a run (for example feedback.md, export/summary.json or a task file). Private and hidden files are not served.",
     "inputSchema": {"type": "object", "properties": {"run": _run(""), "path": {"type": "string", "description": "Path relative to the run directory."}},
                     "required": ["run", "path"], "additionalProperties": False}},
    {"name": "events", "description": "New events from the runs this conversation started or continued (analysis finished, task accepted or rejected, author question, run ended), oldest first. Each event is returned once.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "request_analysis", "description": "Create a run and analyse the request in the background. It never starts production. Calling it again with the same name and prompt returns the existing run.",
     "inputSchema": {"type": "object", "properties": {"name": _run(" for the new run"), "prompt": {"type": "string", "description": "The clarified business request: goals, paths, links and constraints, in the user's words where possible."}},
                     "required": ["name", "prompt"], "additionalProperties": False}},
    {"name": "revise_analysis", "description": "Send your review of a finished analysis back to its session and have it redo the analysis: what is out of scope, missing or unsupported. Its previous result is discarded.",
     "inputSchema": {"type": "object", "properties": {"run": _run(""), "note": {"type": "string"}, "take_over": TAKE_OVER},
                     "required": ["run", "note"], "additionalProperties": False}},
    {"name": "plan_scenes", "description": "Set the scenes of an analysed run, as agreed with the user. Each scene: id, title, prompt (self-contained guidance for its author), form (final_answer, terminal_output, files, service_state or simulated_user), expected_trajectories, and sources: what the author may collect from ({kind: file, path} for an input the analysis classified as material, {kind: link, url}, {kind: public, description}). Replaces an earlier plan until production starts.",
     "inputSchema": {"type": "object", "properties": {"run": _run(""), "scenes": {"type": "array", "items": {"type": "object"}}, "take_over": TAKE_OVER},
                     "required": ["run", "scenes"], "additionalProperties": False}},
    {"name": "start_production", "description": "Paid. Start producing tasks and trajectories for a run with planned scenes. Needs the plan_sha256 from scene_plan and the user's agreement.",
     "inputSchema": {"type": "object", "properties": {"run": _run(""), "target": {"type": "integer", "minimum": 1, "description": "Qualifying complete solver trajectories to produce."},
                                                      "plan_sha256": {"type": "string"}, "take_over": TAKE_OVER}, "required": ["run", "target", "plan_sha256"], "additionalProperties": False}},
    {"name": "continue_run", "description": "Paid. Continue a run that ended or was interrupted: delivers queued messages, collects background evaluations and retries infrastructure errors.",
     "inputSchema": {"type": "object", "properties": {"run": _run(""), "take_over": TAKE_OVER}, "required": ["run"], "additionalProperties": False}},
    {"name": "rewind_scene", "description": "Paid. Replace one scene's author session and continue the run; notes, submissions and evidence are kept. reset_workspace also archives that scene's workspace.",
     "inputSchema": {"type": "object", "properties": {"run": _run(""), "scene": {"type": "string"}, "reset_workspace": {"type": "boolean", "default": False}, "take_over": TAKE_OVER},
                     "required": ["run", "scene"], "additionalProperties": False}},
    {"name": "fork_run", "description": "Paid. Start a new run that reuses another run's finished analysis, for example to produce with a changed configuration.",
     "inputSchema": {"type": "object", "properties": {"run": _run(" to reuse"), "name": _run(" for the new run"), "target": {"type": "integer", "minimum": 1}},
                     "required": ["run", "name", "target"], "additionalProperties": False}},
    {"name": "evaluate_task", "description": "Paid. Evaluate one existing Harbor task directory (lint, review, reference, nop and solver trials) without authors.",
     "inputSchema": {"type": "object", "properties": {"name": _run(" for the evaluation run"), "task": {"type": "string", "description": "Task directory, relative to the project."},
                                                      "target": {"type": "integer", "minimum": 1}, "simulated_user": {"type": "boolean", "default": False},
                                                      "persona": {"type": "string", "description": "With simulated_user: persona file inside the task."}},
                     "required": ["name", "task", "target"], "additionalProperties": False}},
    {"name": "stop_run", "description": "Stop a run. Evaluations it left running end, unscored, and continuing the run retries them.",
     "inputSchema": {"type": "object", "properties": {"run": _run(""), "take_over": TAKE_OVER}, "required": ["run"], "additionalProperties": False}},
    {"name": "message_author", "description": "Send the user's words to one agent of a run (a scene id such as s1, or analysis). It receives them when idle; continue the run if it has ended.",
     "inputSchema": {"type": "object", "properties": {"run": _run(""), "agent": {"type": "string"}, "text": {"type": "string"}, "take_over": TAKE_OVER},
                     "required": ["run", "agent", "text"], "additionalProperties": False}},
]


class ToolError(Exception):
    """A refusal or invalid request, reported to the agent as tool output."""


def positive(target: object) -> None:
    if not isinstance(target, int) or isinstance(target, bool) or target < 1:
        raise ToolError("target must be a positive integer")


class Desk:
    def __init__(self, project: Path, config_path: Path):
        self.project, self.config_path = project.resolve(), config_path.resolve()

    def store(self, name: str) -> Store:
        root = runs.run_root(self.project, name)
        if not (root / "run.json").exists():
            raise ToolError(f"no run named {name}")
        return Store(root)

    def summary(self, store: Store) -> dict:
        path = store.root / "export/summary.json"
        return read_json(path) if path.exists() else {}

    def mine(self, store: Store) -> bool:
        """Whether this desk conversation started or continued the run. Outside a conversation
        (no Paseo agent) every run is reachable."""
        agent = os.environ.get("PASEO_AGENT_ID")
        return not agent or (store.data.get("desk") or {}).get("agent") == agent

    def claim(self, store: Store, take_over: bool) -> None:
        """A run another conversation owns is left alone unless the operator asked for it."""
        if take_over is not True and (store.data.get("desk") or {}).get("agent") and not self.mine(store):
            raise ToolError(f"{store.root.name} was started by another desk conversation; ask the user before "
                            "acting on it, and pass take_over only if they say so")

    # Read-only tools

    def runs(self) -> dict:
        return {"runs": [{"run": store.root.name, "status": store.data["status"], "active": runs.active(store),
                          "target": store.data["target"], "qualifying": self.summary(store).get("n_trajectories", 0),
                          "created_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(store.data["created_at"])),
                          "this_conversation": self.mine(store)}
                         for store in runs.runs(self.project)]}

    def wiki(self, node: str | None = None) -> dict:
        from trajevo.production.wiki import Wiki
        wiki = Wiki(self.project, self.config())
        if node is None:
            return {"query_pack": wiki.regenerate(), "note": "call wiki with a node for its page"}
        nodes, edges = wiki.model()
        if not isinstance(node, str) or node not in nodes:
            raise ToolError(f"no wiki entry {node}")
        return {"node": node, "page": wiki.page(node, nodes, edges)}

    def run_status(self, run: str) -> dict:
        from trajevo.production.pipeline import describe
        store = self.store(run)
        data, summary = store.data, self.summary(store)
        used = sum(item.get("status") in ("evaluating", "accepted", "rejected") for item in data["submissions"].values())
        result = {
            "run": run, "status": data["status"], "active": runs.active(store), "mode": data.get("mode", "produce"),
            "prompt": runs.redact(store, data["prompt"])[:2000], "target": data["target"],
            "qualifying": summary.get("n_trajectories", 0), "sft_records": summary.get("sft_records", 0),
            "this_conversation": self.mine(store), "scene_progress": summary.get("scenarios", {}),
            "submissions_left": None if data["config"]["budget"].get("submissions") is None else max(0, data["config"]["budget"]["submissions"] - used),
            "elapsed_minutes": round(runs.elapsed(store) / 60, 1),
            "scenes": [{"id": s["id"], "title": s.get("title")} for s in data["scenes"]],
            "tasks": [{"revision": key, "scene": item.get("scene"), "task": item.get("task"), "status": item.get("status"),
                       "why": runs.redact(store, describe(item))} for key, item in data["submissions"].items()],
            "agents": [{"id": name, "declared": {**declared, "note": runs.redact(store, declared.get("note", ""))} if declared else None,
                         "waiting_for_permission": bool(actor.get("waiting_permission")),
                         "model_error_exhausted": bool(actor.get("model_error_exhausted"))}
                       for name, actor in data["actors"].items() for declared in [actor.get("declared")]],
            "background_evaluations": len(live_processes(store.root / "private/jobs")),
        }
        log = store.root / "private/console.log"
        if log.exists() and not result["active"] and data["status"] in ("new", "interrupted", "infrastructure_error"):
            result["log_tail"] = runs.redact(store, log.read_text(encoding="utf-8", errors="replace"))[-1500:]
        return result

    def plan(self, store: Store) -> tuple[dict, str]:
        feedback = store.root / "feedback.md"
        plan = {"scenes": store.data["scenes"], "references": store.data.get("references"),
                "feedback": runs.redact(store, feedback.read_text(encoding="utf-8", errors="replace")) if feedback.exists() else ""}
        return plan, hashlib.sha256(json.dumps(plan, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def scene_plan(self, run: str) -> dict:
        store = self.store(run)
        if not store.data["scenes"]:
            raise ToolError(f"{run} has no planned scenes (status {store.data['status']}); read its feedback.md, "
                            "then plan_scenes with the user")
        plan, digest = self.plan(store)
        # The whole plan is returned: plan_sha256 covers exactly what the operator can be shown.
        return {"run": run, "status": store.data["status"], "target": store.data["target"], **plan, "plan_sha256": digest}

    def read_file(self, run: str, path: str) -> dict:
        store = self.store(run)
        try:
            target = runs.public_path(store, path)
        except PermissionError as exc:
            raise ToolError(str(exc)) from None
        if target.is_dir():
            return {"path": path, "entries": sorted(p.name + ("/" if p.is_dir() else "") for p in target.iterdir()
                                                    if not p.name.startswith(".") and p.name != "private")}
        if not target.is_file():
            raise ToolError(f"no file {path}")
        with target.open("rb") as stream:
            data = stream.read(TEXT_LIMIT + 4096)  # the margin lets a secret crossing the limit be redacted whole
        if b"\x00" in data:
            raise ToolError("binary files are not shown")
        text = runs.redact(store, data.decode("utf-8", errors="replace"))
        return {"path": path, "content": text[:TEXT_LIMIT], "truncated": len(text) > TEXT_LIMIT}

    def events(self) -> dict:
        from trajevo.interfaces.notify import acknowledge, acknowledged, journal
        agent, items = os.environ.get("PASEO_AGENT_ID"), []
        for store in runs.runs(self.project) if agent else []:
            # Each event names the conversation it was recorded for, so a run that changes hands
            # never shows one conversation the other's events.
            seen = acknowledged(store.root, agent)
            new = [event for event in journal(store.root, agent) if event["seq"] > seen]
            if new:
                acknowledge(store.root, agent, new[-1]["seq"])
                items.extend({key: value for key, value in event.items() if key != "agent"} for event in new)
        return {"events": sorted(items, key=lambda event: event["ts"])}

    # Tools that create or change runs

    def config(self):
        return load_config(self.config_path)

    def owner(self) -> dict | None:
        """The desk conversation calling this tool: Paseo names it to the agent's whole process tree.
        Its run reports there, and an analysis is listed under the desk's Paseo project."""
        from trajevo.interfaces.desk import desk_project
        agent = os.environ.get("PASEO_AGENT_ID")
        return {"agent": agent, "project": desk_project(self.config())} if agent else None

    def launch(self, store: Store, *extra: str) -> None:
        try:
            runs.launch(store, self.config_path, *extra, owner=self.owner())
        except runs.RunBusy as exc:
            raise ToolError(f"{store.root.name}: {exc}") from None
        except ConfigError as exc:
            raise ToolError(f"{store.root.name}: {exc}; fork the run to use the current configuration") from None

    def request_analysis(self, name: str, prompt: str) -> dict:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ToolError("prompt must describe the request")
        root = runs.run_root(self.project, name)
        if (root / "run.json").exists():
            store = Store(root)
            if not self.mine(store):
                raise ToolError(f"run {name} belongs to another desk conversation; choose a new name")
            if store.data["prompt"] != prompt:
                raise ToolError(f"run {name} already exists with another request; choose a new name")
            return {"run": name, "status": store.data["status"], "note": "this run already exists; nothing new was started"}
        if root.exists():
            raise ToolError(f"{root} exists but is not a run; choose a new name")
        store = Store.create(root, self.config(), prompt, None)
        store.data["cwd"] = str(self.project)
        store.save()
        self.launch(store)
        return {"run": name, "status": "analysing", "note": "analysis runs in the background; an event arrives when it finishes"}

    def start_production(self, run: str, target: int, plan_sha256: str, take_over: bool = False) -> dict:
        store = self.store(run)
        self.claim(store, take_over)
        if store.data.get("mode") == "evaluate" or store.data["target"] is not None:
            raise ToolError(f"{run} already has a target; use continue_run")
        if store.data["status"] != "prepared" or not store.data["scenes"]:
            raise ToolError(f"{run} is {store.data['status']}: review the analysis and plan_scenes with the user first")
        positive(target)
        if self.plan(store)[1] != plan_sha256:
            raise ToolError("the plan changed since you showed it; call scene_plan, show it again and ask the user")
        self.launch(store, "--target", str(target))
        return {"run": run, "status": "producing", "target": target}

    def continue_run(self, run: str, take_over: bool = False) -> dict:
        store = self.store(run)
        self.claim(store, take_over)
        if store.data["status"] in ("analyzed", "prepared") and store.data["target"] is None:
            raise ToolError(f"{run} is analysed: review it, plan_scenes with the user, then start_production "
                            "(revise_analysis if the analysis needs work)")
        if store.data["status"] == "completed":
            raise ToolError(f"{run} already reached its target")
        self.launch(store)
        return {"run": run, "status": "continuing"}

    def revise_analysis(self, run: str, note: str, take_over: bool = False) -> dict:
        store = self.store(run)
        self.claim(store, take_over)
        if store.data["target"] is not None or store.data["status"] not in ("analyzed", "prepared"):
            raise ToolError(f"{run} is {store.data['status']}: only a finished analysis without production can be revised")
        if not isinstance(note, str) or not note.strip():
            raise ToolError("note must say what to change")
        if runs.active(store):
            raise ToolError(f"{run} is active; wait until it is idle")
        try:
            runs.tell(store, "analysis", "The desk reviewed your analysis against the request and asks you to redo it:\n\n"
                      + note.strip() + "\n\nRewrite feedback.md and prepared.json accordingly, then end your turn.")
        except (ConfigError, ValueError) as exc:
            raise ToolError(str(exc)) from None
        store = Store(store.root)
        for key in ("references", "inputs"):
            store.data.pop(key, None)  # the analysis runs again in its own session
        store.data["actors"].get("analysis", {}).pop("validations", None)
        store.data.update(scenes=[], status="new")
        store.save()
        self.launch(store)
        return {"run": run, "status": "analysing", "note": "the analysis session revises its result; an event arrives when it finishes"}

    def plan_scenes(self, run: str, scenes: list, take_over: bool = False) -> dict:
        from trajevo.production.prepare import plan_scenes
        store = self.store(run)
        self.claim(store, take_over)
        if store.data["target"] is not None or store.data["status"] not in ("analyzed", "prepared"):
            raise ToolError(f"{run} is {store.data['status']}: scenes are planned after the analysis and before production")
        if runs.active(store):
            raise ToolError(f"{run} is active; wait until it is idle")
        try:
            plan = plan_scenes(store, self.config(), scenes)
        except ConfigError as exc:
            raise ToolError(str(exc)) from None
        return {"run": run, "status": "prepared", "scenes": [{"id": s["id"], "form": s["form"], "expected_trajectories": s["expected_trajectories"]}
                                                              for s in plan], "note": "show scene_plan to the user before start_production"}

    def rewind_scene(self, run: str, scene: str, reset_workspace: bool = False, take_over: bool = False) -> dict:
        store = self.store(run)
        self.claim(store, take_over)
        if scene not in store.data["actors"] or scene == "analysis":
            raise ToolError(f"{run} has no started scene {scene}")
        self.launch(store, "--rewind-scene", scene, *(("--reset-workspace",) if reset_workspace is True else ()))
        return {"run": run, "scene": scene, "status": "continuing with a new author session"}

    def fork_run(self, run: str, name: str, target: int) -> dict:
        source = self.store(run)
        positive(target)
        root = runs.run_root(self.project, name)
        if root.exists():
            raise ToolError(f"{name} exists; choose a new name")
        try:
            store = runs.fork(source, root, self.config(), target)
        except ConfigError as exc:
            raise ToolError(str(exc)) from None
        self.launch(store)
        return {"run": name, "forked_from": run, "status": "producing", "target": target}

    def evaluate_task(self, name: str, task: str, target: int, simulated_user: bool = False, persona: str | None = None) -> dict:
        root = runs.run_root(self.project, name)
        if root.exists():
            raise ToolError(f"{name} exists; choose a new name")
        positive(target)
        path = (self.project / task).resolve()
        if not path.is_relative_to(self.project):
            raise ToolError("the task must be inside the project")
        if any(path.is_relative_to(self.project / private) for private in (runs.RUNS, ".trajevo")):
            raise ToolError("tasks inside runs/ or .trajevo/ are not evaluated; copy the task elsewhere in the project first")
        try:
            store = runs.create_evaluation(root, self.config(), path, target, user=bool(simulated_user), persona=persona)
        except ConfigError as exc:
            raise ToolError(str(exc)) from None
        store.data["cwd"] = str(self.project)
        store.save()
        self.launch(store)
        return {"run": name, "status": "evaluating", "target": target}

    def stop_run(self, run: str, take_over: bool = False) -> dict:
        store = self.store(run)
        self.claim(store, take_over)
        root = store.root
        result = asyncio.run(runs.stop(root))
        return {"run": run, "status": result["status"],
                "note": "its process finishes the evaluations in progress, then stops" if result["status"] == "stop_requested" else ""}

    def message_author(self, run: str, agent: str, text: str, take_over: bool = False) -> dict:
        store = self.store(run)
        self.claim(store, take_over)
        if not isinstance(text, str) or not text.strip():
            raise ToolError("text must not be empty")
        try:
            runs.tell(store, agent, text)
        except (ConfigError, ValueError) as exc:
            raise ToolError(str(exc)) from None
        note = "delivered when the agent is idle" if runs.active(store) else "queued: continue the run to deliver it"
        return {"run": run, "agent": agent, "note": note}

    def secrets(self) -> set[str]:
        """Credentials of every run and of the desk itself: nothing the desk is shown may contain one."""
        found = run_secrets(self.config().desk.path() / ".trajevo/state")
        for store in runs.runs(self.project):
            found |= run_secrets(store.root)
        return found

    def call(self, name: str, arguments: dict) -> str:
        if name not in {tool["name"] for tool in TOOLS}:
            raise ToolError(f"no tool {name}")
        try:
            result = getattr(self, name)(**arguments)
        except TypeError as exc:
            raise ToolError(f"invalid arguments for {name}: {exc}") from None
        except ConfigError as exc:
            raise ToolError(str(exc)) from None
        return json.dumps(result, ensure_ascii=False, indent=2)


def handle(desk: Desk, message: object) -> dict | None:
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    if "id" not in message:
        return None  # notifications need no answer
    method, ident = message["method"], message["id"]
    params = message.get("params") if isinstance(message.get("params"), dict) else {}

    def ok(result):
        return {"jsonrpc": "2.0", "id": ident, "result": result}
    if method == "initialize":
        asked = str(params.get("protocolVersion", ""))
        return ok({"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "trajevo", "version": __import__("trajevo").__version__},
                   "instructions": INSTRUCTIONS})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        # One redaction boundary for everything the desk sees, results and refusals alike.
        try:
            text = desk.call(str(params.get("name")), arguments)
            return ok({"content": [{"type": "text", "text": scrub(text, desk.secrets())}]})
        except ToolError as exc:
            return ok({"content": [{"type": "text", "text": scrub(str(exc), desk.secrets())}], "isError": True})
        except Exception as exc:  # an unexpected failure must not end the server or leak a traceback
            print(f"trajevo mcp: {params.get('name')} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return ok({"content": [{"type": "text", "text": f"internal error ({type(exc).__name__}); try again or tell the user"}], "isError": True})
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": f"unknown method {method}"}}


def refresh_gateway(config_path: Path) -> None:
    """A new desk conversation starts this server: bring the desk's gateway up, with the current
    configuration (a changed desk model restarts it). Only for a desk `trajevo setup` prepared."""
    from trajevo.interfaces.desk import ensure_gateway
    try:
        config = load_config(config_path)
        if (config.desk.path() / ".trajevo/state/run.json").exists():
            asyncio.run(ensure_gateway(config))
    except Exception as exc:  # the tools still work; the conversation's model calls show the problem
        print(f"trajevo mcp: desk gateway: {type(exc).__name__}: {exc}", file=sys.stderr)


def serve(project: Path, config_path: Path) -> int:
    """Newline-delimited JSON-RPC over stdio, as MCP clients spawn it."""
    desk = Desk(project, config_path)
    threading.Thread(target=refresh_gateway, args=(desk.config_path,), daemon=True).start()
    stdin = open(sys.stdin.fileno(), encoding="utf-8", errors="replace", closefd=False)
    stdout = open(sys.stdout.fileno(), "w", encoding="utf-8", closefd=False, newline="\n")
    for line in stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            response = handle(desk, message)
        if response is not None:
            stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            stdout.flush()
    return 0
