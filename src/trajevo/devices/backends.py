"""Where a leased device's work actually runs: a container the broker starts, or a directory on a
machine it reaches over SSH. Both back the same five operations (create, put, get, exec, reset,
destroy), so a client never learns which one it holds.

A container lease is the isolated one: the device is attached to a container of the kind's image and
nothing else of the host is in it. An SSH lease is a directory on a machine that already has the
accelerator and its toolchain; it is isolated by directory and by the account the broker logs in as,
not by a container, so give the broker an account that may do no more than the work needs.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
import shlex

from trajevo.core.config import DeviceKind, SshTarget
from trajevo.core.process import host_env, run

LABEL = "trajevo.gpud"


class LeaseError(RuntimeError):
    """The lease environment or its transport failed; nothing about the client's work follows."""


@dataclass(frozen=True)
class Place:
    """One device the pool can lease out: an index on this machine, or an index on a machine the
    broker reaches over ssh. A place is always one device, whichever backend serves it."""
    index: int
    host: SshTarget | None = None

    @property
    def label(self) -> str:
        return f"{self.host.host}:{self.index}" if self.host is not None else str(self.index)


def places(kind: DeviceKind) -> list[Place]:
    return ([Place(index=target.device, host=target) for target in kind.hosts]
            or [Place(index=index) for index in kind.devices])


def device_env(kind: str, settings: DeviceKind, index: int) -> dict[str, str]:
    """What every process in the lease sees. `visible_env` is the kind's own way of pinning work to
    one device (vendors each have their own name for it); the TRAJEVO_ names are the same fact under
    a name any script can read without knowing the vendor."""
    env = {**settings.env, "TRAJEVO_DEVICE_KIND": kind, "TRAJEVO_DEVICE_INDEX": str(index)}
    if settings.visible_env:
        env[settings.visible_env] = str(index)
    return env


def substitute(values: list[str], index: int) -> list[str]:
    return [value.replace("{index}", str(index)) for value in values]


def archive_script(path: str) -> str:
    """Pack what a client asked for: a directory gives its contents, a file gives itself. Sending a
    directory back under its own name would nest it one deeper on every round trip."""
    parent, _, name = path.rstrip("/").rpartition("/")
    whole = shlex.quote(path)
    return (f"if [ -d {whole} ]; then tar -czf - -C {whole} .; "
            f"else tar -czf - -C {shlex.quote(parent or '/')} {shlex.quote(name or '.')}; fi")


PROBES = Path(__file__).resolve().parents[1] / "resources/devices/probes"


def probe_script(name: str) -> str:
    """The script a device kind names: one TrajEvo ships, or a path of the operator's own."""
    path = Path(name).expanduser() if ("/" in name or name.endswith(".sh")) else PROBES / f"{name}.sh"
    if not path.is_file():
        shipped = sorted(p.stem for p in PROBES.glob("*.sh"))
        raise LeaseError(f"no probe {name!r} at {path}; TrajEvo ships: {', '.join(shipped) or 'none'}")
    return path.read_text(encoding="utf-8")


def probed_env(output: str) -> dict[str, str]:
    """`NAME=value` lines, and nothing else: a probe may explain itself in prose on the same stream,
    and prose that happens to hold an `=` must not become an environment variable."""
    found = {}
    for line in output.splitlines():
        name, sep, value = line.partition("=")
        if sep and name.strip() == name and name and not name[0].isdigit() \
                and all(c.isalnum() or c == "_" for c in name):
            found[name] = value
    return found


