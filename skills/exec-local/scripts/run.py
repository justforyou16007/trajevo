"""Example execution side: run one TrajEvo handoff with claude-code (or a claude-compatible CLI)
on this machine, behind the recording gateway, with the simulated user for multi-turn tasks.

    python run.py --config exec.yaml [--harness default] [--model M] [--run-id ID] HANDOFF OUT

Fills OUT with gateway.jsonl, workspace/ and result.json (the TrajEvo executor contract).
A Dockerfile in the handoff is not built here (this example runs on the host); a container- or
cluster-based execution side builds it and copies workspace/ to <prefix>/<workdir_name>/.
Needs the ``trajevo`` package and PyYAML.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import secrets
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml
from aiohttp import ClientError, ClientSession, ClientTimeout
from pydantic import BaseModel, ConfigDict, Field

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gateway import DEFAULT_ALLOWED_PATHS, EndpointConfig, Gateway, wait_drained  # noqa: E402

from trajevo.agent import minimal_env, render_template, run_process  # noqa: E402
from trajevo.config import CliTemplate  # noqa: E402
from trajevo.fsutil import copy_tree, remove_tree, safe_relative, write_json  # noqa: E402

PLACEHOLDER_TOKEN = "trajevo-placeholder"  # the gateway swaps in the real credential
QUIET_ENV = {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1",
             "DISABLE_ERROR_REPORTING": "1"}
SIM_CONTRACT = Path(__file__).resolve().parent.parent / "sim_contract.md"


class _Cfg(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class HarnessConfig(_Cfg):
    argv: list[str] = Field(min_length=1)  # first turn; {settings} {mcp_config} {cwd} {config_dir}
    resume_argv: list[str] = Field(min_length=1)  # later turns; also {session_id}
    endpoint: str
    model: str | None = None  # default model (TrajEvo passes --model)
    settings: dict = Field(default_factory=dict)  # merged into settings.json (permissions, hooks …)
    timeout_s: float = Field(default=1800, gt=0)  # the whole dialogue
    config_dir_env: str = "CLAUDE_CONFIG_DIR"
    home_env_vars: list[str] = Field(default_factory=lambda: ["HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"])
    env_passthrough: list[str] = Field(default_factory=list)


class SimConfig(_Cfg):
    endpoint: str
    model: str | None = None  # default: the same model as the harness
    done_marker: str = "[DONE]"
    timeout_s: float = Field(default=300, gt=0)


class ExecConfig(_Cfg):
    endpoints: dict[str, EndpointConfig] = Field(min_length=1)
    allowed_paths: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_PATHS))
    harnesses: dict[str, HarnessConfig] = Field(min_length=1)
    sim: SimConfig | None = None
    scratch_root: Path = Field(default_factory=lambda: Path(tempfile.gettempdir()) / "trajevo-exec")
    scratch_check: bool = True  # refuse a scratch_root below CLAUDE.md / a git repo (claude reads them upwards)
    pin_model: bool = True  # serve every call of the harness endpoint with the run's model (sub-agents too)


class ExecError(RuntimeError):
    pass


_PROJECT_MEMORY = ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md", ".git")


def scratch_problems(root: Path) -> list[str]:
    """claude-code reads CLAUDE.md (and git context) from its cwd upwards: anything above the
    agent's working directory would end up in its context and in the training data."""
    path = root.resolve()
    return [f"scratch_root is below {d / name}; move it outside any git repo / CLAUDE.md tree"
            for d in (path, *path.parents) for name in _PROJECT_MEMORY if (d / name).exists()]


# --- handoff ------------------------------------------------------------------------------------


def load_handoff(root: Path) -> dict[str, Any]:
    """handoff.json, with every listed file checked against its sha256."""
    manifest = json.loads((root / "handoff.json").read_text(encoding="utf-8"))
    for name, digest in manifest["files"].items():
        path = root / safe_relative(name)
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ExecError(f"handoff file {name} is missing or does not match handoff.json")
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$", str(manifest.get("workdir_name", ""))):
        raise ExecError("handoff.json has no valid workdir_name")
    return manifest


def mcp_config(servers: dict[str, Any], mcp_dir: Path, workdir: Path) -> dict[str, Any]:
    """The MCP servers with {mcp_dir} / {workdir} resolved, in --mcp-config shape."""
    values = {"mcp_dir": str(mcp_dir.resolve()), "workdir": str(workdir.resolve())}

    def fill(value: Any) -> Any:
        if isinstance(value, str):
            return re.sub(r"\{(mcp_dir|workdir)\}", lambda m: values[m.group(1)], value)
        if isinstance(value, list):
            return [fill(v) for v in value]
        if isinstance(value, dict):
            return {k: fill(v) for k, v in value.items()}
        return value

    return {"mcpServers": fill(servers)}


def parse_cli_result(stdout_path: Path) -> dict[str, Any]:
    """claude ``-p --output-format json`` prints one result object; take the last JSON dict."""
    text = stdout_path.read_text(encoding="utf-8", errors="replace").strip() if stdout_path.exists() else ""
    for chunk in [text, *reversed(text.splitlines())]:
        try:
            data = json.loads(chunk)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return {}


