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
    TRAJEVO_SANDBOX_KEY              private key (PEM) for reaching environments over ssh
    TRAJEVO_SANDBOX_SSH_OPTS         extra ssh arguments, space separated
    TRAJEVO_SANDBOX_SSH_ALIVE_INTERVAL  ServerAliveInterval / heartbeat seconds (default 30)
    TRAJEVO_SANDBOX_SSH_ALIVE_COUNT     ServerAliveCountMax probes before drop (default 10)
    TRAJEVO_SANDBOX_SSH_RETRIES         retries on SSH transport drop rc=255 (default 5)
    TRAJEVO_SANDBOX_SSH_RETRY_DELAY     base backoff delay in seconds for SSH retries (default 3)
    TRAJEVO_SANDBOX_EXEC_POLL           poll interval in seconds for detached exec jobs (default 2)
    TRAJEVO_SANDBOX_REVERSE_TUNNELS     JSON list of `-R` tunnel specs watched by a watchdog
    TRAJEVO_SANDBOX_INSTALL          commands run in every new environment, one per line
    TRAJEVO_SANDBOX_CREATE     JSON object merged into the create call
    TRAJEVO_SANDBOX_TIMEOUT         seconds for one API call (default 120)
    TRAJEVO_SANDBOX_READY           seconds to wait for an async create to become ready (default 900)
    TRAJEVO_SANDBOX_DESTROY_TIMEOUT seconds to wait for an async stop/destroy to finish (default 600)
    TRAJEVO_SANDBOX_POLL            polling interval in seconds for async status checks (default 5)
    TRAJEVO_SANDBOX_CREATE_RETRIES  attempts to recreate a sandbox if async create fails/times out (default 3)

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
import uuid

from harbor.environments.base import BaseEnvironment, ExecResult

DEFAULT_WORKDIR = "~/workspace"
EXCLUDED_SKILLS = frozenset({"tilelang2ascend-case-simplifier", "ascendc-case-simplifier"})
REMOTE_JOBS_DIR = "/tmp/trajevo_exec_jobs"
SSH_TRANSPORT_ERROR = 255  # OpenSSH convention: 255 means transport/handshake failure, not remote rc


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
    """A started environment, as the provider describes it: an id to poll/destroy it by, plus an
    SSH address that may arrive immediately on create or later once async provisioning finishes."""

    def __init__(self, reply: dict):
        if not reply.get("id"):
            raise ProviderError(f"the provider's reply names no id: {reply}")
        self.id = str(reply["id"])
        self.host = str(reply.get("host") or "")
        self.port = int(reply.get("port") or 22)
        self.workdir = str(reply.get("workdir") or setting("WORKDIR", DEFAULT_WORKDIR))
        self.state = str(reply.get("state") or reply.get("status") or "").strip().lower()

    def update(self, reply: dict) -> None:
        """Refresh connection fields from a status-poll reply once the container is ready."""
        if reply.get("host"):
            self.host = str(reply["host"])
        if reply.get("port"):
            self.port = int(reply["port"])
        if reply.get("workdir"):
            self.workdir = str(reply["workdir"])
        raw_state = reply.get("state") or reply.get("status")
        if raw_state is not None:
            self.state = str(raw_state).strip().lower()

    @property
    def label(self) -> str:
        addr = f"{self.host}:{self.port}" if self.host else "<pending>"
        return f"{addr}/{self.id}"


