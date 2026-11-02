"""Persistent official-SDK connection to one isolated Paseo author daemon."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time

from trajevo.config import Config
from trajevo.state import Store
from trajevo.process import hidden_process, host_env


class Paseo:
    def __init__(self, store: Store, config: Config, actor_id: str):
        self.store, self.config, self.actor_id = store, config, actor_id
        self.actor = store.data["actors"][actor_id]
        self.pending: dict[int, asyncio.Future] = {}
        self.counter = 0

    async def __aenter__(self) -> Paseo:
        self.errors = (self.store.root / "private" / f"{self.actor_id}-bridge.log").open("ab")
        env = None
        if self.actor.get("location") == "host":
            from trajevo.host import tools
            from trajevo.fsutil import read_json
            command, client, _ = tools()
            command = [command[0], str(Path(__file__).parent / "resources/paseo.mjs")]
            connection = read_json(self.store.root / "private" / f"{self.actor_id}-connection.json")
            env = host_env({"PASEO_CLIENT_MODULE": client.as_uri(), "PASEO_URL": self.actor["url"].replace("http://", "ws://") + "/ws",
                            "PASEO_PASSWORD": connection["password"]})
        else:
            command = ["docker", "exec", "-i", "--user", "paseo", self.actor["container"], "node", "/opt/trajevo/paseo.mjs"]
        self.process = await asyncio.create_subprocess_exec(*command, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=self.errors, **hidden_process())
        self.reader = asyncio.create_task(self._read())
        return self

    async def _read(self) -> None:
        try:
            async for line in self.process.stdout:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                future = self.pending.pop(item.get("id"), None)
                if future and not future.done():
                    if "error" in item:
                        future.set_exception(RuntimeError(item["error"]))
                    else:
                        future.set_result(item["result"])
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeError("Paseo SDK bridge disconnected"))

    async def call(self, action: str, **values) -> dict:
        self.counter += 1
        request_id = self.counter
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        self.process.stdin.write((json.dumps({"id": request_id, "action": action, **values}) + "\n").encode())
        await self.process.stdin.drain()
        try:
            return await asyncio.wait_for(future, 60)
        finally:
            self.pending.pop(request_id, None)

    async def start(self, prompt: str, *, new_session: bool = False) -> str:
        if self.actor.get("session") and not new_session:
            state = await self.poll()
            if state.get("state", {}).get("status") == "running":
                return self.actor["session"]  # reattach; never purchase a second live turn
            await self.call("send", agent=self.actor["session"], prompt=prompt)
        else:
            role = self.config.role(self.actor["role"])
            provider = "claude" if role.harness == "claude-code" else "codex"
            result = await self.call("create", options={"config": {
                "provider": f"{provider}/{role.model}", "options": {k: v for k, v in role.options.items() if k != "env"},
                "modeId": self.config.paseo.mode or ("bypassPermissions" if provider == "claude" else "full-access"),
            }, "cwd": self.actor["workspace"] if self.actor.get("location") == "host" else "/workspace", "title": f"TrajEvo {self.actor_id}",
                "labels": {"run": self.store.data["id"], "role": self.actor["role"]}, "prompt": prompt})
            self.actor["session"] = result["id"]
        self.actor["started_at"] = time.time()
        self.store.save()
        return self.actor["session"]

    async def poll(self) -> dict:
        return await self.call("poll", agent=self.actor["session"])

    async def stop(self) -> None:
        if self.actor.get("session"):
            state = await self.poll()
            if state.get("state", {}).get("status") == "running":
                await self.call("stop", agent=self.actor["session"])

    async def __aexit__(self, *_args) -> None:
        self.process.stdin.close()
        try:
            await asyncio.wait_for(self.process.wait(), 10)
        except asyncio.TimeoutError:
            self.process.kill()
            await self.process.wait()
        await self.reader
        self.errors.close()
