"""A stand-in for `claude -p --input-format stream-json --output-format stream-json`: answers every
user message on stdin with a turn's events, until stdin closes.

FAKE_MODE: ok (default) | error (each result has is_error) | crash (exits after the first message,
without a result) | sleep (each answer takes 30s). Each message received is appended to
$FAKE_ARGV_LOG as {"argv": ..., "message": ...}."""
import json
import os
import sys
import time

argv = sys.argv[1:]
session = argv[argv.index("--session-id") + 1] if "--session-id" in argv else argv[argv.index("--resume") + 1]
mode = os.environ.get("FAKE_MODE", "ok")


def emit(event):
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


emit({"type": "system", "subtype": "init", "session_id": session})
for line in sys.stdin:
    message = json.loads(line)["message"]["content"]
    with open(os.environ["FAKE_ARGV_LOG"], "a", encoding="utf-8") as log:
        log.write(json.dumps({"argv": argv, "message": message}) + "\n")
    if mode == "sleep":
        time.sleep(30)
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": f"working on: {message}"},
                                                        {"type": "tool_use", "name": "Write", "input": {"file_path": "x.txt"}}]}})
    emit({"type": "user", "message": {"content": [{"type": "tool_result", "content": "written", "is_error": False}]}})
    if mode == "crash":
        sys.exit(1)
    emit({"type": "result", "subtype": "success", "is_error": mode == "error", "session_id": session,
          "result": "API Error: 529 overloaded" if mode == "error" else "done"})
