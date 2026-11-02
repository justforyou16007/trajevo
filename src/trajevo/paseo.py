"""Thin adapter to the public Paseo CLI; Paseo owns agent sessions."""
from __future__ import annotations

import json
import secrets
import time

from trajevo.config import Config
from trajevo.fsutil import read_json
from trajevo.process import host_env, run
from trajevo.state import Store


class Paseo:
    def __init__(self, store: Store, config: Config, actor_id: str):
        self.store, self.config, self.actor_id = store, config, actor_id
        self.actor = store.data["actors"][actor_id]

    async def __aenter__(self) -> Paseo:
        return self

    async def command(self, action: str, *args: str, json_output: bool = True):
        if self.actor.get("location") == "host":
            from trajevo.host import command
            argv = command(self.config.paseo.command)
            selector = ["--home", self.config.paseo.home] if self.config.paseo.home else []
            env = host_env()
        else:
            argv = ["docker", "exec", "--user", "paseo", self.actor["container"], "paseo"]
            selector, env = [], None
        output = await run([*argv, action, *selector, *(["--json"] if json_output else []), *args], env=env, timeout=60,
            separate_stderr=True, log=self.store.root / "private" / f"{self.actor_id}-cli.log")
        return json.loads(output) if json_output else output

    async def start(self, prompt: str, *, new_session: bool = False) -> str:
        if self.actor.get("pending_start"):
            matches = await self.command("ls", "--all", "--label", f"launch={self.actor['pending_start']}")
            if len(matches) != 1:
                raise RuntimeError("Paseo launch outcome is uncertain; inspect the launch label before creating another paid session")
            self.actor["session"] = matches[0]["id"]
            self.actor.pop("pending_start")
            self.store.save()
            return self.actor["session"]
        if self.actor.get("session") and not new_session:
            state = await self.poll()
            if state["state"]["status"] == "running" or self.actor.get("pending_send"):
                self.actor.pop("pending_send", None)
                self.store.save()
                return self.actor["session"]
            self.actor["pending_send"] = True
            self.store.save()
            await self.command("send", "--no-wait", self.actor["session"], "--", prompt)
            self.actor.pop("pending_send")
        else:
            role = self.config.role(self.actor["role"])
            provider = "claude" if role.harness == "claude-code" else "codex"
            args = ["-d", "--provider", provider, "--model", role.model, "--mode",
                self.config.paseo.mode or ("bypassPermissions" if provider == "claude" else "full-access"),
                "--cwd", self.actor["workspace"] if self.actor.get("location") == "host" else "/workspace",
                "--title", f"TrajEvo {self.actor_id}", "--label", f"run={self.store.data['id']}",
                "--label", f"role={self.actor['role']}"]
            self.actor["pending_start"] = secrets.token_hex(12)
            args.extend(["--label", f"launch={self.actor['pending_start']}"])
            if role.options.get("thinking"):
                args.extend(["--thinking", str(role.options["thinking"])])
            if self.actor.get("location") == "host":
                session_env = read_json(self.store.root / "private" / f"{self.actor_id}-env.json")
                for name, value in session_env.items():
                    args.extend(["--env", f"{name}={value}"])
            self.store.save()
            result = await self.command("run", *args, "--", prompt)
            self.actor["session"] = result["agentId"]
            self.actor.pop("pending_start")
        self.actor["started_at"] = time.time()
        self.store.save()
        return self.actor["session"]

    async def poll(self) -> dict:
        item = await self.command("inspect", self.actor["session"])
        return {"state": {"status": item["Status"], "pendingPermissions": item.get("PendingPermissions", []),
                          "lastError": item.get("LastError")}}

    async def logs(self):
        return await self.command("logs", self.actor["session"], "--tail", "100", json_output=False)

    async def stop(self) -> None:
        if self.actor.get("pending_start"):
            matches = await self.command("ls", "--all", "--label", f"launch={self.actor['pending_start']}")
            if len(matches) > 1:
                raise RuntimeError("multiple agents have this launch label; inspect before stopping")
            if matches:
                self.actor["session"] = matches[0]["id"]
                self.actor.pop("pending_start")
                self.store.save()
        if self.actor.get("session"):
            state = await self.poll()
            if state["state"]["status"] == "running":
                await self.command("stop", self.actor["session"])

    async def __aexit__(self, *_args) -> None:
        pass
