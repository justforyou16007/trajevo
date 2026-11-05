from copy import deepcopy

import pytest

from trajevo.agents.deployment import ASSETS, Deployment
from trajevo.core.config import Config, Endpoint
from trajevo.core.state import Store


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("harness", ["claude-code", "codex"])
async def test_audit_skill_is_installed_when_creating_or_resuming_an_author(tmp_path, monkeypatch, existing, harness):
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")},
                    roles={"author": {"harness": harness}})
    store = Store.create(tmp_path / "run", config, "Create order tasks", 1)
    home = store.root / "private/homes/s1"
    personal = home / ".agents/skills/my-business-method/SKILL.md"
    personal.parent.mkdir(parents=True)
    personal.write_text("A method kept by the author", encoding="utf-8")
    legacy = home / ".claude/skills/author-task/SKILL.md"
    if existing:
        legacy.parent.mkdir(parents=True)
        legacy.write_text("Existing author instructions", encoding="utf-8")
        store.data["actors"]["s1"] = {"session": "kept-session", "epoch": 2}
    item = {"State": {"Running": False}, "Image": "sha256:author-image",
            "NetworkSettings": {"Ports": {"6767/tcp": [{"HostPort": "12345"}]}}}
    present, calls = existing, []

    async def owned(self, name):
        return deepcopy(item) if present else None

    async def invoke(argv, **kwargs):
        nonlocal present
        calls.append(argv[:2])
        assert argv[:2] in (["docker", "run"], ["docker", "start"])
        present, item["State"]["Running"] = True, True

    async def ready(self, url):
        assert url == "http://127.0.0.1:12345"

    monkeypatch.setattr(Deployment, "owned", owned)
    monkeypatch.setattr(Deployment, "ready", ready)
    monkeypatch.setattr("trajevo.agents.deployment.run", invoke)
    actor = await Deployment(store, config).author("s1")
    source = (ASSETS / "skills/task-audit/SKILL.md").read_bytes()
    for folder in (".claude/skills", ".agents/skills"):
        assert (home / folder / "task-audit/SKILL.md").read_bytes() == source
    assert personal.read_text(encoding="utf-8") == "A method kept by the author"
    if existing:
        assert actor["session"] == "kept-session" and actor["epoch"] == 2
    # The shipped skills are refreshed on every start, so a continued author reads the current ones.
    assert legacy.read_bytes() == (ASSETS / "skills/author-task/SKILL.md").read_bytes()
    assert calls == [["docker", "start" if existing else "run"]]

    # A second host process starts the retained container with the same session and home.
    actor["session"] = "kept-session"
    store.save()
    item["State"]["Running"] = False
    restored = await Deployment(Store(store.root), config).author("s1")
    assert restored["session"] == "kept-session" and calls[-1] == ["docker", "start"]
    assert personal.read_text(encoding="utf-8") == "A method kept by the author"
    for folder in (".claude/skills", ".agents/skills"):
        assert (home / folder / "task-audit/SKILL.md").read_bytes() == source