@dataclass
class Backend:
    """One lease's environment and the single device it holds."""
    lease: str
    kind: str
    settings: DeviceKind
    place: Place
    discovered: dict[str, str] = field(default_factory=dict)  # what the kind's probe found on this machine

    @property
    def index(self) -> int:
        return self.place.index

    @property
    def workdir(self) -> str:
        return self.settings.workdir

    def environment(self, extra: dict[str, str]) -> dict[str, str]:
        """Weakest first: what the probe discovered about the machine, then what the operator
        configured for the kind, then what this one command asked for."""
        return {**self.discovered, **device_env(self.kind, self.settings, self.index), **extra}

    async def probe(self) -> None:
        """Ask the machine where its toolchain is, once, as the lease comes up. A machine that
        cannot answer is refused here rather than failing every compile later with less to go on."""
        self.discovered = {}
        if not self.settings.probe:
            return
        code, output = await self.exec(["bash", "-c", probe_script(self.settings.probe)], self.workdir, {}, 300)
        found = probed_env(output)
        if code != 0 or not found:
            raise LeaseError(f"the {self.kind} probe found nothing usable on {self.place.label} "
                             f"(exit {code}): {output.strip()[-500:]}")
        self.discovered = found

    async def create(self) -> None: ...
    async def destroy(self) -> None: ...

    async def reset(self) -> None:
        """Back to the state a fresh lease starts in, keeping the device."""

    async def put(self, archive: bytes, path: str) -> None: ...
    async def get(self, path: str) -> bytes: ...
    async def exec(self, argv: list[str], cwd: str, env: dict[str, str], timeout: float) -> tuple[int, str]: ...


