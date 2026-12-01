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
    write_json(tmp_path / "private/gateway/gateway.json", {"endpoints": {"main": {"api_key": "gateway-upstream"}, "none": {}}})
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid", api_key="upstream-key")})
    assert run_secrets(tmp_path) == {"gateway-token", "issued-key", "gateway-upstream"}
    assert "upstream-key" in run_secrets(tmp_path, config)
    assert redact(tmp_path, "gateway-token and upstream-key", config) == "[redacted] and [redacted]"
    assert scrub("abc-long abc", {"abc", "abc-long"}) == "[redacted] [redacted]"  # the longer one first


def test_issued_keys_are_found_in_one_pass_wherever_they_stand():
    """The gateway's keys (64 hex digits, thousands of them) are looked up run by run of hex
    digits: one inside a longer run, at its start, its end or its middle, is found all the same."""
    from trajevo.core.secrets import credentials
    keys = {f"{n:064x}" for n in range(1, 3000)}
    key = f"{1234:064x}"
    found = credentials(keys | {"sk-upstream"})
    assert found.found(f"token {key}.") and found.found(f"abc{key}") and found.found(f"{key}def0") and found.found(f"ab{key}cd")
    assert found.found("the sk-upstream key") and not found.found("a sha " + "f" * 64) and not found.found(key[:63])
    assert found.found_bytes(f"x={key}\n".encode()) and not found.found_bytes(b"nothing here")
    assert found.scrub(f"a {key} b ab{key}cd sk-upstream") == "a [redacted] b ab[redacted]cd [redacted]"
    assert found.scrub("f" * 64) == "f" * 64
    first, second = "a" * 63 + "b", "b" + "c" * 63  # two keys sharing a digit: neither shows
    both = credentials({first, second})
    assert both.scrub("x" + first + second[1:] + "y") == "x[redacted]y"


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