READY_STATES = frozenset({"ready", "running", "active", "started", "succeeded"})
FAILED_STATES = frozenset({"failed", "error", "errored", "terminated", "deleted", "stopped", "crashed", "cancelled", "canceled"})
DELETED_STATES = frozenset({"deleted", "terminated", "stopped", "removed", "destroyed", "not_found", "gone"})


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
        """Request an environment from `image`. Because provider creation is asynchronous (often
        5–10 minutes), `host` may not be populated yet; `wait_ready()` polls until the container is
        running and `host` is available."""
        extra = json.loads(setting("CREATE", "{}") or "{}")
        return Sandbox(self.call("POST", "/sandboxes", {"image": image, "label": label, **extra}))

    def destroy(self, sandbox: Sandbox) -> None:
        """Request async stop/destroy and poll until the container is actually gone (or returns
        404), so the NPU slot is genuinely released before the next job uses it."""
        try:
            reply = self.call("DELETE", f"/sandboxes/{sandbox.id}")
        except ProviderError as exc:
            if "(404)" in str(exc):
                return
            raise
        initial_state = str(reply.get("state") or reply.get("status") or "").strip().lower()
        if initial_state in DELETED_STATES:
            return
        poll_s = max(float(setting("POLL", "5")), 0.1)
        timeout_s = float(setting("DESTROY_TIMEOUT", "600"))
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                status_reply = self.call("GET", f"/sandboxes/{sandbox.id}")
            except ProviderError as exc:
                if "(404)" in str(exc):
                    return
                if time.monotonic() > deadline:
                    raise ProviderError(
                        f"{sandbox.label} destroy polling timed out after {timeout_s:.0f}s: {exc}"
                    ) from exc
                time.sleep(poll_s)
                continue
            state = str(status_reply.get("state") or status_reply.get("status") or "").strip().lower()
            if not status_reply or state in DELETED_STATES:
                return
            if state in ("failed", "error", "errored"):
                reason = status_reply.get("error") or status_reply.get("message") or state
                raise ProviderError(f"{sandbox.label} failed to destroy: {reason}")
            if time.monotonic() > deadline:
                raise ProviderError(
                    f"{sandbox.label} did not finish destroying within {timeout_s:.0f}s (state {state!r})"
                )
            time.sleep(poll_s)

    def wait_ready(self, sandbox: Sandbox) -> None:
        """Poll until async container creation completes (5–10 min) and returns a reachable SSH
        `host`. Fails fast when the provider reports a terminal failure state (`failed`/`error`/...)
        so the caller can destroy the broken container and recreate a fresh one."""
        poll_s = max(float(setting("POLL", "5")), 0.1)
        timeout_s = float(setting("READY", "900"))
        deadline = time.monotonic() + timeout_s
        last_error = ""
        while True:
            try:
                reply = self.call("GET", f"/sandboxes/{sandbox.id}")
            except ProviderError as exc:
                last_error = str(exc)
                if "(404)" in last_error:
                    raise ProviderError(f"{sandbox.label} vanished while waiting to become ready: {exc}") from exc
                if time.monotonic() > deadline:
                    raise ProviderError(
                        f"{sandbox.label} was not ready within {timeout_s:.0f}s (last poll error: {last_error})"
                    ) from exc
                time.sleep(poll_s)
                continue
            sandbox.update(reply)
            state = sandbox.state
            if state in FAILED_STATES:
                reason = reply.get("error") or reply.get("message") or state
                raise ProviderError(f"{sandbox.label} entered failed state {state!r}: {reason}")
            if (not state or state in READY_STATES) and sandbox.host:
                return
            if time.monotonic() > deadline:
                raise ProviderError(
                    f"{sandbox.label} was not ready within {timeout_s:.0f}s "
                    f"(state {state!r}, host {sandbox.host!r})"
                )
            time.sleep(poll_s)


