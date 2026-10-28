"""Stand-in for claude-code in tests and the dry run.

``teacher --role R --settings F``: writes the files role R must produce (prompt on stdin) and
makes one model call through the gateway, like a real teacher would.
``student --settings F [--resume ID]``: a minimal agent harness speaking the Anthropic
protocol to ANTHROPIC_BASE_URL (the gateway). It executes write_file tool calls in the cwd,
makes an auxiliary title call, compacts in place for LONG tasks, persists sessions under the
claude config dir (so --resume only works if the same config dir is reused), and prints a
claude-style JSON result.

Policy: the strong model always passes; the student passes on EASY, fails on HARD and
otherwise passes on even rollout indices. Env switches: FAKE_VALIDATOR_REJECT, FAKE_FORCE_FAIL,
FAKE_HANG, FAKE_WRITE_SKILL, FAKE_PROBE (writes .fake_probe.json with what the process saw).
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

from trajevo.anthropic import assemble_anthropic_stream

TOOLS = [{
    "name": "write_file",
    "description": "Write a file in the working directory",
    "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                     "required": ["path", "content"]},
}]
CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"


def _write(path: str | Path, data: Any) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, indent=2) if not isinstance(data, str) else data, encoding="utf-8")


def _read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


class Client:
    def __init__(self, settings: dict[str, Any]) -> None:
        env = settings["env"]
        self.base = env["ANTHROPIC_BASE_URL"].rstrip("/")
        self.model = env["ANTHROPIC_MODEL"]
        self.token = env["ANTHROPIC_AUTH_TOKEN"]
        self.calls = 0

    @property
    def key(self) -> str:
        return self.base.rsplit("/", 1)[-1]

    def messages(self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> dict[str, Any]:
        stream = self.calls % 2 == 1  # alternate to exercise both gateway paths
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
            return assemble_anthropic_stream(raw)["message"]
        return {"role": "assistant", "content": json.loads(raw)["content"]}


def _probe(role: str) -> None:
    if not os.environ.get("FAKE_PROBE"):
        return
    _write(".fake_probe.json", {
        "role": role,
        "cwd": os.getcwd(),
        "env_keys": sorted(os.environ),
        "home": {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "APPDATA")},
        "temp": {k: os.environ.get(k) for k in ("TEMP", "TMP", "TMPDIR")},
        "config_dir": os.environ.get(CONFIG_DIR_ENV),
        "skills": sorted(p.name for p in (Path(os.environ.get(CONFIG_DIR_ENV, ".")) / "skills").glob("*")),
        "settings": _read_json(Path(os.environ.get(CONFIG_DIR_ENV, ".")) / "settings.json"),
    })


# --- teacher roles ------------------------------------------------------------------------------


def feedback(_prompt: str) -> None:
    n_results = len(list(Path("results").rglob("*"))) if Path("results").exists() else 0
    _write("directions.json", {"directions": [
        {"id": "single-gap", "category": "cat-single", "description": f"from {n_results} result files", "language": "en",
         "priority": 4, "target_tasks": 4},
        {"id": "chat-gap", "category": "cat-chat", "description": "clarify before acting", "language": "en",
         "priority": 3, "target_tasks": 1, "conversation": True},
    ]})


def designer(prompt: str) -> None:
    direction = _read_json("direction.json")
    match = re.search(r"N_TASKS=(\d+)", prompt)
    n = int(match.group(1)) if match else 1
    flavours = ["CHAT"] if direction.get("conversation") else ["NORMAL", "HARD", "EASY", "LONG"]
    for k in range(1, n + 1):
        flavour = flavours[(k - 1) % len(flavours)]
        items = [
            {"id": "r1", "text": "result.txt contains done", "kind": "deterministic", "critical": True,
             "weight": 2, "how_to_verify": "cat result.txt"},
            {"id": "r2", "text": "the agent explains what it did", "kind": "judgment", "weight": 1},
        ]
        _write(f"rubric_{k}.json", {"title": f"{flavour} fake task {k}", "summary": "write result.txt", "items": items})


def env_builder(_prompt: str) -> None:
    rubric = _read_json("rubric.json")
    title = rubric["title"]
    flavour = title.split()[0]
    _write("instruction.md", f"[{flavour}] Create result.txt with the word that means finished. ({title})")
    # the data file is produced by a generator, as build.md asks (blueprint first, then materialize)
    _write("generators/make_data.py", "import sys\nopen(sys.argv[1], 'w').write('n\\n' * 6000)\n")
    _write("workspace/data/lines.txt", "n\n" * 6000)
    _write("workspace/README.md", "fake workspace\n")
    conversation = bool(_read_json("direction.json").get("conversation"))
    boundary = {"instruction": ["the output file name"], "workspace": ["README"], "inferred": ["the word"]}
    if conversation:
        boundary["conversation"] = ["asked: whether a note is wanted"]
    _write("blueprint.json", {
        "goal": "write result.txt", "challenges": ["find the right word"],
        "information_boundary": boundary,
        "acceptance": {i["id"]: "checked by the judge" for i in rubric["items"]},
        "substrate": "plain files",
        "generators": [{"script": "generators/make_data.py", "outputs": ["data/lines.txt"], "seed": 0}],
    })
    if conversation:
        _write("user_sim.md", "Persona: a busy manager.\nSAY: Please also leave a short note for me.\n")


def validator(_prompt: str) -> None:
    if os.environ.get("FAKE_VALIDATOR_REJECT"):
        _write("validation.json", {"ok": False, "reasons": ["rubric item r2 is not inferable"]})
    else:
        _write("validation.json", {"ok": True, "reasons": ["fake validator"]})


def judge(_prompt: str) -> None:
    rubric = _read_json("rubric.json")
    result = Path("workspace/result.txt")
    ok = result.exists() and result.read_text(encoding="utf-8").strip() == "done"
    _write("grade.json", {"verdicts": [{"id": i["id"], "passed": ok, "evidence": f"result.txt ok={ok}"}
                                      for i in rubric["items"]]})


ROLES = {"feedback": feedback, "designer": designer, "env_builder": env_builder, "validator": validator, "judge": judge}


def teacher(role: str, prompt: str, client: Client) -> dict[str, Any]:
    _probe(role)
    client.messages("You are a teacher.", [{"role": "user", "content": f"ping from {role}"}], None)
    ROLES[role](prompt)
    if os.environ.get("FAKE_WRITE_SKILL"):
        _write(f"skills_new/{role}-helper/SKILL.md", f"---\nname: {role}-helper\ndescription: helper made by {role}\n---\nUse it.\n")
        _write(f"skills_new/{role}-helper/scripts/run.py", "print('hi')\n")
    return {"type": "result", "subtype": "success", "is_error": False, "result": f"{role} done",
            "session_id": str(uuid.uuid4())}


# --- student harness ---------------------------------------------------------------------------


def _mode(client: Client, instruction: str) -> str:
    if os.environ.get("FAKE_FORCE_FAIL"):
        return "fail"
    if "strong" in client.model or "[EASY]" in instruction:
        return "pass"
    if "[HARD]" in instruction:
        return "fail"
    match = re.search(r"-(\d+)-[0-9a-f]{16}$", client.key)
    return "pass" if (int(match.group(1)) if match else 0) % 2 == 0 else "fail"


def _execute(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    results = []
    for block in blocks:
        if block.get("type") == "tool_use":
            args = block["input"]
            _write(args["path"], args["content"])
            results.append({"type": "tool_result", "tool_use_id": block["id"], "content": f"wrote {args['path']}"})
    return results


def _loop(client: Client, system: str, messages: list[dict[str, Any]], max_steps: int = 6) -> tuple[list[dict[str, Any]], str]:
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


def student(prompt: str, client: Client, resume: str | None) -> dict[str, Any]:
    _probe("student")
    sessions = Path(os.environ[CONFIG_DIR_ENV]) / "projects"
    if resume:
        path = sessions / f"{resume}.json"
        if not path.exists():
            print(f"No conversation found with session ID: {resume}", file=sys.stderr)
            raise SystemExit(1)
        state = _read_json(path)
        session_id, system = resume, state["system"]
        messages, final = _loop(client, system, [*state["messages"], {"role": "user", "content": prompt}])
    else:
        session_id = str(uuid.uuid4())
        system = f"You are a fake harness. MODE: {_mode(client, prompt)}"
        client.messages("Generate a short title.", [{"role": "user", "content": f"Title for: {prompt[:60]}"}], None)
        messages, final = _loop(client, system, [{"role": "user", "content": prompt}])
        if "[LONG]" in prompt:
            compact = [*messages, {"role": "user", "content": "Please summarize the conversation so far."}]
            summary = client.messages(system, compact, TOOLS)["content"][0]["text"]
            messages, final = _loop(client, system, [{"role": "user", "content": f"{prompt}\n\nSummary of previous work: {summary}"}])
    _write(sessions / f"{session_id}.json", {"system": system, "messages": messages})
    return {"type": "result", "subtype": "success", "is_error": False, "result": final, "session_id": session_id}


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="mode", required=True)
    t = sub.add_parser("teacher")
    t.add_argument("--role", required=True)
    t.add_argument("--settings", required=True)
    s = sub.add_parser("student")
    s.add_argument("--settings", required=True)
    s.add_argument("--resume")
    args = parser.parse_args()
    settings = _read_json(args.settings)
    client = Client(settings)
    prompt = sys.stdin.read()
    try:
        result = teacher(args.role, prompt, client) if args.mode == "teacher" else student(prompt, client, args.resume)
    except urllib.error.URLError as exc:
        print(json.dumps({"type": "result", "subtype": "error", "is_error": True, "result": str(exc)}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
