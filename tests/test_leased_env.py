"""Tests for the Harbor `LeasedEnvironment` adapter backed by `polar.runtime.RemoteSshRuntime`
(`third_party/ProRL-Agent-Server` git submodule)."""
from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import types

from conftest import config

from trajevo.evaluation.harbor import leased_environment

REPO_ROOT = Path(__file__).resolve().parents[1]
LEASED = REPO_ROOT / "src/trajevo/resources/harbor/leased_env.py"
POLAR_SRC = REPO_ROOT / "third_party/ProRL-Agent-Server/src"


def provider(**sandbox):
    return config(kernel={"sandbox": {"url": "https://sandbox.invalid/api", "image": "cann:8", **sandbox}})


def test_without_a_provider_harbor_keeps_its_own_docker():
    spec, env = leased_environment(config())
    assert spec == {"type": "docker"} and env == {}


def test_harbor_is_pointed_at_leased_env_and_polar_submodule_src():
    spec, env = leased_environment(provider())
    assert spec == {"import_path": "leased_env:LeasedEnvironment"}
    py_paths = env["PYTHONPATH"].split(os.pathsep)
    assert str(LEASED.parent) in py_paths
    assert str(POLAR_SRC) in py_paths


def test_settings_translate_to_polar_runtime_kwargs(tmp_path):
    key = tmp_path / "npu.pem"
    key.write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    _, env = leased_environment(
        provider(
            key=str(key),
            token="secret-token",
            install=["npm i -g @anthropic-ai/claude-code@2.1.153", "node --version"],
            ssh_options=["-o", "StrictHostKeyChecking=accept-new"],
            create_fields={"pool": "ascend-910b"},
            reverse_tunnel_enabled=True,
            tunnel_remote_port=18100,
            gateway_url="http://127.0.0.1:8200",
            fast_init={
                "enabled": True,
                "pool_size": 2,
                "containers": [
                    {"container_id": "pre-1", "host": "10.0.0.1", "port": 2222, "user": "root"},
                ],
            },
        )
    )
    polar_kwargs = json.loads(env["TRAJEVO_POLAR_RUNTIME_KWARGS"])
    assert polar_kwargs["rest_api"]["base_url"] == "https://sandbox.invalid/api"
    assert polar_kwargs["rest_api"]["auth_token"] == "secret-token"
    assert polar_kwargs["rest_api"]["create_extra_payload"] == {"pool": "ascend-910b"}
    assert polar_kwargs["rest_api"]["start_timeout_sec"] == 900.0
    assert polar_kwargs["rest_api"]["stop_timeout_sec"] == 600.0
    assert polar_kwargs["rest_api"]["delete_timeout_sec"] == 600.0
    assert polar_kwargs["rest_api"]["create_max_attempts"] == 3

    assert polar_kwargs["ssh"]["pem_path"] == str(key)
    assert polar_kwargs["ssh"]["reverse_tunnel_enabled"] is True
    assert polar_kwargs["ssh"]["tunnel_remote_port"] == 18100
    assert polar_kwargs["ssh"]["exec_detached"] is True
    assert "StrictHostKeyChecking=accept-new" in polar_kwargs["ssh"]["extra_ssh_options"]
    assert polar_kwargs["gateway_url"] == "http://127.0.0.1:8200"
    assert polar_kwargs["fast_init"]["enabled"] is True
    assert polar_kwargs["fast_init"]["pool_size"] == 2
    assert env["TRAJEVO_SANDBOX_IMAGE"] == "cann:8"
    assert env["TRAJEVO_SANDBOX_INSTALL"].splitlines() == [
        "npm i -g @anthropic-ai/claude-code@2.1.153",
        "node --version",
    ]


