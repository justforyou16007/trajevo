"""Start one direction session of ``trajevo data`` in a container (hub.env_command).

    python run_env.py --config exec.yaml --work DIR --prompt FILE --model M --port P --token T \
                      --direction D --skills JSON --out DIR

The work dir is bind-mounted at /work (the session's cwd); the session reaches the hub through
host.docker.internal:P (trajevo-env) and the model through the recording gateway of this
script (key injected here, a placeholder in the container). The container has the network
(collecting needs it) but no Docker: attempts run in containers the hub starts.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, ConfigDict

HERE = Path(__file__).resolve().parent
IMAGES = HERE.parent / "images"
sys.path.insert(0, str(HERE.parent.parent / "exec-local" / "scripts"))
sys.path.insert(0, str(HERE.parent.parent / "exec-docker" / "scripts"))
from gateway import Gateway, wait_drained  # noqa: E402
from run import PLACEHOLDER_TOKEN, QUIET_ENV, ExecError, served_model  # noqa: E402
from run_docker import DockerExecConfig, _docker, load_exec_config  # noqa: E402

from trajevo.fsutil import write_json  # noqa: E402


class EnvSection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    cpus: float | None = 1
    memory: str | None = "1500m"
    endpoint: str = "main"
    user: str = "agent"
    home: str = "/home/agent"
    argv: list[str] = ["claude", "-p", "--output-format", "json", "--permission-mode", "bypassPermissions",
                       "--settings", "{settings}"]
    settings: dict = {}


class EnvExecConfig(DockerExecConfig):
    env: EnvSection = EnvSection()


def env_image() -> str:
    content = (IMAGES / "env.Dockerfile").read_bytes() + (HERE / "trajevo_env.py").read_bytes()
    tag = f"trajevo-env:{hashlib.sha256(content).hexdigest()[:10]}"
    if _docker("image", "inspect", tag, check=False).returncode != 0:
        with tempfile.TemporaryDirectory(dir=HERE.parent) as context:
            shutil.copyfile(HERE / "trajevo_env.py", Path(context) / "trajevo_env.py")
            _docker("build", "-t", tag, "-f", str(IMAGES / "env.Dockerfile"), context, timeout=7200)
    return tag


async def run(args: argparse.Namespace) -> int:
    cfg = load_exec_config(args.config, EnvExecConfig)
    assert isinstance(cfg, EnvExecConfig)
    e = cfg.env
    if e.endpoint not in cfg.endpoints:
        raise ExecError(f"env.endpoint {e.endpoint!r} is not one of {sorted(cfg.endpoints)}")
    args.out.mkdir(parents=True, exist_ok=True)
    logs = Path(tempfile.mkdtemp(prefix="trajevo-envgw-"))
    endpoints = dict(cfg.endpoints)
    endpoints[e.endpoint] = endpoints[e.endpoint].model_copy(
        update={"model": endpoints[e.endpoint].model or served_model(args.model)})
    gateway = Gateway(endpoints, logs, allowed_paths=cfg.allowed_paths)
    await gateway.start("127.0.0.1", 0)
    run_id = f"env-{args.direction}-{hashlib.sha256(str(args.out).encode()).hexdigest()[:8]}"
    name = f"trajevo-env-{run_id}"
    image = await asyncio.to_thread(env_image)
    stage = Path(tempfile.mkdtemp(prefix="trajevo-env-"))
    code = 1
    try:
        config_home = PurePosixPath(e.home) / ".trajevo"
        base = f"http://host.docker.internal:{gateway.port}/r/{run_id}/agent/{e.endpoint}"
        settings = {**json.loads(json.dumps(e.settings)), "model": args.model,
                    "env": {**QUIET_ENV, "ANTHROPIC_BASE_URL": base, "ANTHROPIC_AUTH_TOKEN": PLACEHOLDER_TOKEN,
                            "ANTHROPIC_MODEL": args.model}}
        write_json(stage / "config" / "settings.json", settings)
        for skill in json.loads(args.skills or "[]"):
            shutil.copytree(skill, stage / "config" / "skills" / Path(skill).name)
        limits = [*(["--cpus", str(e.cpus)] if e.cpus else []), *(["--memory", e.memory] if e.memory else [])]
        mount = f"type=bind,source={args.work.resolve()},target=/work"
        _docker("run", "-d", "--init", "--name", name, "--add-host", "host.docker.internal:host-gateway", *limits,
                "--mount", mount, image, "sleep", "infinity")
        _docker("exec", "-u", "root", name, "mkdir", "-p", str(config_home))
        _docker("cp", f"{stage / 'config'}/.", f"{name}:{config_home}/")
        _docker("exec", "-u", "root", name, "chown", "-R", f"{e.user}:{e.user}", str(config_home), "/work")
        env = {"HOME": e.home, "CLAUDE_CONFIG_DIR": str(config_home), "TMPDIR": "/tmp",
               "TRAJEVO_ENV_URL": f"http://host.docker.internal:{args.port}", "TRAJEVO_ENV_TOKEN": args.token,
               "TRAJEVO_ENV_DIRECTION": args.direction}
        argv = [a.replace("{settings}", f"{config_home}/settings.json") for a in e.argv]
        command = ["docker", "exec", "-i", "-u", e.user, "-w", "/work"]
        for key, value in env.items():
            command += ["-e", f"{key}={value}"]
        prompt = args.prompt.read_text(encoding="utf-8")
        proc = await asyncio.create_subprocess_exec(*command, name, *argv, stdin=subprocess.PIPE,
                                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout, stderr = await proc.communicate(prompt.encode("utf-8"))
        (args.out / "session.stdout.json").write_bytes(stdout)
        (args.out / "session.stderr.log").write_bytes(stderr)
        code = proc.returncode or 0
    finally:
        await wait_drained(f"http://127.0.0.1:{gateway.port}", run_id)
        await gateway.stop()
        log = gateway.log_path(run_id)
        if log.exists():
            shutil.copyfile(log, args.out / "gateway.jsonl")
        _docker("rm", "-f", name, check=False)
        shutil.rmtree(stage, ignore_errors=True)
        shutil.rmtree(logs, ignore_errors=True)
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--prompt", required=True, type=Path)
    parser.add_argument("--model", required=True)
    parser.add_argument("--port", required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--direction", required=True)
    parser.add_argument("--skills", default="[]")
    parser.add_argument("--out", required=True, type=Path)
    return asyncio.run(run(parser.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
