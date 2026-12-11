"""The Harbor environment a provider starts for us: it runs in Harbor's interpreter, not ours."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import sys

from conftest import config

from trajevo.evaluation.harbor import leased_environment

LEASED = Path(__file__).resolve().parents[1] / "src/trajevo/resources/harbor/leased_env.py"


def provider(**sandbox):
    return config(kernel={"sandbox": {"url": "https://sandbox.invalid/api", "image": "cann:8", **sandbox}})


def test_without_a_provider_harbor_keeps_its_own_docker():
    spec, env = leased_environment(config())
    assert spec == {"type": "docker"} and env == {}


def test_harbor_is_pointed_at_the_environment_by_import_path():
    """Harbor's registry of environment types is a closed dict, but it loads a class by name, so
    this needs no patched Harbor."""
    spec, env = leased_environment(provider())
    assert spec == {"import_path": "leased_env:LeasedEnvironment"}
    assert str(LEASED.parent) in env["PYTHONPATH"].split(":")


def test_the_settings_cross_into_harbors_process_as_variables(tmp_path):
    """Harbor runs beside TrajEvo rather than inside it, so a class attribute would never reach it."""
    key = tmp_path / "npu.pem"
    key.write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    _, env = leased_environment(provider(key=str(key), token="secret-token",
                                         install=["npm i -g @anthropic-ai/claude-code@2.1.153",
                                                  "node --version"],
                                         ssh_options=["-o", "StrictHostKeyChecking=accept-new"],
                                         create_fields={"pool": "ascend-910b"}))
    assert env["TRAJEVO_SANDBOX_URL"] == "https://sandbox.invalid/api"
    assert env["TRAJEVO_SANDBOX_IMAGE"] == "cann:8"
    assert env["TRAJEVO_SANDBOX_TOKEN"] == "secret-token"
    assert env["TRAJEVO_SANDBOX_KEY"] == str(key)
    assert env["TRAJEVO_SANDBOX_SSH_OPTS"] == "-o StrictHostKeyChecking=accept-new"
    assert json.loads(env["TRAJEVO_SANDBOX_CREATE"]) == {"pool": "ascend-910b"}
    # One command per line: the agent is installed in every environment, at this run's version.
    assert env["TRAJEVO_SANDBOX_INSTALL"].splitlines() == [
        "npm i -g @anthropic-ai/claude-code@2.1.153", "node --version"]


def test_the_environment_module_depends_on_nothing_of_trajevo():
    """It is imported by Harbor's interpreter, which has Harbor's packages and not TrajEvo's."""
    tree = ast.parse(LEASED.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module.split(".")[0])
    assert "trajevo" not in imported
    outside = imported - set(sys.stdlib_module_names) - {"harbor"}
    assert not outside, f"only the standard library and Harbor itself: {sorted(outside)}"


def test_the_whole_rest_api_is_three_calls_in_one_place():
    """It is a placeholder; replacing it must mean editing one class and nothing else."""
    tree = ast.parse(LEASED.read_text(encoding="utf-8"))
    provider_class = next(n for n in ast.walk(tree)
                          if isinstance(n, ast.ClassDef) and n.name == "Provider")
    methods = {n.name for n in provider_class.body if isinstance(n, ast.FunctionDef)}
    assert methods == {"call", "create", "destroy", "wait_ready"}
    # Nothing else in the file talks HTTP.
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "urlopen"]
    assert len(calls) == 1


def test_every_environment_is_emptied_and_the_agent_installed():
    """Preparing rather than trusting is what makes two runs of one task the same run twice: an
    agent the image happens to hold is not the version this run records against."""
    source = LEASED.read_text(encoding="utf-8")
    assert "rm -rf" in source and "mkdir -p" in source
    prepared = source[source.index("async def prepare"):source.index("async def stop")]
    assert "the workspace could not be emptied" in prepared
    assert 'setting("INSTALL")' in prepared


