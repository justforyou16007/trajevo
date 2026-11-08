"""Shared helpers in core: append-only logs and credential redaction."""
from trajevo.core.config import Config, Endpoint, recorded_config
from trajevo.core.fsutil import append_jsonl, read_jsonl, write_json
from trajevo.core.secrets import redact, run_secrets, scrub


def test_logs_survive_a_torn_line_and_skip_it(tmp_path):
    log = tmp_path / "logs/events.jsonl"
    assert read_jsonl(log) == []
    append_jsonl(log, [{"seq": 1}])
    with log.open("ab") as fh:
        fh.write(b'{"seq": 2, "te')  # interrupted append
    append_jsonl(log, [{"seq": 3}, {"seq": 4}])
    assert [row["seq"] for row in read_jsonl(log)] == [1, 3, 4]


def test_run_secrets_cover_every_credential_a_run_holds(tmp_path):
    write_json(tmp_path / "private/access.json", {"solver": "gateway-token"})
    write_json(tmp_path / "private/issued.json", {"solver/job": "issued-key"})
    write_json(tmp_path / "private/s1-connection.json", {"url": "u", "password": "paseo-password"})
    write_json(tmp_path / "private/gateway-config/gateway.json", {"endpoints": {"main": {"api_key": "gateway-upstream"}, "none": {}}})
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid", api_key="upstream-key")})
    assert run_secrets(tmp_path) == {"gateway-token", "issued-key", "paseo-password", "gateway-upstream"}
    assert "upstream-key" in run_secrets(tmp_path, config)
    assert redact(tmp_path, "gateway-token and upstream-key", config) == "[redacted] and [redacted]"
    assert scrub("abc-long abc", {"abc", "abc-long"}) == "[redacted] [redacted]"  # the longer one first


def test_the_last_log_row_is_found_from_the_end(tmp_path):
    from trajevo.core.fsutil import last_jsonl
    log = tmp_path / "records.jsonl"
    assert last_jsonl(log) is None
    append_jsonl(log, [{"seq": n, "kind": "probe" if n == 3 else "call", "body": "x" * 100_000} for n in range(4)])
    with log.open("ab") as fh:
        fh.write(b'{"seq": 4, "bo')  # interrupted append
    assert last_jsonl(log)["seq"] == 3
    assert last_jsonl(log, lambda row: row["kind"] == "call")["seq"] == 2
    assert last_jsonl(log, lambda row: False) is None


def test_recorded_config_drops_fields_this_version_does_not_know():
    data = Config(endpoints={"main": Endpoint(upstream="https://x.example")}).public()
    data["paseo"]["timeout_s"] = None
    data["paseo"]["max_authors"] = 6
    data["planning"] = {"max_small_per_direction": 8}
    data["roles"] = {"producer": {"harness": "claude-code", "image": "old"}}
    config = recorded_config(data)
    assert config.sessions.poll_s == 3 and config.role("producer").harness == "claude-code"
