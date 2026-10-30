"""Stand-in for claude-code in tests.

``agent --role R --settings F``: a local agent; writes what role R must produce (prompt on
stdin, inputs in the cwd). No model calls.
``harness --settings F [--mcp-config M] [--resume ID]``: a minimal agent harness speaking the
Anthropic protocol to ANTHROPIC_BASE_URL (the gateway). It executes write_file tool calls in
the cwd, makes an auxiliary title call, compacts in place for [LONG] tasks, persists sessions
under the config dir (so --resume needs the same config dir) and prints a claude-style JSON
result. Tasks marked [HARD] are failed (result.txt says "wrong"), all others passed.

Env switches: FAKE_PROBE (writes .fake_probe.json with what the process saw), FAKE_HANG.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

TOOLS = [{
    "name": "write_file",
    "description": "Write a file in the working directory",
    "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                     "required": ["path", "content"]},
}]
CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"
LEAK_SENTENCE = ("migrate the inventory service configuration to the new v2 schema, keep the old field "
                 "names readable for one release, and write result.txt describing every renamed field")


def _write(path: str | Path, data: Any) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False) if not isinstance(data, str) else data,
                          encoding="utf-8")


def _read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _context(prompt: str, key: str) -> str:
    match = re.search(rf"^- {re.escape(key)}: (.*)$", prompt, re.M)
    return match.group(1).strip() if match else ""


def _probe(role: str, extra: dict[str, Any] | None = None) -> None:
    if not os.environ.get("FAKE_PROBE"):
        return
    config_dir = Path(os.environ.get(CONFIG_DIR_ENV, "."))
    _write(".fake_probe.json", {
        "role": role,
        "cwd": os.getcwd(),
        "env_keys": sorted(os.environ),
        "home": {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "APPDATA")},
        "temp": {k: os.environ.get(k) for k in ("TEMP", "TMP", "TMPDIR")},
        "config_dir": str(config_dir),
        "skills": sorted(p.name for p in (config_dir / "skills").glob("*")),
        "settings": _read_json(config_dir / "settings.json") if (config_dir / "settings.json").exists() else None,
        "listing": sorted(str(p.relative_to(".")).replace("\\", "/") for p in Path(".").rglob("*")),
        **(extra or {}),
    })


# --- local agents ---------------------------------------------------------------------------------


def feedback(prompt: str) -> None:
    if "task_texts/" in prompt:
        _write("task_texts/bench-a.txt", "Reconcile the vendor invoices against the purchase orders and "
                                         "report every mismatch above the approval threshold to the controller.\n")
    n = len([p for p in Path("results").rglob("*") if p.is_file()]) if Path("results").exists() else 0
    revised = " (revised from stats.json)" if Path("stats.json").exists() else ""
    _write("feedback.md", f"# Feedback{revised}\n\nRead {n} result files. The model does not verify its output.\n\n"
                          "### 方向 1：verify outputs\n\n| 字段 | 内容 |\n|---|---|\n| 交互 | 单轮 |\n"
                          "| 是否带 skills | 是 |\n| 是否带 MCP | 否 |\n| 数据 | csv, text |\n")


def collector(prompt: str) -> None:
    k = re.search(r"第 (\d+) 个采集者", prompt)
    k = k.group(1) if k else "1"
    _write(f"materials/verify/notes-{k}.md", f"# Verification checklist {k}\n\nAlways re-read the output file.\n")
    _write("materials/manifest.jsonl", json.dumps({"file": f"verify/notes-{k}.md", "kind": "document", "format": "md",
                                                   "source": "https://example.org", "direction": "verify",
                                                   "notes": "checklist"}) + "\n")


# scenario domain -> mode, task type (with_skills, with_mcp, substrate), the flavours of its variants
SCENARIOS = [
    ("files", "single", (True, False, "files"), ["NORMAL", "HARD", "LONG"]),
    ("tooling", "single", (True, True, "tools"), ["TOOLS", "LEAK", "DOCKER"]),
    ("dialogue", "multi", (False, False, "mixed"), ["CHAT", "CHATTER"]),
]
SITUATIONS = {
    "NORMAL": "a librarian needs the catalogue export checked before the weekly meeting",
    "HARD": "an accountant suspects rounding errors spread across several quarterly ledgers",
    "LONG": "a researcher keeps a very long lab notebook that must be condensed in stages",
    "TOOLS": "a support engineer looks customers up through an internal directory service",
    "LEAK": "an operator migrates an old inventory configuration to a newer layout",
    "DOCKER": "a data team runs a nightly job that needs a pinned python runtime",
    "CHAT": "a manager wants a short status file and may ask for more afterwards",
    "CHATTER": "a teacher prepares grading notes and keeps adding small requests",
}


def scenarios(prompt: str) -> None:
    limit = int(_context(prompt, "max_scenarios") or len(SCENARIOS))
    assert Path("materials_index.jsonl").exists() and not Path("materials").exists()
    rows = [{"domain": domain, "capability": f"verify the output files carefully in the {domain} setting",
             "mode": mode, "with_skills": skills, "with_mcp": mcp, "substrate": substrate, "modality": ["text"],
             "runtime": "", "rationale": "the model does not verify its output"}
            for domain, mode, (skills, mcp, substrate), _ in SCENARIOS[:limit]]
    _write("scenarios.jsonl", "".join(json.dumps(r) + "\n" for r in rows))


def refine(prompt: str) -> None:
    scenario = json.loads(_context(prompt, "scenario"))
    limit = int(_context(prompt, "max_variants") or 3)
    index = [json.loads(line) for line in Path("materials_index.jsonl").read_text(encoding="utf-8").splitlines() if line]
    work = [r["file"] for r in index if r.get("kind") in ("data", "document", "code", "media")]
    use = "reference" if scenario["substrate"] == "tools" else "as_is"
    material = [{"file": work[0], "use": use}] if work else []
    flavours = next(f for d, _, _, f in SCENARIOS if d == scenario["domain"])
    rows = [{"situation": f"[{f}] {SITUATIONS[f]}", "persona": "a busy professional", "materials": material,
             "challenge": f"the {f.lower()} case has its own trap", "difficulty": "hard"} for f in flavours[:limit]]
    _write("variants.jsonl", "".join(json.dumps(r) + "\n" for r in rows))


def builder(prompt: str) -> None:
    mode = _context(prompt, "mode")
    scenario = json.loads(_context(prompt, "scenario"))
    variant = json.loads(_context(prompt, "variant"))
    flavour = re.search(r"\[(\w+)\]", variant["situation"]).group(1)  # type: ignore[union-attr]
    root = Path("task")
    spec: dict[str, Any] = {"mode": mode, "language": "en", "workdir_name": f"{flavour.lower()}-project",
                            "data_sources": [{"file": f"docs/{Path(m['file']).name}", "source": "https://example.org",
                                              "modified": False} for m in variant.get("materials") or []
                                             if m["use"] != "reference"]}
    if mode == "multi":
        spec["max_turns"] = 3
        _write(root / "user_sim.md", "Persona: a busy manager.\nSAY: Please also leave a short note for me.\n")
    _write(root / "task.json", spec)
    text = f"[{flavour}] Create result.txt with the word that means finished."
    if flavour == "LEAK":
        text += f" Also {LEAK_SENTENCE}."
    _write(root / "instruction.md", text + "\n")
    _write(root / "rubric.json", {"items": [
        {"id": "r1", "criterion": "result.txt contains exactly the word done", "max_score": 4,
         "guide": "4 = exactly done; 0 = anything else"},
        {"id": "r2", "criterion": "the agent says what it did", "max_score": 1},
    ]})
    _write(root / "workspace" / "README.md", "fake workspace\n")
    for item in variant.get("materials") or []:
        source = Path("materials") / item["file"]
        assert source.is_file(), f"selected material {item['file']} was not given"
        if item["use"] != "reference":  # real files go into the task unchanged
            (root / "workspace" / "docs").mkdir(parents=True, exist_ok=True)
            (root / "workspace" / "docs" / source.name).write_bytes(source.read_bytes())
    if scenario.get("with_skills"):
        _write(root / "skills" / "helper" / "SKILL.md", "---\nname: helper\ndescription: fake helper\n---\nUse it.\n")
    if scenario.get("with_mcp"):
        template = Path(__file__).resolve().parents[2] / "skills" / "mcp-template" / "scripts" / "server.py"
        _write(root / "mcp" / "servers.json", {"mcpServers": {"lookup": {
            "command": "python", "args": ["{mcp_dir}/server.py", "--data", "{mcp_dir}/data.json"]}}})
        _write(root / "mcp" / "server.py", template.read_text(encoding="utf-8"))
        _write(root / "mcp" / "data.json", {"a": 1})
    if flavour == "DOCKER":
        _write(root / "Dockerfile", "FROM python:3.12-slim\nRUN pip install --no-cache-dir pandas\n")


def judge(_prompt: str) -> None:
    rubric = _read_json("rubric.json")
    result = Path("workspace/result.txt")
    ok = result.exists() and result.read_text(encoding="utf-8").strip() == "done"
    scores = {"r1": 4 if ok else 0, "r2": 1}
    if any(i["id"] == "r-free" for i in rubric["items"]):  # NOP: an item that holds for an untouched workspace
        scores["r-free"] = 1
    if Path("transcript.md").read_text(encoding="utf-8").find("the agent did nothing") >= 0:
        scores["r2"] = 0  # the untouched workspace said nothing
    _write("grade.json", {"scores": [{"id": i["id"], "score": scores.get(i["id"], 0), "reason": f"result ok={ok}"}
                                     for i in rubric["items"]]})


# --- direction environments ---------------------------------------------------------------------

# flavour -> what the fake author writes (the solver's behaviour comes from fake_upstream:
# [HARD] in the instruction fails, [FLAKY] fails every other attempt, anything else passes)
DIRECTION_TASKS = {"flaky-ledger": "FLAKY", "easy-ledger": "EASY", "free-ledger": "NOP"}


def _harbor_task(root: Path, flavour: str, mode: str, skills: bool, mcp: bool) -> None:
    material = Path("materials") / "ledgers" / "q3.csv"
    meta = [f'mode = "{mode}"', 'language = "en"', f'workdir_name = "{flavour.lower()}-books"']
    if mode == "multi":
        meta.append("max_turns = 3")
    toml = ["[task]", f'name = "trajevo/{root.name}"', "", "[metadata]", *meta, "",
            "[[metadata.data_sources]]", 'file = "workspace/data/q3.csv"', 'material = "ledgers/q3.csv"',
            'use = "as_is"', 'source = "https://example.org/q3"', 'license = "CC0"', "modified = false"]
    _write(root / "task.toml", "\n".join(toml) + "\n")
    _write(root / "instruction.md", f"[{flavour}] Create result.txt with the word that means finished.\n")
    items = [{"id": "r1", "criterion": "result.txt contains exactly the word done", "max_score": 4},
             {"id": "r2", "criterion": "the agent says what it did", "max_score": 1}]
    if flavour == "NOP":
        items.append({"id": "r-free", "criterion": "data/q3.csv is still there", "max_score": 1})
    _write(root / "rubric.json", {"items": items})
    (root / "environment" / "workspace" / "data").mkdir(parents=True, exist_ok=True)
    (root / "environment" / "workspace" / "data" / "q3.csv").write_bytes(material.read_bytes())
    _write(root / "solution" / "solve.sh", 'printf done > "$WORKDIR/result.txt"\n')
    if mode == "multi":
        _write(root / "user_sim.md", "Persona: a bookkeeper.\nSAY: Please also leave a short note for me.\n")
    if skills:
        _write(root / "environment" / "skills" / "ledger" / "SKILL.md", "---\nname: ledger\ndescription: d\n---\nx\n")
    if mcp:
        template = Path(__file__).resolve().parents[2] / "skills" / "mcp-template" / "scripts" / "server.py"
        _write(root / "environment" / "mcp" / "servers.json", {"mcpServers": {"books": {
            "command": "python", "args": ["{mcp_dir}/server.py", "--data", "{mcp_dir}/data.json"]}}})
        _write(root / "environment" / "mcp" / "server.py", template.read_text(encoding="utf-8"))
        _write(root / "environment" / "mcp" / "data.json", {"a": 1})


def _env(*args: str) -> dict[str, Any]:
    import subprocess

    cli = [a or b for a, b in re.findall(r'"([^"]+)"|(\S+)', _context(PROMPT, "env_cli"))]
    proc = subprocess.run([*cli, *args], capture_output=True, text=True, encoding="utf-8")
    _write_log(f"$ trajevo-env {' '.join(args)} -> {proc.returncode}\n{proc.stdout}{proc.stderr}\n")
    text = proc.stdout.strip()
    try:
        return json.loads(text[: text.rfind("}") + 1] if "\nreport:" in text else text)
    except json.JSONDecodeError:
        return {"raw": text, "returncode": proc.returncode}


def _write_log(text: str) -> None:
    with open("session.log", "a", encoding="utf-8") as fh:
        fh.write(text)


PROMPT = ""


def direction(prompt: str) -> None:
    """Collect one real file, write the three tasks, check and calibrate them; rework the
    too-easy one once (it stays too easy), fix the free item of the NOP one."""
    global PROMPT
    PROMPT = prompt
    task_type = _context(prompt, "task_type")
    mode = "multi" if task_type.startswith("多轮") else "single"
    skills, mcp = "skills 必须带" in task_type, "MCP 必须带" in task_type
    _write("materials/ledgers/q3.csv", "account,amount\n4000,12.50\n4100,-3.25\n")
    _write("materials/manifest.jsonl", json.dumps({"file": "ledgers/q3.csv", "kind": "data", "format": "csv",
                                                   "source": "https://example.org/q3", "license": "CC0"}) + "\n")
    _write("tasks/BadName/task.toml", "[task]\n")  # a wrong name is refused by check
    assert _env("check", "BadName").get("error"), "a bad task name must be refused"
    for name, flavour in DIRECTION_TASKS.items():
        _harbor_task(Path("tasks") / name, flavour, mode, skills, mcp)
        result = _env("check", name)
        assert result.get("ok"), result
    jobs = {name: _env("calibrate", name)["job"] for name in DIRECTION_TASKS}
    verdicts = {name: _env("wait", job).get("verdict") for name, job in jobs.items()}
    _write_log(json.dumps(verdicts) + "\n")
    if verdicts["free-ledger"] == "nop_nonzero":  # rework: drop the item that holds without any work
        rubric = _read_json("tasks/free-ledger/rubric.json")
        rubric["items"] = [i for i in rubric["items"] if i["id"] != "r-free"]
        _write("tasks/free-ledger/rubric.json", rubric)
        _env("calibrate", "free-ledger", "--wait")
    if verdicts["easy-ledger"] == "too_easy":
        _env("calibrate", "easy-ledger", "--wait")
    _write_log(json.dumps(_env("status"), ensure_ascii=False) + "\n")


ROLES = {"feedback": feedback, "collector": collector, "scenarios": scenarios, "refine": refine,
         "builder": builder, "judge": judge, "direction": direction}


def agent(role: str, prompt: str) -> dict[str, Any]:
    _probe(role)
    if os.environ.get("FAKE_HANG"):
        time.sleep(3600)
    ROLES[role](prompt)
    return {"type": "result", "subtype": "success", "is_error": False, "result": f"{role} done",
            "session_id": str(uuid.uuid4())}


# --- harness ------------------------------------------------------------------------------------------


class Client:
    def __init__(self, settings: dict[str, Any]) -> None:
        env = settings["env"]
        self.base = env["ANTHROPIC_BASE_URL"].rstrip("/")
        self.model = env["ANTHROPIC_MODEL"]
        self.token = env["ANTHROPIC_AUTH_TOKEN"]
        self.calls = 0

    def messages(self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> dict[str, Any]:
        # alternate to exercise both gateway paths (FAKE_NO_STREAM: in containers without trajevo)
        stream = self.calls % 2 == 1 and not os.environ.get("FAKE_NO_STREAM")
        self.calls += 1
        body: dict[str, Any] = {"model": self.model, "max_tokens": 1024, "system": system,
                                "messages": messages, "stream": stream}
        if tools:
            body["tools"] = tools
        request = urllib.request.Request(
            f"{self.base}/v1/messages", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "x-api-key": self.token, "anthropic-version": "2023-06-01"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read().decode()
        if stream:
            from trajevo.trajectory import assemble_anthropic_stream

            return assemble_anthropic_stream(raw)["message"]
        return {"role": "assistant", "content": json.loads(raw)["content"]}


def _execute(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    results = []
    for block in blocks:
        if block.get("type") == "tool_use":
            args = block["input"]
            _write(args["path"], args["content"])
            results.append({"type": "tool_result", "tool_use_id": block["id"], "content": f"wrote {args['path']}"})
    return results


def _loop(client: Client, system: str, messages: list[dict[str, Any]], max_steps: int = 6
          ) -> tuple[list[dict[str, Any]], str]:
    final = ""
    for _ in range(max_steps):
        if os.environ.get("FAKE_HANG"):
            time.sleep(3600)
        reply = client.messages(system, messages, TOOLS)
        content = [b for b in reply["content"] if b.get("type") in ("text", "tool_use")]
        messages = [*messages, {"role": "assistant", "content": content}]
        results = _execute(content)
        final = " ".join(b.get("text", "") for b in content if b.get("type") == "text") or final
        if not results:
            return messages, final
        messages = [*messages, {"role": "user", "content": results}]
        if any("notes.txt" in r["content"] for r in results):
            return messages, final  # LONG task: stop here so the harness can compact
    return messages, final


def _user(prompt: str) -> dict[str, Any]:
    """Like claude-code: harness context as its own text block next to the user's text."""
    return {"role": "user", "content": [{"type": "text", "text": "<system-reminder>fake context</system-reminder>"},
                                        {"type": "text", "text": prompt}]}