def test_ssh_never_prompts_keeps_alive_and_never_talks_over_the_command():
    """A password prompt would hang a job until its deadline, silent runs must stay alive via SSH
    keepalive, and ssh's own notices share the stream that tells a failed build from a good one."""
    source = LEASED.read_text(encoding="utf-8")
    ssh = source[source.index("def ssh(self"):source.index("async def run(")]
    assert '"-o", "BatchMode=yes"' in ssh
    assert ssh.index("BatchMode=yes") < ssh.index("SSH_OPTS")  # cannot be overridden
    assert ssh.index("SSH_OPTS") < ssh.index("LogLevel=ERROR")  # this one can
    assert "ServerAliveInterval=" in ssh
    assert "ServerAliveCountMax=" in ssh
    assert "TCPKeepAlive=yes" in ssh
    assert "ConnectTimeout=30" in ssh


async def test_leased_environment_uploads_environment_provisions_skills_and_resolves_paths(
    tmp_path, monkeypatch
):
    """End-to-end runtime check of `LeasedEnvironment` with a fake `harbor.environments.base` and
    local `sh -c` runner:
    - `start()` expands `~/workspace` on the remote host, uploads `environment/`, and provisions
      `cannbot-skills` into `.claude/skills/`, `ops/`, and `community/ops/` (with `case-simplifier`
      excluded).
    - Relative paths in `upload_file`, `download_file`, and `download_dir` resolve against `workdir`
      rather than `/`.
    """
    import importlib.util
    import types

    fake_harbor = types.ModuleType("harbor")
    fake_envs = types.ModuleType("harbor.environments")
    fake_base = types.ModuleType("harbor.environments.base")

    class ExecResult:
        def __init__(self, stdout: str = "", stderr: str = "", return_code: int = 0):
            self.stdout, self.stderr, self.return_code = stdout, stderr, return_code

    class BaseEnvironment:
        def __init__(self, environment_dir: Path, environment_name: str, docker_image: str):
            self.environment_dir = environment_dir
            self.environment_name = environment_name
            self.task_env_config = types.SimpleNamespace(docker_image=docker_image, workdir=None)
            self._enable_environment_dir_upload = True

        async def _upload_environment_dir_after_start(self) -> None:
            if self._enable_environment_dir_upload and self.environment_dir.is_dir():
                res = await self.exec("pwd")
                await self.upload_dir(self.environment_dir, res.stdout.strip())

    fake_base.BaseEnvironment = BaseEnvironment
    fake_base.ExecResult = ExecResult
    monkeypatch.setitem(sys.modules, "harbor", fake_harbor)
    monkeypatch.setitem(sys.modules, "harbor.environments", fake_envs)
    monkeypatch.setitem(sys.modules, "harbor.environments.base", fake_base)

    spec = importlib.util.spec_from_file_location("leased_env_under_test", LEASED)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    remote_home = tmp_path / "remote_home"
    remote_home.mkdir()
    task_env = tmp_path / "task_environment"
    task_env.mkdir()
    (task_env / "CLAUDE.md").write_text("# CANNBot\n", encoding="utf-8")
    (task_env / "model.py").write_text("class Model: pass\n", encoding="utf-8")

    # Also test directory-based skills source containing a forbidden `tilelang2ascend-case-simplifier`
    skills_src = tmp_path / "cannbot-skills"
    (skills_src / "ops/npu-arch").mkdir(parents=True)
    (skills_src / "ops/npu-arch/SKILL.md").write_text("# npu-arch\n", encoding="utf-8")
    (skills_src / "community/ops/tilelang2ascend-translator/scripts").mkdir(parents=True)
    (skills_src / "community/ops/tilelang2ascend-translator/SKILL.md").write_text("# tr\n", encoding="utf-8")
    (skills_src / "community/ops/tilelang2ascend-translator/scripts/evaluate_ascendc.sh").write_text(
        "#!/bin/bash\necho ok\n", encoding="utf-8"
    )
    (skills_src / "community/ops/tilelang2ascend-case-simplifier").mkdir(parents=True)
    (skills_src / "community/ops/tilelang2ascend-case-simplifier/SKILL.md").write_text("bad\n", encoding="utf-8")

    monkeypatch.setenv("TRAJEVO_SANDBOX_URL", "https://sandbox.invalid/api")
    monkeypatch.setenv("TRAJEVO_SANDBOX_WORKDIR", "~/workspace")
    monkeypatch.setenv("TRAJEVO_SANDBOX_SKILLS", str(skills_src))

    env_obj = mod.LeasedEnvironment(task_env, "trial-1", "cann:8")
    monkeypatch.setattr(env_obj.provider, "create",
                        lambda image, label: mod.Sandbox({"id": "sbx-1", "host": "10.0.0.2"}))
    monkeypatch.setattr(env_obj.provider, "wait_ready", lambda sbx: None)
    destroyed = []
    monkeypatch.setattr(env_obj.provider, "destroy", lambda sbx: destroyed.append(sbx.id))

    import asyncio

    async def local_run(command: str, stdin: bytes | None = None, timeout: float | None = None):
        proc = await asyncio.create_subprocess_exec(
            "bash", "-c", command,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "HOME": str(remote_home)},
        )
        out, err = await proc.communicate(stdin)
        return proc.returncode or 0, out, err

    import os
    monkeypatch.setattr(env_obj, "run", local_run)
    # Keepalive uses `ssh` directly; stub it out in this local-bash test so it never dials 10.0.0.2.
    monkeypatch.setattr(env_obj, "_start_keepalive", lambda: asyncio.sleep(0))

    await env_obj.start(force_build=False)
    ws = remote_home / "workspace"
    assert env_obj.workdir() == str(ws)
    assert (ws / "CLAUDE.md").is_file() and (ws / "model.py").is_file()
    # Skills live under `.cannbot/skills/` (never `.claude/skills/` or `~/.claude/skills/`) so
    # Claude Code never injects 20+ skill descriptions into the system prompt.
    assert (ws / ".cannbot/skills/npu-arch/SKILL.md").is_file()
    assert (ws / ".cannbot/skills/tilelang2ascend-translator/SKILL.md").is_file()
    assert (ws / "ops/npu-arch/SKILL.md").is_file()
    assert not (ws / ".claude/skills").exists()
    assert not (remote_home / ".claude/skills").exists()
    assert not (ws / ".cannbot/skills/tilelang2ascend-case-simplifier").exists()
    assert not (ws / "community/ops/tilelang2ascend-case-simplifier").exists()

    # Relative artifact collection resolves against `workdir`, never `/`.
    (ws / "model_new_ascendc.py").write_text("class ModelNew: pass\n", encoding="utf-8")
    (ws / "kernel/op_host").mkdir(parents=True)
    (ws / "kernel/op_host/op.cpp").write_text("// ok\n", encoding="utf-8")
    collected_file = tmp_path / "collected/model_new_ascendc.py"
    collected_dir = tmp_path / "collected/kernel"
    await env_obj.download_file("model_new_ascendc.py", collected_file)
    await env_obj.download_dir("kernel", collected_dir)
    assert collected_file.read_text() == "class ModelNew: pass\n"
    assert (collected_dir / "op_host/op.cpp").read_text() == "// ok\n"

    await env_obj.stop(delete=True)
    assert destroyed == ["sbx-1"]


