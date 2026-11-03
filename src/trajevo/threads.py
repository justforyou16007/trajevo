"""Host ↔ agent message threads.

Each agent (host analysis or a scene author) has one append-only thread. The host queues
messages (briefs, evaluation reports, user remarks, nudges, validation errors, completion) and
delivers every pending message as one inbox file (in the host-owned outbox, read-only to the
agent) into the agent's own session, but only while the agent is idle. A delivery whose outcome
is uncertain counts as delivered: a message is never sent twice into a paid session.
"""
from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import time

from filelock import FileLock

from trajevo.fsutil import write_text

KINDS = ("brief", "report", "user", "nudge", "validation", "done")
HEADINGS = {"brief": "Start", "report": "Evaluation report", "user": "Message from the operator",
            "nudge": "Host check-in", "validation": "Your output needs fixing", "done": "Production finished"}
MAX_USER_TEXT = 8000
# Paseo may still report a just-messaged agent as idle; it has this long to start its turn.
TURN_START_GRACE_S = 30


def observe(actor: dict, state: dict) -> str:
    """The agent's status with a just-delivered, not yet started turn counted as running."""
    turn = actor.get("turn") or {}
    if state["status"] == "running":
        actor["turn"] = {**turn, "seen_running": True}
        return "running"
    if turn and not turn.get("seen_running") and time.time() - turn.get("sent_at", 0) < TURN_START_GRACE_S:
        return "running"
    actor.pop("turn", None)
    return state["status"]


