"""A minimal MCP client over stdio: initialize, tools/list and tools/call. Standard library only,
because it runs inside environment and author containers."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import threading

PROTOCOL = "2025-06-18"
TIMEOUT_S = 120


class ServerError(RuntimeError):
    """The server is broken; a tool's own failure is a result, not this."""


class StdioServer:
    def __init__(self, name: str, command: list[str], cwd: str, env: dict[str, str], base: dict[str, str] | None = None):
        self.name, self.ident = name, 0
        process = subprocess.Popen(command, cwd=cwd, env={**(os.environ if base is None else base), **env},
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1)
        assert process.stdin is not None and process.stdout is not None
        self.process, self.stdin, self.stdout = process, process.stdin, process.stdout
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                    "clientInfo": {"name": "trajevo-harness", "version": "1"}})
        self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self) -> None:
        for line in self.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def _write(self, message: dict) -> None:
        try:
            self.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            self.stdin.flush()
        except OSError as exc:
            raise ServerError(f"{self.name}: server closed its input: {exc}") from exc

    def request(self, method: str, params: dict) -> dict:
        self.ident += 1
        self._write({"jsonrpc": "2.0", "id": self.ident, "method": method, "params": params})
        while True:
            try:
                line = self.lines.get(timeout=TIMEOUT_S)
            except queue.Empty:
                raise ServerError(f"{self.name}: no answer to {method} in {TIMEOUT_S}s") from None
            if line is None:
                raise ServerError(f"{self.name}: server exited during {method}")
            try:
                message = json.loads(line)
            except ValueError:
                continue  # a server may print noise; only JSON-RPC answers count
            if not isinstance(message, dict) or message.get("id") != self.ident:
                continue
            if "error" in message:
                raise ServerError(f"{self.name}: {method}: {message['error']}")
            return message.get("result") or {}

    def tools(self) -> list[dict]:
        return self.request("tools/list", {}).get("tools") or []

    def call(self, tool: str, arguments: dict) -> tuple[str, bool]:
        """The tool's text and whether it reported an error."""
        result = self.request("tools/call", {"name": tool, "arguments": arguments})
        parts = [item.get("text", "") for item in result.get("content") or [] if isinstance(item, dict)]
        return "\n".join(parts), bool(result.get("isError"))

    def close(self) -> None:
        try:
            self.stdin.close()
            self.process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            self.process.kill()
