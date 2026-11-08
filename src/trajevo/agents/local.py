"""Producer sessions as plain CLI processes, their event streams in `private/sessions/<actor>/`.

- Claude Code runs **live**: one `claude -p --input-format stream-json` process per session, its
  stdin held by a small relay (`agents/relay.py`) that passes on every message the host drops in the
  session's `inbox/`, also while Claude Code is working; it reads it at its next step. A session
  whose process ended (a crash) is started again with `--resume` and the next message.
- Codex runs one `codex exec --json` process per turn (`exec resume` after the first); a message
  waits for the turn to end.

The interface is the one the supervisor and `agents/threads.py` use for any session (`start`,
`send`, `poll`, `stop`, `logs`). Processes outlive the supervisor that started them, and the next
supervisor finds them by their pid files. Nothing is shared between sessions, so one session
failing never touches another."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import read_json, write_json
from trajevo.core.process import detached_process, host_env, process_alive, process_created, terminate_tree
from trajevo.core.state import Store

# Tools a session working offline is not given: everything that reaches the network.
OFFLINE_TOOLS = ("WebFetch", "WebSearch")
# Turns this process started, so an ended one is reaped instead of lingering as a zombie.
_CHILDREN: dict[int, subprocess.Popen] = {}
_SHIM = re.compile(r'"%dp0%\\([^"]+\.(exe|js|cjs|mjs))"', re.I)


def resolve(argv: list[str]) -> list[str]:
    """The command of a CLI as an argv a process can start: npm's Windows `.cmd` shims are read for
    the program they run, since a shim cannot be started detached without a console."""
    result = list(argv)
    found = shutil.which(result[0])
    if not found:
        raise ConfigError(f"{result[0]} not found; install it or set sessions.claude / sessions.codex to its argv")
    result[0] = found
    if Path(found).suffix.lower() in (".cmd", ".bat"):
        match = _SHIM.search(Path(found).read_text(encoding="utf-8", errors="replace"))
        if not match:
            raise ConfigError(f"cannot tell what {found} runs; set sessions.claude / sessions.codex to the program's argv")
        program = Path(found).parent / match.group(1)
        node = shutil.which("node")
        result = ([str(program)] if match.group(2).lower() == "exe" else [node or "node", str(program)]) + result[1:]
    return result


def events(path: Path) -> list[dict]:
    found = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("{"):
                try:
                    found.append(json.loads(line))
                except ValueError:
                    pass
    return found


class LocalSession:
    def __init__(self, store: Store, config: Config, actor_id: str):
        self.store, self.config, self.actor_id = store, config, actor_id
        self.actor = store.data["actors"][actor_id]
        self.dir = store.root / "private/sessions" / actor_id
        self._reconcile()

    def _reconcile(self) -> None:
        """A turn started just before a crash is recorded in `process.json` before run.json; the
        newer record wins, so that turn is watched and stopped like any other."""
        path = self.dir / "process.json"
        try:
            recorded = read_json(path) if path.is_file() else None
        except (OSError, ValueError):
            recorded = None
        if recorded and recorded.get("turn", 0) > (self.actor.get("process") or {}).get("turn", 0):
            self.actor.update(process=recorded, turns=max(self.actor.get("turns", 0), recorded["turn"]),
                              session=self.actor.get("session") or recorded.get("session"))

    @property
    def harness(self) -> str:
        return self.config.role(self.actor["role"]).harness

    @property
    def live(self) -> bool:
        """Whether a message reaches the session while it works."""
        return self.harness == "claude-code"

    def agent_path(self, path: Path) -> str:
        return str(path)

    def turn_file(self, number: int) -> Path:
        return self.dir / f"turn-{number:03}.jsonl"

    def argv(self, prompt: str, first: bool) -> list[str]:
        role = self.config.role(self.actor["role"])
        if self.harness == "codex":
            base = resolve(self.config.sessions.codex)
            head = ["exec"] if first else ["exec", "resume", self.actor["session"]]
            return [*base, *head, "--json", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox",
                    "-m", role.model, *([] if not first else ["-C", self.actor["workspace"]]), prompt]
        base = resolve(self.config.sessions.claude)
        argv = [*base, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                "--model", role.model, "--permission-mode", self.config.paseo.mode or "bypassPermissions",
                *(["--session-id", self.actor["session"]] if first else ["--resume", self.actor["session"]])]
        if self.actor.get("offline"):
            argv += ["--disallowedTools", *OFFLINE_TOOLS]
        return argv  # its messages come on stdin, through the relay

    def _env(self) -> dict[str, str]:
        return host_env(read_json(self.store.root / "private" / f"{self.actor_id}-env.json"))

    def _queue(self, text: str) -> None:
        inbox = self.dir / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        write_json(inbox / f"{time.time_ns()}.json", {"text": text})

    def _turn(self, prompt: str, first: bool) -> None:
        """Start a process: a Codex turn, or a live Claude Code session (a relay and Claude Code)
        with `prompt` as its first message."""
        number = self.actor.get("turns", 0) + 1
        self.dir.mkdir(parents=True, exist_ok=True)
        if self.live:
            write_json(self.dir / "relay.json", {"argv": self.argv(prompt, first), "cwd": self.actor["workspace"],
                                                 "events": str(self.turn_file(number)),
                                                 "errors": str(self.dir / f"turn-{number:03}.err")})
            (self.dir / "state.json").unlink(missing_ok=True)
            self._queue(prompt)
            argv = [sys.executable, str(Path(__file__).with_name("relay.py")), str(self.dir)]
            stdout = stderr = subprocess.DEVNULL
            process = subprocess.Popen(argv, cwd=self.actor["workspace"], env=self._env(), stdin=subprocess.DEVNULL,
                                       stdout=stdout, stderr=stderr, **detached_process())
        else:
            with self.turn_file(number).open("wb") as out, (self.dir / f"turn-{number:03}.err").open("wb") as err:
                process = subprocess.Popen(self.argv(prompt, first), cwd=self.actor["workspace"], env=self._env(),
                                           stdin=subprocess.DEVNULL, stdout=out, stderr=err, **detached_process())
        _CHILDREN[process.pid] = process
        self.actor.update(turns=number, process={"pid": process.pid, "created": process_created(process.pid),
                                                 "turn": number, "started_at": time.time(), "session": self.actor["session"]})
        write_json(self.dir / "process.json", self.actor["process"])
        self.store.save()

    async def start(self, prompt: str) -> bool:
        """Start the session with its first turn. False when it already exists, so the prompt is
        sent as a message instead."""
        if self.actor.get("session"):
            return False
        # Claude Code takes the session id it is given; Codex announces its own (`thread.started`).
        self.actor["session"] = str(uuid.uuid4()) if self.harness == "claude-code" else "pending"
        self._turn(prompt, first=True)
        return True

    async def send(self, path: Path) -> None:
        prompt = f"Read the host message in {self.agent_path(path)} and act on it."
        if self.live:
            if self.alive():
                self._queue(prompt)  # it reaches Claude Code at its next step, working or not
            else:
                self._turn(prompt, first=False)  # its process ended: resume the session with this message
            return
        if self.running():
            raise RuntimeError(f"{self.actor_id} is still in a turn; a message is sent only between turns")
        if self.actor.get("session") == "pending":
            self.actor["session"] = self.codex_thread() or "pending"
            if self.actor["session"] == "pending":  # its first turn failed before it began: begin again
                self._turn(prompt, first=True)
                return
        self._turn(prompt, first=False)

    def codex_thread(self) -> str | None:
        for number in range(1, self.actor.get("turns", 0) + 1):
            for event in events(self.turn_file(number)):
                if event.get("type") == "thread.started" and event.get("thread_id"):
                    return event["thread_id"]
        return None

    def relay_state(self) -> dict:
        try:
            return read_json(self.dir / "state.json") if (self.dir / "state.json").is_file() else {}
        except (OSError, ValueError):
            return {}

    def running(self) -> bool:
        """Whether the session is working: a Codex turn's process runs, or a live session's relay
        runs with a message not yet answered."""
        if self.live:
            return self.alive() and (bool(self.relay_state().get("busy")) or any((self.dir / "inbox").glob("*.json")))
        return self.alive()

    def alive(self) -> bool:
        process = self.actor.get("process") or {}
        if not process:
            return False
        child = _CHILDREN.get(process["pid"])
        if child is not None:
            if child.poll() is None:
                return True
            _CHILDREN.pop(process["pid"], None)
            return False
        return process_alive(process["pid"], process.get("created"))

    def outcome(self) -> tuple[str, str | None]:
        """How the last turn ended: idle after a successful result, otherwise an error and why."""
        number = (self.actor.get("process") or {}).get("turn") or self.actor.get("turns", 0)
        if not number:
            return "idle", None
        found = events(self.turn_file(number))
        if self.harness == "codex":
            if any(e.get("type") == "turn.completed" for e in found):
                return "idle", None
            failed = [e for e in found if e.get("type") in ("turn.failed", "error")]
            reason = (failed[-1].get("error") or {}).get("message") if failed and isinstance(failed[-1].get("error"), dict) else None
            return "error", reason or (failed[-1].get("message") if failed else None) or self._stderr(number)
        if self.live and self.alive():
            last = self.relay_state().get("last_result") or {}
            return ("error", last.get("result")) if last.get("is_error") else ("idle", None)
        results = [e for e in found if e.get("type") == "result"]
        if results and not results[-1].get("is_error") and not self.live:
            return "idle", None
        if results and results[-1].get("is_error"):
            return "error", str(results[-1].get("result") or results[-1].get("subtype"))[:300]
        if self.live:
            return "error", self._stderr(number) or "the session's process ended"
        return "error", self._stderr(number) or "the turn's process ended without a result"

    def _stderr(self, number: int) -> str | None:
        path = self.dir / f"turn-{number:03}.err"
        text = path.read_text(encoding="utf-8", errors="replace").strip() if path.is_file() else ""
        lines = [line for line in text.splitlines() if line.strip() and "no stdin data received" not in line]
        return " ".join(lines[-3:])[:300] or None

    async def poll(self) -> dict:
        number = (self.actor.get("process") or {}).get("turn") or self.actor.get("turns", 0)
        if self.live:  # one process answers many messages: a failure is told apart by its answer's number too
            number = f"{number}.{self.relay_state().get('results', 0)}"
        if self.running():
            return {"status": "running", "pending_permissions": [], "last_error": None, "turn": number}
        status, reason = self.outcome()
        return {"status": status, "pending_permissions": [], "last_error": reason, "turn": number}

    async def stop(self) -> None:
        process = self.actor.get("process") or {}
        if process and not await terminate_tree(process["pid"], process.get("created")):
            raise RuntimeError(f"the turn of {self.actor_id} (pid {process['pid']}) did not stop")

    async def logs(self) -> str:
        return transcript(self.dir)


def _text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_text(item.get("text", item.get("content", ""))) if isinstance(item, dict) else str(item) for item in value)
    return json.dumps(value, ensure_ascii=False) if value is not None else ""


def transcript(directory: Path, limit: int = 400) -> str:
    """A readable account of a session's turns: what it said, each tool call and its result."""
    lines: list[str] = []
    for path in sorted(directory.glob("turn-*.jsonl")):
        lines.append(f"──── {path.stem} ────")
        for event in events(path):
            kind = event.get("type")
            if kind in ("assistant", "user"):
                for block in (event.get("message") or {}).get("content") or []:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text" and block.get("text", "").strip():
                        lines.append(f"[assistant] {block['text'].strip()[:2000]}")
                    elif block.get("type") == "tool_use":
                        lines.append(f"[tool] {block.get('name')} {json.dumps(block.get('input'), ensure_ascii=False)[:600]}")
                    elif block.get("type") == "tool_result":
                        mark = "[error]" if block.get("is_error") else "[result]"
                        lines.append(f"{mark} {_text(block.get('content')).strip()[:800]}")
            elif kind == "result":
                lines.append(f"[turn ended] {'error: ' + str(event.get('result'))[:300] if event.get('is_error') else 'ok'}")
            elif kind == "item.completed":  # Codex
                item = event.get("item") or {}
                if item.get("type") == "agent_message":
                    lines.append(f"[assistant] {str(item.get('text', ''))[:2000]}")
                elif item.get("type") == "command_execution":
                    lines.append(f"[tool] shell {str(item.get('command', ''))[:600]}")
                    lines.append(f"[result] {str(item.get('aggregated_output', ''))[:800]}")
            elif kind in ("turn.failed", "error"):
                lines.append(f"[turn ended] error: {json.dumps(event, ensure_ascii=False)[:300]}")
    return "\n".join(lines[-limit:])