class LeasedEnvironment(BaseEnvironment):
    """One environment of a trial, started by the provider and reached over SSH."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sandbox: Sandbox | None = None
        self.provider = Provider()
        self._resolved_workdir: str | None = None
        self._stopping: bool = False
        self._keepalive_task: asyncio.Task | None = None
        self._keepalive_proc: asyncio.subprocess.Process | None = None
        self._tunnel_task: asyncio.Task | None = None
        self._tunnel_proc: asyncio.subprocess.Process | None = None

    @staticmethod
    def type() -> str:
        return "leased"

    def _validate_definition(self):
        """Harbor's own checks on the task have already run; what is left is the one thing only
        this environment knows."""
        if not setting("URL"):
            raise ValueError("TRAJEVO_SANDBOX_URL is not set: there is no provider to start an "
                             "environment from")

    # --- lifecycle & resilience --------------------------------------------------------------

    async def _refresh_sandbox(self) -> None:
        """Query the provider REST API for the sandbox's latest state and SSH host/port.

        - Updates `sandbox.host` / `sandbox.port` in place if a proxy/NAT endpoint drifted.
        - Raises `ProviderError` immediately when the container died, was evicted, or vanished
          (404), so callers abort cleanly instead of burning timeout waiting on a dead sandbox.
        """
        if self.sandbox is None:
            raise ProviderError("this environment has not been started")
        try:
            reply = await asyncio.to_thread(self.provider.call, "GET", f"/sandboxes/{self.sandbox.id}")
        except ProviderError as exc:
            if "(404)" in str(exc):
                raise ProviderError(
                    f"sandbox {self.sandbox.label} vanished (404); container is gone"
                ) from exc
            raise
        self.sandbox.update(reply)
        if self.sandbox.state in FAILED_STATES or self.sandbox.state in DELETED_STATES:
            reason = reply.get("error") or reply.get("message") or self.sandbox.state
            raise ProviderError(
                f"sandbox {self.sandbox.label} is no longer running (state={self.sandbox.state!r}): {reason}"
            )

    def _reverse_tunnels(self) -> list[str]:
        raw = setting("REVERSE_TUNNELS")
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except ValueError:
            return [item.strip() for item in raw.split(",") if item.strip()]
        return [str(item).strip() for item in parsed if str(item).strip()] if isinstance(parsed, list) else []

    async def _wait_ssh_reachable(self) -> None:
        """Even after the REST status says `running`, sshd inside the newly created container may
        need extra seconds to come up. Poll with `true` until SSH answers or `READY` expires."""
        poll_s = max(float(setting("POLL", "5")), 0.1)
        timeout_s = min(float(setting("READY", "900")), 180.0)
        deadline = time.monotonic() + timeout_s
        last_err = ""
        while True:
            code, _, err = await self.run("true", timeout=min(float(setting("TIMEOUT", "120")), 30.0))
            if code == 0:
                return
            last_err = err.decode("utf-8", "replace").strip()[-300:]
            if time.monotonic() > deadline:
                raise ProviderError(
                    f"{self.sandbox.label if self.sandbox else '<sandbox>'} SSH not reachable within "
                    f"{timeout_s:.0f}s: {last_err}"
                )
            await asyncio.sleep(poll_s)

    async def _stop_bg_process(
        self,
        task_attr: str,
        proc_attr: str,
    ) -> None:
        task: asyncio.Task | None = getattr(self, task_attr, None)
        setattr(self, task_attr, None)
        proc: asyncio.subprocess.Process | None = getattr(self, proc_attr, None)
        setattr(self, proc_attr, None)
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass

    async def _start_tunnel_watchdog(self) -> None:
        """Scenario A: supervise `ssh -N -T -R ...` reverse tunnel(s) and automatically reconnect
        with backoff whenever the tunnel exits unexpectedly. After consecutive failures, refreshes
        the sandbox's SSH host/port from REST (and stops retrying if the container died)."""
        await self._stop_bg_process("_tunnel_task", "_tunnel_proc")
        tunnels = self._reverse_tunnels()
        if not tunnels:
            return
        base_delay = max(float(setting("SSH_RETRY_DELAY", "3")), 0.05)

        async def _watchdog() -> None:
            consecutive_failures = 0
            while not self._stopping and self.sandbox is not None:
                started = time.monotonic()
                try:
                    cmd = self.ssh_tunnel(tunnels)
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    self._tunnel_proc = proc
                    await proc.wait()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                finally:
                    self._tunnel_proc = None
                if self._stopping or self.sandbox is None:
                    break
                # Reset failure streak if the tunnel stayed healthy for a while before dropping.
                if time.monotonic() - started >= 30.0:
                    consecutive_failures = 1
                else:
                    consecutive_failures += 1
                if consecutive_failures >= 2:
                    try:
                        await self._refresh_sandbox()
                    except ProviderError as exc:
                        # Container itself died or vanished: stop reconnecting.
                        if "no longer running" in str(exc) or "vanished" in str(exc):
                            break
                    except Exception:
                        pass
                backoff = min(base_delay * (2 ** min(consecutive_failures - 1, 4)), 30.0)
                await asyncio.sleep(backoff)

        self._tunnel_task = asyncio.create_task(_watchdog())

    async def _start_keepalive(self) -> None:
        """Maintain a dedicated background SSH keepalive channel for this sandbox so idle NAT /
        firewall / bastion sessions stay warm throughout multi-hour sampling runs, and automatically
        reconnect if the tunnel drops."""
        await self._stop_bg_process("_keepalive_task", "_keepalive_proc")
        interval = max(int(setting("SSH_ALIVE_INTERVAL", "30") or 30), 5)
        base_delay = max(float(setting("SSH_RETRY_DELAY", "3")), 0.05)

        async def _loop() -> None:
            consecutive_failures = 0
            while not self._stopping and self.sandbox is not None:
                started = time.monotonic()
                try:
                    cmd = self.ssh(f"while true; do sleep {interval}; done")
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    self._keepalive_proc = proc
                    await proc.wait()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                finally:
                    self._keepalive_proc = None
                if self._stopping or self.sandbox is None:
                    break
                consecutive_failures = 1 if (time.monotonic() - started >= 30.0) else (consecutive_failures + 1)
                if consecutive_failures >= 2:
                    try:
                        await self._refresh_sandbox()
                    except ProviderError as exc:
                        if "no longer running" in str(exc) or "vanished" in str(exc):
                            break
                    except Exception:
                        pass
                await asyncio.sleep(min(base_delay * (2 ** min(consecutive_failures - 1, 3)), 15.0))

        self._keepalive_task = asyncio.create_task(_loop())

    async def _stop_keepalive(self) -> None:
        await self._stop_bg_process("_tunnel_task", "_tunnel_proc")
        await self._stop_bg_process("_keepalive_task", "_keepalive_proc")

    async def start(self, force_build: bool) -> None:
        image = getattr(self.task_env_config, "docker_image", None) or setting("IMAGE")
        if not image:
            raise ValueError("this environment is started from an image: give the task an "
                             "`[environment].docker_image` or set kernel.sandbox.image")
        self._stopping = False
        max_attempts = max(int(setting("CREATE_RETRIES", "3") or 3), 1)
        poll_s = max(float(setting("POLL", "5")), 0.1)
        last_error: ProviderError | None = None

        for attempt in range(1, max_attempts + 1):
            try:
                self.sandbox = await asyncio.to_thread(self.provider.create, image, self.environment_name)
                await asyncio.to_thread(self.provider.wait_ready, self.sandbox)
                await self._wait_ssh_reachable()
                await self.prepare()
                await self._upload_environment_dir_after_start()
                if getattr(self, "_enable_environment_dir_upload", True):
                    await self.install_skills()
                await self._start_keepalive()
                await self._start_tunnel_watchdog()
                return
            except ProviderError as exc:
                last_error = exc
                # Clean up the failed/timed-out sandbox before retrying with a fresh create.
                try:
                    await self.stop(delete=True)
                except Exception:
                    await self._stop_keepalive()
                    self.sandbox = None
                    self._resolved_workdir = None
                self._stopping = False
                if attempt < max_attempts:
                    await asyncio.sleep(min(poll_s, 10.0))
                    continue
                raise ProviderError(
                    f"sandbox creation failed after {max_attempts} attempt(s): {last_error}"
                ) from exc
            except BaseException:
                # Non-provider interruption (e.g. CancelledError): clean up without retrying.
                try:
                    await self.stop(delete=True)
                except Exception:
                    await self._stop_keepalive()
                    self.sandbox = None
                    self._resolved_workdir = None
                raise

    async def prepare(self) -> None:
        """Empty the workspace and install the agent, in every environment. What an earlier task
        left behind is not this task's, and an agent the image happens to hold is not the version
        this run records against. Preparing rather than trusting is what makes two runs of one task
        the same run twice."""
        raw = self.workdir()
        where = shell_path(raw)
        code, out, err = await self._run_resilient(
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
        code, _, err = await self._run_resilient(script, stdin=payload, timeout=float(setting("TIMEOUT", "120")))
        if code != 0:
            raise ProviderError(f"cannot install skills in the environment: {err.decode('utf-8', 'replace')[-500:]}")

    async def stop(self, delete: bool):
        self._stopping = True
        await self._stop_keepalive()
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

    def _ssh_base_args(self) -> list[str]:
        if self.sandbox is None:
            raise ProviderError("this environment has not been started")
        key = ["-i", str(Path(setting("KEY")).expanduser())] if setting("KEY") else []
        port = ["-p", str(self.sandbox.port)] if self.sandbox.port != 22 else []
        alive_interval = max(int(setting("SSH_ALIVE_INTERVAL", "30") or 30), 5)
        alive_count = max(int(setting("SSH_ALIVE_COUNT", "10") or 10), 1)
        keepalive = [
            "-o", f"ServerAliveInterval={alive_interval}",
            "-o", f"ServerAliveCountMax={alive_count}",
            "-o", "TCPKeepAlive=yes",
            "-o", "ConnectTimeout=30",
        ]
        return ["ssh", "-o", "BatchMode=yes", *key, *port, *shlex.split(setting("SSH_OPTS")),
                *keepalive, "-o", "LogLevel=ERROR"]

    def ssh_tunnel(self, tunnels: list[str]) -> list[str]:
        """Build an `ssh -N -T -R ...` command for Scenario A reverse port forwarding."""
        base = self._ssh_base_args()
        forward_args: list[str] = ["-N", "-T", "-o", "ExitOnForwardFailure=yes"]
        for spec in tunnels:
            forward_args.extend(["-R", spec])
        assert self.sandbox is not None
        return [*base, *forward_args, self.sandbox.host]

    def ssh(self, command: str) -> list[str]:
        """Never prompts, stays alive across long silent periods (compiling / model thinking), and
        never talks over the command it carries: ssh's own notices share the command's error stream,
        and what reads that stream is telling a failed build from a good one."""
        if self.sandbox is None:
            raise ProviderError("this environment has not been started")
        key = ["-i", str(Path(setting("KEY")).expanduser())] if setting("KEY") else []
        port = ["-p", str(self.sandbox.port)] if self.sandbox.port != 22 else []
        alive_interval = max(int(setting("SSH_ALIVE_INTERVAL", "30") or 30), 5)
        alive_count = max(int(setting("SSH_ALIVE_COUNT", "10") or 10), 1)
        keepalive = [
            "-o", f"ServerAliveInterval={alive_interval}",
            "-o", f"ServerAliveCountMax={alive_count}",
            "-o", "TCPKeepAlive=yes",
            "-o", "ConnectTimeout=30",
        ]
        return ["ssh", "-o", "BatchMode=yes", *key, *port, *shlex.split(setting("SSH_OPTS")),
                *keepalive, "-o", "LogLevel=ERROR", self.sandbox.host, command]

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

    async def _run_resilient(
        self,
        command: str,
        stdin: bytes | None = None,
        timeout: float | None = None,
        retries: int | None = None,
    ) -> tuple[int, bytes, bytes]:
        """Scenario B: retry idempotent short commands / transfers on SSH transport drops
        (`rc == 255`), refreshing the sandbox's SSH endpoint via REST and aborting immediately if
        the container itself has died or been evicted."""
        max_attempts = max(int(setting("SSH_RETRIES", "5") or 5) if retries is None else retries, 1)
        base_delay = max(float(setting("SSH_RETRY_DELAY", "3")), 0.05)
        last_result: tuple[int, bytes, bytes] = (SSH_TRANSPORT_ERROR, b"", b"")
        for attempt in range(1, max_attempts + 1):
            code, out, err = await self.run(command, stdin=stdin, timeout=timeout)
            last_result = (code, out, err)
            if code != SSH_TRANSPORT_ERROR:
                return last_result
            if attempt >= max_attempts:
                break
            # After an SSH transport drop, check REST so we learn immediately if the container died
            # or if its SSH host/port drifted.
            try:
                await self._refresh_sandbox()
            except ProviderError as exc:
                if "no longer running" in str(exc) or "vanished" in str(exc):
                    raise
            except Exception:
                pass
            await asyncio.sleep(min(base_delay * attempt, 15.0))
        return last_result

    async def must(self, command: str, problem: str) -> None:
        code, _, err = await self._run_resilient(command, timeout=float(setting("TIMEOUT", "120")))
        if code != 0:
            raise ProviderError(f"{problem}: {err.decode('utf-8', 'replace')[-500:]}")

    async def _kill_remote_job(self, job_dir: str) -> None:
        """Best-effort kill of a detached remote job's process group on timeout or cancellation."""
        qdir = shlex.quote(job_dir)
        kill_cmd = (
            f"if [ -f {qdir}/pid ]; then "
            f"  p=$(cat {qdir}/pid 2>/dev/null || true); "
            f"  if [ -n \"$p\" ]; then "
            f"    kill -TERM -\"$p\" 2>/dev/null || kill -TERM \"$p\" 2>/dev/null || true; "
            f"    sleep 1; "
            f"    kill -KILL -\"$p\" 2>/dev/null || kill -KILL \"$p\" 2>/dev/null || true; "
            f"  fi; "
            f"fi; rm -rf {qdir}"
        )
        try:
            await self._run_resilient(kill_cmd, timeout=30.0, retries=2)
        except Exception:
            pass

    async def exec(self, command: str, cwd: str | None = None, env: dict | None = None,
                   timeout_sec: int | None = None, user: str | int | None = None) -> ExecResult:
        """Scenario C: decouple remote command execution from the SSH transport connection.

        1. Launch the command inside the container as a session-detached background job
           (`nohup setsid ...`), recording its process-group PID in `pid`, redirecting output to
           `out`/`err`, and atomically writing its real exit code to `rc` on completion.
        2. Poll for `rc` using resilient SSH calls. If the SSH connection drops (`rc == 255`), the
           remote agent/command keeps running uninterrupted; we reconnect (and refresh SSH host/port
           via REST) and resume waiting. If REST reports the container itself died/evicted, abort
           immediately instead of burning `timeout_sec`.
        3. On host-side timeout or cancellation, kill the remote process group via its saved PID.
        """
        assignments = " ".join(f"{name}={shlex.quote(str(value))}" for name, value in (env or {}).items())
        where = shell_path(self.resolve_remote(cwd) if cwd else self.workdir())
        inner = f"cd {where} && " + (f"env {assignments} " if assignments else "") + command
        if timeout_sec:
            inner = f"timeout {int(timeout_sec)} sh -c {shlex.quote(inner)}"
        if user is not None:
            inner = f"su - {shlex.quote(str(user))} -c {shlex.quote(inner)}"

        job_id = f"{int(time.time())}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        job_dir = f"{REMOTE_JOBS_DIR}/{job_id}"
        qdir = shlex.quote(job_dir)
        # Runner script writes its own PID (which is also PGID under setsid) before executing the
        # payload, and writes the real exit code atomically via `rc.tmp -> rc`.
        runner_script = (
            "#!/bin/sh\n"
            f"echo $$ > {qdir}/pid\n"
            f"{inner}\n"
            "code=$?\n"
            f"printf '%s\\n' \"$code\" > {qdir}/rc.tmp && mv -f {qdir}/rc.tmp {qdir}/rc\n"
            "exit 0\n"
        )
        launch_cmd = (
            f"mkdir -p {qdir} && cat > {qdir}/run.sh && chmod +x {qdir}/run.sh && "
            f"(if command -v setsid >/dev/null 2>&1; then "
            f"   nohup setsid {qdir}/run.sh </dev/null >{qdir}/out 2>{qdir}/err & "
            f" else "
            f"   nohup {qdir}/run.sh </dev/null >{qdir}/out 2>{qdir}/err & "
            f" fi; echo $! > {qdir}/launcher_pid)"
        )
        short_timeout = float(setting("TIMEOUT", "120"))
        code, _, err = await self._run_resilient(
            launch_cmd, stdin=runner_script.encode("utf-8"), timeout=short_timeout
        )
        if code != 0:
            raise ProviderError(
                f"failed to launch detached command in sandbox: {err.decode('utf-8', 'replace')[-500:]}"
            )

        deadline = (time.monotonic() + float(timeout_sec) + 60.0) if timeout_sec else None
        max_poll = max(float(setting("EXEC_POLL", "2")), 0.05)
        poll_delay = min(0.1, max_poll)
        poll_cmd = (
            f"if [ -f {qdir}/rc ]; then printf 'DONE:'; cat {qdir}/rc; "
            f"elif [ -f {qdir}/pid ] && kill -0 \"$(cat {qdir}/pid 2>/dev/null)\" 2>/dev/null; then printf 'RUNNING'; "
            f"elif [ -f {qdir}/launcher_pid ] && kill -0 \"$(cat {qdir}/launcher_pid 2>/dev/null)\" 2>/dev/null; then printf 'RUNNING'; "
            f"elif [ -f {qdir}/rc ]; then printf 'DONE:'; cat {qdir}/rc; "
            f"else printf 'LOST'; fi"
        )
        remote_code: int | None = None
        consecutive_ssh_drops = 0

        try:
            while True:
                if deadline is not None and time.monotonic() > deadline:
                    await self._kill_remote_job(job_dir)
                    return ExecResult(stdout="", stderr=f"detached remote command timed out after {timeout_sec}s", return_code=124)

                p_code, p_out, p_err = await self.run(poll_cmd, timeout=min(short_timeout, 60.0))
                if p_code == SSH_TRANSPORT_ERROR:
                    consecutive_ssh_drops += 1
                    # Remote job keeps running; verify container liveness & refresh SSH host/port.
                    try:
                        await self._refresh_sandbox()
                    except ProviderError as exc:
                        if "no longer running" in str(exc) or "vanished" in str(exc):
                            raise
                    except Exception:
                        pass
                    await asyncio.sleep(min(float(setting("SSH_RETRY_DELAY", "3")), 10.0))
                    continue

                consecutive_ssh_drops = 0
                status_text = p_out.decode("utf-8", "replace").strip()
                if status_text.startswith("DONE:"):
                    raw_rc = status_text.split(":", 1)[1].strip().splitlines()[0] if status_text.split(":", 1)[1].strip() else "1"
                    try:
                        remote_code = int(raw_rc)
                    except ValueError:
                        remote_code = 1
                    break
                if status_text == "LOST":
                    # Process exited without writing rc (e.g. OOM-killed / SIGKILL).
                    remote_code = 137
                    break
                if p_code != 0 and not status_text:
                    raise ProviderError(
                        f"failed to poll detached job {job_id}: {p_err.decode('utf-8', 'replace')[-300:]}"
                    )
                await asyncio.sleep(poll_delay)
                poll_delay = min(poll_delay * 1.5, max_poll)
        except BaseException:
            await self._kill_remote_job(job_dir)
            raise

        # Collect stdout and stderr via resilient SSH calls and clean up the remote job directory.
        _, out_bytes, _ = await self._run_resilient(
            f"cat {qdir}/out 2>/dev/null || true", timeout=short_timeout
        )
        _, err_bytes, _ = await self._run_resilient(
            f"cat {qdir}/err 2>/dev/null || true", timeout=short_timeout
        )
        try:
            await self._run_resilient(f"rm -rf {qdir}", timeout=30.0, retries=2)
        except Exception:
            pass
        return ExecResult(
            stdout=out_bytes.decode("utf-8", "replace"),
            stderr=err_bytes.decode("utf-8", "replace"),
            return_code=remote_code if remote_code is not None else 1,
        )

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
        code, _, err = await self._run_resilient(
            f"mkdir -p {where} && tar -xzf - -C {where}", buffer.getvalue()
        )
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
        code, out, err = await self._run_resilient(
            f"if [ -d {whole} ]; then tar -czf - -C {whole} .; "
            f"else tar -czf - -C {parent_expr} {shlex.quote(name or '.')}; fi")
        if code != 0:
            raise ProviderError(f"cannot read {path} from the environment: "
                                f"{err.decode('utf-8', 'replace')[-500:]}")
        return out