class ContainerLease(Backend):
    """A container of the kind's image with the device attached. Resetting recreates it: a fresh
    container from the image is clean by construction, where undoing what the last holder installed
    is a guess. The name holds the device, so two leases can never share one."""

    @property
    def name(self) -> str:
        return f"trajevo-gpud-{self.kind}-{self.index}"

    async def create(self) -> None:
        settings = self.settings
        environment = device_env(self.kind, settings, self.index)
        argv = ["docker", "run", "-d", "--init", "--name", self.name, "--label", f"{LABEL}=1",
                "--label", f"{LABEL}.lease={self.lease}", "-w", settings.workdir]
        for path in substitute(settings.device_paths, self.index):
            argv += ["--device", path]
        for mount in substitute(settings.mounts, self.index):
            argv += ["-v", mount]
        argv += substitute(settings.docker_args, self.index)
        for name, value in environment.items():
            argv += ["--env", f"{name}={value}"]
        argv += [settings.image, "sleep", "infinity"]
        await self._remove()  # a container the broker left behind holds this device; it is replaced, not shared
        try:
            await run(argv, env=host_env(), timeout=300)
        except RuntimeError as exc:
            raise LeaseError(f"cannot start the lease container: {exc}") from exc
        await self.exec(["mkdir", "-p", settings.workdir], "/", {}, 60)

    async def _remove(self) -> None:
        await run(["docker", "rm", "-f", self.name], env=host_env(), check=False, timeout=120)

    async def destroy(self) -> None:
        await self._remove()

    async def reset(self) -> None:
        await self.create()

    async def put(self, archive: bytes, path: str) -> None:
        script = f"mkdir -p {shlex.quote(path)} && tar -xzf - -C {shlex.quote(path)}"
        code, output = await self._pipe(["docker", "exec", "-i", self.name, "sh", "-c", script], archive, 600)
        if code != 0:
            raise LeaseError(f"cannot unpack into the lease: {output[-500:]}")

    async def get(self, path: str) -> bytes:
        argv = ["docker", "exec", self.name, "sh", "-c", archive_script(path)]
        process = await asyncio.create_subprocess_exec(*argv, env=host_env(), stdout=asyncio.subprocess.PIPE,
                                                       stderr=asyncio.subprocess.PIPE)
        data, errors = await process.communicate()
        if process.returncode != 0:
            raise LeaseError(f"cannot read {path} from the lease: {errors.decode('utf-8', 'replace')[-500:]}")
        return data

    async def exec(self, argv: list[str], cwd: str, env: dict[str, str], timeout: float) -> tuple[int, str]:
        command = ["docker", "exec", "-w", cwd or self.settings.workdir]
        for name, value in self.environment(env).items():
            command += ["--env", f"{name}={value}"]
        command += [self.name, *argv]
        try:
            return await self._pipe(command, None, timeout)
        except asyncio.TimeoutError:
            # The client's process outlived its limit and still holds the device inside the
            # container; only replacing the container is certain to let go of it.
            await self.create()
            return 124, f"timed out after {timeout:g}s; the lease was reset"

    async def _pipe(self, argv: list[str], stdin: bytes | None, timeout: float) -> tuple[int, str]:
        process = await asyncio.create_subprocess_exec(
            *argv, env=host_env(), stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            output, _ = await asyncio.wait_for(process.communicate(stdin), timeout)
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        return process.returncode or 0, output.decode("utf-8", errors="replace")


class SshLease(Backend):
    """A directory on a machine that has the accelerator. The remote side enforces the time limit
    itself (`timeout`), because a dropped SSH connection does not end what it started."""

    @property
    def target(self):
        assert self.place.host is not None, "an ssh lease is always placed on a host"
        return self.place.host

    @property
    def root(self) -> str:
        return f"{self.target.workdir.rstrip('/')}/{self.lease}"

    def _ssh(self, command: str) -> list[str]:
        return ["ssh", *self.target.argv(), command]

    def _path(self, path: str) -> str:
        """Paths a client names are inside its lease: its workdir is the root of what it can see."""
        relative = path[len(self.settings.workdir):] if path.startswith(self.settings.workdir) else path
        return f"{self.root}/{relative.strip('/')}".rstrip("/")

    async def create(self) -> None:
        await self._call(f"mkdir -p {shlex.quote(self.root)}", None, 120, "cannot create the lease directory")

    async def destroy(self) -> None:
        """Hand the machine back empty. A wipe that failed is said rather than swallowed: the next
        holder gets a directory of its own either way, but what this one left is still on the
        machine, and only an operator can deal with that."""
        await self._call(f"rm -rf {shlex.quote(self.root)}", None, 300,
                         f"the lease workspace on {self.target.host} could not be cleared")

    async def reset(self) -> None:
        await self._call(f"rm -rf {shlex.quote(self.root)} && mkdir -p {shlex.quote(self.root)}", None, 300,
                         "cannot reset the lease directory")

    async def put(self, archive: bytes, path: str) -> None:
        target = shlex.quote(self._path(path))
        await self._call(f"mkdir -p {target} && tar -xzf - -C {target}", archive, 1800, "cannot unpack into the lease")

    async def get(self, path: str) -> bytes:
        argv = self._ssh(archive_script(self._path(path)))
        process = await asyncio.create_subprocess_exec(*argv, env=host_env(), stdout=asyncio.subprocess.PIPE,
                                                       stderr=asyncio.subprocess.PIPE)
        data, errors = await process.communicate()
        if process.returncode != 0:
            raise LeaseError(f"cannot read {path} from the lease: {errors.decode('utf-8', 'replace')[-500:]}")
        return data

    async def exec(self, argv: list[str], cwd: str, env: dict[str, str], timeout: float) -> tuple[int, str]:
        assignments = " ".join(f"{name}={shlex.quote(value)}" for name, value in self.environment(env).items())
        inner = " ".join(shlex.quote(part) for part in argv)
        script = (f"cd {shlex.quote(self._path(cwd or self.settings.workdir))} && "
                  f"exec env {assignments} timeout {timeout:.0f} {inner}")
        process = await asyncio.create_subprocess_exec(
            *self._ssh(script), env=host_env(), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        # The remote `timeout` ends the work; waiting a little longer here covers the trip home.
        output, _ = await asyncio.wait_for(process.communicate(), timeout + 60)
        return process.returncode or 0, output.decode("utf-8", errors="replace")

    async def _call(self, script: str, stdin: bytes | None, timeout: float, problem: str) -> None:
        process = await asyncio.create_subprocess_exec(
            *self._ssh(script), env=host_env(),
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        output, _ = await asyncio.wait_for(process.communicate(stdin), timeout)
        if process.returncode != 0:
            raise LeaseError(f"{problem}: {output.decode('utf-8', 'replace')[-500:]}")


def backend(lease: str, kind: str, settings: DeviceKind, place: Place) -> Backend:
    cls = SshLease if place.host is not None else ContainerLease
    return cls(lease=lease, kind=kind, settings=settings, place=place)


async def sweep() -> None:
    """Remove lease containers an earlier broker left running: they hold devices nobody leases."""
    output = await run(["docker", "ps", "-aq", "--filter", f"label={LABEL}=1"], env=host_env(), check=False, timeout=60)
    if names := [line.strip() for line in output.splitlines() if line.strip()]:
        await run(["docker", "rm", "-f", *names], env=host_env(), check=False, timeout=300)
