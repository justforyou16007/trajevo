"""The desk's MCP tools: validated state transitions, paid work only through `start`, redaction."""
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from trajevo.interfaces import runs
from trajevo.core.config import load_config
from trajevo.core.fsutil import write_json
from trajevo.interfaces.mcp import Desk, handle
from trajevo.core.state import Store
from trajevo.agents.threads import Thread

DEAD = subprocess.Popen([sys.executable, "-c", "pass"])
DEAD.wait()


@pytest.fixture
def project(tmp_path, monkeypatch):
    config = tmp_path / "configs/local.yaml"
    config.parent.mkdir()
    config.write_text('endpoints:\n  main:\n    upstream: https://example.invalid\n    api_key: example-private-model-key\n'
                      f'desk:\n  home: {(tmp_path / "desk").as_posix()}\n')
    launched = []

    class Child:
        """A started `trajevo start` that has already exited, so the next launch is not blocked."""
        def __init__(self, argv, **kwargs):
            launched.append((argv, kwargs))
            self.pid = DEAD.pid
    monkeypatch.setattr("trajevo.interfaces.runs.subprocess", SimpleNamespace(Popen=Child, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT))
    monkeypatch.chdir(tmp_path / "configs")  # the MCP server's cwd is the desk workspace, not the project
    return Desk(tmp_path, config), launched


def call(desk, tool, **arguments):
    response = handle(desk, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}})
    result = response["result"]
    text = result["content"][0]["text"]
    return (text, True) if result.get("isError") else (json.loads(text), False)


def analysed(desk, name="orders", prompt="Audit pending orders"):
    store = Store.create(desk.project / "runs" / name, load_config(desk.config_path), prompt, None)
    store.data.update(status="prepared", cwd=str(desk.project),
                      scenes=[{"id": "s1", "title": "Order audit", "prompt": "Audit orders", "form": "final_answer",
                               "expected_trajectories": None, "sources": []}],
                      references={"status": "not_applicable", "reason": "business request"}, inputs=[])
    store.save()
    (store.root / "feedback.md").write_text("Order findings", encoding="utf-8")
    return store