def test_fast_init_static_containers_enables_leased_environment_without_rest_url(tmp_path):
    key = tmp_path / "npu.pem"
    key.write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    cfg = config(
        kernel={
            "sandbox": {
                "image": "cann:8",
                "key": str(key),
                "fast_init": {
                    "enabled": True,
                    "containers": [{"container_id": "pre-1", "host": "10.0.0.10", "port": 22}],
                },
            }
        }
    )
    spec, env = leased_environment(cfg)
    assert spec == {"import_path": "leased_env:LeasedEnvironment"}
    polar_kwargs = json.loads(env["TRAJEVO_POLAR_RUNTIME_KWARGS"])
    assert polar_kwargs["fast_init"]["enabled"] is True
    assert polar_kwargs["fast_init"]["containers"][0]["host"] == "10.0.0.10"


def test_leased_env_delegates_all_http_and_ssh_to_polar_runtime():
    """`leased_env.py` must import only stdlib, `harbor`, and `polar` (never `trajevo`), and
    contain zero direct `urllib`/`ssh` transport logic of its own."""
    source = LEASED.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module.split(".")[0])
    assert "trajevo" not in imported
    assert "polar" in imported
    outside = imported - set(sys.stdlib_module_names) - {"harbor", "polar"}
    assert not outside, f"only stdlib, harbor, and polar: {sorted(outside)}"
    assert "urllib" not in imported
    assert "urlopen" not in source


