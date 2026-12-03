"""A Harbor environment that a provider starts for us and we reach over SSH.

Harbor is told to use this by import path, so nothing of Harbor is patched: it keeps its agent, its
artifacts, its separate verifier and its judging, and only the question of where a container comes
from is answered differently. A provider starts one from a Docker image on a machine that holds an
accelerator; files and commands travel over SSH to the address it hands back.

What this buys is the only thing that matters for the data. The agent runs **inside** the
environment, on the machine with the device, so a trajectory records `cmake`, `make` and
`bash evaluate_ascendc.sh` — what someone writing an operator actually types. An agent that had to
send its work elsewhere to build it would teach a model to use a tool that exists nowhere but here.

Harbor runs in a process of its own, installed beside TrajEvo rather than inside it, so this file
imports nothing of TrajEvo and nothing Harbor does not already have: the standard library, and
Harbor's own base class. Its settings arrive as environment variables, which is all that crosses
into that process.

    TRAJEVO_SANDBOX_URL        the provider's base URL
    TRAJEVO_SANDBOX_TOKEN      bearer token for it, if it wants one
    TRAJEVO_SANDBOX_IMAGE      image to start, when the task names none
    TRAJEVO_SANDBOX_WORKDIR    emptied and filled again for every environment (default ~/workspace)
    TRAJEVO_SANDBOX_SKILLS     optional skills archive (.tar.gz) or directory provisioned into workdir
    TRAJEVO_SANDBOX_KEY        private key (PEM) for reaching environments over ssh
    TRAJEVO_SANDBOX_SSH_OPTS   extra ssh arguments, space separated
    TRAJEVO_SANDBOX_INSTALL    commands run in every new environment, one per line
    TRAJEVO_SANDBOX_CREATE     JSON object merged into the create call
    TRAJEVO_SANDBOX_TIMEOUT    seconds for one API call (default 120)
    TRAJEVO_SANDBOX_READY      seconds to wait for a started environment (default 600)

**The REST calls are a placeholder.** Their shape is the contract the rest of this is written
against — create returns something addressable by SSH, destroy takes it away — but the paths and
payloads are invented. Replacing them means editing `Provider` below and nothing else.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path, PurePosixPath
import shlex
import tarfile
import time
import urllib.error
import urllib.request

from harbor.environments.base import BaseEnvironment, ExecResult

DEFAULT_WORKDIR = "~/workspace"
EXCLUDED_SKILLS = frozenset({"tilelang2ascend-case-simplifier", "ascendc-case-simplifier"})


class ProviderError(RuntimeError):
    """The provider could not give us an environment. Nothing about a task follows from it."""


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
    expects (`ops/<name>`, `community/ops/<name>`, or `local/<name>`), dereferencing internal symlinks,
    excluding any test-case simplification skills, and always layering TrajEvo's unified
    `ascendc-testcase-design` skill when present beside this package."""
    builtin_testcase_skill = Path(__file__).resolve().parents[1] / "skills/ascendc-testcase-design"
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
            for extra in ("knowledge", "scripts"):
                if (source / extra).exists():
                    archive.add(source / extra, arcname=extra)
            if builtin_testcase_skill.is_dir() and not (source / "local/ascendc-testcase-design").is_dir():
                archive.add(builtin_testcase_skill, arcname="local/ascendc-testcase-design")
        else:
            seen_local = set()
            for child in sorted(source.iterdir()):
                if child.is_dir() and child.name not in EXCLUDED_SKILLS and "triton" not in child.name.lower():
                    archive.add(child, arcname=f"local/{child.name}")
                    seen_local.add(child.name)
            if builtin_testcase_skill.is_dir() and "ascendc-testcase-design" not in seen_local:
                archive.add(builtin_testcase_skill, arcname="local/ascendc-testcase-design")
    return buffer.getvalue()


class Sandbox:
    """A started environment, as the provider describes it: an address to reach it at, and an id to
    take it away by."""

    def __init__(self, reply: dict):
        missing = [key for key in ("id", "host") if not reply.get(key)]
        if missing:
            raise ProviderError(f"the provider's reply names no {', '.join(missing)}: {reply}")
        self.id = str(reply["id"])
        self.host = str(reply["host"])
        self.port = int(reply.get("port") or 22)
        self.workdir = str(reply.get("workdir") or setting("WORKDIR", DEFAULT_WORKDIR))

    @property
    def label(self) -> str:
        return f"{self.host}:{self.port}/{self.id}"