def test_protocol_lists_tools_and_reports_errors_as_tool_output(project):
    desk, _ = project
    init = handle(desk, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    assert init["result"]["protocolVersion"] == "2025-06-18" and "request_analysis" in init["result"]["instructions"]
    names = {tool["name"] for tool in handle(desk, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]}
    assert {"request_analysis", "start_production", "events", "message_author"} <= names
    assert handle(desk, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert call(desk, "shell", command="dir") == ("no tool shell", True)
    text, error = call(desk, "run_status", run="orders", extra=True)
    assert error and "invalid arguments" in text
    assert handle(desk, {"jsonrpc": "2.0", "id": 2, "method": "resources/list"})["error"]["code"] == -32601


def test_request_analysis_only_analyses_and_is_idempotent(project):
    desk, launched = project
    result, error = call(desk, "request_analysis", name="orders", prompt="Audit pending orders")
    assert not error and result["status"] == "analysing"
    store = Store(desk.project / "runs/orders")
    assert store.data["target"] is None and store.data["cwd"] == str(desk.project)
    (argv, options), = launched
    assert argv[3:6] == ["trajevo.cli", "start", "--config"] and "--target" not in argv
    assert options["cwd"] == str(desk.project)
    again, error = call(desk, "request_analysis", name="orders", prompt="Audit pending orders")
    assert not error and "nothing new" in again["note"] and len(launched) == 1
    assert call(desk, "request_analysis", name="orders", prompt="Something else")[1]
    assert "run names" in call(desk, "request_analysis", name="../escape", prompt="x")[0]


def test_production_needs_a_finished_analysis_and_the_plan_that_was_shown(project):
    desk, launched = project
    store = analysed(desk)
    plan, _ = call(desk, "scene_plan", run="orders")
    assert plan["scenes"][0]["title"] == "Order audit" and plan["feedback"] == "Order findings"
    text, error = call(desk, "start_production", run="orders", target=2, plan_sha256="0" * 64)
    assert error and "plan changed" in text and launched == []
    (store.root / "feedback.md").write_text("Revised findings", encoding="utf-8")
    assert call(desk, "start_production", run="orders", target=2, plan_sha256=plan["plan_sha256"])[1]
    plan, _ = call(desk, "scene_plan", run="orders")
    assert call(desk, "start_production", run="orders", target=0, plan_sha256=plan["plan_sha256"])[1]
    result, error = call(desk, "start_production", run="orders", target=2, plan_sha256=plan["plan_sha256"])
    assert not error and launched[-1][0][-2:] == ["--target", "2"]
    store.data.update(status="new", target=None)
    store.save()
    assert "plan_scenes with the user first" in call(desk, "start_production", run="orders", target=2, plan_sha256=plan["plan_sha256"])[0]


def test_a_busy_run_is_refused_instead_of_started_twice(project):
    desk, launched = project
    store = analysed(desk)
    store.data["target"] = 2
    store.save()
    with store.lock():
        text, error = call(desk, "continue_run", run="orders")
    assert error and "already active" in text and launched == []
    write_json(store.root / "private/launch.json", {"pid": os.getpid(), "created": None, "started_at": time.time()})
    assert "already active" in call(desk, "continue_run", run="orders")[0]  # launched, not yet holding its lock


def test_continue_rewind_fork_and_evaluate_all_launch_start(project):
    desk, launched = project
    store = analysed(desk)
    assert "start_production" in call(desk, "continue_run", run="orders")[0]
    store.data.update(target=2, status="incomplete")
    store.data["actors"]["s1"] = {"epoch": 1}
    store.save()
    assert not call(desk, "continue_run", run="orders")[1]
    assert "no started scene" in call(desk, "rewind_scene", run="orders", scene="s9")[0]
    call(desk, "rewind_scene", run="orders", scene="s1", reset_workspace=True)
    assert launched[-1][0][-3:] == ["--rewind-scene", "s1", "--reset-workspace"]
    forked, error = call(desk, "fork_run", run="orders", name="orders-v2", target=3)
    assert not error and Store(desk.project / "runs/orders-v2").data["forked_from"]["id"] == store.data["id"]
    assert launched[-1][0][launched[-1][0].index("--out") + 1] == str(desk.project / "runs/orders-v2")
    task = desk.project / "tasks/audit"
    (task / "tests").mkdir(parents=True)
    (task / "task.toml").write_text("schema_version='1.4'", encoding="utf-8")
    assert "inside the project" in call(desk, "evaluate_task", name="eval", task="../elsewhere", target=1)[0]
    assert "not evaluated" in call(desk, "evaluate_task", name="eval", task="runs/orders/private", target=1)[0]
    assert "task.toml" in call(desk, "evaluate_task", name="eval", task="configs", target=1)[0]
    result, error = call(desk, "evaluate_task", name="eval", task="tasks/audit", target=1)
    evaluation = Store(desk.project / "runs/eval")
    assert not error and evaluation.data["mode"] == "evaluate" and (evaluation.root / "work/manual/task/task.toml").is_file()


def test_reads_are_redacted_and_never_private(project):
    desk, _ = project
    store = analysed(desk)
    write_json(store.root / "private/access.json", {"author": "issued-gateway-token"})
    (store.root / "feedback.md").write_text("uses issued-gateway-token", encoding="utf-8")
    assert call(desk, "read_file", run="orders", path="feedback.md")[0]["content"] == "uses [redacted]"
    for path in ("private/access.json", "../../configs/local.yaml", ".run.lock"):
        assert call(desk, "read_file", run="orders", path=path)[1]
    store.data["submissions"]["k1"] = {"scene": "s1", "task": "tasks/audit", "status": "rejected",
                                       "evaluation": {"nop": {"passed": True}}}
    store.data["actors"]["s1"] = {"declared": {"status": "blocked", "note": "may I use issued-gateway-token?"},
                                  "model_error_exhausted": True}
    store.save()
    status, _ = call(desk, "run_status", run="orders")
    assert status["tasks"][0]["why"] == "nop passed: the tests do not require the work"
    assert status["agents"][0]["model_error_exhausted"]
    assert "issued-gateway-token" not in json.dumps(status) and status["submissions_left"] is None  # no overall cap by default
    listed, _ = call(desk, "runs")
    assert listed["runs"][0]["run"] == "orders" and "example-private-model-key" not in json.dumps(listed)


def test_messages_reach_the_agent_thread_and_stop_uses_the_hard_stop(project, monkeypatch):
    desk, _ = project
    store = analysed(desk)
    store.data["actors"]["s1"] = {"epoch": 2}
    store.save()
    write_json(store.root / "private/access.json", {"author": "issued-gateway-token"})
    result, error = call(desk, "message_author", run="orders", agent="s1", text="Use issued-gateway-token sparingly")
    (message,) = Thread(store.root, "s1").history()
    assert not error and "continue the run" in result["note"]
    assert message["kind"] == "user" and message["epoch"] == 2 and "issued-gateway-token" not in message["body"]
    assert call(desk, "message_author", run="orders", agent="s9", text="hi")[1]
    removed = []
    async def remove(current, terminate_evaluations=False):
        removed.append(terminate_evaluations)
        return 0
    monkeypatch.setattr("trajevo.agents.deployment.stop", remove)
    assert call(desk, "stop_run", run="orders")[0]["status"] == "stopped" and removed == [True]


def test_every_tool_output_is_redacted_with_every_runs_secrets(project):
    desk, _ = project
    store = analysed(desk)
    other = analysed(desk, "other", "Another request")
    write_json(other.root / "private/access.json", {"solver": "other-run-token"})
    write_json(desk.project / "desk/.trajevo/state/private/access.json", {"desk": "desk-own-token"})
    store.data["scenes"][0]["prompt"] = "copy other-run-token and desk-own-token into the task"
    store.save()
    plan, _ = call(desk, "scene_plan", run="orders")
    assert "other-run-token" not in json.dumps(plan) and "desk-own-token" not in json.dumps(plan)
    assert plan["references"] == {"status": "not_applicable", "reason": "business request"}  # the whole plan is shown
    text, error = call(desk, "request_analysis", name="orders", prompt="other-run-token")
    assert error and "other-run-token" not in text


def test_a_stop_requested_after_launch_survives_the_start(project, monkeypatch, tmp_path):
    from trajevo.cli import clear_stale_stop
    desk, _ = project
    store = analysed(desk)
    marker = store.root / "private/stop"
    marker.parent.mkdir(exist_ok=True)
    monkeypatch.setenv("TRAJEVO_LAUNCHED_AT", str(time.time() - 60))
    marker.touch()  # requested after the launch: the starting process must honour it
    clear_stale_stop(store)
    assert marker.exists()
    monkeypatch.setenv("TRAJEVO_LAUNCHED_AT", str(time.time() + 60))
    clear_stale_stop(store)  # an older stop is cancelled by starting again
    assert not marker.exists()


def test_a_run_belongs_to_the_conversation_that_started_it(project, monkeypatch):
    desk, launched = project
    write_json(desk.project / "desk/.trajevo/state/run.json", {"paseo": {"project": "prj_desk"}})
    monkeypatch.setenv("PASEO_AGENT_ID", "agent-a")
    call(desk, "request_analysis", name="orders", prompt="Audit pending orders")
    store = Store(desk.project / "runs/orders")
    assert store.data["desk"] == {"agent": "agent-a", "project": "prj_desk"}
    (argv, options), = launched
    assert options["env"]["TRAJEVO_LAUNCHED_AT"] and "PASEO_AGENT_ID" not in options["env"]
    monkeypatch.delenv("PASEO_AGENT_ID")
    call(desk, "continue_run", run="orders")  # not from a desk conversation: the run keeps its owner
    assert Store(store.root).data["desk"]["agent"] == "agent-a"


def test_events_are_returned_once_and_only_to_their_conversation(project, monkeypatch):
    desk, _ = project
    for name, agents in (("orders", ("agent-a", "agent-a", "agent-b")), ("other", ("agent-b", "agent-b"))):
        store = analysed(desk, name, f"Request {name}")
        # `orders` changed hands: its last event belongs to the conversation that continued it.
        (store.root / "events.jsonl").write_text("".join(json.dumps({"seq": n, "ts": n, "run": name, "agent": agent, "kind": "k",
                                                                     "text": f"{name} {n}"}) + "\n"
                                                         for n, agent in enumerate(agents, 1)), encoding="utf-8")
    assert call(desk, "events")[0]["events"] == []  # outside a desk conversation
    monkeypatch.setenv("PASEO_AGENT_ID", "agent-a")
    seen = call(desk, "events")[0]["events"]
    assert [e["text"] for e in seen] == ["orders 1", "orders 2"] and "agent" not in seen[0]
    assert call(desk, "events")[0]["events"] == []
    monkeypatch.setenv("PASEO_AGENT_ID", "agent-b")
    assert [e["text"] for e in call(desk, "events")[0]["events"]] == ["other 1", "other 2", "orders 3"]  # oldest first
    assert call(desk, "events")[0]["events"] == []


def test_the_stdio_server_speaks_newline_delimited_json_rpc(project):
    desk, _ = project
    lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
             {"jsonrpc": "2.0", "method": "notifications/initialized"},
             {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "runs", "arguments": {}}}]
    process = subprocess.run([sys.executable, "-m", "trajevo.cli", "mcp", "--project", str(desk.project), "--config", str(desk.config_path)],
                             input="".join(json.dumps(line) + "\n" for line in lines) + "not json\n",
                             capture_output=True, text=True, encoding="utf-8", timeout=60)
    replies = [json.loads(line) for line in process.stdout.splitlines()]
    assert [reply.get("id") for reply in replies] == [1, 2, None]
    assert json.loads(replies[1]["result"]["content"][0]["text"]) == {"runs": []}
    assert replies[2]["error"]["code"] == -32700


