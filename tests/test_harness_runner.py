"""The harness runner: a plain tool-calling loop, run as its own process like in a container."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import shutil
import subprocess
import sys
import threading

from conftest import FIXTURES
from trajevo.agents.deployment import ASSETS

RUNNER = ASSETS / "harness/runner.py"


class Scripted:
    """An Anthropic-style model service answering each call with the next scripted reply."""
    def __init__(self, replies: dict[str, list]):
        self.replies, self.requests = replies, []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                side = "user" if "role-playing" in str(body.get("system", "")) else "agent"
                outer.requests.append((side, body))
                content = outer.replies[side].pop(0)
                data = json.dumps({"content": content, "stop_reason": "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn",
                                   "usage": {"input_tokens": 1000, "output_tokens": 50}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format, *args):
                pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"


def tool(ident, name, arguments):
    return {"type": "tool_use", "id": ident, "name": name, "input": arguments}


def text(value):
    return [{"type": "text", "text": value}]


def run_trial(tmp_path, mode, model=None, before=None, **overrides):
    environment = tmp_path / "env"
    shutil.copytree(FIXTURES / "harness/ledger-env", environment)
    if before:
        before(environment)
    task = FIXTURES / "harness/clear-duplicates"
    settings = {"protocol": "anthropic", "base_url": model.url if model else "http://127.0.0.1:9", "model": "m", "key_env": "KEY"}
    described = json.loads((environment / "environment.json").read_text())
    local = lambda argv: [sys.executable if part == "python3" else part for part in argv]  # Windows has no python3
    described.update(seed=local(described["seed"]), export=local(described["export"]),
                     servers=[{**server, "command": local(server["command"])} for server in described["servers"]])
    spec = {"mode": mode, "environment": described,
            "environment_dir": str(environment), "task_dir": str(task), "out": str(tmp_path / "out"),
            "system_prompt": "You are a workflow automation agent.",
            "task": {"instruction": (task / "instruction.md").read_text(), "solution": json.loads((task / "solution.json").read_text()),
                     "persona": "You are Mara Velden. You want the duplicate debit EX-7 refunded."},
            "agent_model": settings, "user_model": settings,
            "limits": {"max_tool_calls": 50, "max_user_turns": 30, "max_tool_result_chars": 20000, "max_context_tokens": 131072},
            **overrides}
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    subprocess.run([sys.executable, str(RUNNER), str(tmp_path / "spec.json")], check=True, capture_output=True, timeout=120)
    out = tmp_path / "out"
    return json.loads((out / "result.json").read_text()), out


def verify(tmp_path, out):
    verdict = tmp_path / "verdict"
    subprocess.run([sys.executable, str(FIXTURES / "harness/clear-duplicates/tests/verify.py")], check=True, capture_output=True,
                   env={"PYTHONPATH": str(ASSETS / "harness"), "TRAJEVO_OUT": str(out), "TRAJEVO_VERDICT": str(verdict),
                        "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", "")})
    return json.loads((verdict / "reward.json").read_text())["task_completed_correctly"]


def test_replay_passes_and_nop_fails_the_same_verifier(tmp_path):
    result, out = run_trial(tmp_path / "replay", "replay")
    assert result["stop_reason"] == "replayed" and result["agent_tool_calls"] == 4 and verify(tmp_path / "replay", out) == 1
    result, out = run_trial(tmp_path / "nop", "nop")
    assert result["stop_reason"] == "nop" and result["actions"] == [] and verify(tmp_path / "nop", out) == 0


def test_the_agent_uses_business_tools_by_their_own_names(tmp_path):
    model = Scripted({"agent": [
        [tool("a", "ledger_list_entries", {"status": "OPEN"}), tool("b", "customer_lookup", {"customer_id": "C-31"})],
        [{"type": "thinking", "thinking": "EX-7 is the duplicate.", "signature": "s"}, tool("c", "ledger_update_entry", {"entry_id": "EX-7", "status": "CLEARED"}),
         tool("d", "notice_send", {"to": "mara.velden@example.org", "subject": "Refund", "body": "EX-7 84.10 refunded"})],
        text("Done: EX-7 cleared and Mara Velden notified."),
    ]})
    result, out = run_trial(tmp_path, "tool_calling", model)
    assert result["stop_reason"] == "answered" and result["final_answer"].startswith("Done")
    assert [a["tool"] for a in result["actions"]] == ["ledger_list_entries", "customer_lookup", "ledger_update_entry", "notice_send"]
    assert verify(tmp_path, out) == 1
    first = model.requests[0][1]
    assert {t["name"] for t in first["tools"]} == {"ledger_list_entries", "ledger_update_entry", "notice_send", "customer_lookup"}
    assert first["system"] == "You are a workflow automation agent." and first["messages"][0]["content"].startswith("Clear every")
    # The assistant turn goes back exactly as it came, thinking included.
    third = model.requests[2][1]["messages"]
    assert third[3]["content"][0] == {"type": "thinking", "thinking": "EX-7 is the duplicate.", "signature": "s"}
    assert third[4]["content"][0]["type"] == "tool_result"


def test_limits_end_a_trial_without_judging_it(tmp_path):
    model = Scripted({"agent": [[tool("a", "ledger_list_entries", {}), tool("b", "ledger_list_entries", {})]]})
    result, _ = run_trial(tmp_path / "budget", "tool_calling", model,
                          limits={"max_tool_calls": 1, "max_user_turns": 30, "max_tool_result_chars": 20000, "max_context_tokens": 131072})
    assert result["stop_reason"] == "tool_budget" and result["actions"] == []
    model = Scripted({"agent": [[tool("a", "ledger_list_entries", {})]]})
    result, _ = run_trial(tmp_path / "context", "tool_calling", model,
                          limits={"max_tool_calls": 50, "max_user_turns": 30, "max_tool_result_chars": 40, "max_context_tokens": 9000})
    assert result["stop_reason"] == "context_exhausted"
    model = Scripted({"agent": [[tool("a", "ledger_list_entries", {})], text("ok")]})
    result, _ = run_trial(tmp_path / "clip", "tool_calling", model,
                          limits={"max_tool_calls": 50, "max_user_turns": 30, "max_tool_result_chars": 40, "max_context_tokens": 131072})
    sent = model.requests[1][1]["messages"][2]["content"][0]["content"]
    assert "[truncated:" in sent and result["stop_reason"] == "answered"


def test_a_conversation_gives_user_tools_to_the_user_only(tmp_path):
    model = Scripted({
        "user": [text("Hi, I was charged twice for the same purchase."),
                 [tool("u1", "app_confirm_refund", {"entry_id": "EX-7"})], text("I confirmed it in the app. Thanks!"),
                 text("###STOP###")],
        "agent": [[tool("a", "ledger_update_entry", {"entry_id": "EX-7", "status": "CLEARED"})],
                  text("I refunded it; please confirm in your app."), text("You're welcome.")]})
    result, out = run_trial(tmp_path, "conversation", model)
    assert result["stop_reason"] == "user_stopped" and result["user_turns"] == 2
    assert [(a["side"], a["tool"]) for a in result["actions"]] == [("agent", "ledger_update_entry"), ("user", "app_confirm_refund")]
    agent_calls = [body for side, body in model.requests if side == "agent"]
    user_calls = [body for side, body in model.requests if side == "user"]
    assert all({t["name"] for t in body["tools"]} == {"ledger_list_entries", "ledger_update_entry", "notice_send", "customer_lookup"}
               for body in agent_calls)
    assert all([t["name"] for t in body["tools"]] == ["app_confirm_refund"] for body in user_calls)
    assert "Mara Velden" in user_calls[0]["system"] and "Mara" not in json.dumps(agent_calls)
    assert json.loads((out / "outbox.json").read_text())["confirmations"] == ["EX-7"]


def test_a_broken_environment_is_not_a_failed_task(tmp_path):
    result, _ = run_trial(tmp_path, "replay", task={"instruction": "", "persona": "",
                          "solution": {"steps": [{"side": "agent", "tool": "ledger_update_entry", "arguments": {"entry_id": "EX-404", "status": "X"}}]}})
    assert result["stop_reason"] == "environment_error" and "EX-404" in result["error"]


def test_skills_are_read_on_demand(tmp_path):
    model = Scripted({"agent": [[tool("a", "load_skill", {"name": "ledger-routine"})], [tool("b", "load_skill", {"name": "escape"})], text("ok")]})
    (tmp_path / "secret.txt").write_text("outside the environment")
    result, _ = run_trial(tmp_path / "trial", "tool_calling", model, skills=[
        {"name": "ledger-routine", "description": "d", "path": "skills/routine.md"}, {"name": "escape", "description": "d", "path": "../../secret.txt"}],
        before=lambda environment: (environment / "skills").mkdir() or (environment / "skills/routine.md").write_text("Always list open entries first."))
    assert model.requests[2][1]["messages"][4]["content"][0]["content"] == "no skill 'escape'"  # nothing outside the environment
    assert model.requests[1][1]["messages"][2]["content"][0]["content"] == "Always list open entries first."
    assert result["agent_tool_calls"] == 0 and "load_skill" in {t["name"] for t in model.requests[0][1]["tools"]}


def test_a_task_can_offer_only_some_of_the_environments_tools(tmp_path):
    model = Scripted({"agent": [[tool("a", "notice_send", {"to": "x", "subject": "s", "body": "b"})], text("done")]})
    result, _ = run_trial(tmp_path, "tool_calling", model, agent_tools=["ledger_list_entries", "ledger_update_entry"])
    assert {t["name"] for t in model.requests[0][1]["tools"]} == {"ledger_list_entries", "ledger_update_entry"}
    assert result["actions"][0] == {"side": "agent", "tool": "notice_send", "arguments": {"to": "x", "subject": "s", "body": "b"}, "error": True}


def test_failed_calls_are_listed_by_id_without_changing_the_actions(tmp_path):
    model = Scripted({"agent": [[tool("a", "notice_send", {"to": "x", "subject": "s", "body": "b"}),
                                 tool("b", "ledger_list_entries", {"status": "OPEN"})], text("done")]})
    result, _ = run_trial(tmp_path, "tool_calling", model, agent_tools=["ledger_list_entries"])
    assert result["failed_calls"] == ["a"] and [a["error"] for a in result["actions"]] == [True, False]