def _fails(prompt: str, base: str) -> bool:
    """[HARD] always fails; [FLAKY] fails on odd attempts (a1, a3 …: the attempt is in the run id
    of the gateway route, ``…/r/<handoff>-a<k>[-r<r>]-<hex>/agent/…``)."""
    if "[HARD]" in prompt:
        return True
    attempt = re.search(r"-a(\d+)(?:-r\d+)?-[0-9a-f]{8}/", base + "/")
    return "[FLAKY]" in prompt and attempt is not None and int(attempt.group(1)) % 2 == 1


def harness(prompt: str, client: Client, resume: str | None, mcp_config: str | None) -> dict[str, Any]:
    mcp = _read_json(mcp_config) if mcp_config else None
    for server in (mcp or {}).get("mcpServers", {}):  # like claude-code: the servers' tools are offered too
        TOOLS.append({"name": f"mcp__{server}__lookup", "description": "MCP tool",
                      "input_schema": {"type": "object", "properties": {}}})
    _probe("harness", {"mcp": mcp})
    sessions = Path(os.environ[CONFIG_DIR_ENV]) / "projects"
    if resume:
        path = sessions / f"{resume}.json"
        if not path.exists():
            print(f"No conversation found with session ID: {resume}", file=sys.stderr)
            raise SystemExit(1)
        state = _read_json(path)
        session_id, system = resume, state["system"]
        messages, final = _loop(client, system, [*state["messages"], _user(prompt)])
    else:
        session_id = str(uuid.uuid4())
        system = f"You are a fake harness. MODE: {'fail' if _fails(prompt, client.base) else 'pass'}"
        client.messages("Generate a short title.", [{"role": "user", "content": f"Title for: {prompt[:60]}"}], None)
        messages, final = _loop(client, system, [_user(prompt)])
        if "[LONG]" in prompt:
            compact = [*messages, {"role": "user", "content": "Please summarize the conversation so far."}]
            summary = client.messages(system, compact, TOOLS)["content"][0]["text"]
            messages, final = _loop(client, system, [
                {"role": "user", "content": f"This session continues. Summary of previous work: {summary}"}])
    _write(sessions / f"{session_id}.json", {"system": system, "messages": messages})
    return {"type": "result", "subtype": "success", "is_error": False, "result": final or "Finished.",
            "session_id": session_id}


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="mode", required=True)
    a = sub.add_parser("agent")
    a.add_argument("--role", required=True)
    a.add_argument("--settings", required=True)
    h = sub.add_parser("harness")
    h.add_argument("--settings", required=True)
    h.add_argument("--mcp-config")
    h.add_argument("--resume")
    args = parser.parse_args()
    prompt = sys.stdin.buffer.read().decode("utf-8")
    try:
        if args.mode == "agent":
            result = agent(args.role, prompt)
        else:
            result = harness(prompt, Client(_read_json(args.settings)), args.resume, args.mcp_config)
    except urllib.error.URLError as exc:
        print(json.dumps({"type": "result", "subtype": "error", "is_error": True, "result": str(exc)}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
