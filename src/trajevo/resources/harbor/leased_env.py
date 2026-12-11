"""Harbor `BaseEnvironment` adapter backed entirely by `polar.runtime.RemoteSshRuntime`
from the `third_party/ProRL-Agent-Server` git submodule.

All RESTful container lifecycle calls (async create / status poll / ssh info / stop / delete,
recreate-on-failure retry), SSH+PEM disconnect recovery (reverse-tunnel watchdog, tar-stream retry
on rc=255, session-detached `exec()`), and optional `fast_init` reusable container pooling are
delegated directly to `polar.runtime` — this module contains zero custom HTTP or SSH transport
logic.

Harbor runs in its own process, so settings cross via environment variables:

    TRAJEVO_POLAR_RUNTIME_KWARGS  JSON dict passed to `RuntimeSpec(backend="remote_ssh", kwargs=...)`
                                  (`rest_api`, `ssh`, `fast_init`, `gateway_url`)
    TRAJEVO_SANDBOX_IMAGE         container image when the task does not specify one
    TRAJEVO_SANDBOX_WORKDIR       remote workspace directory (default /opt/workspace/agent_workdir)
    TRAJEVO_SANDBOX_SKILLS        optional skills archive (.tar.gz) or directory provisioned to
                                  `.cannbot/skills/` (never `.claude/skills/`)
    TRAJEVO_SANDBOX_INSTALL       optional setup commands run after container start, one per line
    TRAJEVO_SANDBOX_TIMEOUT       timeout in seconds for prepare/install commands (default 120)
"""
from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path, PurePosixPath
import shlex
import sys
import tarfile
import tempfile

# Make the bundled git submodule importable even when Harbor invokes this module directly.
_SUBMODULE_SRC = Path(__file__).resolve().parents[4] / "third_party/ProRL-Agent-Server/src"
if _SUBMODULE_SRC.is_dir() and str(_SUBMODULE_SRC) not in sys.path:
    sys.path.insert(0, str(_SUBMODULE_SRC))

from harbor.environments.base import BaseEnvironment, ExecResult
from polar.runtime import RemoteSshRuntime, RuntimeSpec, create_runtime

DEFAULT_WORKDIR = "/opt/workspace/agent_workdir"
EXCLUDED_SKILLS = frozenset({
    "tilelang2ascend-case-simplifier",
    "ascendc-case-simplifier",
    "tilelang2ascend-trace-recorder",
    "tilelang2ascendc-knowledge",
    "tilelang-op-test-design",
    "ascendc-testcase-design",
})


class ProviderError(RuntimeError):
    """The remote Polar runtime could not start or prepare an environment."""


def setting(name: str, fallback: str = "") -> str:
    return os.environ.get(f"TRAJEVO_SANDBOX_{name}", "") or fallback


def shell_path(path: str) -> str:
    """Quote a remote POSIX path while preserving leading `~` or `~/` home expansion."""
    if path == "~":
        return '"$HOME"'
    if path.startswith("~/"):
        return f'"$HOME"/{shlex.quote(path[2:])}'
    return shlex.quote(path)