class Provider:
    """The REST API that owns the machines. Three calls; everything else is SSH."""

    def call(self, method: str, path: str, body: dict | None = None) -> dict:
        url = setting("URL").rstrip("/") + path
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        if token := setting("TOKEN"):
            request.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(request, timeout=float(setting("TIMEOUT", "120"))) as response:
                text = response.read().decode("utf-8", "replace")
                return json.loads(text) if text.strip() else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            raise ProviderError(f"{method} {path} failed ({exc.code}): {detail}") from exc
        except urllib.error.URLError as exc:
            raise ProviderError(f"cannot reach the sandbox provider at {url}: {exc.reason}") from exc
        except ValueError as exc:
            raise ProviderError(f"{method} {path} did not answer with JSON: {exc}") from exc

    # --- placeholder: the three calls a real provider has to answer -------------------------

    def create(self, image: str, label: str) -> Sandbox:
        """Start an environment from `image`. The reply must say how to reach it over SSH."""
        extra = json.loads(setting("CREATE", "{}") or "{}")
        return Sandbox(self.call("POST", "/sandboxes", {"image": image, "label": label, **extra}))

    def destroy(self, sandbox: Sandbox) -> None:
        """Take it away. What was in it goes with it; nothing of one task reaches the next."""
        self.call("DELETE", f"/sandboxes/{sandbox.id}")

    def wait_ready(self, sandbox: Sandbox) -> None:
        """Wait until it answers. Starting a container is not instant, and a first command that
        arrives too early fails as though the task had."""
        deadline = time.monotonic() + float(setting("READY", "600"))
        while True:
            try:
                state = self.call("GET", f"/sandboxes/{sandbox.id}").get("state")
            except ProviderError:
                state = None
            if state in (None, "ready", "running"):
                return
            if time.monotonic() > deadline:
                raise ProviderError(f"{sandbox.label} was not ready within "
                                    f"{setting('READY', '600')}s (state {state!r})")
            time.sleep(2)


