"""Thin adapter to the public Paseo CLI; Paseo owns agent sessions."""
from __future__ import annotations

import json
from pathlib import Path
import secrets

from trajevo.core.config import Config
from trajevo.core.fsutil import read_json
from trajevo.core.process import host_env, run
from trajevo.core.state import Store


class Paseo:
    def __init__(self, store: Store, config: Config, actor_id: str):
        self.store, self.config, self.actor_id = store, config, actor_id
        self.actor = store.data["actors"][actor_id]

    async def command(self, action: str, *args: str, json_output: bool = True):
        if self.actor.get("location") == "host":
            from trajevo.agents.host import command
            argv = command(self.config.paseo.command)
            selector = ["--home", self.config.paseo.home] if self.config.paseo.home else []
            env = host_env()
        else:
            argv = ["docker", "exec", "--user", "paseo", self.actor["container"], "paseo"]
            selector, env = [], None
        output = await run([*argv, action, *selector, *(["--json"] if json_output else []), *args], env=env, timeout=60,
            separate_stderr=True, log=self.store.root / "private" / f"{self.actor_id}-cli.log")
        return json.loads(output) if json_output else output

    async def start(self, prompt: str) -> bool:
        """Create this actor's session once. True when this call launched it with ``prompt``;
        False when an existing session was found, so the prompt still has to be sent."""
        if self.actor.get("pending_start"):
            matches = await self.command("ls", "--all", "--label", f"launch={self.actor['pending_start']}")
            if len(matches) > 1:
                raise RuntimeError("Paseo launch outcome is uncertain; inspect the launch label before creating another paid session")
            self.actor.pop("pending_start")
            if matches:
                self.actor["session"] = matches[0]["id"]
                self.store.save()
                return False
            self.store.save()  # no session carries the label: the earlier launch never started
        if self.actor.get("session"):
            return False
        role = self.config.role(self.actor["role"])
        provider = "claude" if role.harness == "claude-code" else "codex"
        mode = self.config.paseo.mode or ("bypassPermissions" if provider == "claude" else "full-access")
        # A host agent may have its own Paseo workspace (under the desk project); Paseo then runs it in
        # that workspace's directory, which is the agent's workspace.
        place = (["--workspace", self.actor["paseo_workspace"]] if self.actor.get("paseo_workspace") else
                 ["--cwd", self.actor["workspace"] if self.actor.get("location") == "host" else "/workspace"])
        args = ["-d", "--provider", provider, "--model", role.model, "--mode", mode, *place,
            "--title", self.actor.get("title") or f"TrajEvo {self.actor_id}", "--label", f"run={self.store.data['id']}",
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
        self.store.save()
        return True

    def agent_path(self, path: Path) -> str:
        """Where the agent sees a host file of its workspace or outbox."""
        if self.actor.get("location") == "host":
            return str(path)
        from trajevo.agents.deployment import AGENT_OUTBOX
        own = self.store.root / "outbox" / self.actor_id
        if path.is_relative_to(own):
            return f"{AGENT_OUTBOX}/{path.relative_to(own).as_posix()}"
        return "/workspace/" + path.relative_to(Path(self.actor["workspace"])).as_posix()

    async def send(self, path: Path) -> None:
        await self.command("send", "--no-wait", self.actor["session"], "--prompt-file", self.agent_path(path),
                           json_output=False)

    async def poll(self) -> dict:
        item = await self.command("inspect", self.actor["session"])
        return {"status": item["Status"], "pending_permissions": item.get("PendingPermissions", []),
                "last_error": item.get("LastError")}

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
            if state["status"] == "running":
                await self.command("stop", self.actor["session"])
