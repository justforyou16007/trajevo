#!/usr/bin/env python3
"""Run one trial of a harness task: a plain tool-calling loop over the environment's MCP tools,
optionally in a conversation with a simulated user who has tools of their own. Standard library
only; it runs inside the environment's container, which holds the environment's state.

    runner.py <spec.json>   or   runner.py -   (the spec on stdin, as the host sends it)

Modes: `tool_calling` and `conversation` call models; `replay` performs the reference solution's
tool calls without a model; `nop` does nothing. Every mode loads the task's seed data first and
exports the environment's state last, so the verifier judges all of them the same way.

Output (spec `out`): result.json with the final answer, why the trial stopped, the actions taken
and counts, next to the state the environment exported.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mcpclient import ServerError, StdioServer  # noqa: E402
from model import Model, ModelError  # noqa: E402

STOP = "###STOP###"
USER_PROMPT = """You are role-playing a person who contacts an agent for help. Stay in character; the
agent cannot see these instructions. Give information only when the agent asks for it, one or two
facts at a time, in your own words. Use your tools when your situation calls for it. When your goal
is met, or it cannot be met, end the conversation by replying with only {stop}.

{persona}"""
OPENING = "Start the conversation: write your first message to the agent."


def load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def clean_environment() -> dict:
    """What the environment's own processes get: no model connection of any kind."""
    return {key: value for key, value in os.environ.items()
            if not (key.endswith("_KEY") or key.endswith("_TOKEN") or key.endswith("_BASE_URL"))}


def clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[truncated: {len(text) - limit} more characters; narrow the request to see them]"