async def test_async_rest_create_poll_recreate_on_failure_and_async_destroy(tmp_path, monkeypatch):
    """Async REST provider bugfix:
    1. `create()` may return only `{id, state: 'creating'}` without `host` yet; `wait_ready()`
       polls until state becomes `running` and populates `host`/`port`.
    2. If an async create transitions into `failed` (or SSH never becomes reachable), `start()`
       destroys the failed container and automatically recreates a fresh one up to `create_retries`.
    3. `destroy()` sends DELETE and polls until the async stop/destroy completes (`deleted` or 404).
    """
    import importlib.util
    import types

    fake_harbor = types.ModuleType("harbor")
    fake_envs = types.ModuleType("harbor.environments")
    fake_base = types.ModuleType("harbor.environments.base")

    class ExecResult:
        def __init__(self, stdout: str = "", stderr: str = "", return_code: int = 0):
            self.stdout, self.stderr, self.return_code = stdout, stderr, return_code

    class BaseEnvironment:
        def __init__(self, environment_dir: Path, environment_name: str, docker_image: str):
            self.environment_dir = environment_dir
            self.environment_name = environment_name
            self.task_env_config = types.SimpleNamespace(docker_image=docker_image, workdir=None)
            self._enable_environment_dir_upload = False

        async def _upload_environment_dir_after_start(self) -> None:
            return None

    fake_base.BaseEnvironment = BaseEnvironment
    fake_base.ExecResult = ExecResult
    monkeypatch.setitem(sys.modules, "harbor", fake_harbor)
    monkeypatch.setitem(sys.modules, "harbor.environments", fake_envs)
    monkeypatch.setitem(sys.modules, "harbor.environments.base", fake_base)

    spec = importlib.util.spec_from_file_location("leased_env_async_test", LEASED)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    monkeypatch.setenv("TRAJEVO_SANDBOX_URL", "https://sandbox.invalid/api")
    monkeypatch.setenv("TRAJEVO_SANDBOX_POLL", "0.1")
    monkeypatch.setenv("TRAJEVO_SANDBOX_READY", "5")
    monkeypatch.setenv("TRAJEVO_SANDBOX_DESTROY_TIMEOUT", "5")
    monkeypatch.setenv("TRAJEVO_SANDBOX_CREATE_RETRIES", "3")

    # Simulate an async REST provider:
    # - 1st create (`sbx-1`): creating -> failed (must destroy and recreate)
    # - 2nd create (`sbx-2`): creating (no host yet) -> creating -> running (with host+port)
    # - DELETE `sbx-1`: deleting -> 404 (gone)
    # - DELETE `sbx-2`: stopping -> deleted
    create_count = 0
    poll_counts: dict[str, int] = {}
    destroy_polls: dict[str, int] = {}
    deleted_ids: list[str] = []

    def fake_call(method: str, path: str, body=None):
        nonlocal create_count
        if method == "POST" and path == "/sandboxes":
            create_count += 1
            sid = f"sbx-{create_count}"
            return {"id": sid, "state": "creating"}
        if method == "GET" and path.startswith("/sandboxes/"):
            sid = path.split("/")[-1]
            if sid in destroy_polls:
                destroy_polls[sid] += 1
                if sid == "sbx-1":
                    if destroy_polls[sid] >= 2:
                        raise mod.ProviderError(f"GET {path} failed (404): not found")
                    return {"id": sid, "state": "deleting"}
                if destroy_polls[sid] >= 2:
                    return {"id": sid, "state": "deleted"}
                return {"id": sid, "state": "stopping"}
            poll_counts[sid] = poll_counts.get(sid, 0) + 1
            if sid == "sbx-1":
                if poll_counts[sid] == 1:
                    return {"id": sid, "state": "creating"}
                return {"id": sid, "state": "failed", "error": "npu card init failed"}
            if sid == "sbx-2":
                if poll_counts[sid] < 2:
                    return {"id": sid, "state": "creating"}
                return {"id": sid, "state": "running", "host": "10.0.0.9", "port": 2222}
        if method == "DELETE" and path.startswith("/sandboxes/"):
            sid = path.split("/")[-1]
            deleted_ids.append(sid)
            destroy_polls[sid] = 0
            return {"id": sid, "state": "deleting"}
        raise AssertionError(f"unexpected call {method} {path}")

    env_obj = mod.LeasedEnvironment(tmp_path, "trial-async", "cann:8")
    monkeypatch.setattr(env_obj.provider, "call", fake_call)

    # SSH probe (`true`) fails once while sshd warms up, then succeeds; `prepare` succeeds.
    ssh_probes = 0

    async def fake_run(command: str, stdin=None, timeout=None):
        nonlocal ssh_probes
        if command == "true":
            ssh_probes += 1
            return (0, b"", b"") if ssh_probes >= 2 else (255, b"", b"Connection refused")
        return 0, b"/root/workspace\n", b""

    monkeypatch.setattr(env_obj, "run", fake_run)

    keepalive_cmds: list[list[str]] = []

    def fake_ssh(command: str) -> list[str]:
        cmd = mod.LeasedEnvironment.ssh(env_obj, command)
        keepalive_cmds.append(cmd)
        return ["bash", "-c", "sleep 60"]

    monkeypatch.setattr(env_obj, "ssh", fake_ssh)

    await env_obj.start(force_build=False)
    assert create_count == 2
    assert env_obj.sandbox is not None and env_obj.sandbox.id == "sbx-2"
    assert env_obj.sandbox.host == "10.0.0.9" and env_obj.sandbox.port == 2222
    assert deleted_ids == ["sbx-1"] and destroy_polls["sbx-1"] == 2
    assert ssh_probes == 2
    # Background keepalive task is running and uses ServerAliveInterval + TCPKeepAlive
    import asyncio
    await asyncio.sleep(0.05)
    assert env_obj._keepalive_task is not None and not env_obj._keepalive_task.done()
    assert keepalive_cmds and "ServerAliveInterval=30" in keepalive_cmds[0]
    assert "ServerAliveCountMax=10" in keepalive_cmds[0]
    assert "TCPKeepAlive=yes" in keepalive_cmds[0]

    await env_obj.stop(delete=True)
    assert env_obj._keepalive_task is None
    assert env_obj._keepalive_proc is None
    assert deleted_ids == ["sbx-1", "sbx-2"]
    assert destroy_polls["sbx-2"] == 2
    assert env_obj.sandbox is None


