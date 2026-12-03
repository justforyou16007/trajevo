"""The run's evaluation container for the self-built harness: one container on the shared runtime
image, started once, in which every trial and verification runs as a process of its own (see
`resources/harness/launch.py`). Work goes in and out as tar archives over `docker exec`, so nothing
of the run is mounted into it except the harness itself."""
from __future__ import annotations

import asyncio
import io
from pathlib import Path
import tarfile

from filelock import FileLock, Timeout

from trajevo.agents.deployment import ASSETS, RUNTIME_IMAGE, Deployment, inspect
from trajevo.core.fsutil import walk_tree, FILE
from trajevo.core.process import host_env, run
from trajevo.core.state import Store

HARNESS = "/opt/trajevo/harness"


class ContainerError(RuntimeError):
    """The evaluation container or Docker failed; nothing about the task follows from this."""


def pack(entries: dict[str, Path | bytes]) -> bytes:
    """A gzipped tar of directories, files and in-memory files, under the given names."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, value in entries.items():
            if isinstance(value, bytes):
                info = tarfile.TarInfo(name)
                info.size = len(value)
                archive.addfile(info, io.BytesIO(value))
            elif value.is_dir():
                for relative, path, kind in walk_tree(value):
                    if kind == FILE:
                        archive.add(path, arcname=f"{name}/{relative}", recursive=False)
            elif value.is_file():
                archive.add(value, arcname=name, recursive=False)
    return buffer.getvalue()


def unpack(data: bytes, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        archive.extractall(destination, filter="data")


class EvalContainer:
    def __init__(self, store: Store, deployment: Deployment):
        self.store, self.deployment = store, deployment
        self.name = f"trajevo-{store.data['id']}-eval"

    async def ensure(self) -> None:
        """Start the container if it is not running; several submissions may ask at once."""
        item = await inspect(self.name)
        if item and item.get("Config", {}).get("Labels", {}).get("trajevo.run") != self.store.data["id"]:
            raise ContainerError(f"container name collision: {self.name}")
        if item and item["State"]["Running"]:
            return
        # Never wait for the lock on the loop: a synchronous `with FileLock` here stalls every
        # coroutine of the process, including the one holding the lock, until the wait times out.
        # Trials of one evaluation run gathered in a single loop, so that stall is the common
        # case, not a corner case. Try without waiting, and let the loop breathe between tries.
        lock = FileLock(str(self.store.layout.lock("eval-container")), timeout=0)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 300
        while True:
            try:
                lock.acquire()
                break
            except Timeout:
                if loop.time() >= deadline:
                    raise
                await asyncio.sleep(0.5)
        try:
            item = await inspect(self.name)
            if item and item.get("Config", {}).get("Labels", {}).get("trajevo.run") != self.store.data["id"]:
                raise ContainerError(f"container name collision: {self.name}")
            if item is None:
                if not await inspect(self.deployment.network):
                    await self.deployment.gateway()  # creates the run's network, which trials reach the gateway on
                await run(["docker", "run", "-d", "--init", "--name", self.name, "--label", f"trajevo.run={self.store.data['id']}",
                           "--network", self.deployment.network,
                           "--mount", f"type=bind,source={ASSETS / 'harness'},target={HARNESS},readonly",
                           RUNTIME_IMAGE, "sleep", "infinity"], timeout=120)
            elif not item["State"]["Running"]:
                await run(["docker", "start", self.name], timeout=120)
        finally:
            lock.release()

    async def call(self, mode: str, label: str, payload: bytes, env: dict[str, str] | None = None,
                   timeout: float | None = None) -> tuple[bytes, str]:
        """Run one trial or verification; returns the archive it sent back and its log."""
        await self.ensure()
        env = env or {}
        argv = ["docker", "exec", "-i", *[arg for name in env for arg in ("--env", name)], self.name,
                "python3", f"{HARNESS}/launch.py", mode, label]
        process = await asyncio.create_subprocess_exec(*argv, env=host_env(env), stdin=asyncio.subprocess.PIPE,
                                                       stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            output, log = await asyncio.wait_for(process.communicate(payload), timeout)
        except BaseException:
            # A call that outlives its limit is ended inside the container with all it started.
            await run(["docker", "exec", self.name, "python3", f"{HARNESS}/launch.py", "kill", label], check=False, timeout=60)
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        text = log.decode("utf-8", errors="replace")
        if not output:
            raise ContainerError(f"the evaluation container returned nothing (exit {process.returncode}): {text[-1500:]}")
        return output, text

    async def remove(self) -> None:
        if await inspect(self.name):
            await run(["docker", "rm", "-f", self.name], check=False, timeout=120)
