"""Host → agent message threads.

Each producer session has one append-only thread. The host queues messages (briefs, the desk's
messages, check-ins, completion) and
delivers every pending message as one inbox file (in the host-owned outbox, read-only to the
agent) into the agent's own session: at once to a live session (it reads it at its next step),
otherwise while the agent is idle. A message sent into a
session whose outcome is uncertain counts as delivered, so it is not sent twice; a launch that was
cut short is tried again.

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
from trajevo.core.state import Layout

KINDS = ("brief", "user", "nudge", "done", "resume", "deadline", "reminder")
HEADINGS = {"brief": "Start", "user": "Message from the desk", "nudge": "Host check-in", "done": "Assignment finished",
            "resume": "Interrupted by a model service error", "deadline": "Time is up", "reminder": "Hand something in"}
MAX_USER_TEXT = 8000
# A just-messaged agent may still look idle; it has this long to start its turn.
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
        self.path = Layout(root).threads / f"{actor_id}.jsonl"
        self.lock = FileLock(str(Layout(root).lock(f"thread-{actor_id}")), timeout=10)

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
    """Send every pending message as one inbox file in the host-owned outbox. Call while the agent
    is idle, or any time for a live session. Execution credentials are removed from the whole
    message first."""
    messages = thread.pending()
    if not messages:
        return False
    seqs = [m["seq"] for m in messages]
    relative = f"inbox/{seqs[0]:05}.md"
    path = outbox / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text(path, redact(compose(messages, footer)))
    thread.mark(seqs, relative, "sending")
    had_session = bool(actor.get("session"))
    try:
        if had_session or not await client.start(f"Read the host message in {client.agent_path(path)} and act on it."):
            await client.send(path)  # an existing (or recovered) session still needs this message
    except RuntimeError:
        # The CLI reported a definite failure: nothing reached the session, so queue it again.
        thread.mark(seqs, relative, "failed")
        raise
    except BaseException:
        if not had_session and not actor.get("session"):
            # A launch cut short: the next delivery finds the session by its launch label and sends
            # the messages there, or launches it then. A brief is better twice than never.
            thread.mark(seqs, relative, "failed")
        raise
    thread.mark(seqs, relative, "sent")
    actor["started_at"] = time.time()
    actor["turn"] = {"sent_at": time.time(), "seen_running": False}
    return True


def log_name(actor_id: str) -> str:
    """The gateway log of a producer session's own model calls."""
    return f"{actor_id}-producer"


def failed_call(root: Path, actor_id: str) -> dict | None:
    """The agent's last model call, when it failed. Harnesses retry transient failures themselves,
    so an idle agent whose last call failed was stopped by the error, not done with its turn."""
    record = last_jsonl(Layout(root).session_calls / f"{log_name(actor_id)}.jsonl",
                        lambda row: row.get("protocol") not in ("probe", "blocked")
                        and not str(row.get("path", "")).endswith("count_tokens"))  # an optional estimate, not a turn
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
        return None
    if record.get("seq") == actor.get("model_error_seq"):
        return None
    if actor.get("model_errors", 0) >= MODEL_ERROR_RESUMES:
        return "exhausted"
    actor.update(model_errors=actor.get("model_errors", 0) + 1, model_error_seq=record.get("seq"))
    thread.queue("resume", f"Your last turn was cut off because a model call failed ({failure_text(record)}). "
                 "Nothing you did caused it and your work so far is kept: continue where you left off.", actor.get("epoch", 1))
    return "resumed"


def resume_after_error(thread: Thread, actor: dict, turn: int | None, reason: str | None) -> str | None:
    """Queue a request to resume when a turn's process ended without a result (it was killed, or
    its harness failed before calling the model). Each failed turn is answered once; returns
    "resumed", "exhausted" after MODEL_ERROR_RESUMES failures in a row, or None."""
    if turn is None or actor.get("error_turn") == turn:
        return None
    if actor.get("model_errors", 0) >= MODEL_ERROR_RESUMES:
        return "exhausted"
    actor.update(model_errors=actor.get("model_errors", 0) + 1, error_turn=turn)
    thread.queue("resume", "Your last turn was cut off" + (f" ({' '.join(str(reason).split())[:300]})" if reason else "")
                 + ". Nothing you did caused it and your work so far is kept: continue where you left off.", actor.get("epoch", 1))
    return "resumed"


def user_body(text: str) -> str:
    text = text.strip()
    if not text or len(text) > MAX_USER_TEXT:
        raise ValueError(f"message must be 1–{MAX_USER_TEXT} characters")
    return "The desk wrote:\n\n> " + "\n> ".join(text.splitlines())
