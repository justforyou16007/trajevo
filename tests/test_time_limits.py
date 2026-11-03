from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from trajevo.core.config import Config, ConfigError, Endpoint
from trajevo.core.fsutil import write_json
from trajevo.production.prepare import prepare
from trajevo.core.process import run
from trajevo.core.state import Store


def configuration():
    return Config(endpoints={"main": Endpoint(upstream="https://example.invalid")})


def test_time_limits_are_optional_and_can_change_when_resuming(tmp_path):
    config = configuration()
    assert config.paseo.timeout_s is config.harbor.timeout_s is config.budget.seconds is None
    limited = config.model_copy(deep=True)
    limited.paseo.timeout_s, limited.harbor.timeout_s, limited.budget.seconds = 1800, 900, 7200
    store = Store.create(tmp_path / "run", limited, "Create tasks", 1)
    store.check_config(config)
    config.roles["solver"] = config.role("solver").model_copy(update={"model": "another-model"})
    with pytest.raises(ConfigError, match="configuration changed"):
        store.check_config(config)


@pytest.mark.parametrize("limit,stop_requested", [(None, False), (1, False), (None, True)])
async def test_analysis_waits_without_a_deadline_but_honors_limits_and_stop(tmp_path, monkeypatch, limit, stop_requested):
    config = configuration()
    config.paseo.timeout_s = limit
    store = Store.create(tmp_path / "run", config, "Create original scenarios", 1)
    work = store.root / "work/analysis"
    work.mkdir(parents=True)
    clock, polls, stops = [0], [], []

    async def sleep(_):
        clock[0] += 3600

    class Client:
        def __init__(self, *args): pass
        def agent_path(self, path): return str(path)
        async def start(self, prompt):
            store.data["actors"]["analysis"]["session"] = "analysis-session"
            write_json(work / "prepared.json", {"scenes": [{"id": "s1", "title": "Orders", "prompt": "Audit orders"}],
                "references": {"status": "not_applicable", "reason": "Original business request"}})
            (work / "feedback.md").write_text("Original order auditing scenarios")
            if stop_requested:
                (store.root / "private").mkdir(exist_ok=True)
                (store.root / "private/stop").touch()
            return True  # launched with this prompt
        async def poll(self):
            polls.append(clock[0])
            return {"status": "running" if len(polls) == 1 else "idle", "pending_permissions": [], "last_error": None}
        async def stop(self): stops.append(True)

    async def analysis(*args): pass
    monkeypatch.setattr("trajevo.production.prepare.Paseo", Client)
    monkeypatch.setattr("trajevo.production.prepare.time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr("trajevo.production.prepare.asyncio.sleep", sleep)
    if stop_requested:
        assert not await prepare(store, config, SimpleNamespace(analysis=analysis))
        assert store.data["status"] == "stopped" and polls == []
    elif limit is None:
        assert await prepare(store, config, SimpleNamespace(analysis=analysis))
        assert polls == [3600, 7200] and store.data["status"] == "prepared"
    else:
        with pytest.raises(TimeoutError, match="time budget"):
            await prepare(store, config, SimpleNamespace(analysis=analysis))
        assert polls == []
    assert stops == [True]


async def test_subprocess_supports_unlimited_wait_and_explicit_timeout():
    assert (await run([sys.executable, "-c", "print('finished')"], timeout=None)).strip() == "finished"
    with pytest.raises(TimeoutError):
        await run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.1)