# --- simulated user ------------------------------------------------------------------------------


def render_dialogue(turns: list[tuple[str, str]]) -> str:
    return "\n\n".join(f"### {role}\n{text}" for role, text in turns)


async def sim_reply(base: str, sim: SimConfig, model: str, system: str, turns: list[tuple[str, str]]) -> str:
    body = {"model": model, "stream": False,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": render_dialogue(turns) + "\n\n（请只输出用户的下一句话）"}]}
    url = f"{base}/{sim.endpoint}/v1/chat/completions"
    try:
        async with ClientSession(timeout=ClientTimeout(total=sim.timeout_s)) as session:
            async with session.post(url, json=body, headers={"Authorization": f"Bearer {PLACEHOLDER_TOKEN}"}) as resp:
                text = await resp.text()
                if resp.status != 200:
                    raise ExecError(f"sim call failed: HTTP {resp.status}: {text[:300]}")
    except (ClientError, asyncio.TimeoutError) as exc:
        raise ExecError(f"sim call failed: {type(exc).__name__}: {exc}") from exc
    try:
        return (json.loads(text)["choices"][0]["message"]["content"] or "").strip()
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise ExecError(f"unexpected sim response: {text[:300]}") from exc


# --- one attempt ------------------------------------------------------------------------------------


class Attempt:
    def __init__(self, cfg: ExecConfig, harness_name: str, model: str | None, handoff: Path, out: Path,
                 run_id: str) -> None:
        if harness_name not in cfg.harnesses:
            raise ExecError(f"unknown harness {harness_name!r}; configured: {sorted(cfg.harnesses)}")
        self.cfg, self.name, self.harness = cfg, harness_name, cfg.harnesses[harness_name]
        self.model: str = model or self.harness.model or ""
        if not self.model:
            raise ExecError("no model: pass --model or set harnesses.<name>.model")
        self.handoff, self.out, self.run_id = handoff, out, run_id
        cfg.scratch_root.mkdir(parents=True, exist_ok=True)
        # nothing in these paths names the task: the agent sees its working directory
        self.scratch = Path(tempfile.mkdtemp(dir=cfg.scratch_root))
        self.prefix = self.scratch / "w"
        self.config_dir, self.mcp_dir = self.scratch / "config", self.scratch / "mcp"
        # the log holds the simulator's prompts (user_sim.md): never next to the agent's dirs
        self.logs = Path(tempfile.mkdtemp(prefix="trajevo-gw-"))
        endpoints = dict(cfg.endpoints)
        if cfg.pin_model and self.harness.endpoint in endpoints:
            endpoint = endpoints[self.harness.endpoint]
            endpoints[self.harness.endpoint] = endpoint.model_copy(update={"model": endpoint.model or self.model})
        self.gateway = Gateway(endpoints, self.logs, allowed_paths=cfg.allowed_paths)
        self.manifest: dict[str, Any] = {}
        self.instruction = self.user_sim = ""

    @property
    def cwd(self) -> Path:
        return self.prefix / str(self.manifest.get("workdir_name", "work"))

    def _prepare(self, base: str) -> dict[str, str]:
        problems = scratch_problems(self.cfg.scratch_root) if self.cfg.scratch_check else []
        if problems:
            raise ExecError(problems[0])
        self.manifest = load_handoff(self.handoff)
        kinds = {c["kind"] for c in self.manifest["components"]}
        # read what only the harness / simulator may see; never written next to the agent
        self.instruction = (self.handoff / "instruction.md").read_text(encoding="utf-8-sig")
        if "user_sim" in kinds:
            self.user_sim = (self.handoff / "user_sim.md").read_text(encoding="utf-8-sig")
        copy_tree(self.handoff / "workspace", self.cwd)
        for sub in ("home", "tmp"):
            (self.scratch / sub).mkdir()
        settings = json.loads(json.dumps(self.harness.settings))
        settings["model"] = self.model
        settings["env"] = {**QUIET_ENV, **(settings.get("env") or {}),
                           "ANTHROPIC_BASE_URL": f"{base}/{self.harness.endpoint}",
                           "ANTHROPIC_AUTH_TOKEN": PLACEHOLDER_TOKEN, "ANTHROPIC_MODEL": self.model}
        write_json(self.config_dir / "settings.json", settings)
        for component in self.manifest["components"]:
            if component["kind"] == "skill":
                copy_tree(self.handoff / "skills" / component["name"], self.config_dir / "skills" / component["name"])
        servers = {c["name"]: c["launch"] for c in self.manifest["components"] if c["kind"] == "mcp"}
        if servers:
            copy_tree(self.handoff / "mcp", self.mcp_dir)
        write_json(self.scratch / "mcp.json", mcp_config(servers, self.mcp_dir, self.cwd))
        return {"settings": str(self.config_dir / "settings.json"), "mcp_config": str(self.scratch / "mcp.json"),
                "cwd": str(self.cwd), "config_dir": str(self.config_dir), "python": sys.executable,
                "model": self.model}

    def _env(self) -> dict[str, str]:
        """The harness reads the gateway URL from settings.json; the process environment does
        not carry it, so programs the agent writes do not inherit it."""
        h = self.harness
        env = minimal_env(h.env_passthrough)
        env.update({name: str(self.scratch / "home") for name in h.home_env_vars})
        env.update({name: str(self.scratch / "tmp") for name in ("TEMP", "TMP", "TMPDIR")})
        env[h.config_dir_env] = str(self.config_dir)
        return env

    async def _turn(self, n: int, prompt: str, variables: dict[str, str], env: dict[str, str],
                    budget: float) -> tuple[dict[str, Any], bool]:
        argv = self.harness.argv if n == 1 else self.harness.resume_argv
        invocation = render_template(CliTemplate(argv=argv), variables, prompt)
        result = await run_process(invocation, self.cwd, budget, self.out / "harness" / f"turn-{n}.stdout.json",
                                   self.out / "harness" / f"turn-{n}.stderr.log", env)
        if result.timed_out:
            return {}, True
        cli = parse_cli_result(result.stdout_path)
        if result.returncode != 0 or not cli or cli.get("is_error"):
            raise ExecError(f"turn {n}: the harness failed (exit {result.returncode}): {str(cli.get('result'))[:300]}")
        return cli, False

    async def _dialogue(self, sim_base: str, variables: dict[str, str], env: dict[str, str]) -> dict[str, Any]:
        multi = self.manifest.get("mode") == "multi"
        max_turns = int(self.manifest.get("max_turns") or 1) if multi else 1
        if multi and self.cfg.sim is None:
            raise ExecError("a multi-turn task needs the sim section in the exec config")
        system = ""
        if multi:
            assert self.cfg.sim is not None
            contract = SIM_CONTRACT.read_text(encoding="utf-8").replace("{done_marker}", self.cfg.sim.done_marker)
            system = f"{contract}\n\n---\n\n{self.user_sim}"
        prompt = self.instruction
        deadline = time.monotonic() + self.harness.timeout_s
        turns: list[tuple[str, str]] = []
        n, done = 0, not multi
        while True:
            n += 1
            budget = deadline - time.monotonic()
            if budget <= 0:
                return {"status": "timeout", "turns": n - 1, "done": False}
            cli, timed_out = await self._turn(n, prompt, variables, env, budget)
            if timed_out:
                return {"status": "timeout", "turns": n, "done": False}
            variables = {**variables, "session_id": str(cli.get("session_id") or "")}
            turns += [("user", prompt), ("assistant", str(cli.get("result") or ""))]
            if not multi:
                break
            assert self.cfg.sim is not None
            reply = await sim_reply(sim_base, self.cfg.sim, self.cfg.sim.model or self.model, system, turns)
            if self.cfg.sim.done_marker in reply:
                done = True
                break
            if n >= max_turns or not reply:
                break
            prompt = reply  # sent verbatim: TrajEvo checks every user turn against the simulator's replies
        return {"status": "ok", "turns": n, "done": done}

    async def run(self) -> dict[str, Any]:
        result: dict[str, Any] = {"status": "error", "agent": self.name, "turns": 0, "done": False}
        await self.gateway.start("127.0.0.1", 0)
        base = f"http://127.0.0.1:{self.gateway.port}/r/{self.run_id}"
        try:
            variables = {**self._prepare(f"{base}/agent"), "session_id": ""}
            result["workdir"] = str(self.cwd)
            result.update(await self._dialogue(f"{base}/sim", variables, self._env()))
        except Exception as exc:  # noqa: BLE001 - any failure of the run is reported, never a crash
            result["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            await wait_drained(f"http://127.0.0.1:{self.gateway.port}", self.run_id)
            await self.gateway.stop()
            log = self.gateway.log_path(self.run_id)
            if log.exists():
                shutil.copyfile(log, self.out / "gateway.jsonl")
            if self.cwd.is_dir():
                copy_tree(self.cwd, self.out / "workspace")
            write_json(self.out / "result.json", result)
            remove_tree(self.scratch)
            remove_tree(self.logs)
        return result


def load_exec_config(path: Path) -> ExecConfig:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if "scratch_root" in data:
        root = Path(str(data["scratch_root"])).expanduser()
        data["scratch_root"] = root if root.is_absolute() else (path.parent / root).resolve()
    return ExecConfig.model_validate(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TrajEvo example execution side")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--harness", default="default")
    parser.add_argument("--model")
    parser.add_argument("--run-id")
    parser.add_argument("handoff", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args(argv)
    cfg = load_exec_config(args.config)
    run_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", args.run_id or "run").strip("-.")[:80] or "run"
    run_id = f"{run_id}-{secrets.token_hex(4)}"
    args.out.mkdir(parents=True, exist_ok=True)
    result = asyncio.run(Attempt(cfg, args.harness, args.model, args.handoff, args.out, run_id).run())
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
