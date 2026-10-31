"""Example execution side: run one TrajEvo handoff with claude-code (or a claude-compatible CLI)
on this machine, behind the recording gateway, with the simulated user for multi-turn tasks.

    python run.py --config exec.yaml [--harness default] [--model M] [--run-id ID] HANDOFF OUT
    python run.py solve --config exec.yaml --solution DIR HANDOFF OUT

Fills OUT with gateway.jsonl, workspace/ and result.json (the TrajEvo executor contract);
``solve`` runs a task's reference solution instead of an agent (calibration).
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
from pydantic import BaseModel, ConfigDict, Field, model_validator

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gateway import DEFAULT_ALLOWED_PATHS, EndpointConfig, Gateway, wait_drained  # noqa: E402

from trajevo.agent import ProcessResult, minimal_env, render_template, run_process  # noqa: E402
from trajevo.config import CliTemplate  # noqa: E402
from trajevo.fsutil import copy_tree, remove_tree, safe_relative, write_json  # noqa: E402

PLACEHOLDER_TOKEN = "trajevo-placeholder"  # the gateway swaps in the real credential
QUIET_ENV = {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1",
             "DISABLE_ERROR_REPORTING": "1"}
SIM_CONTRACT = Path(__file__).resolve().parent.parent / "sim_contract.md"


class _Cfg(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class HarnessConfig(_Cfg):
    command: list[str] = Field(default_factory=lambda: ['claude'], min_length=1)
    endpoint: str
    model: str | None = None  # default model (TrajEvo passes --model)
    settings: dict = Field(default_factory=dict)  # merged into settings.json (permissions, hooks …)
    timeout_s: float = Field(default=1800, gt=0)  # the whole dialogue
    config_dir_env: str = "CLAUDE_CONFIG_DIR"
    home_env_vars: list[str] = Field(default_factory=lambda: ["HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"])
    env_passthrough: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _adapter(self):
        if Path(self.command[0]).stem.lower() == "codex":
            raise ValueError("native Codex harness adapter is not implemented; installing its CLI is not sufficient")
        return self


class SimConfig(_Cfg):
    endpoint: str
    model: str | None = None  # default: the same model as the harness
    done_marker: str = "[DONE]"
    timeout_s: float = Field(default=300, gt=0)
    # an empty reply (e.g. the upstream's content filter) is not the user ending the dialogue: ask again
    retries: int = Field(default=2, ge=0)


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


def mcp_config(servers: dict[str, Any], mcp_dir: str, workdir: str) -> dict[str, Any]:
    """The MCP servers with {mcp_dir} / {workdir} (absolute paths where the agent runs)
    resolved, in --mcp-config shape."""
    values = {"mcp_dir": mcp_dir, "workdir": workdir}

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
    """The simulated user's next message. Only the done marker ends a dialogue: an empty reply
    is asked for again, and after ``sim.retries`` more tries the attempt fails (a serving problem,
    not something the agent did)."""
    finish = ""
    for k in range(sim.retries + 1):
        if k:
            await asyncio.sleep(2 * k)
        reply, finish = await _sim_call(base, sim, model, system, turns)
        if reply:
            return reply
    raise ExecError(f"the simulated user gave no reply in {sim.retries + 1} tries (finish_reason {finish or 'none'})")


async def _sim_call(base: str, sim: SimConfig, model: str, system: str, turns: list[tuple[str, str]]
                    ) -> tuple[str, str]:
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
        choice = json.loads(text)["choices"][0]
        return (choice["message"]["content"] or "").strip(), str(choice.get("finish_reason") or "")
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise ExecError(f"unexpected sim response: {text[:300]}") from exc


# --- one attempt ------------------------------------------------------------------------------------


def served_model(model: str) -> str:
    """The model name sent upstream: claude-code drops a ``[1M]``-style context suffix."""
    return re.sub(r"\[[^\]]*\]$", "", model).strip()


class Attempt:
    """One attempt on this machine. Subclasses (e.g. exec-docker) replace the agent-side hooks:
    ``agent_gateway_url``, ``setup``, ``invoke``, ``collect`` and ``teardown``."""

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
            endpoints[self.harness.endpoint] = endpoint.model_copy(
                update={"model": endpoint.model or served_model(self.model)})
        self.gateway = Gateway(endpoints, self.logs, allowed_paths=cfg.allowed_paths)
        self.manifest: dict[str, Any] = {}
        self.instruction = self.user_sim = ""

    @property
    def workdir_name(self) -> str:
        return str(self.manifest.get("workdir_name", "work"))

    @property
    def cwd(self) -> Path:
        return self.prefix / self.workdir_name

    # --- shared ----------------------------------------------------------------------------------
    def load(self) -> None:
        self.manifest = load_handoff(self.handoff)
        kinds = {c["kind"] for c in self.manifest["components"]}
        # read what only the harness / simulator may see; never written next to the agent
        self.instruction = (self.handoff / "instruction.md").read_text(encoding="utf-8-sig")
        if "user_sim" in kinds:
            self.user_sim = (self.handoff / "user_sim.md").read_text(encoding="utf-8-sig")

    def settings(self, base: str) -> dict[str, Any]:
        settings = json.loads(json.dumps(self.harness.settings))
        settings["model"] = self.model
        settings["env"] = {**QUIET_ENV, **(settings.get("env") or {}),
                           "ANTHROPIC_BASE_URL": f"{base}/{self.harness.endpoint}",
                           "ANTHROPIC_AUTH_TOKEN": PLACEHOLDER_TOKEN, "ANTHROPIC_MODEL": self.model}
        return settings

    def mcp_servers(self) -> dict[str, Any]:
        return {c["name"]: c["launch"] for c in self.manifest["components"] if c["kind"] == "mcp"}

    def skill_names(self) -> list[str]:
        return [c["name"] for c in self.manifest["components"] if c["kind"] == "skill"]

    # --- agent side (this machine) ------------------------------------------------------------------
    def agent_gateway_url(self) -> str:
        return f"http://127.0.0.1:{self.gateway.port}"

    async def setup(self, base: str) -> dict[str, str]:
        """Put the task where the agent runs; returns the template variables of the harness argv."""
        problems = scratch_problems(self.cfg.scratch_root) if self.cfg.scratch_check else []
        if problems:
            raise ExecError(problems[0])
        copy_tree(self.handoff / "workspace", self.cwd)
        for sub in ("home", "tmp"):
            (self.scratch / sub).mkdir()
        write_json(self.config_dir / "settings.json", self.settings(base))
        for name in self.skill_names():
            copy_tree(self.handoff / "skills" / name, self.config_dir / "skills" / name)
        servers = self.mcp_servers()
        if servers:
            copy_tree(self.handoff / "mcp", self.mcp_dir)
        if servers:
            write_json(self.scratch / "mcp.json", mcp_config(servers, str(self.mcp_dir.resolve()), str(self.cwd.resolve())))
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

    async def invoke(self, argv: list[str], variables: dict[str, str], prompt: str, budget: float,
                     stdout: Path, stderr: Path) -> ProcessResult:
        invocation = render_template(CliTemplate(argv=argv), variables, prompt)
        return await run_process(invocation, self.cwd, budget, stdout, stderr, self._env())

    async def collect(self) -> None:
        if self.cwd.is_dir():
            copy_tree(self.cwd, self.out / "workspace")
        if self.mcp_servers() and self.mcp_dir.is_dir():
            copy_tree(self.mcp_dir, self.out / "mcp_state")  # the MCP servers' final state, for the judge

    async def teardown(self) -> None:
        remove_tree(self.scratch)

    # --- the dialogue ---------------------------------------------------------------------------------
    async def _turn(self, n: int, prompt: str, variables: dict[str, str], budget: float
                    ) -> tuple[dict[str, Any], bool]:
        from trajevo.commands import claude_command
        if n > 1 and not variables.get('session_id'):
            raise ExecError('a resumed turn requires the previous session_id')
        argv = claude_command(self.harness.command, '{settings}',
                              mcp_config='{mcp_config}' if self.mcp_servers() else None,
                              session_id=variables.get('session_id') if n > 1 else None)
        result = await self.invoke(argv, variables, prompt, budget, self.out / "harness" / f"turn-{n}.stdout.json",
                                   self.out / "harness" / f"turn-{n}.stderr.log")
        if result.timed_out:
            return {}, True
        cli = parse_cli_result(result.stdout_path)
        if result.returncode != 0 or not cli or cli.get("is_error"):
            raise ExecError(f"turn {n}: the harness failed (exit {result.returncode}): {str(cli.get('result'))[:300]}")
        return cli, False

    async def _dialogue(self, sim_base: str, variables: dict[str, str]) -> dict[str, Any]:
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
            cli, timed_out = await self._turn(n, prompt, variables, budget)
            if timed_out:
                return {"status": "timeout", "turns": n, "done": False}
            variables = {**variables, "session_id": str(cli.get("session_id") or "")}
            turns += [("user", prompt), ("assistant", str(cli.get("result") or ""))]
            if not multi:
                break
            assert self.cfg.sim is not None
            reply = await sim_reply(sim_base, self.cfg.sim, served_model(self.cfg.sim.model or self.model),
                                    system, turns)
            if self.cfg.sim.done_marker in reply:
                done = True
                break
            if n >= max_turns:
                break
            prompt = reply  # sent verbatim: TrajEvo checks every user turn against the simulator's replies
        return {"status": "ok", "turns": n, "done": done}

    async def run(self) -> dict[str, Any]:
        result: dict[str, Any] = {"status": "error", "agent": self.name, "turns": 0, "done": False}
        await self.gateway.start(getattr(self, "gateway_bind_host", "127.0.0.1"), 0)
        local = f"http://127.0.0.1:{self.gateway.port}"
        try:
            self.load()
            variables = {**await self.setup(f"{self.agent_gateway_url()}/r/{self.run_id}/agent"), "session_id": ""}
            result["workdir"] = variables["cwd"]
            result.update(await self._dialogue(f"{local}/r/{self.run_id}/sim", variables))
        except Exception as exc:  # noqa: BLE001 - any failure of the run is reported, never a crash
            result["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            await wait_drained(local, self.run_id)
            await self.gateway.stop()
            log = self.gateway.log_path(self.run_id)
            if log.exists():
                shutil.copyfile(log, self.out / "gateway.jsonl")
            try:
                await self.collect()
            except Exception as exc:  # noqa: BLE001 - the result must still be written
                result.setdefault("error", f"collecting the workspace failed: {type(exc).__name__}: {exc}")
                result["status"] = "error"
            write_json(self.out / "result.json", result)
            await self.teardown()
            remove_tree(self.logs)
        return result


def load_exec_config(path: Path, model: type[ExecConfig] = ExecConfig) -> ExecConfig:
    from trajevo.config import execution_root
    base = execution_root()
    path = path.expanduser()
    if not path.is_absolute():
        path = base / path
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    def resolve(value: str) -> Path:
        source = Path(value).expanduser()
        return source.resolve() if source.is_absolute() else (base / source).resolve()
    if "scratch_root" in data:
        data["scratch_root"] = resolve(str(data["scratch_root"]))
    if docker := data.get("docker"):
        if "copy_in" in docker:
            docker["copy_in"] = {str(resolve(src)): dst for src, dst in docker["copy_in"].items()}
        if "bases" in docker:
            docker["bases"] = {name: str(resolve(source)) for name, source in docker["bases"].items()}
    return model.model_validate(data)


def parse_args(argv: list[str] | None, description: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--harness", default="default")
    parser.add_argument("--model")
    parser.add_argument("--run-id")
    parser.add_argument("handoff", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    return args


def make_run_id(value: str | None) -> str:
    run_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", value or "run").strip("-.")[:80] or "run"
    return f"{run_id}-{secrets.token_hex(4)}"


def solve(argv: list[str]) -> int:
    """Run a task's reference solution on this machine: the handoff's workspace in a scratch
    working directory (``$WORKDIR``), its MCP files at ``$MCP_DIR``, the solution at
    ``$SOLUTION_DIR``; ``OUT/workspace``, ``OUT/mcp_state`` and ``OUT/solve.log`` afterwards.
    ``bash`` must be on PATH. Exit code: the script's."""
    import subprocess

    parser = argparse.ArgumentParser(prog="run.py solve", description=solve.__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--solution", required=True, type=Path)
    parser.add_argument("--timeout", type=float, default=1800)
    parser.add_argument("handoff", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args(argv)
    cfg = load_exec_config(args.config)
    cfg.scratch_root.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(dir=cfg.scratch_root))
    try:
        manifest = load_handoff(args.handoff)
        workdir, mcp_dir, solution = scratch / "w" / manifest["workdir_name"], scratch / "mcp", scratch / "solution"
        copy_tree(args.handoff / "workspace", workdir)
        if (args.handoff / "mcp").is_dir():
            copy_tree(args.handoff / "mcp", mcp_dir)
        copy_tree(args.solution, solution)
        from trajevo.verify import bash_path
        bash = bash_path()
        if bash is None:
            raise ExecError("bash is not on PATH")
        env = {**minimal_env(), "WORKDIR": workdir.as_posix(), "MCP_DIR": mcp_dir.as_posix(), "SOLUTION_DIR": solution.as_posix(),
               "HOME": str(scratch), "PYTHON": Path(sys.executable).as_posix()}
        try:
            proc = subprocess.run([bash], input=(solution / "solve.sh").read_text(encoding="utf-8"), cwd=workdir, env=env, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=args.timeout)
            code, output = proc.returncode, (proc.stdout or "") + (proc.stderr or "")
        except subprocess.TimeoutExpired:
            code, output = 124, f"timed out after {args.timeout:.0f}s"
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "solve.log").write_text(output[-200_000:], encoding="utf-8")
        copy_tree(workdir, args.out / "workspace")
        if mcp_dir.is_dir():
            copy_tree(mcp_dir, args.out / "mcp_state")
    finally:
        remove_tree(scratch)
    write_json(args.out / "solve.result.json", {"returncode": code})
    print(json.dumps({"returncode": code, "log": str(args.out / "solve.log")}))
    return code


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["solve"]:
        return solve(argv[1:])
    args = parse_args(argv, "TrajEvo example execution side")
    cfg = load_exec_config(args.config)
    attempt = Attempt(cfg, args.harness, args.model, args.handoff, args.out, make_run_id(args.run_id))
    result = asyncio.run(attempt.run())
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