def _load_leased_module(monkeypatch, name: str):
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

    spec = importlib.util.spec_from_file_location(name, LEASED)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def test_leased_environment_builds_real_polar_remote_ssh_runtime_and_provisions_workspace(
    tmp_path, monkeypatch
):
    """End-to-end integration test with real `polar.runtime.RemoteSshRuntime` constructed via
    `create_runtime` from the `third_party/ProRL-Agent-Server` submodule:
    - Verifies `LeasedEnvironment` instantiates real `RemoteSshRuntime` with parsed `RestApiConfig`,
      `SshRuntimeConfig`, and `FastInitPoolConfig`.
    - Stubs only the remote execution/file-transfer boundary on that `RemoteSshRuntime` instance
      to verify workspace preparation, `.cannbot/skills/` provisioning (zero `.claude/skills/`),
      relative artifact download, and `stop()` delegation."""
    mod = _load_leased_module(monkeypatch, "leased_env_polar_e2e")

    pem = tmp_path / "id.pem"
    pem.write_text("-----BEGIN PRIVATE KEY-----\nfake\n-----END PRIVATE KEY-----\n", encoding="utf-8")
    remote_home = tmp_path / "remote_home"
    remote_home.mkdir()
    task_env = tmp_path / "task_environment"
    task_env.mkdir()
    (task_env / "CLAUDE.md").write_text("# Ascend C\n", encoding="utf-8")
    (task_env / "model.py").write_text("class Model: pass\n", encoding="utf-8")

    skills_src = tmp_path / "cannbot-skills"
    (skills_src / "ops/npu-arch").mkdir(parents=True)
    (skills_src / "ops/npu-arch/SKILL.md").write_text("# npu-arch\n", encoding="utf-8")
    (skills_src / "community/ops/tilelang2ascend-translator/scripts").mkdir(parents=True)
    (skills_src / "community/ops/tilelang2ascend-translator/SKILL.md").write_text("# tr\n", encoding="utf-8")
    (skills_src / "community/ops/tilelang2ascend-case-simplifier").mkdir(parents=True)
    (skills_src / "community/ops/tilelang2ascend-case-simplifier/SKILL.md").write_text("bad\n", encoding="utf-8")

    polar_kwargs = {
        "rest_api": {
            "base_url": "https://sandbox.invalid/api",
            "auth_token": "tok",
            "start_timeout_sec": 900.0,
            "create_max_attempts": 3,
        },
        "ssh": {
            "pem_path": str(pem),
            "user": "root",
            "reverse_tunnel_enabled": False,
            "exec_detached": True,
        },
    }
    monkeypatch.setenv("TRAJEVO_POLAR_RUNTIME_KWARGS", json.dumps(polar_kwargs))
    monkeypatch.setenv("TRAJEVO_SANDBOX_WORKDIR", "~/workspace")
    monkeypatch.setenv("TRAJEVO_SANDBOX_SKILLS", str(skills_src))

    env_obj = mod.LeasedEnvironment(task_env, "trial-polar-1", "cann:8")

    # Build the real `polar.runtime.RemoteSshRuntime` and wire its transport methods to local fs.
    real_build = env_obj._build_runtime
    lifecycle_events: list[str] = []

    def build_and_attach_local_transport(image: str):
        rt = real_build(image)
        assert isinstance(rt, mod.RemoteSshRuntime)
        assert rt._rest_config.base_url == "https://sandbox.invalid/api"
        assert rt._rest_config.create_max_attempts == 3
        assert rt._ssh_config.pem_path == str(pem)
        assert rt._ssh_config.exec_detached is True

        async def fake_start():
            lifecycle_events.append("start")

        async def fake_stop():
            lifecycle_events.append("stop")

        async def local_exec(command: str, *, cwd: str | None = None, env: dict[str, str] | None = None,
                             timeout_sec: float | None = None):
            from polar.runtime import ExecResult as PolarExecResult

            proc_env = {**os.environ, "HOME": str(remote_home), **(env or {})}
            full = f"cd {cwd} && {command}" if cwd and cwd != "/" else command
            proc = await asyncio.create_subprocess_exec(
                "bash", "-c", full,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=proc_env,
            )
            out, err = await proc.communicate()
            return PolarExecResult(
                stdout=out.decode("utf-8", "replace"),
                stderr=err.decode("utf-8", "replace"),
                return_code=proc.returncode or 0,
            )

        async def local_upload_file(local_path: str, remote_path: str):
            dst = Path(remote_path.replace("~", str(remote_home)))
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(local_path, dst)

        async def local_upload_dir(local_path: str, remote_path: str):
            dst = Path(remote_path.replace("~", str(remote_home)))
            dst.mkdir(parents=True, exist_ok=True)
            for item in Path(local_path).rglob("*"):
                rel = item.relative_to(local_path)
                if item.is_dir():
                    (dst / rel).mkdir(parents=True, exist_ok=True)
                else:
                    (dst / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, dst / rel)

        async def local_download_file(remote_path: str, local_path: str):
            src = Path(remote_path.replace("~", str(remote_home)))
            Path(local_path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, local_path)

        async def local_download_dir(remote_path: str, local_path: str):
            src = Path(remote_path.replace("~", str(remote_home)))
            dst = Path(local_path)
            dst.mkdir(parents=True, exist_ok=True)
            for item in src.rglob("*"):
                rel = item.relative_to(src)
                if item.is_dir():
                    (dst / rel).mkdir(parents=True, exist_ok=True)
                else:
                    (dst / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, dst / rel)

        monkeypatch.setattr(rt, "start", fake_start)
        monkeypatch.setattr(rt, "stop", fake_stop)
        monkeypatch.setattr(rt, "exec", local_exec)
        monkeypatch.setattr(rt, "upload_file", local_upload_file)
        monkeypatch.setattr(rt, "upload_dir", local_upload_dir)
        monkeypatch.setattr(rt, "download_file", local_download_file)
        monkeypatch.setattr(rt, "download_dir", local_download_dir)
        return rt

    monkeypatch.setattr(env_obj, "_build_runtime", build_and_attach_local_transport)

    await env_obj.start(force_build=False)
    ws = remote_home / "workspace"
    assert env_obj.workdir() == str(ws)
    assert lifecycle_events == ["start"]
    assert (ws / "CLAUDE.md").is_file() and (ws / "model.py").is_file()
    assert (ws / ".cannbot/skills/npu-arch/SKILL.md").is_file()
    assert (ws / ".cannbot/skills/tilelang2ascend-translator/SKILL.md").is_file()
    assert not (ws / ".claude/skills").exists()
    assert not (remote_home / ".claude/skills").exists()
    assert not (ws / ".cannbot/skills/tilelang2ascend-case-simplifier").exists()

    # Relative artifact download resolves against `workdir()`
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
    assert lifecycle_events == ["start", "stop"]
    assert env_obj.runtime is None
