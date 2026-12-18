"""Tests for the standalone `ascendc-sandbox` package and its Polar (`ProRL-Agent-Server`)
integration replacing Harbor in TrajEvo."""
from __future__ import annotations

import ast
import asyncio
import json
import os
from pathlib import Path
import shutil
import sys

from conftest import config

from trajevo.evaluation.harbor import Harbor, build_runtime_config
from ascendc_sandbox import (
    KernelSandbox,
    ModelEndpoint,
    RuntimeConfig,
    lint_task_package,
    load_task_package,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SANDBOX_PKG = REPO_ROOT / "packages/ascendc-sandbox/src/ascendc_sandbox"


def provider(**sandbox):
    return config(kernel={"sandbox": {"url": "https://sandbox.invalid/api", "image": "cann:8", **sandbox}})


def test_ascendc_sandbox_package_is_independent_of_trajevo_and_harbor():
    """`ascendc-sandbox` must be independently pip-installable by RL trainers with zero imports
    from `trajevo` or `harbor`."""
    for py_file in sorted(SANDBOX_PKG.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imported.add(node.module.split(".")[0])
        assert "trajevo" not in imported, f"{py_file.name} must not import trajevo"
        assert "harbor" not in imported, f"{py_file.name} must not import harbor"


def test_build_runtime_config_switches_between_docker_and_polar_remote_ssh(tmp_path):
    # Default (no sandbox URL / no fast_init containers) -> local polar Docker backend
    docker_cfg = build_runtime_config(config())
    assert docker_cfg.backend == "docker"

    # Remote REST + SSH + fast_init -> polar remote_ssh backend
    key = tmp_path / "npu.pem"
    key.write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    remote_cfg = build_runtime_config(
        provider(
            key=str(key),
            token="secret-token",
            install=["npm i -g @anthropic-ai/claude-code@2.1.153"],
            ssh_options=["-o", "StrictHostKeyChecking=accept-new"],
            create_fields={"pool": "ascend-910b"},
            reverse_tunnel_enabled=True,
            tunnel_remote_port=18100,
            gateway_url="http://127.0.0.1:8200",
            fast_init={
                "enabled": True,
                "pool_size": 2,
                "containers": [{"container_id": "pre-1", "host": "10.0.0.1", "port": 2222}],
            },
        )
    )
    assert remote_cfg.backend == "remote_ssh"
    kwargs = remote_cfg.to_polar_kwargs()
    assert kwargs["rest_api"]["base_url"] == "https://sandbox.invalid/api"
    assert kwargs["rest_api"]["auth_token"] == "secret-token"
    assert kwargs["rest_api"]["create_extra_payload"] == {"pool": "ascend-910b"}
    assert kwargs["rest_api"]["start_timeout_sec"] == 900.0
    assert kwargs["ssh"]["pem_path"] == str(key)
    assert kwargs["ssh"]["reverse_tunnel_enabled"] is True
    assert kwargs["ssh"]["tunnel_remote_port"] == 18100
    assert kwargs["ssh"]["exec_detached"] is True
    assert "StrictHostKeyChecking=accept-new" in kwargs["ssh"]["extra_ssh_options"]
    assert kwargs["gateway_url"] == "http://127.0.0.1:8200"
    assert kwargs["fast_init"]["enabled"] is True and kwargs["fast_init"]["pool_size"] == 2
    assert remote_cfg.install_commands == ("npm i -g @anthropic-ai/claude-code@2.1.153",)

    # Pre-created static containers without REST URL also select remote_ssh
    static_cfg = build_runtime_config(
        config(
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
    )
    assert static_cfg.backend == "remote_ssh"


def _make_sample_task(root: Path) -> Path:
    task = root / "10_Relu"
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir(parents=True)
    (task / "task.toml").write_text(
        'schema_version = "1.4"\n'
        "[agent]\ntimeout_sec = 60\n"
        '[environment]\ndocker_image = "cann:8"\n'
        '[verifier]\nenvironment_mode = "separate"\ntimeout_sec = 60\n'
        '[verifier.environment]\ndocker_image = "cann:8"\n',
        encoding="utf-8",
    )
    (task / "instruction.md").write_text("Generate AscendC kernel for ReLU.\n", encoding="utf-8")
    (task / "environment/CLAUDE.md").write_text("# Ascend C\n", encoding="utf-8")
    (task / "environment/model.py").write_text("class Model: pass\n", encoding="utf-8")
    (task / "tests/test.sh").write_text(
        "#!/bin/bash\n"
        "set -e\n"
        'ART="${TRAJEVO_ARTIFACTS:-/logs/artifacts}"\n'
        'VER="${TRAJEVO_VERIFIER_DIR:-/logs/verifier}"\n'
        'if [ -f "$ART/model_new_ascendc.py" ] && [ -f "$ART/kernel/op.cpp" ]; then\n'
        '  echo \'{"task_completed_correctly": 1, "partial_credit": 1.0}\' > "$VER/reward.json"\n'
        '  echo \'{"passed": true, "reason": "ok", "performance": {"geomean_speedup": 1.65}}\' > "$VER/reward-details.json"\n'
        "else\n"
        '  echo \'{"task_completed_correctly": 0, "partial_credit": 0.0}\' > "$VER/reward.json"\n'
        '  echo \'{"passed": false, "reason": "missing kernel"}\' > "$VER/reward-details.json"\n'
        "fi\n",
        encoding="utf-8",
    )
    return task


async def test_kernel_sandbox_full_episode_agent_and_separate_verifier_on_polar_runtime(
    tmp_path, monkeypatch
):
    """End-to-end test of `KernelSandbox.run_episode()` using real `polar.runtime.RemoteSshRuntime`
    instantiation (with local fs transport bound to two isolated container root dirs: one for agent,
    one for verifier):
    1. `nop` mode fails verification (`passed=False`, `graded=True`).
    2. `agent` mode provisions `.cannbot/skills/` (zero `.claude/skills/`), runs agent with
       reverse-tunnel `gateway_url_override`, collects pure sources & native Claude `.jsonl`
       transcripts, stops the agent container BEFORE launching the separate verifier container,
       and returns structured `VerifyResult` with `geomean_speedup=1.65`."""
    from polar.runtime import ExecResult as PolarExecResult, RemoteSshRuntime

    task_dir = _make_sample_task(tmp_path)
    assert lint_task_package(task_dir) == []
    pkg = load_task_package(task_dir)
    assert pkg.separate_verifier is True

    pem = tmp_path / "id.pem"
    pem.write_text("-----BEGIN PRIVATE KEY-----\nfake\n-----END PRIVATE KEY-----\n", encoding="utf-8")
    skills_src = tmp_path / "cannbot-skills"
    (skills_src / "ops/npu-arch").mkdir(parents=True)
    (skills_src / "ops/npu-arch/SKILL.md").write_text("# npu-arch\n", encoding="utf-8")
    (skills_src / "community/ops/tilelang2ascend-case-simplifier").mkdir(parents=True)
    (skills_src / "community/ops/tilelang2ascend-case-simplifier/SKILL.md").write_text("bad\n", encoding="utf-8")

    # Fake `claude` binary in PATH that writes deliverables & a native session jsonl transcript.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_claude = fake_bin / "claude"
    fake_claude.write_text(
        "#!/bin/bash\n"
        "set -e\n"
        'echo "BASE=$ANTHROPIC_BASE_URL MODEL=$ANTHROPIC_MODEL"\n'
        "mkdir -p 10_Relu/kernel 10_Relu/kernel/build \"$HOME/.claude/projects/demo\"\n"
        'echo "class ModelNew: pass" > 10_Relu/model_new_ascendc.py\n'
        'echo "// ascendc kernel" > 10_Relu/kernel/op.cpp\n'
        'echo \'{"speedup": 1.65}\' > 10_Relu/performance.json\n'
        'echo "build artifact" > 10_Relu/kernel/build/ignore.so\n'
        'echo \'{"type":"assistant","message":"done"}\' > "$HOME/.claude/projects/demo/session.jsonl"\n',
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)

    sandbox = KernelSandbox(
        RuntimeConfig(
            backend="remote_ssh",
            image="cann:8",
            workdir=str(tmp_path / "container_ws"),
            logs_dir=str(tmp_path / "container_logs"),
            rest_api={"base_url": "https://sandbox.invalid/api", "auth_token": "tok"},
            ssh={
                "pem_path": str(pem),
                "user": "root",
                "reverse_tunnel_enabled": True,
                "tunnel_remote_port": 18100,
                "exec_detached": True,
            },
            skills_source=skills_src,
        )
    )

    events: list[tuple[str, str]] = []
    real_create = sandbox._create_polar_runtime

    def create_local_backed_polar(*, image, session_id, session_dir, gateway_url_override=None):
        rt = real_create(
            image=image,
            session_id=session_id,
            session_dir=session_dir,
            gateway_url_override=gateway_url_override,
        )
        assert isinstance(rt, RemoteSshRuntime)
        assert rt.gateway_url_override == "http://127.0.0.1:18100"

        # Each runtime gets its own isolated simulated container filesystem (HOME, logs_dir, ws).
        croot = tmp_path / f"ctr_{session_id}"
        chome = croot / "home"
        chome.mkdir(parents=True, exist_ok=True)
        clogs = croot / "logs"
        cws = croot / "ws"

        def _rewrite(cmd: str) -> str:
            return (
                cmd.replace(str(tmp_path / "container_ws"), str(cws))
                .replace(str(tmp_path / "container_logs"), str(clogs))
            )

        def _map_path(remote_path: str) -> Path:
            p = remote_path
            if p.startswith(str(tmp_path / "container_ws")):
                p = p.replace(str(tmp_path / "container_ws"), str(cws), 1)
            elif p.startswith(str(tmp_path / "container_logs")):
                p = p.replace(str(tmp_path / "container_logs"), str(clogs), 1)
            return Path(p)

        async def fake_start():
            events.append(("start", session_id))

        async def fake_stop():
            events.append(("stop", session_id))

        async def fake_exec(command: str, *, cwd: str | None = None, env: dict[str, str] | None = None,
                            timeout_sec: float | None = None):
            rewritten = _rewrite(command)
            mapped_cwd = _map_path(cwd) if cwd and cwd != "/" else None
            mapped_env = {
                k: _rewrite(v) for k, v in (env or {}).items()
            }
            proc_env = {
                **os.environ,
                "HOME": str(chome),
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                "TRAJEVO_VERIFIER_DIR": str(clogs / "verifier"),
                **mapped_env,
            }
            full = f"cd {mapped_cwd} && {rewritten}" if mapped_cwd else rewritten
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

        async def fake_upload_file(local_path: str, remote_path: str):
            dst = _map_path(remote_path)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(local_path, dst)

        async def fake_upload_dir(local_path: str, remote_path: str):
            dst = _map_path(remote_path)
            dst.mkdir(parents=True, exist_ok=True)
            for item in Path(local_path).rglob("*"):
                rel = item.relative_to(local_path)
                if item.is_dir():
                    (dst / rel).mkdir(parents=True, exist_ok=True)
                else:
                    (dst / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, dst / rel)

        async def fake_download_dir(remote_path: str, local_path: str):
            src = _map_path(remote_path)
            dst = Path(local_path)
            dst.mkdir(parents=True, exist_ok=True)
            if not src.is_dir():
                return
            for item in src.rglob("*"):
                rel = item.relative_to(src)
                if item.is_dir():
                    (dst / rel).mkdir(parents=True, exist_ok=True)
                else:
                    (dst / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, dst / rel)

        monkeypatch.setattr(rt, "start", fake_start)
        monkeypatch.setattr(rt, "stop", fake_stop)
        monkeypatch.setattr(rt, "exec", fake_exec)
        monkeypatch.setattr(rt, "upload_file", fake_upload_file)
        monkeypatch.setattr(rt, "upload_dir", fake_upload_dir)
        monkeypatch.setattr(rt, "download_dir", fake_download_dir)
        return rt

    monkeypatch.setattr(sandbox, "_create_polar_runtime", create_local_backed_polar)

    # 1. nop episode skips starting an agent container and directly verifies empty artifacts (score 0)
    events.clear()
    nop_ep = await sandbox.run_episode(
        task_dir, session_id="ep-nop", work_dir=tmp_path / "run_nop", mode="nop"
    )
    assert nop_ep.graded is True
    assert nop_ep.passed is False
    assert nop_ep.verify.score == 0.0
    assert events == [("start", "ep-nop-eval"), ("stop", "ep-nop-eval")]

    # 2. agent episode succeeds end-to-end across two sequential isolated containers
    events.clear()
    ep = await sandbox.run_episode(
        task_dir,
        session_id="ep-agent",
        work_dir=tmp_path / "run_agent",
        mode="agent",
        model=ModelEndpoint(
            model_name="qwen3-coder",
            base_url="http://127.0.0.1:8200/r/ep-agent/agent/solver",
            api_key="rl-token",
            harness="claude-code",
        ),
    )
    assert ep.graded is True and ep.passed is True
    assert ep.verify.score == 1.0
    assert ep.verify.performance == {"geomean_speedup": 1.65}
    # Reverse tunnel override preserves the gateway path prefix `/r/ep-agent/agent/solver`
    assert "BASE=http://127.0.0.1:18100/r/ep-agent/agent/solver" in ep.agent.stdout
    # Pure sources + performance.json collected (build/ excluded) and native Claude session jsonl pulled
    assert (ep.work_dir / "artifacts/model_new_ascendc.py").is_file()
    assert (ep.work_dir / "artifacts/kernel/op.cpp").is_file()
    assert (ep.work_dir / "artifacts/performance.json").is_file()
    assert not (ep.work_dir / "artifacts/kernel/build").exists()
    assert "model_new_ascendc.py" in ep.agent.collected_files
    assert "kernel/op.cpp" in ep.agent.collected_files
    assert "performance.json" in ep.agent.collected_files
    assert ep.agent.collect_error == ""
    assert len(ep.agent.claude_sessions) == 1
    # Skills provisioned under .claude/skills/ with case-simplifier excluded
    agent_ws = tmp_path / "ctr_ep-agent/ws"
    assert (agent_ws / ".claude/skills/npu-arch/SKILL.md").is_file()
    assert not (agent_ws / ".claude/skills/tilelang2ascend-case-simplifier").exists()
    assert not (agent_ws / ".claude/skills/ascendc-case-simplifier").exists()
    # Agent container was stopped BEFORE separate verifier container started (peak = 1 container)
    assert events == [
        ("start", "ep-agent"),
        ("stop", "ep-agent"),
        ("start", "ep-agent-eval"),
        ("stop", "ep-agent-eval"),
    ]


async def test_host_process_gateway_starts_serves_health_and_stops_without_docker(tmp_path):
    """When `harbor.gateway_process: true`, `Deployment.gateway()` starts a pure-Python host
    gateway process (zero Docker calls) and `stop()` terminates it cleanly."""
    import socket
    from conftest import run_at
    from trajevo.agents.deployment import Deployment, stop as stop_deployment

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        free_port = sock.getsockname()[1]

    cfg = config(harbor={"gateway_process": True, "gateway_port": free_port})
    store = run_at(tmp_path, cfg, directions=[
        {"id": "ops", "title": "ops", "brief": "ops", "count": 1, "source": "import"}], target=1)
    dep = Deployment(store, cfg)
    service = await dep.gateway()
    try:
        assert service["port"] == free_port
        assert service["mode"] == "process"
        # No OS symlinks are created (Windows compatibility — avoids WinError 1314)
        assert not (store.layout.private / "gateway-records/trials").is_symlink()
        gw_cfg = json.loads((store.layout.gateway_config / "gateway.json").read_text(encoding="utf-8"))
        assert gw_cfg["log_group_dirs"]["trials"] == str(store.layout.trial_calls)
        assert gw_cfg["log_group_dirs"]["sessions"] == str(store.layout.session_calls)
        # Verify Gateway routes trial logs directly to `store.layout.trial_calls`
        from trajevo.data.gateway import Gateway, load_gateway_config
        loaded_gw = load_gateway_config(store.layout.gateway_config / "gateway.json")
        gw_obj = Gateway(loaded_gw.endpoints, loaded_gw.log_dir, log_group_dirs=loaded_gw.log_group_dirs)
        assert gw_obj.log_path("run-1", "solver") == store.layout.trial_calls / "run-1.jsonl"
        assert gw_obj.log_path("sess-1", "desk") == store.layout.session_calls / "sess-1.jsonl"
        # Idempotent second call reuses the running process
        again = await dep.gateway()
        assert again["port"] == free_port
    finally:
        await stop_deployment(store, terminate_evaluations=True)
    gw_pid_file = store.layout.jobs / f"trajevo-{store.data['id']}-gateway.pid.json"
    assert gw_pid_file.is_file()
    assert json.loads(gw_pid_file.read_text(encoding="utf-8")).get("running") is False


async def test_concurrent_processes_reusing_gateway_update_snapshot_and_merge_manifest(tmp_path):
    """Regression for multi-process `trajevo import` sharing one run:
    Process B loads `run.json` before Process A starts the host-process gateway (so Process B holds
    an empty `services: {}` snapshot). When Process B enters `gateway()` and hits the reuse branch,
    it must reload + merge `services.gateway` into its own `store.data` without clobbering fields
    written by Process A, so `model_env()` never raises `KeyError: 'gateway'`."""
    import socket
    from conftest import run_at
    from trajevo.agents.deployment import Deployment, stop as stop_deployment
    from trajevo.core.state import Store

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        free_port = sock.getsockname()[1]

    cfg = config(harbor={"gateway_process": True, "gateway_port": free_port})
    store_a = run_at(tmp_path, cfg, directions=[
        {"id": "ops", "title": "ops", "brief": "ops", "count": 1, "source": "import"}], target=1)
    # Process B and Process C open `run.json` BEFORE Process A starts the gateway.
    store_b = Store(store_a.root)
    store_c = Store(store_a.root)
    assert "gateway" not in store_b.data["services"]
    assert "gateway" not in store_c.data["services"]

    dep_a = Deployment(store_a, cfg)
    dep_b = Deployment(store_b, cfg)
    dep_c = Deployment(store_c, cfg)
    try:
        svc_a = await dep_a.gateway()
        assert svc_a["port"] == free_port
        # Process A also writes another manifest field meanwhile; Process B must merge, not clobber.
        store_a.update(custom_marker="from-process-a")

        # Process B takes the reuse path (gateway process already alive & config unchanged).
        svc_b = await dep_b.gateway()
        assert svc_b["port"] == free_port
        assert store_b.data["services"]["gateway"]["port"] == free_port
        assert store_b.data.get("custom_marker") == "from-process-a"
        env_b = dep_b.model_env("solver", "job-b", local=True)
        assert f":{free_port}/r/job-b/agent/solver" in env_b["ANTHROPIC_BASE_URL"]

        # Process C never called `gateway()`, still holding a stale empty snapshot:
        # `model_env()` and `gateway_port()` must reload from disk and still succeed.
        assert "gateway" not in store_c.data["services"]
        env_c = dep_c.model_env("judge", "job-c", local=True)
        assert f":{free_port}/r/job-c/agent/judge" in env_c["ANTHROPIC_BASE_URL"]
        assert dep_c.gateway_port() == free_port
    finally:
        await stop_deployment(store_a, terminate_evaluations=True)


async def test_trial_wait_drained_reloads_stale_snapshot_and_falls_back_to_gateway_port(tmp_path, monkeypatch):
    """`Trials.trial()` must reload `run.json` before calling `wait_drained()` and fall back to
    `config.harbor.gateway_port` in host-process mode so a stale snapshot never causes KeyError."""
    from conftest import run_at
    from trajevo.core.state import Store
    from trajevo.harness.trial import Trials

    cfg = config(harbor={"gateway_process": True, "gateway_port": 18299})
    store = run_at(tmp_path, cfg, directions=[
        {"id": "ops", "title": "ops", "brief": "ops", "count": 1, "source": "import"}], target=1)
    stale = Store(store.root)
    assert "gateway" not in stale.data["services"]

    seen_bases: list[str] = []

    async def fake_wait_drained(base: str, job_id: str, timeout_s: float = 30) -> bool:
        seen_bases.append(base)
        return True

    async def fake_judged(*args, **kwargs):
        return {"graded": True, "passed": True, "score": 1.0, "stop_reason": "end_turn"}

    monkeypatch.setattr("trajevo.harness.trial.wait_drained", fake_wait_drained)
    trials = Trials(stale, cfg, deployment=None)  # type: ignore[arg-type]
    monkeypatch.setattr(trials, "judged", fake_judged)

    # Case 1: `run.json` has no `services.gateway` yet -> falls back to `config.harbor.gateway_port`.
    res1 = await trials.trial("k1", "solver-001", tmp_path, tmp_path, {}, {}, "tool_calling")
    assert res1["graded"] is True
    assert seen_bases[-1] == "http://127.0.0.1:18299"

    # Case 2: Another process wrote port 18355 into `run.json` while `stale` still had empty cache.
    store.update(services={"gateway": {"container": "gw", "port": 18355, "mode": "process"}})
    stale.data["services"] = {}
    res2 = await trials.trial("k2", "solver-001", tmp_path, tmp_path, {}, {}, "tool_calling")
    assert res2["graded"] is True
    assert seen_bases[-1] == "http://127.0.0.1:18355"


async def test_slot_releases_lock_even_if_note_unlink_fails(tmp_path, monkeypatch):
    """If another process holds the slot note JSON open on Windows and `note.unlink()` raises
    `PermissionError`, `slot()` must still release the underlying FileLock so the slot never jams."""
    from trajevo.core import slots

    slots_dir = tmp_path / "slots"
    real_unlink = Path.unlink

    def failing_unlink(self, *args, **kwargs):
        if self.suffix == ".json":
            raise PermissionError("simulated Windows reader lock")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    async with slots.slot(slots_dir, "harbor", lambda: 1, what="job-1", label="polar:remote_ssh") as idx:
        assert idx == 0
        assert slots.busy(slots_dir, "harbor", 1) == 1
    assert slots.busy(slots_dir, "harbor", 1) == 0


async def test_polar_remote_ssh_respects_custom_session_dir_and_windows_no_fcntl(tmp_path, monkeypatch):
    """Verify:
    1. `RemoteSshRuntime` consumes `ssh.session_dir` for all session/log/artifact/exec_job dirs
       (fixing non-root containers such as `ma-user` that cannot `mkdir /polar`), while keeping
       `/polar/session` as default.
    2. `polar.runtime.ascend` gracefully imports when `fcntl` is unavailable (Windows hosts)."""
    import importlib
    from ascendc_sandbox.sandbox import ensure_polar_importable

    ensure_polar_importable()
    from polar.runtime import ExecResult as PolarExecResult, RemoteSshRuntime, RuntimeSpec
    from polar.runtime.base import RUNTIME_SESSION_DIR

    pem = tmp_path / "id.pem"
    pem.write_text("-----BEGIN PRIVATE KEY-----\nfake\n-----END PRIVATE KEY-----\n", encoding="utf-8")

    # Default (no session_dir): keeps `/polar/session`
    default_rt = RemoteSshRuntime(
        RuntimeSpec(
            backend="remote_ssh",
            image="cann:8",
            workdir="/home/ma-user/workspace",
            kwargs={
                "rest_api": {"base_url": "https://sandbox.invalid/api"},
                "ssh": {"pem_path": str(pem), "user": "root"},
            },
        ),
        session_id="sess-default",
        session_dir=tmp_path / "default",
    )
    assert default_rt.runtime_session_dir == RUNTIME_SESSION_DIR
    assert default_rt._exec_jobs_dir == f"{RUNTIME_SESSION_DIR}/.exec_jobs"
    assert RUNTIME_SESSION_DIR in default_rt._workspace_reset_dirs()

    # Custom non-root session_dir (trailing slash normalized)
    custom_root = "/home/ma-user/polar/session"
    custom_rt = RemoteSshRuntime(
        RuntimeSpec(
            backend="remote_ssh",
            image="cann:8",
            workdir="/home/ma-user/workspace",
            kwargs={
                "rest_api": {"base_url": "https://sandbox.invalid/api"},
                "ssh": {
                    "pem_path": str(pem),
                    "user": "ma-user",
                    "session_dir": custom_root + "/",
                },
            },
        ),
        session_id="sess-custom",
        session_dir=tmp_path / "custom",
    )
    assert custom_rt.runtime_session_dir == custom_root
    assert custom_rt.runtime_artifacts_dir == f"{custom_root}/artifacts"
    assert custom_rt.runtime_logs_dir == f"{custom_root}/logs"
    assert custom_rt.runtime_agent_log_dir == f"{custom_root}/logs/agent"
    assert custom_rt._exec_jobs_dir == f"{custom_root}/.exec_jobs"
    assert custom_rt._workspace_reset_dirs() == [custom_root, "/home/ma-user/workspace"]

    seen_cmds: list[str] = []

    async def fake_exec_direct(cmd: str, *, cwd=None, env=None, timeout_sec=None):
        seen_cmds.append(cmd)
        return PolarExecResult(return_code=0, stdout="", stderr="")

    monkeypatch.setattr(custom_rt, "_exec_direct", fake_exec_direct)
    await custom_rt._ensure_remote_session_dirs()
    assert len(seen_cmds) == 1
    mkdir_tokens = seen_cmds[0].split()
    assert custom_root in mkdir_tokens
    assert f"{custom_root}/.exec_jobs" in mkdir_tokens
    assert not any(tok.startswith("/polar/") for tok in mkdir_tokens)

    # Simulate Windows host without `fcntl`: reloading `polar.runtime.ascend` must succeed
    import polar.runtime.ascend as ascend_mod

    monkeypatch.setitem(sys.modules, "fcntl", None)
    reloaded = importlib.reload(ascend_mod)
    assert reloaded.fcntl is None
    monkeypatch.undo()
    importlib.reload(ascend_mod)



