"""The pool of devices and the leases held on them.

One lease holds exactly one device for as long as its holder keeps calling. That is the whole
contract: a client acquires, works, releases, and never learns where the device is or what else
shares the machine. The broker is the only thing that knows, so moving an accelerator to another
host, or adding a second kind of one, changes configuration and nothing else.

A holder that stops calling (its container was killed, its job was cancelled) would otherwise keep
a device busy forever, so every lease has a deadline that each call pushes back; the sweeper
reclaims what passes it. Reclaiming destroys the environment, which is also what makes the next
holder's device clean.
"""
from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass, field

from trajevo.core.config import DeviceKind, GpudSettings
from trajevo.devices import backends
from trajevo.devices.backends import Backend, LeaseError, Place, places

SWEEP_S = 10


class PoolError(RuntimeError):
    """The request cannot be served as asked (unknown kind, unknown or expired lease)."""


@dataclass
class Lease:
    id: str
    kind: str
    place: Place
    token: str
    backend: Backend
    created: float
    deadline: float
    busy: bool = False  # one command at a time: a lease is a device, and a device does one thing
    last_used: float = field(default_factory=time.time)

    @property
    def index(self) -> int:
        return self.place.index

    def view(self, token: bool = False) -> dict:
        return {"lease": self.id, "kind": self.kind, "device": self.index, "place": self.place.label,
                "workdir": self.backend.workdir, "created": self.created, "expires": self.deadline,
                "busy": self.busy, **({"token": self.token} if token else {})}


class Pool:
    def __init__(self, settings: GpudSettings):
        self.settings = settings
        self.leases: dict[str, Lease] = {}
        self.free: dict[str, list[Place]] = {name: places(kind) for name, kind in settings.kinds.items()}
        self.waiting: dict[str, int] = {name: 0 for name in settings.kinds}
        self.lock = asyncio.Lock()
        self.released = asyncio.Condition(self.lock)

    def kind(self, name: str) -> DeviceKind:
        if name not in self.settings.kinds:
            known = ", ".join(sorted(self.settings.kinds)) or "none configured"
            raise PoolError(f"unknown device kind {name!r}; this broker has: {known}")
        return self.settings.kinds[name]

    def lease(self, ident: str, token: str) -> Lease:
        """The lease this token holds. An expired or reclaimed lease is gone, not refused silently:
        a client that lost its device must learn it rather than work on a stranger's."""
        held = self.leases.get(ident)
        if held is None:
            raise PoolError(f"no lease {ident}: it was released or reclaimed after its deadline")
        if not secrets.compare_digest(held.token, token):
            raise PoolError("this token does not hold that lease")
        return held

    def renew(self, held: Lease) -> None:
        held.last_used = time.time()
        held.deadline = held.last_used + self.settings.lease_ttl_s

    async def acquire(self, name: str, ttl_s: float | None = None) -> Lease:
        """Wait for a free device of `name` and bring up its environment. Waiting is the normal
        case: the pool is as large as the machine, not as large as the demand."""
        settings = self.kind(name)
        deadline = time.monotonic() + self.settings.acquire_timeout_s
        async with self.lock:
            self.waiting[name] += 1
            try:
                while not self.free[name]:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise PoolError(f"no {name} device came free within {self.settings.acquire_timeout_s:g}s; "
                                        f"{len(places(settings))} in the pool, all held")
                    try:
                        await asyncio.wait_for(self.released.wait(), left)
                    except asyncio.TimeoutError:
                        pass
                place = self.free[name].pop(0)
            finally:
                self.waiting[name] -= 1
            ident = secrets.token_hex(8)
            now = time.time()
            held = Lease(id=ident, kind=name, place=place, token=secrets.token_urlsafe(24),
                         backend=backends.backend(ident, name, settings, place), created=now,
                         deadline=now + (ttl_s or self.settings.lease_ttl_s))
            self.leases[ident] = held
        try:
            await held.backend.create()
            await held.backend.probe()  # the machine says where its toolchain is, before any work
        except BaseException:
            # A client that disconnects while its environment comes up must not leave the device
            # held until the deadline: cancellation is not an error here, it is the normal way a
            # cancelled job lets go. Tearing down can only add a second failure, never explain the
            # first, so what went wrong here is what the caller is told.
            try:
                await held.backend.destroy()
            except Exception:
                pass
            await self._give_back(held)
            raise
        return held

    async def release(self, held: Lease) -> None:
        try:
            await held.backend.destroy()
        finally:
            await self._give_back(held)

    async def _give_back(self, held: Lease) -> None:
        async with self.lock:
            self.leases.pop(held.id, None)
            if held.place not in self.free[held.kind]:
                self.free[held.kind].append(held.place)
            self.released.notify_all()

    async def use(self, held: Lease):
        """Hold the lease for one operation. Two commands at once would share a device that can only
        do one thing, so the second is refused rather than queued behind a stranger's work."""
        async with self.lock:
            if held.busy:
                raise PoolError(f"lease {held.id} is already running a command")
            held.busy = True
        return _Use(self, held)

    async def sweep(self) -> list[str]:
        """Reclaim the leases whose holder stopped calling."""
        now = time.time()
        async with self.lock:
            lapsed = [held for held in self.leases.values() if held.deadline < now and not held.busy]
        for held in lapsed:
            try:
                await self.release(held)
            except LeaseError:
                await self._give_back(held)
        return [held.id for held in lapsed]

    async def sweeping(self) -> None:
        while True:
            await asyncio.sleep(SWEEP_S)
            try:
                await self.sweep()
            except Exception:  # the sweeper outlives one bad lease; the next pass tries again
                pass

    async def drain(self) -> None:
        for held in list(self.leases.values()):
            try:
                await self.release(held)
            except Exception:
                pass

    def status(self) -> dict:
        return {"kinds": {name: {"places": [place.label for place in places(kind)],
                                 "free": sorted(place.label for place in self.free[name]),
                                 "held": sorted(held.place.label for held in self.leases.values() if held.kind == name),
                                 "waiting": self.waiting[name],
                                 "backend": "ssh" if kind.hosts else "container"}
                          for name, kind in self.settings.kinds.items()},
                "leases": [held.view() for held in self.leases.values()]}


class _Use:
    """Marks a lease busy for one operation and pushes its deadline back when it ends: a command
    that runs longer than the lease's time left must not have the device reclaimed under it."""

    def __init__(self, pool: Pool, held: Lease):
        self.pool, self.held = pool, held

    async def __aenter__(self) -> Lease:
        return self.held

    async def __aexit__(self, *_) -> None:
        async with self.pool.lock:
            self.held.busy = False
            self.pool.renew(self.held)