def _load_leased_module(monkeypatch, name: str):
    import importlib.util
    import types

    fake_harbor = types.ModuleType("harbor")
    fake_envs = types.ModuleType("harbor.environments")
    fake_base = types.ModuleType("harbor.environments.base")

    class ExecResult:
        def __init__(self, stdout: str = "", stderr: str = "", return_code: int = 0):
            self.stdout, self.stderr, self.return_code = stdout, stderr, return_code

    class BaseEnvironment:
        def __init__(self, environment_dir: Path, environment_name: str, docker_image: str):
            self.environment_dir = environment_dir
            self.environment_name = environment_name
            self.task_env_config = types.SimpleNamespace(docker_image=docker_image, workdir=None)
            self._enable_environment_dir_upload = False

        async def _upload_environment_dir_after_start(self) -> None:
            return None

    fake_base.BaseEnvironment = BaseEnvironment
    fake_base.ExecResult = ExecResult
    monkeypatch.setitem(sys.modules, "harbor", fake_harbor)
    monkeypatch.setitem(sys.modules, "harbor.environments", fake_envs)
    monkeypatch.setitem(sys.modules, "harbor.environments.base", fake_base)

    spec = importlib.util.spec_from_file_location(name, LEASED)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def test_scenario_a_reverse_tunnel_watchdog_reconnects_and_refreshes_endpoint(tmp_path, monkeypatch):
    """Scenario A: when `ssh -N -R` exits unexpectedly, `_tunnel_watchdog` automatically restarts
    it and refreshes the sandbox's SSH host/port from REST after consecutive failures."""
    import asyncio

    mod = _load_leased_module(monkeypatch, "leased_env_scenario_a")
    monkeypatch.setenv("TRAJEVO_SANDBOX_URL", "https://sandbox.invalid/api")
    monkeypatch.setenv("TRAJEVO_SANDBOX_SSH_RETRY_DELAY", "0.05")
    monkeypatch.setenv("TRAJEVO_SANDBOX_REVERSE_TUNNELS", json.dumps(["127.0.0.1:18100:127.0.0.1:8100"]))

    env_obj = mod.LeasedEnvironment(tmp_path, "trial-tunnel", "cann:8")
    env_obj.sandbox = mod.Sandbox({"id": "sbx-t1", "host": "10.0.0.1", "port": 2201, "state": "running"})

    refreshed = 0

    def fake_call(method: str, path: str, body=None):
        nonlocal refreshed
        if method == "GET" and path == "/sandboxes/sbx-t1":
            refreshed += 1
            return {"id": "sbx-t1", "host": "10.0.0.2", "port": 2202, "state": "running"}
        return {}

    monkeypatch.setattr(env_obj.provider, "call", fake_call)

    launches: list[list[str]] = []

    def fake_ssh_tunnel(tunnels: list[str]) -> list[str]:
        real_cmd = mod.LeasedEnvironment.ssh_tunnel(env_obj, tunnels)
        launches.append(real_cmd)
        # First 2 tunnel processes die immediately (simulating transient drops); 3rd stays alive.
        if len(launches) < 3:
            return ["bash", "-c", "exit 255"]
        return ["bash", "-c", "sleep 60"]

    monkeypatch.setattr(env_obj, "ssh_tunnel", fake_ssh_tunnel)

    await env_obj._start_tunnel_watchdog()
    for _ in range(40):
        if len(launches) >= 3:
            break
        await asyncio.sleep(0.05)

    assert len(launches) >= 3
    assert "-R" in launches[0] and "127.0.0.1:18100:127.0.0.1:8100" in launches[0]
    assert "ExitOnForwardFailure=yes" in launches[0]
    assert refreshed >= 1
    # 3rd launch picked up the refreshed endpoint from REST (`10.0.0.2:2202`).
    assert "10.0.0.2" in launches[2] and "2202" in launches[2]

    await env_obj.stop(delete=False)
    assert env_obj._tunnel_task is None and env_obj._tunnel_proc is None


