"""The relay of a live Claude Code session: it starts `claude -p --input-format stream-json` with its
stdin held open, writes its event stream to the session's events file, and passes on every message
the host drops into the session's `inbox/`, even while Claude Code is working: Claude Code reads it
at its next step. It runs detached from the host's supervisor, so messages still arrive after the
supervisor restarts, and it ends with Claude Code.

Usage: python relay.py <session directory>. The directory holds `relay.json` ({"argv", "cwd",
"events", "errors"}); the relay keeps `state.json` ({"busy", "results", "last_result", "exited"}).
`busy` follows what Claude Code does: set when a message goes in or it starts working again, cleared
by its result. A message leaves the inbox only once it is written to Claude Code, so one that never
reached it is passed on by the next relay of the session. Standard library only."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

directory = Path(sys.argv[1])
spec = json.loads((directory / "relay.json").read_text(encoding="utf-8"))
inbox, sent = directory / "inbox", directory / "sent"
inbox.mkdir(exist_ok=True)
sent.mkdir(exist_ok=True)
lock = threading.Lock()
state = {"busy": False, "results": 0, "last_result": None, "exited": False, "returncode": None, "pid": os.getpid()}


def save(**changes) -> bool:
    """Apply `changes` and publish the state; False when it could not be written (a reader held the
    file open on Windows for seconds), so the caller does not act on an unpublished state."""
    with lock:
        state.update(changes)
        temporary = directory / "state.json.tmp"
        temporary.write_text(json.dumps(state), encoding="utf-8")
        for _ in range(100):
            try:
                os.replace(temporary, directory / "state.json")
                return True
            except PermissionError:
                time.sleep(0.05)
        return False


with open(spec["errors"], "ab") as errors:
    claude = subprocess.Popen(spec["argv"], cwd=spec["cwd"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors)
save(claude=claude.pid)


def read() -> None:
    with open(spec["events"], "ab", buffering=0) as events:
        for line in claude.stdout:
            events.write(line)
            if not line.startswith(b"{"):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "result":
                save(busy=False, results=state["results"] + 1,
                     last_result={"is_error": bool(event.get("is_error")), "result": str(event.get("result"))[:500]})
            elif event.get("type") in ("assistant", "user", "stream_event") and not state["busy"]:
                save(busy=True)  # it works again: a message that came as it finished started a new turn


reader = threading.Thread(target=read, daemon=True)
reader.start()
while claude.poll() is None:
    for path in sorted(inbox.glob("*.json")):
        try:
            message = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            break  # being written or held open for a moment: this one and those after it next round, in order
        # Busy before Claude Code can answer, so its answer is never overtaken by this state.
        if not save(busy=True):
            break
        line = json.dumps({"type": "user", "message": {"role": "user", "content": message["text"]}}) + "\n"
        try:
            claude.stdin.write(line.encode("utf-8"))
            claude.stdin.flush()
        except OSError:
            break  # Claude Code has ended: the message stays in the inbox for the session's next relay
        for _ in range(100):
            try:
                os.replace(path, sent / path.name)
                break
            except PermissionError:
                time.sleep(0.05)
        else:
            path.unlink(missing_ok=True)  # written to Claude Code: never pass it on twice
    time.sleep(0.5)
reader.join(timeout=10)
save(exited=True, busy=False, returncode=claude.returncode)
