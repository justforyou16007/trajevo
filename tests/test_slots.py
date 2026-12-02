"""The queue every evaluation waits in: places, not a line, shared across a run's processes."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time

from trajevo.core.slots import busy, queued, slot


async def test_only_as_many_run_as_there_are_places(tmp_path):
    limit = 2
    running, peak = 0, 0

    async def job(name: str):
        nonlocal running, peak
        async with slot(tmp_path, "harbor", lambda: limit, what=name, label="docker"):
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.1)
            running -= 1

    await asyncio.gather(*(job(f"job-{i}") for i in range(6)))
    assert peak == limit
    assert busy(tmp_path, "harbor", limit) == 0  # all given back


async def test_one_queue_holds_both_kinds_of_environment(tmp_path):
    """What they compete for is the same machines. Two limits, one per kind, would each be
    satisfied while together asking for twice what there is."""
    limit = 2
    seen: list[dict] = []

    async def job(name: str, kind: str):
        async with slot(tmp_path, "harbor", lambda: limit, what=name, label=kind):
            seen.append(queued(tmp_path, "harbor", limit))
            await asyncio.sleep(0.05)

    await asyncio.gather(job("a", "docker"), job("b", "provider"),
                         job("c", "docker"), job("d", "provider"))
    assert max(item["running"] for item in seen) == limit
    full = [item for item in seen if item["running"] == limit]
    assert any(set(item["labels"]) == {"docker", "provider"} for item in full), \
        "both kinds take places from the same limit"


async def test_a_place_is_left_when_a_job_ends_not_when_its_turn_comes(monkeypatch, tmp_path):
    """A reference run takes seconds where a solver attempt takes hours, so the queue is a set of
    places and a job waits for any of them, not for the one in front."""
    monkeypatch.setattr("trajevo.core.slots.WAIT_S", 0.02)
    order: list[str] = []

    async def job(name: str, seconds: float):
        async with slot(tmp_path, "harbor", lambda: 2, what=name, label="docker"):
            await asyncio.sleep(seconds)
            order.append(name)

    # Two places: `slow` and `quick` start, `third` waits for whichever frees one first.
    await asyncio.gather(job("slow", 0.4), job("quick", 0.05), job("third", 0.05))
    assert order == ["quick", "third", "slow"]  # third took the place quick left, before slow ended


async def test_a_bigger_limit_reaches_what_is_already_waiting(monkeypatch, tmp_path):
    """`trajevo load` applies to the queue as it is, not only to what joins later."""
    monkeypatch.setattr("trajevo.core.slots.WAIT_S", 0.02)
    limit = 1
    started = asyncio.Event()
    second = asyncio.Event()

    async def first():
        async with slot(tmp_path, "harbor", lambda: limit, what="first", label="docker"):
            started.set()
            await asyncio.wait_for(second.wait(), 5)

    async def waiting():
        async with slot(tmp_path, "harbor", lambda: limit, what="second", label="provider"):
            second.set()

    task = asyncio.create_task(first())
    await asyncio.wait_for(started.wait(), 5)
    queued_task = asyncio.create_task(waiting())
    await asyncio.sleep(0.05)
    assert not second.is_set()  # no room yet
    limit = 2
    await asyncio.wait_for(asyncio.gather(task, queued_task), 10)


async def test_a_report_says_what_is_in_the_queue(tmp_path):
    async with slot(tmp_path, "harbor", lambda: 3, what="rev-1-solver-001", label="provider"):
        state = queued(tmp_path, "harbor", 3)
        assert state == {"running": 1, "limit": 3, "labels": {"provider": 1},
                         "jobs": ["rev-1-solver-001"]}
    assert queued(tmp_path, "harbor", 3)["running"] == 0


async def test_a_note_beside_a_free_place_says_nothing_about_now(tmp_path):
    """What a job did not get to clean up must not read as something running."""
    async with slot(tmp_path, "harbor", lambda: 1, what="gone", label="docker"):
        pass
    (tmp_path / "harbor-0.json").write_text(json.dumps({"job": "gone", "label": "docker"}),
                                            encoding="utf-8")
    assert queued(tmp_path, "harbor", 1) == {"running": 0, "limit": 1, "labels": {}, "jobs": []}


def test_a_place_is_released_when_its_process_dies(tmp_path):
    """Evaluations run in processes of their own, so a queue has to survive one of them being
    killed without anything noticing the death."""
    script = f'''
import asyncio, sys
sys.path.insert(0, {str(tmp_path.parents[0])!r})
sys.path.insert(0, "src")
from trajevo.core.slots import slot
from pathlib import Path

async def main():
    async with slot(Path({str(tmp_path)!r}), "harbor", lambda: 1, what="doomed", label="docker"):
        print("held", flush=True)
        await asyncio.sleep(60)

asyncio.run(main())
'''
    process = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "held"
        assert busy(tmp_path, "harbor", 1) == 1  # held by another process
        process.kill()
        process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
    deadline = time.monotonic() + 10
    while busy(tmp_path, "harbor", 1) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert busy(tmp_path, "harbor", 1) == 0, "the operating system gives the place back"


def test_the_queue_names_the_kind_of_environment_a_job_starts():
    """One limit over both; the label only says which is which in a report."""
    from trajevo.core.config import Config
    from trajevo.evaluation.harbor import Harbor

    def kind(**kernel):
        config = Config.model_validate({"endpoints": {"main": {"upstream": "https://x.invalid"}},
                                        **({"kernel": kernel} if kernel else {})})
        harbor = Harbor.__new__(Harbor)
        harbor.config = config
        return harbor.environment_kind()

    assert kind() == "docker"
    assert kind(sandbox={"url": "https://provider.invalid/api", "image": "cann:8"}) == "provider"