async def test_scenario_b_transfer_retries_on_rc_255_and_refreshes_endpoint(tmp_path, monkeypatch):
    """Scenario B: idempotent file upload/download retries automatically when `ssh` exits 255
    (transport drop), refreshing the endpoint via REST and succeeding once SSH returns."""
    import asyncio
    import os

    mod = _load_leased_module(monkeypatch, "leased_env_scenario_b")
    monkeypatch.setenv("TRAJEVO_SANDBOX_URL", "https://sandbox.invalid/api")
    monkeypatch.setenv("TRAJEVO_SANDBOX_SSH_RETRIES", "4")
    monkeypatch.setenv("TRAJEVO_SANDBOX_SSH_RETRY_DELAY", "0.05")

    remote_ws = tmp_path / "remote_ws"
    remote_ws.mkdir()
    env_obj = mod.LeasedEnvironment(tmp_path, "trial-b", "cann:8")
    env_obj.sandbox = mod.Sandbox({"id": "sbx-b1", "host": "10.0.0.1", "port": 2201, "state": "running"})
    env_obj._resolved_workdir = str(remote_ws)

    refreshes = 0

    def fake_call(method: str, path: str, body=None):
        nonlocal refreshes
        if method == "GET" and path == "/sandboxes/sbx-b1":
            refreshes += 1
            return {"id": "sbx-b1", "host": "10.0.0.5", "port": 2205, "state": "running"}
        return {}

    monkeypatch.setattr(env_obj.provider, "call", fake_call)

    attempts = 0

    async def flaky_run(command: str, stdin: bytes | None = None, timeout: float | None = None):
        nonlocal attempts
        attempts += 1
        # Simulate two transient SSH drops (rc=255) before succeeding.
        if attempts <= 2:
            return 255, b"", b"ssh_exchange_identification: Connection reset by peer"
        proc = await asyncio.create_subprocess_exec(
            "bash", "-c", command,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=os.environ.copy(),
        )
        out, err = await proc.communicate(stdin)
        return proc.returncode or 0, out, err

    monkeypatch.setattr(env_obj, "run", flaky_run)

    src = tmp_path / "hello.txt"
    src.write_text("survives ssh drop\n", encoding="utf-8")
    await env_obj.upload_file(src, "hello.txt")

    assert attempts == 3
    assert refreshes == 2
    assert env_obj.sandbox.host == "10.0.0.5" and env_obj.sandbox.port == 2205
    assert (remote_ws / "hello.txt").read_text(encoding="utf-8") == "survives ssh drop\n"


