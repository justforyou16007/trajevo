import asyncio

import pytest

from trajevo.agents.threads import Thread, compose, deliver, observe, user_body


class Client:
    """A Paseo stand-in whose agent is running until told otherwise."""
    def __init__(self, status="idle"):
        self.status, self.sent, self.started, self.stopped = status, [], [], 0
        self.actor = {}
    def agent_path(self, path):
        return str(path)
    async def poll(self):
        return {"status": self.status, "pending_permissions": [], "last_error": None}
    async def start(self, prompt):
        self.started.append(prompt)
        self.actor["session"] = "session"
        return True
    async def send(self, path):
        self.sent.append(path.read_text(encoding="utf-8"))
    async def stop(self):
        self.stopped += 1


def test_thread_queues_merges_and_keeps_only_the_newest_brief(tmp_path):
    thread = Thread(tmp_path, "s1")
    first = thread.queue("brief", "old session brief", 1)
    thread.queue("brief", "new session brief", 2)
    thread.queue("nudge", "task a rejected", 2)
    text = compose(thread.pending(), "## Your notes pack\n\n(no notes yet)")
    assert "new session brief" in text and "old session brief" not in text
    assert text.index("new session brief") < text.index("task a rejected") < text.index("notes pack")
    assert [m["seq"] for m in Thread(tmp_path, "s1").pending()] == [first, first + 1, first + 2]
    with pytest.raises(ValueError):
        thread.queue("shout", "x", 1)


async def test_definite_send_failures_requeue_but_uncertain_ones_are_never_resent(tmp_path):
    workspace = tmp_path / "outbox"
    thread, actor = Thread(tmp_path, "s1"), {"session": "s"}
    thread.queue("nudge", "first", 1)
    class Failing(Client):
        def __init__(self, error):
            super().__init__()
            self.error = error
        async def send(self, path):
            raise self.error
    with pytest.raises(RuntimeError):
        await deliver(thread, Failing(RuntimeError("paseo send failed (1)")), actor, workspace)
    assert [m["body"] for m in thread.pending()] == ["first"]
    with pytest.raises(asyncio.TimeoutError):
        await deliver(thread, Failing(asyncio.TimeoutError()), actor, workspace)
    assert thread.pending() == []  # the session may have received it: never send it twice
    thread.queue("user", user_body("please add a harder variant"), 1)
    client = Client()
    assert await deliver(thread, client, actor, workspace)
    assert len(client.sent) == 1 and "harder variant" in client.sent[0] and "first" not in client.sent[0]
    assert not await deliver(thread, client, actor, workspace)
    assert (workspace / "inbox").is_dir() and actor["turn"]["seen_running"] is False


async def test_first_delivery_starts_the_session_with_a_pointer_to_the_inbox(tmp_path):
    thread, client = Thread(tmp_path, "analysis"), Client()
    client.actor = actor = {}
    thread.queue("brief", "Read request.json", 1)
    assert await deliver(thread, client, actor, tmp_path / "outbox")
    (prompt,) = client.started
    assert prompt.startswith("Read the host message in ") and "inbox" in prompt and actor["session"] == "session"
    assert client.sent == []  # the launch itself carried the message


def test_a_just_messaged_agent_counts_as_running_until_it_starts_or_the_grace_ends(monkeypatch):
    actor = {"turn": {"sent_at": 1000.0, "seen_running": False}}
    monkeypatch.setattr("trajevo.agents.threads.time.time", lambda: 1010.0)
    assert observe(actor, {"status": "idle"}) == "running"
    assert observe(actor, {"status": "running"}) == "running" and actor["turn"]["seen_running"]
    assert observe(actor, {"status": "idle"}) == "idle" and "turn" not in actor
    actor["turn"] = {"sent_at": 1000.0, "seen_running": False}
    monkeypatch.setattr("trajevo.agents.threads.time.time", lambda: 1100.0)
    assert observe(actor, {"status": "idle"}) == "idle"


def test_user_messages_are_bounded():
    with pytest.raises(ValueError):
        user_body("   ")
    with pytest.raises(ValueError):
        user_body("x" * 9000)
    assert user_body("make it harder").startswith("The desk wrote:")


async def test_a_launch_cut_short_is_tried_again_with_its_messages(tmp_path):
    thread = Thread(tmp_path, "s1")
    thread.queue("brief", "Read direction.md", 1)
    class Slow(Client):
        async def start(self, prompt):
            raise asyncio.TimeoutError()
    actor = {}
    with pytest.raises(asyncio.TimeoutError):
        await deliver(thread, Slow(), actor, tmp_path / "outbox")
    assert [m["body"] for m in thread.pending()] == ["Read direction.md"]
    client = Client()
    client.actor = actor
    assert await deliver(thread, client, actor, tmp_path / "outbox") and actor["session"] == "session"
