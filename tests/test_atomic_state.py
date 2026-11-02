import os

import pytest

from trajevo.fsutil import read_json, write_json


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
    monkeypatch.setattr("trajevo.fsutil.os.replace", conflict)
    write_json(destination, {"status": "completed"})
    assert read_json(destination) == {"status": "completed"} and len(calls) == 3
    assert list(tmp_path.iterdir()) == [destination]