async def test_scenario_c_detached_exec_survives_ssh_drop_and_aborts_if_container_dies(tmp_path, monkeypatch):
    """Scenario C:
    1. Long-running `exec()` launches detached inside the container; mid-run SSH transport drops
       (`rc == 255`) during polling do NOT kill the remote process — once SSH recovers, `exec()`
       collects the real stdout/stderr and exit code.
    2. If REST reports the container itself entered `failed`/`terminated` while reconnecting,
       `exec()` aborts immediately with `ProviderError` instead of burning `timeout_sec`.
    """
    import asyncio
    import os
    import pytest

    mod = _load_leased_module(monkeypatch, "leased_env_scenario_c")
    monkeypatch.setenv("TRAJEVO_SANDBOX_URL", "https://sandbox.invalid/api")
    monkeypatch.setenv("TRAJEVO_SANDBOX_SSH_RETRY_DELAY", "0.05")
    monkeypatch.setenv("TRAJEVO_SANDBOX_EXEC_POLL", "0.05")

    remote_ws = tmp_path / "ws_c"
    remote_ws.mkdir()
    env_obj = mod.LeasedEnvironment(tmp_path, "trial-c", "cann:8")
    env_obj.sandbox = mod.Sandbox({"id": "sbx-c1", "host": "10.0.0.1", "port": 22, "state": "running"})
    env_obj._resolved_workdir = str(remote_ws)

    container_state = {"state": "running"}

    def fake_call(method: str, path: str, body=None):
        if method == "GET" and path == "/sandboxes/sbx-c1":
            return {"id": "sbx-c1", "host": "10.0.0.1", "port": 22, **container_state}
        return {}

    monkeypatch.setattr(env_obj.provider, "call", fake_call)

    poll_calls = 0

    async def flaky_bash_run(command: str, stdin: bytes | None = None, timeout: float | None = None):
        nonlocal poll_calls
        # Inject two SSH rc=255 drops specifically on the poll calls while the detached job runs.
        if "printf 'DONE:'" in command:
            poll_calls += 1
            if poll_calls in (1, 2):
                return 255, b"", b"client_loop: send disconnect: Broken pipe"
        proc = await asyncio.create_subprocess_exec(
            "bash", "-c", command,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=os.environ.copy(),
        )
        out, err = await proc.communicate(stdin)
        return proc.returncode or 0, out, err

    monkeypatch.setattr(env_obj, "run", flaky_bash_run)

    # 1. Remote job sleeps 0.3s, prints to stdout/stderr, and exits 7 — survives the two SSH drops.
    result = await env_obj.exec("sleep 0.3 && echo ok-after-drop && echo err-line >&2 && exit 7", timeout_sec=30)
    assert poll_calls >= 3
    assert result.return_code == 7
    assert "ok-after-drop" in result.stdout
    assert "err-line" in result.stderr

    # 2. Container dies mid-poll -> REST reports `terminated` -> exec aborts immediately (no 600s wait).
    poll_calls = 0
    container_state["state"] = "terminated"
    with pytest.raises(mod.ProviderError, match="no longer running"):
        await env_obj.exec("sleep 30", timeout_sec=600)