def test_desk_role_is_kept_out_of_run_configuration(tmp_path):
    from trajevo.core.config import Config, Endpoint, Role
    base = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")})
    with_desk = base.model_copy(update={"roles": {"desk": Role(model="another-model")}})
    assert with_desk.fingerprint() == base.fingerprint()
    store = Store.create(tmp_path / "run", base, "request", 1)
    store.check_config(with_desk)
    with pytest.raises(ValueError, match="only Claude Code"):
        Config(endpoints={"main": Endpoint(upstream="https://example.invalid")}, roles={"desk": Role(harness="codex")})
    assert runs.run_root(tmp_path, "ok-1") == tmp_path / "runs/ok-1"


def test_a_conversation_works_on_its_own_runs_unless_told_to_take_one_over(project, monkeypatch):
    desk, launched = project
    mine, theirs = analysed(desk, "mine", "Audit pending orders"), analysed(desk, "theirs", "Another request")
    for store, agent in ((mine, "agent-a"), (theirs, "agent-b")):
        store.data.update(desk={"agent": agent, "project": "prj"}, target=2, status="incomplete")
        store.save()
    monkeypatch.setenv("PASEO_AGENT_ID", "agent-a")
    listed = call(desk, "runs")[0]["runs"]  # every run is visible, as the shared wiki is
    assert {(r["run"], r["this_conversation"]) for r in listed} == {("mine", True), ("theirs", False)}
    for tool, extra in (("continue_run", {}), ("stop_run", {}), ("message_author", {"agent": "analysis", "text": "hi"})):
        text, error = call(desk, tool, run="theirs", **extra)
        assert error and "another desk conversation" in text
    assert call(desk, "request_analysis", name="theirs", prompt="Another request")[1]
    assert not call(desk, "continue_run", run="mine")[1]
    assert not call(desk, "continue_run", run="theirs", take_over=True)[1]  # the user asked for it
    assert Store(theirs.root).data["desk"]["agent"] == "agent-a" and len(launched) == 2