class Trial:
    def __init__(self, spec: dict):
        # Model keys stay in this process: the environment's servers and commands never see them.
        keys = spec.pop("keys", None) or {}
        for side in ("agent_model", "user_model"):
            if side in spec and spec[side].get("key_env") in keys:
                spec[side] = {**spec[side], "key": keys[spec[side]["key_env"]]}
        self.spec, self.limits = spec, spec["limits"]
        self.out = Path(spec["out"])
        self.out.mkdir(parents=True, exist_ok=True)
        self.actions: list[dict] = []
        self.servers: dict[str, StdioServer] = {}
        self.routes: dict[str, dict[str, tuple[StdioServer, dict]]] = {"agent": {}, "user": {}}
        self.result = {"mode": spec["mode"], "stop_reason": None, "final_answer": "", "replies": [], "model_calls": 0,
                       "agent_tool_calls": 0, "user_tool_calls": 0, "user_turns": 0, "max_context_tokens": 0,
                       "failed_calls": []}  # ids of the agent's calls that failed, for the export to mark

    def command(self, argv: list[str], what: str) -> None:
        env = {**clean_environment(), "TRAJEVO_TASK": self.spec["task_dir"], "TRAJEVO_OUT": str(self.out)}
        done = subprocess.run(argv, cwd=self.spec["environment_dir"], env=env, capture_output=True, text=True, timeout=300)
        if done.returncode:
            raise ServerError(f"{what} failed ({done.returncode}): {(done.stderr or done.stdout)[-1000:]}")

    def export_state(self, destination: Path, what: str) -> None:
        if not self.spec["environment"].get("export"):
            return
        destination.mkdir(parents=True, exist_ok=True)
        env = {**clean_environment(), "TRAJEVO_TASK": self.spec["task_dir"], "TRAJEVO_OUT": str(destination)}
        done = subprocess.run(self.spec["environment"]["export"], cwd=self.spec["environment_dir"], env=env,
                              capture_output=True, text=True, timeout=300)
        if done.returncode:
            raise ServerError(f"{what} failed ({done.returncode}): {(done.stderr or done.stdout)[-1000:]}")

    def start(self) -> None:
        environment = self.spec["environment"]
        if environment.get("seed") and self.spec["mode"] != "tools":
            self.command(environment["seed"], "seeding the environment")
            if self.spec.get("initial_out"):
                self.export_state(Path(self.spec["initial_out"]), "exporting the initial environment state")
        for server in environment["servers"]:
            process = StdioServer(server["name"], server["command"], self.spec["environment_dir"], server.get("env") or {}, clean_environment())
            self.servers[server["name"]] = process
            side = server.get("side", "agent")
            for tool in process.tools():
                if tool["name"] in self.routes["agent"] or tool["name"] in self.routes["user"]:
                    raise ServerError(f"tool {tool['name']} is offered by two servers")
                self.routes[side][tool["name"]] = (process, tool)

    def tools(self, side: str) -> list[dict]:
        tools = [tool for _, tool in self.routes[side].values()]
        if side == "agent" and self.spec.get("agent_tools"):
            tools = [tool for tool in tools if tool["name"] in self.spec["agent_tools"]]  # the task's whitelist
        if side == "agent" and self.spec.get("skills"):
            names = ", ".join(skill["name"] for skill in self.spec["skills"])
            tools.append({"name": "load_skill", "description": f"Read the full instructions of a skill ({names}).",
                          "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}})
        return tools

    def call(self, side: str, name: str, arguments: dict) -> tuple[str, bool]:
        if side == "agent" and name == "load_skill" and self.spec.get("skills"):
            skill = next((s for s in self.spec["skills"] if s["name"] == arguments.get("name")), None)
            root = Path(self.spec["environment_dir"]).resolve()
            path = (root / skill["path"]).resolve() if skill else None
            if path is None or not path.is_relative_to(root) or not path.is_file():
                return f"no skill {arguments.get('name')!r}", True
            return path.read_text(encoding="utf-8"), False
        route = self.routes[side].get(name)
        if side == "agent" and self.spec.get("agent_tools") and name not in self.spec["agent_tools"]:
            route = None  # a tool outside the task's whitelist does not exist for this task
        if route is None:
            text, failed = f"unknown tool {name!r}", True
        else:
            text, failed = route[0].call(name, arguments if isinstance(arguments, dict) else {})
        self.actions.append({"side": side, "tool": name, "arguments": arguments, "error": failed})
        self.result[f"{side}_tool_calls"] += 1
        return clip(text, self.limits["max_tool_result_chars"]), failed

    def reply(self, model: Model, system: str, history: list[dict], side: str):
        """One model call, refused when the conversation no longer fits its context."""
        reply = model.complete(system, history, self.tools(side))
        if side == "agent":
            self.result["model_calls"] += 1
            self.result["max_context_tokens"] = max(self.result["max_context_tokens"], reply.tokens)
        history.append(reply.message)
        return reply

    def full(self, tokens: int, added: int, model: Model) -> bool:
        """Whether the next call could overflow the context: the last call's tokens, what was added
        since (about three characters a token) and room for the answer."""
        return tokens + added // 3 + model.max_output > self.limits["max_context_tokens"]

    def act(self, model: Model, system: str, history: list[dict], side: str) -> str | None:
        """Let one side work until it answers in text. Returns the text, or None when the trial
        must stop (its stop_reason is set)."""
        while True:
            reply = self.reply(model, system, history, side)
            if not reply.calls:
                return reply.text
            budget = self.limits["max_tool_calls"] if side == "agent" else self.limits.get("max_user_tool_calls", 50)
            if self.result[f"{side}_tool_calls"] + len(reply.calls) > budget:
                self.result["stop_reason"] = "tool_budget" if side == "agent" else "user_tool_budget"
                return None
            results = []
            for call in reply.calls:
                if call["id"] in reply.invalid:
                    self.result[f"{side}_tool_calls"] += 1  # a malformed call still uses the budget
                    text, failed = "the arguments were not valid JSON", True
                else:
                    text, failed = self.call(side, call["name"], call["arguments"])
                if failed and side == "agent":
                    self.result["failed_calls"].append(call["id"])
                results.append((call["id"], text, failed))
            history.extend(model.results(results))
            if side == "agent" and set(c["name"] for c in reply.calls) & set(self.spec.get("end_tools") or ()):
                self.result["stop_reason"] = "ended_by_tool"
                return None
            if self.full(reply.tokens, sum(len(text) for _, text, _ in results), model):
                self.result["stop_reason"] = "context_exhausted"
                return None

    def tool_calling(self) -> None:
        model = Model(self.spec["agent_model"])
        history = [model.user(self.spec["task"]["instruction"])]
        answer = self.act(model, self.spec["system_prompt"], history, "agent")
        if answer is not None:
            self.result["replies"].append(answer)
            self.result.update(final_answer=answer, stop_reason="answered")

    def conversation(self) -> None:
        agent, user = Model(self.spec["agent_model"]), Model(self.spec["user_model"])
        user_system = USER_PROMPT.format(stop=STOP, persona=self.spec["task"]["persona"])
        agent_history, user_history = [], [user.user(OPENING)]
        while True:
            said = self.act(user, user_system, user_history, "user")
            if said is None:
                return
            if STOP in said or not said.strip():
                self.result["stop_reason"] = "user_stopped"
                return
            if self.result["user_turns"] >= self.limits["max_user_turns"]:
                self.result["stop_reason"] = "turn_budget"
                return
            self.result["user_turns"] += 1
            agent_history.append(agent.user(said))
            answer = self.act(agent, self.spec["system_prompt"], agent_history, "agent")
            if answer is None:
                return
            self.result["replies"].append(answer)
            self.result["final_answer"] = answer
            user_history.append(user.user(answer))

    def replay(self) -> None:
        solution = self.spec["task"]["solution"]
        for step in solution.get("steps", []):
            text, failed = self.call(step.get("side", "agent"), step["tool"], step.get("arguments") or {})
            if failed and not step.get("expect_error"):
                raise ServerError(f"reference step {step['tool']} failed: {text[:500]}")
        self.result.update(final_answer=solution.get("answer", ""), stop_reason="replayed")

    def run(self) -> dict:
        started = time.monotonic()
        try:
            self.start()
            self.result["tools"] = {side: self.tools(side) for side in self.routes}
            if self.spec["mode"] == "tools":
                self.result["stop_reason"] = "tools"  # the environment's tools, listed for the host
            elif self.spec["mode"] == "nop":
                self.result["stop_reason"] = "nop"
            else:
                getattr(self, self.spec["mode"])()
            if self.spec["mode"] != "tools" and self.spec["environment"].get("export"):
                self.command(self.spec["environment"]["export"], "exporting the environment state")
        except ModelError as exc:
            self.result.update(stop_reason="model_error", error=str(exc)[:2000])
        except (ServerError, OSError, subprocess.SubprocessError, KeyError, ValueError) as exc:
            self.result.update(stop_reason="environment_error", error=f"{type(exc).__name__}: {exc}"[:2000])
        finally:
            for server in self.servers.values():
                server.close()
        self.result.update(actions=self.actions, elapsed_s=round(time.monotonic() - started, 3))
        (self.out / "result.json").write_text(json.dumps(self.result, ensure_ascii=False, indent=1), encoding="utf-8")
        return self.result


def main() -> int:
    spec = json.loads(sys.stdin.read()) if sys.argv[1] == "-" else load(sys.argv[1])
    result = Trial(spec).run()
    print(json.dumps({k: result[k] for k in ("stop_reason", "model_calls", "agent_tool_calls", "user_turns")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