class LeasedEnvironment(BaseEnvironment):
    """One environment of a trial, started by the provider and reached over SSH."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sandbox: Sandbox | None = None
        self.provider = Provider()
        self._resolved_workdir: str | None = None

    @staticmethod
    def type() -> str:
        return "leased"

    def _validate_definition(self):
        """Harbor's own checks on the task have already run; what is left is the one thing only
        this environment knows."""
        if not setting("URL"):
            raise ValueError("TRAJEVO_SANDBOX_URL is not set: there is no provider to start an "
                             "environment from")

    # --- lifecycle ---------------------------------------------------------------------------

    async def start(self, force_build: bool) -> None:
        image = getattr(self.task_env_config, "docker_image", None) or setting("IMAGE")
        if not image:
            raise ValueError("this environment is started from an image: give the task an "
                             "`[environment].docker_image` or set kernel.sandbox.image")
        self.sandbox = await asyncio.to_thread(self.provider.create, image, self.environment_name)
        try:
            await asyncio.to_thread(self.provider.wait_ready, self.sandbox)
            await self.prepare()
            await self._upload_environment_dir_after_start()
            if getattr(self, "_enable_environment_dir_upload", True):
                await self.install_skills()
        except BaseException:
            # A half-prepared environment is nobody's; it goes back before the failure is reported.
            await self.stop(delete=True)
            raise

    async def prepare(self) -> None:
        """Empty the workspace and install the agent, in every environment. What an earlier task
        left behind is not this task's, and an agent the image happens to hold is not the version
        this run records against. Preparing rather than trusting is what makes two runs of one task
        the same run twice."""
        raw = self.workdir()
        where = shell_path(raw)
        code, out, err = await self.run(
            f"rm -rf {where} && mkdir -p {where} && cd {where} && pwd",
            timeout=float(setting("TIMEOUT", "120")),
        )
        if code != 0:
            raise ProviderError(f"the workspace could not be emptied: {err.decode('utf-8', 'replace')[-500:]}")
        resolved = out.decode("utf-8", "replace").strip().splitlines()
        if resolved:
            self._resolved_workdir = resolved[-1].strip()
        for command in [line for line in setting("INSTALL").splitlines() if line.strip()]:
            await self.must(command, f"the environment could not be prepared: {command}")

    async def install_skills(self) -> None:
        """Provision `cannbot-skills` into the solver workspace so both Cl4vd3 C0d3's Skill tool
        (`.claude/skills/<name>` and `~/.claude/skills/<name>`) and cross-skill relative paths
        (`ops/<name>`, `community/ops/<name>`) resolve inside the container."""
        configured = setting("SKILLS")
        if not configured:
            return
        source = Path(configured).expanduser()
        if not source.exists():
            raise ProviderError(f"configured skills source does not exist: {source}")
        payload = await asyncio.to_thread(
            source.read_bytes if source.is_file() else lambda: pack_skills_directory(source)
        )
        where = shell_path(self.workdir())
        script = (
            f"set -e; cd {where}; "
            "rm -rf .cannbot-bundle && mkdir -p .cannbot-bundle .claude/skills \"$HOME/.claude/skills\"; "
            "tar -xzf - -C .cannbot-bundle; "
            "if [ -d .cannbot-bundle/ops ]; then rm -rf ops && mv .cannbot-bundle/ops ops; fi; "
            "if [ -d .cannbot-bundle/community/ops ]; then mkdir -p community && rm -rf community/ops && mv .cannbot-bundle/community/ops community/ops; fi; "
            "if [ -d .cannbot-bundle/knowledge ]; then rm -rf .claude/knowledge && mv .cannbot-bundle/knowledge .claude/knowledge; fi; "
            "if [ -d .cannbot-bundle/scripts ]; then mkdir -p .claude/scripts && cp -r .cannbot-bundle/scripts/. .claude/scripts/ && chmod +x .claude/scripts/*.sh 2>/dev/null || true; fi; "
            "for grp in ops community/ops .cannbot-bundle/local; do "
            "  if [ -d \"$grp\" ]; then "
            "    for s in \"$grp\"/*; do "
            "      [ -d \"$s\" ] || continue; "
            "      name=$(basename \"$s\"); "
            "      if [ \"$grp\" = \".cannbot-bundle/local\" ]; then "
            "        rm -rf \".claude/skills/$name\" && mv \"$s\" \".claude/skills/$name\"; "
            "      else "
            "        ln -sfn \"$(cd \"$s\" && pwd)\" \".claude/skills/$name\"; "
            "      fi; "
            "      ln -sfn \"$(cd \".claude/skills/$name\" && pwd)\" \"$HOME/.claude/skills/$name\"; "
            "    done; "
            "  fi; "
            "done; "
            "rm -rf .cannbot-bundle"
        )
        code, _, err = await self.run(script, stdin=payload, timeout=float(setting("TIMEOUT", "120")))
        if code != 0:
            raise ProviderError(f"cannot install skills in the environment: {err.decode('utf-8', 'replace')[-500:]}")

    async def stop(self, delete: bool):
        if self.sandbox is not None and delete:
            try:
                await asyncio.to_thread(self.provider.destroy, self.sandbox)
            finally:
                self.sandbox = None
                self._resolved_workdir = None

    # --- reaching it -------------------------------------------------------------------------

    def workdir(self) -> str:
        if self._resolved_workdir:
            return self._resolved_workdir
        configured = getattr(self.task_env_config, "workdir", None)
        if configured:
            return str(configured)
        return self.sandbox.workdir if self.sandbox else setting("WORKDIR", DEFAULT_WORKDIR)

    def resolve_remote(self, path: str) -> str:
        """Resolve relative container paths (such as Harbor artifact entries) against `workdir()`."""
        if not path or path == ".":
            return self.workdir()
        if path.startswith(("/", "~")):
            return path
        return f"{self.workdir().rstrip('/')}/{path}"

    def ssh(self, command: str) -> list[str]:
        """Never prompts, and never talks over the command it carries: ssh's own notices share the
        command's error stream, and what reads that stream is telling a failed build from a good one."""
        if self.sandbox is None:
            raise ProviderError("this environment has not been started")
        key = ["-i", str(Path(setting("KEY")).expanduser())] if setting("KEY") else []
        port = ["-p", str(self.sandbox.port)] if self.sandbox.port != 22 else []
        return ["ssh", "-o", "BatchMode=yes", *key, *port, *shlex.split(setting("SSH_OPTS")),
                "-o", "LogLevel=ERROR", self.sandbox.host, command]

    async def run(self, command: str, stdin: bytes | None = None,
                  timeout: float | None = None) -> tuple[int, bytes, bytes]:
        process = await asyncio.create_subprocess_exec(
            *self.ssh(command),
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(process.communicate(stdin), timeout)
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        return process.returncode or 0, out, err

    async def must(self, command: str, problem: str) -> None:
        code, _, err = await self.run(command, timeout=float(setting("TIMEOUT", "120")))
        if code != 0:
            raise ProviderError(f"{problem}: {err.decode('utf-8', 'replace')[-500:]}")

    async def exec(self, command: str, cwd: str | None = None, env: dict | None = None,
                   timeout_sec: int | None = None, user: str | int | None = None) -> ExecResult:
        """One command in the environment. The remote side holds the time limit, because a dropped
        connection does not end what it started."""
        assignments = " ".join(f"{name}={shlex.quote(str(value))}" for name, value in (env or {}).items())
        where = shell_path(self.resolve_remote(cwd) if cwd else self.workdir())
        inner = f"cd {where} && " + (f"env {assignments} " if assignments else "") + command
        if timeout_sec:
            inner = f"timeout {int(timeout_sec)} sh -c {shlex.quote(inner)}"
        if user is not None:
            inner = f"su - {shlex.quote(str(user))} -c {shlex.quote(inner)}"
        code, out, err = await self.run(inner, timeout=(timeout_sec + 60) if timeout_sec else None)
        return ExecResult(stdout=out.decode("utf-8", "replace"),
                          stderr=err.decode("utf-8", "replace"), return_code=code)

    # --- files -------------------------------------------------------------------------------

    async def upload_file(self, source_path, target_path: str):
        source = Path(source_path)
        remote = PurePosixPath(self.resolve_remote(target_path))
        await self.put({remote.name: source.read_bytes()}, remote.parent.as_posix())

    async def upload_dir(self, source_dir, target_dir: str):
        root = Path(source_dir)
        await self.put({path.relative_to(root).as_posix(): path.read_bytes()
                        for path in sorted(root.rglob("*")) if path.is_file()},
                       self.resolve_remote(target_dir))

    async def download_file(self, source_path: str, target_path):
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(await self.get(source_path)), mode="r:gz") as archive:
            member = next((m for m in archive.getmembers() if m.isfile()), None)
            handle = archive.extractfile(member) if member else None
            if handle is None:
                raise ProviderError(f"{source_path} is not a file in the environment")
            target.write_bytes(handle.read())

    async def download_dir(self, source_dir: str, target_dir):
        target = Path(target_dir)
        target.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(await self.get(source_dir)), mode="r:gz") as archive:
            archive.extractall(target, filter="data")

    async def put(self, files: dict, target_dir: str) -> None:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                if name.endswith(".sh"):
                    info.mode = 0o755
                archive.addfile(info, io.BytesIO(data))
        where = shell_path(self.resolve_remote(target_dir))
        code, _, err = await self.run(f"mkdir -p {where} && tar -xzf - -C {where}", buffer.getvalue())
        if code != 0:
            raise ProviderError(f"cannot write {target_dir} in the environment: "
                                f"{err.decode('utf-8', 'replace')[-500:]}")

    async def get(self, path: str) -> bytes:
        """A directory comes back as its contents and a file as itself, so what went in under a
        name comes back under the same one."""
        resolved = self.resolve_remote(path)
        whole = shell_path(resolved)
        parent, _, name = resolved.rstrip("/").rpartition("/")
        parent_expr = shell_path(parent or "/")
        code, out, err = await self.run(
            f"if [ -d {whole} ]; then tar -czf - -C {whole} .; "
            f"else tar -czf - -C {parent_expr} {shlex.quote(name or '.')}; fi")
        if code != 0:
            raise ProviderError(f"cannot read {path} from the environment: "
                                f"{err.decode('utf-8', 'replace')[-500:]}")
        return out