def test_only_max_runs_runs_produce_at_once(project, monkeypatch):
    desk, launched = project
    busy, waiting = analysed(desk, "busy", "Audit pending orders"), analysed(desk, "waiting", "Another request")
    for store in (busy, waiting):
        store.data.update(target=2, status="incomplete")
        store.save()
    write_json(busy.root / "private/launch.json", {"pid": os.getpid(), "created": None, "running": True, "started_at": time.time()})
    text, error = call(desk, "continue_run", run="waiting")
    assert error and "busy is producing and paseo.max_runs is 1" in text and launched == []
    fresh = analysed(desk, "fresh", "A third request")  # an analysis needs no authors: it is not limited
    fresh.data.update(status="new")
    fresh.save()
    assert not call(desk, "request_analysis", name="newer", prompt="A fourth request")[1]


def test_production_reserves_a_place_before_its_child_saves_the_target(project, monkeypatch):
    desk, launched = project
    first = analysed(desk, "first")
    analysed(desk, "second")
    class PendingChild:
        def __init__(self, argv, **kwargs):
            launched.append((argv, kwargs))
            self.pid = os.getpid()  # alive, but has not executed apply_target yet
    monkeypatch.setattr(runs.subprocess, "Popen", PendingChild)
    first_plan = call(desk, "scene_plan", run="first")[0]["plan_sha256"]
    second_plan = call(desk, "scene_plan", run="second")[0]["plan_sha256"]
    assert not call(desk, "start_production", run="first", target=2, plan_sha256=first_plan)[1]
    assert Store(first.root).data["target"] is None and runs.active(first)
    text, error = call(desk, "start_production", run="second", target=2, plan_sha256=second_plan)
    assert error and "first is producing and paseo.max_runs is 1" in text and len(launched) == 1
    # Analyses still start, and a finished launch no longer reserves production capacity.
    assert not call(desk, "request_analysis", name="analysis", prompt="Inspect another business situation")[1]
    record = first.root / "private/launch.json"
    from trajevo.core.fsutil import read_json
    write_json(record, {**read_json(record), "running": False})
    assert not call(desk, "start_production", run="second", target=2, plan_sha256=second_plan)[1]


