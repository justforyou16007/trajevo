"""Host ↔ agent message threads.

Each agent (host analysis or a scene author) has one append-only thread. The host queues
messages (briefs, evaluation reports, user remarks, nudges, validation errors, completion) and
delivers every pending message as one inbox file (in the host-owned outbox, read-only to the
agent) into the agent's own session, but only while the agent is idle. A delivery whose outcome
is uncertain counts as delivered: a message is never sent twice into a paid session.

A harness ends an agent's turn when a model call fails for good (an API error), which looks like
the agent finishing. The gateway records every call, so the host tells the two apart and asks the
agent to resume instead of judging unfinished work.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import time

from filelock import FileLock

from trajevo.core.fsutil import append_jsonl, last_jsonl, read_jsonl, write_text

KINDS = ("brief", "report", "user", "nudge", "validation", "done", "resume")
HEADINGS = {"brief": "Start", "report": "Evaluation report", "user": "Message from the operator",
            "nudge": "Host check-in", "validation": "Your output needs fixing", "done": "Production finished",
            "resume": "Interrupted by a model service error"}
MAX_USER_TEXT = 8000
# Paseo may still report a just-messaged agent as idle; it has this long to start its turn.
TURN_START_GRACE_S = 30
# Turns in a row an agent is asked to resume after a failed model call, per host process.
MODEL_ERROR_RESUMES = 3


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
        return read_jsonl(self.path)

    def _append(self, event: dict) -> None:
        append_jsonl(self.path, [event])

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


def failed_call(root: Path, actor_id: str) -> dict | None:
    """The agent's last model call, when it failed. Harnesses retry transient failures themselves,
    so an idle agent whose last call failed was stopped by the error, not done with its turn."""
    record = last_jsonl(root / "private/records" / f"{actor_id}-author.jsonl",
                        lambda row: row.get("protocol") not in ("probe", "blocked"))
    if record is None or record.get("client_disconnected"):
        return None  # no call yet, or the turn was stopped on purpose
    response = record.get("response") or {}
    if (record.get("status") or 0) < 400 and not record.get("error") and not response.get("error"):
        return None
    return record


def failure_text(record: dict) -> str:
    error = (record.get("response") or {}).get("error") or record.get("error") or (record.get("response") or {}).get("raw") or ""
    if isinstance(error, dict):
        error = error.get("message") or error
    detail = " ".join(str(error).split())[:300]
    return f"HTTP {record.get('status')}" + (f": {detail}" if detail else "")


def resume_after_failure(thread: Thread, root: Path, actor_id: str, actor: dict) -> str | None:
    """Queue a request to resume when the agent's last turn ended on a failed model call. Returns
    "resumed", "exhausted" when it already failed MODEL_ERROR_RESUMES turns in a row, or None when
    the turn ended normally or this failure was already answered. Call while the agent is idle."""
    record = failed_call(root, actor_id)
    if record is None:
        actor.pop("model_errors", None)  # the last turn ended normally: the count is of failures in a row
        return None
    if record.get("seq") == actor.get("model_error_seq"):
        return None
    if actor.get("model_errors", 0) >= MODEL_ERROR_RESUMES:
        return "exhausted"
    actor.update(model_errors=actor.get("model_errors", 0) + 1, model_error_seq=record.get("seq"))
    thread.queue("resume", f"Your last turn was cut off because a model call failed ({failure_text(record)}). "
                 "Nothing you did caused it and your work so far is kept: continue where you left off.", actor.get("epoch", 1))
    return "resumed"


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
    if report.get("status") == "rejected" and report.get("revisions_left") is not None:
        lines.append(f"- Revisions of this task left: {report['revisions_left']}")
    if report.get("remaining_trajectories") is not None:
        lines.append(f"- Global progress: {report['remaining_trajectories']} qualifying trajectories remain")
    lines.append(f"- Full report: `.trajevo/host/reports/{name}.json`")
    return "\n".join(lines)


def user_body(text: str) -> str:
    text = text.strip()
    if not text or len(text) > MAX_USER_TEXT:
        raise ValueError(f"message must be 1–{MAX_USER_TEXT} characters")
    return "The operator of this production run wrote:\n\n> " + "\n> ".join(text.splitlines())