class Thread:
    def __init__(self, root: Path, actor_id: str):
        self.path = root / "threads" / f"{actor_id}.jsonl"
        self.lock = FileLock(str(self.path) + ".lock", timeout=10)

    def _events(self) -> list[dict]:
        if not self.path.is_file():
            return []
        events = []
        for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue  # a torn final line from an interrupted append
            if isinstance(event, dict):
                events.append(event)
        return events

    def _append(self, event: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a+b") as fh:
            fh.seek(0, 2)
            if fh.tell():
                fh.seek(-1, 2)
                if fh.read(1) != b"\n":
                    fh.write(b"\n")  # close an interrupted line so this event stays parseable
            fh.write((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))

    def queue(self, kind: str, body: str, epoch: int) -> int:
        if kind not in KINDS:
            raise ValueError(f"unknown message kind: {kind}")
        with self.lock:
            seq = 1 + max((e.get("seq", 0) for e in self._events() if e.get("op") == "queue"), default=0)
            self._append({"op": "queue", "seq": seq, "ts": time.time(), "epoch": epoch, "kind": kind, "body": body})
            return seq

    def history(self) -> list[dict]:
        """Queued messages with delivery state, oldest first."""
        with self.lock:
            events = self._events()
        delivered = {}
        for event in events:
            if event.get("op") == "deliver":
                for seq in event.get("seqs", []):
                    delivered[seq] = {"file": event.get("file"), "phase": event.get("phase"), "delivered_at": event.get("ts")}
        return [{**{k: e.get(k) for k in ("seq", "ts", "epoch", "kind", "body")}, **delivered.get(e["seq"], {})}
                for e in events if e.get("op") == "queue"]

    def pending(self) -> list[dict]:
        return [m for m in self.history() if m.get("phase") not in ("sending", "sent")]

    def mark(self, seqs: list[int], file: str, phase: str) -> None:
        with self.lock:
            self._append({"op": "deliver", "seqs": seqs, "file": file, "phase": phase, "ts": time.time()})

    def has(self, kind: str, epoch: int) -> bool:
        return any(m["kind"] == kind and m["epoch"] == epoch for m in self.history())


def compose(messages: list[dict], footer: str) -> str:
    # Only the newest brief matters; an older undelivered brief belongs to a replaced session.
    briefs = [m for m in messages if m["kind"] == "brief"]
    ordered = briefs[-1:] + [m for m in messages if m["kind"] != "brief"]
    parts = [f"# Message from the TrajEvo host ({len(ordered)} item{'s' if len(ordered) > 1 else ''})"]
    for message in ordered:
        parts.append(f"## {HEADINGS[message['kind']]} (#{message['seq']})\n\n{message['body'].strip()}")
    if footer:
        parts.append(footer.strip())
    return "\n\n".join(parts) + "\n"


async def deliver(thread: Thread, client, actor: dict, outbox: Path, footer: str = "",
                  redact: Callable[[str], str] = lambda text: text) -> bool:
    """Send every pending message as one inbox file in the host-owned outbox. Call only while
    the agent is idle. Execution credentials are removed from the whole message first."""
    messages = thread.pending()
    if not messages:
        return False
    seqs = [m["seq"] for m in messages]
    relative = f"inbox/{seqs[0]:05}.md"
    path = outbox / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text(path, redact(compose(messages, footer)))
    thread.mark(seqs, relative, "sending")
    try:
        if actor.get("session") or not await client.start(f"Read the host message in {client.agent_path(path)} and act on it."):
            await client.send(path)  # an existing (or recovered) session still needs this message
    except RuntimeError:
        # The CLI reported a definite failure: nothing reached the session, so queue it again.
        thread.mark(seqs, relative, "failed")
        raise
    thread.mark(seqs, relative, "sent")
    actor["started_at"] = time.time()
    actor["turn"] = {"sent_at": time.time(), "seen_running": False}
    return True


def _why(stage: dict) -> str:
    """Why a stage was not graded, short enough for a message; details stay in the report file."""
    exception = stage.get("exception") or {}
    if exception:
        return f"{exception.get('exception_type', 'error')}: {' '.join(str(exception.get('exception_message', '')).split())[:300]}"
    return stage.get("problem") or "no grade recorded"


def report_body(request_id: str, task: str, report: dict) -> str:
    """A concise, author-facing evaluation summary; the full JSON stays in .trajevo/host/reports/."""
    name = request_id.split("/")[-1]
    lines = [f"Task `{task}` (request `{name}`, revision `{report.get('task', '—')}`): **{report.get('status', 'not evaluated')}**"
             + (" — submission budget used" if report.get("budget_counted") else " — no submission budget used")]
    if report.get("error"):
        lines.append(f"- Error: {report['error']}")
    check = report.get("check") or {}
    if check and not check.get("passed"):
        lines.append("- Source check failed: " + "; ".join(check.get("reasons", [])))
    evaluation = report.get("evaluation") or {}
    review = evaluation.get("review")
    if review:
        if not review.get("graded"):
            lines.append(f"- Rubric review did not finish: {review.get('problem', '')}")
        elif review.get("failed"):
            lines.append("- Rubric review failed: " + "; ".join(f"{i['criterion']}: {i['explanation']}" for i in review["failed"]))
        else:
            lines.append("- Rubric review passed")
    for stage_name in ("oracle", "nop"):
        if evaluation.get(stage_name):
            stage = evaluation[stage_name]
            lines.append(f"- {stage_name}: {'passed' if stage.get('passed') else 'failed'} (score {stage.get('score')})"
                         + ("" if stage.get("graded") else f" — not graded: {_why(stage)}"))
    for index, attempt in enumerate(evaluation.get("attempts", [])):
        outcome = "passed" if attempt.get("passed") else f"failed (score {attempt.get('score')})"
        extra = f"; transcript `{attempt['transcript']}`" if attempt.get("transcript") else (
            f"; {attempt['transcript_error']}" if attempt.get("transcript_error") else "")
        problems = f"; trajectory problems: {', '.join(attempt['trajectory_problems'])}" if attempt.get("trajectory_problems") else ""
        lines.append(f"- solver {index + 1:03}: {outcome if attempt.get('graded') else 'not graded: ' + _why(attempt)}{problems}{extra}")
    if report.get("remaining_trajectories") is not None:
        lines.append(f"- Global progress: {report['remaining_trajectories']} qualifying trajectories remain")
    lines.append(f"- Full report: `.trajevo/host/reports/{name}.json`")
    return "\n".join(lines)


def user_body(text: str) -> str:
    text = text.strip()
    if not text or len(text) > MAX_USER_TEXT:
        raise ValueError(f"message must be 1–{MAX_USER_TEXT} characters")
    return "The operator of this production run wrote:\n\n> " + "\n> ".join(text.splitlines())
