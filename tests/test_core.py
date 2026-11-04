"""Shared helpers in core: append-only logs and credential redaction."""
from trajevo.core.config import Config, Endpoint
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


def test_the_analysis_workspace_is_named_after_the_run(tmp_path):
    from trajevo.core.state import Store
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")})
    store = Store.create(tmp_path / "order-audit", config, "Audit orders", None)
    # Paseo lists a session under its directory name, so each run's analysis is recognisable there.
    assert store.analysis_workspace == store.root / "work/order-audit-analysis"
    store.data["actors"]["analysis"] = {"workspace": str(tmp_path / "elsewhere")}
    assert store.analysis_workspace == tmp_path / "elsewhere"  # a started session keeps its directory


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