def pack_skills_directory(source: Path) -> bytes:
    """Pack a host `cannbot-skills` checkout or flat skills directory into the layout `install_skills`
    expects (`ops/<name>`, `community/ops/<name>`, or `local/<name>`), dereferencing internal
    symlinks and excluding retired/redundant skills (`EXCLUDED_SKILLS`)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", dereference=True) as archive:
        if (source / "ops").is_dir() or (source / "community/ops").is_dir():
            for group in ("ops", "community/ops"):
                root = source / group
                if not root.is_dir():
                    continue
                for child in sorted(root.iterdir()):
                    if child.is_dir() and child.name not in EXCLUDED_SKILLS and "triton" not in child.name.lower():
                        archive.add(child, arcname=f"{group}/{child.name}")
            if (source / "scripts").exists():
                archive.add(source / "scripts", arcname="scripts")
        else:
            for child in sorted(source.iterdir()):
                if child.is_dir() and child.name not in EXCLUDED_SKILLS and "triton" not in child.name.lower():
                    archive.add(child, arcname=f"local/{child.name}")
    return buffer.getvalue()


def _load_polar_kwargs() -> dict:
    raw = os.environ.get("TRAJEVO_POLAR_RUNTIME_KWARGS", "").strip()
    if not raw:
        raise ValueError(
            "TRAJEVO_POLAR_RUNTIME_KWARGS is not set: configure kernel.sandbox for polar.runtime"
        )
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"TRAJEVO_POLAR_RUNTIME_KWARGS is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("TRAJEVO_POLAR_RUNTIME_KWARGS must be a JSON object")
    return parsed


class LeasedEnvironment(BaseEnvironment):
    """Harbor environment delegating container lifecycle, SSH recovery, detached exec, file sync,
    and optional `fast_init` pooling to `polar.runtime.RemoteSshRuntime`."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.runtime: RemoteSshRuntime | None = None
        self._resolved_workdir: str | None = None
        self._session_dir: Path | None = None

    @staticmethod
    def type() -> str:
        return "leased"

    def _validate_definition(self):
        _load_polar_kwargs()

    def _build_runtime(self, image: str) -> RemoteSshRuntime:
        polar_kwargs = _load_polar_kwargs()
        session_dir = Path(tempfile.mkdtemp(prefix=f"trajevo_polar_{self.environment_name}_"))
        self._session_dir = session_dir
        spec = RuntimeSpec(
            backend="remote_ssh",
            image=image,
            workdir=self.workdir(),
            kwargs=polar_kwargs,
        )
        rt = create_runtime(spec, session_id=str(self.environment_name), session_dir=session_dir)
        assert isinstance(rt, RemoteSshRuntime)
        return rt

    # --- lifecycle ---------------------------------------------------------------------------

    async def start(self, force_build: bool) -> None:
        image = getattr(self.task_env_config, "docker_image", None) or setting("IMAGE")
        if not image:
            raise ValueError(
                "this environment is started from an image: give the task an "
                "`[environment].docker_image` or set kernel.sandbox.image"
            )
        self.runtime = self._build_runtime(image)
        try:
            await self.runtime.start()
            await self.prepare()
            await self._upload_environment_dir_after_start()
            if getattr(self, "_enable_environment_dir_upload", True):
                await self.install_skills()
        except BaseException:
            await self.stop(delete=True)
            raise

    async def prepare(self) -> None:
        """Empty the workspace and run configured install commands inside the Polar runtime."""
        if self.runtime is None:
            raise ProviderError("this environment has not been started")
        raw = self.workdir()
        where = shell_path(raw)
        timeout = float(setting("TIMEOUT", "120"))
        res = await self.runtime.exec(
            f"rm -rf {where} && mkdir -p {where} && cd {where} && pwd",
            cwd="/",
            timeout_sec=timeout,
        )
        if res.return_code != 0:
            raise ProviderError(f"the workspace could not be emptied: {(res.stderr or '')[-500:]}")
        resolved = (res.stdout or "").strip().splitlines()
        if resolved:
            self._resolved_workdir = resolved[-1].strip()
        for command in [line for line in setting("INSTALL").splitlines() if line.strip()]:
            step = await self.runtime.exec(command, cwd=self.workdir(), timeout_sec=timeout)
            if step.return_code != 0:
                raise ProviderError(
                    f"the environment could not be prepared: {command}: {(step.stderr or step.stdout or '')[-500:]}"
                )

    async def install_skills(self) -> None:
        """Provision local reference manuals & evaluation scripts under `.cannbot/skills/` (plus
        `ops/` and `community/ops/` for relative script imports). Deliberately installs NOTHING
        under `.claude/skills/` or `~/.claude/skills/` so system prompts stay clean."""
        if self.runtime is None:
            raise ProviderError("this environment has not been started")
        configured = setting("SKILLS")
        if not configured:
            return
        source = Path(configured).expanduser()
        if not source.exists():
            raise ProviderError(f"configured skills source does not exist: {source}")
        payload = await asyncio.to_thread(
            source.read_bytes if source.is_file() else lambda: pack_skills_directory(source)
        )
        remote_tar = f"{self.workdir().rstrip('/')}/.cannbot-skills.tar.gz"
        with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tmp:
            tmp.write(payload)
            tmp_path = Path(tmp.name)
        try:
            await self.runtime.upload_file(str(tmp_path), remote_tar)
        finally:
            tmp_path.unlink(missing_ok=True)

        where = shell_path(self.workdir())
        q_tar = shlex.quote(remote_tar)
        script = (
            f"set -e; cd {where}; "
            "rm -rf .cannbot-bundle .cannbot/skills .claude/skills \"$HOME/.claude/skills\"; "
            "mkdir -p .cannbot-bundle .cannbot/skills; "
            f"tar -xzf {q_tar} -C .cannbot-bundle; rm -f {q_tar}; "
            "if [ -d .cannbot-bundle/ops ]; then rm -rf ops && mv .cannbot-bundle/ops ops; fi; "
            "if [ -d .cannbot-bundle/community/ops ]; then mkdir -p community && rm -rf community/ops && mv .cannbot-bundle/community/ops community/ops; fi; "
            "if [ -d .cannbot-bundle/scripts ]; then mkdir -p .cannbot/scripts && cp -r .cannbot-bundle/scripts/. .cannbot/scripts/ && chmod +x .cannbot/scripts/*.sh 2>/dev/null || true; fi; "
            "for grp in ops community/ops .cannbot-bundle/local; do "
            "  if [ -d \"$grp\" ]; then "
            "    for s in \"$grp\"/*; do "
            "      [ -d \"$s\" ] || continue; "
            "      name=$(basename \"$s\"); "
            "      if [ \"$grp\" = \".cannbot-bundle/local\" ]; then "
            "        rm -rf \".cannbot/skills/$name\" && mv \"$s\" \".cannbot/skills/$name\"; "
            "      else "
            "        ln -sfn \"$(cd \"$s\" && pwd)\" \".cannbot/skills/$name\"; "
            "      fi; "
            "    done; "
            "  fi; "
            "done; "
            "rm -rf .cannbot-bundle"
        )
        res = await self.runtime.exec(script, cwd=self.workdir(), timeout_sec=float(setting("TIMEOUT", "120")))
        if res.return_code != 0:
            raise ProviderError(
                f"cannot install skills in the environment: {(res.stderr or res.stdout or '')[-500:]}"
            )

    async def stop(self, delete: bool):
        runtime = self.runtime
        self.runtime = None
        self._resolved_workdir = None
        if runtime is not None:
            await runtime.stop()

    # --- reaching it -------------------------------------------------------------------------

    def workdir(self) -> str:
        if self._resolved_workdir:
            return self._resolved_workdir
        configured = getattr(self.task_env_config, "workdir", None)
        if configured:
            return str(configured)
        return setting("WORKDIR", DEFAULT_WORKDIR)

    def resolve_remote(self, path: str) -> str:
        """Resolve relative container paths (such as Harbor artifact entries) against `workdir()`."""
        if not path or path == ".":
            return self.workdir()
        if path.startswith(("/", "~")):
            return path
        return f"{self.workdir().rstrip('/')}/{path}"

    async def exec(self, command: str, cwd: str | None = None, env: dict | None = None,
                   timeout_sec: int | None = None, user: str | int | None = None) -> ExecResult:
        if self.runtime is None:
            raise ProviderError("this environment has not been started")
        target_cwd = self.resolve_remote(cwd) if cwd else self.workdir()
        run_cmd = command
        if user is not None:
            run_cmd = f"su - {shlex.quote(str(user))} -c {shlex.quote(command)}"
        res = await self.runtime.exec(
            run_cmd,
            cwd=target_cwd,
            env={k: str(v) for k, v in (env or {}).items()} if env else None,
            timeout_sec=float(timeout_sec) if timeout_sec else None,
        )
        return ExecResult(
            stdout=res.stdout or "",
            stderr=res.stderr or "",
            return_code=res.return_code,
        )

    # --- files -------------------------------------------------------------------------------

    async def upload_file(self, source_path, target_path: str):
        if self.runtime is None:
            raise ProviderError("this environment has not been started")
        remote = PurePosixPath(self.resolve_remote(target_path)).as_posix()
        await self.runtime.upload_file(str(Path(source_path)), remote)

    async def upload_dir(self, source_dir, target_dir: str):
        if self.runtime is None:
            raise ProviderError("this environment has not been started")
        await self.runtime.upload_dir(str(Path(source_dir)), self.resolve_remote(target_dir))

    async def download_file(self, source_path: str, target_path):
        if self.runtime is None:
            raise ProviderError("this environment has not been started")
        await self.runtime.download_file(self.resolve_remote(source_path), str(Path(target_path)))

    async def download_dir(self, source_dir: str, target_dir):
        if self.runtime is None:
            raise ProviderError("this environment has not been started")
        await self.runtime.download_dir(self.resolve_remote(source_dir), str(Path(target_dir)))
