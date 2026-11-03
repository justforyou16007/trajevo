import os

import pytest

from trajevo.core.config import Config, ConfigError, Endpoint
from trajevo.core.fsutil import read_json, write_json
from trajevo.core.state import Store


def test_runs_from_an_earlier_format_are_rejected_without_migration(tmp_path):
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")})
    store = Store.create(tmp_path / "run", config, "Create tasks", 1)
    store.data["schema_version"] = 1
    store.save()
    with pytest.raises(ConfigError, match="unsupported run format"):
        Store(store.root)


@pytest.mark.skipif(os.name != "nt", reason="Windows delete-sharing behavior")
def test_state_replacement_retries_transient_windows_reader_conflicts(tmp_path, monkeypatch):
    destination = tmp_path / "run.json"
    write_json(destination, {"status": "producing"})
    replace = os.replace
    calls = []
    def conflict(source, target):
        calls.append(target)
        assert read_json(destination) == {"status": "producing"}
        if len(calls) < 3:
            raise PermissionError("reader has not released delete sharing")
        replace(source, target)
    monkeypatch.setattr("trajevo.core.fsutil.os.replace", conflict)
    write_json(destination, {"status": "completed"})
    assert read_json(destination) == {"status": "completed"} and len(calls) == 3
    assert list(tmp_path.iterdir()) == [destination]