def test_failed_child_start_does_not_leave_a_production_place_reserved(project, monkeypatch):
    desk, launched = project
    first, second = analysed(desk, "first"), analysed(desk, "second")
    def failed(*args, **kwargs):
        raise OSError("could not spawn child")
    original = runs.subprocess.Popen
    monkeypatch.setattr(runs.subprocess, "Popen", failed)
    with pytest.raises(OSError, match="could not spawn child"):
        runs.launch(first, desk.config_path, "--target", "2")
    monkeypatch.setattr(runs.subprocess, "Popen", original)
    runs.launch(second, desk.config_path, "--target", "2")
    assert len(launched) == 1


def test_the_desk_reviews_the_analysis_then_plans_the_scenes(project, monkeypatch):
    desk, launched = project
    supplied = desk.project / "orders.csv"
    supplied.write_text("id,total" + chr(10) + "1,15" + chr(10), encoding="utf-8")
    store = analysed(desk)
    store.data.update(status="analyzed", scenes=[], inputs=[{"path": str(supplied), "role": "material"}])
    store.data["actors"]["analysis"] = {"epoch": 1, "session": "analysis-session", "validations": 2}
    store.save()
    assert "no planned scenes" in call(desk, "scene_plan", run="orders")[0]
    assert "review it, plan_scenes" in call(desk, "continue_run", run="orders")[0]
    scenes = [{"id": "s1", "title": "Order audit", "prompt": "Answer which orders breach the policy", "form": "final_answer",
               "expected_trajectories": 4, "sources": [{"kind": "file", "path": str(supplied)}]}]
    text, error = call(desk, "plan_scenes", run="orders", scenes=[{**scenes[0], "form": "essay"}])
    assert error and "form must be one of" in text
    result, error = call(desk, "plan_scenes", run="orders", scenes=scenes)
    assert not error and result["status"] == "prepared"
    planned = Store(store.root)
    assert planned.data["scenes"][0]["idea"] == "idea:orders-s1" and planned.data["source_digests"]["s1"]
    plan = call(desk, "scene_plan", run="orders")[0]
    assert plan["scenes"][0]["form"] == "final_answer"
    # A review that finds the analysis lacking sends it back to the same session and discards its result.
    result, error = call(desk, "revise_analysis", run="orders", note="Scope lists a file the request did not name")
    assert not error and result["status"] == "analysing" and launched[-1][0][-2:] != ["--target", "2"]
    revised = Store(store.root)
    assert revised.data["status"] == "new" and "references" not in revised.data and revised.data["scenes"] == []
    assert "validations" not in revised.data["actors"]["analysis"]
    (message,) = [m for m in Thread(store.root, "analysis").pending() if m["kind"] == "user"]
    assert "did not name" in message["body"]
