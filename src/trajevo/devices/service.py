"""`trajevo gpud`: the broker's HTTP face.

Two kinds of credential, for two different blast radii. The pool token lets a caller ask for a
device; it is the one secret an operator deploys. Each lease then gets a token of its own, and
every operation on that lease wants it, so a token that leaks out of one task container reaches
that container's lease and nothing else — not the pool, not another task's device.

Files move as gzipped tar, the same shape the evaluation container already uses, so a client needs
no library beyond the standard one (`resources/devices/gpuctl.py` is the whole client).
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import sys
from pathlib import Path

from aiohttp import web

from trajevo.core.config import Config, ConfigError
from trajevo.devices import backends
from trajevo.devices.broker import Lease, Pool, PoolError

log = logging.getLogger(__name__)
MAX_UPLOAD = 2 * 1024 * 1024 * 1024  # a kernel tree with its build output


def _bearer(request: web.Request) -> str:
    value = request.headers.get("Authorization", "")
    return value[7:].strip() if value.lower().startswith("bearer ") else ""


class Service:
    def __init__(self, pool: Pool, token: str):
        self.pool, self.token = pool, token
        self._runner: web.AppRunner | None = None
        self._sweeper: asyncio.Task | None = None

    def app(self) -> web.Application:
        app = web.Application(client_max_size=MAX_UPLOAD, middlewares=[self._errors])
        app.add_routes([
            web.get("/health", self._health),
            web.get("/leases", self._status),
            web.post("/leases", self._acquire),
            web.delete("/leases/{id}", self._release),
            web.post("/leases/{id}/exec", self._exec),
            web.post("/leases/{id}/reset", self._reset),
            web.put("/leases/{id}/files", self._put),
            web.get("/leases/{id}/files", self._get),
        ])
        return app

    @web.middleware
    async def _errors(self, request: web.Request, handler):
        """What the caller asked for and what the machine did are different failures: a bad lease or
        an unknown kind is the caller's (4xx), a lease environment that broke is ours (502)."""
        try:
            return await handler(request)
        except PoolError as exc:
            return web.json_response({"error": str(exc)}, status=404 if "lease" in str(exc) else 400)
        except backends.LeaseError as exc:
            return web.json_response({"error": str(exc)}, status=502)
        except web.HTTPException:
            raise
        except Exception as exc:
            log.exception("gpud: %s", exc)
            return web.json_response({"error": f"{type(exc).__name__}: {exc}"}, status=500)

    def _pool_caller(self, request: web.Request) -> None:
        if not secrets.compare_digest(_bearer(request), self.token):
            raise web.HTTPUnauthorized(text='{"error": "the pool token is required to acquire a lease"}',
                                       content_type="application/json")

    def _holder(self, request: web.Request) -> Lease:
        return self.pool.lease(request.match_info["id"], _bearer(request))

    async def _health(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "kinds": sorted(self.pool.settings.kinds)})

    async def _status(self, request: web.Request) -> web.Response:
        self._pool_caller(request)
        return web.json_response(self.pool.status())

    async def _acquire(self, request: web.Request) -> web.Response:
        self._pool_caller(request)
        body = await request.json() if request.can_read_body else {}
        kind = body.get("kind") or (sorted(self.pool.settings.kinds)[:1] or [""])[0]
        held = await self.pool.acquire(kind, body.get("ttl_s"))
        log.info("lease %s: %s device %d", held.id, held.kind, held.index)
        return web.json_response(held.view(token=True))

    async def _release(self, request: web.Request) -> web.Response:
        held = self._holder(request)
        await self.pool.release(held)
        log.info("lease %s released: %s device %d", held.id, held.kind, held.index)
        return web.json_response({"released": held.id})

    async def _reset(self, request: web.Request) -> web.Response:
        held = self._holder(request)
        async with await self.pool.use(held) as lease:
            await lease.backend.reset()
        return web.json_response(held.view())

    async def _exec(self, request: web.Request) -> web.Response:
        held = self._holder(request)
        body = await request.json()
        argv = body.get("argv") or (["sh", "-lc", body["command"]] if body.get("command") else None)
        if not argv or not all(isinstance(part, str) for part in argv):
            raise web.HTTPBadRequest(text='{"error": "give argv (a list of strings) or command (a shell line)"}',
                                     content_type="application/json")
        limit = min(float(body.get("timeout_s") or self.pool.settings.exec_timeout_s),
                    self.pool.settings.exec_timeout_s)
        async with await self.pool.use(held) as lease:
            code, output = await lease.backend.exec(argv, body.get("cwd") or "", body.get("env") or {}, limit)
        return web.json_response({"exit_code": code, "output": output, "lease": held.id, "device": held.index})

    async def _put(self, request: web.Request) -> web.Response:
        held = self._holder(request)
        data = await request.read()
        async with await self.pool.use(held) as lease:
            await lease.backend.put(data, request.query.get("path") or lease.backend.workdir)
        return web.json_response({"bytes": len(data)})

    async def _get(self, request: web.Request) -> web.Response:
        held = self._holder(request)
        async with await self.pool.use(held) as lease:
            data = await lease.backend.get(request.query.get("path") or lease.backend.workdir)
        return web.Response(body=data, headers={"Content-Type": "application/gzip"})

    async def start(self, host: str, port: int) -> int:
        runner = web.AppRunner(self.app())
        await runner.setup()
        await web.TCPSite(runner, host, port).start()
        self._runner = runner
        self._sweeper = asyncio.create_task(self.pool.sweeping())
        return int(runner.addresses[0][1])

    async def stop(self) -> None:
        if self._sweeper is not None:
            self._sweeper.cancel()
            self._sweeper = None
        await self.pool.drain()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None


def token_of(config: Config, project: Path, create: bool = True) -> str:
    """The pool token: the configured one, or one kept in the project so that a broker started
    without a token is still not open to whoever reaches the port. Readers that only want to pass
    the token on (a task container being told how to reach the broker) ask not to create one: a run
    whose tasks need no accelerator should not leave a credential behind in the project."""
    if config.gpud.token is not None:
        return config.gpud.token.get_secret_value()
    path = project / ".trajevo" / "gpud-token"
    if not path.is_file():
        if not create:
            return ""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_urlsafe(32), encoding="utf-8")
        path.chmod(0o600)
    return path.read_text(encoding="utf-8").strip() if path.is_file() else ""


def check_keys(config: Config) -> None:
    """Private keys are checked before the first lease, not on it: ssh refuses a key others can
    read, and a broker that only finds out when a job asks for a device has already made that job
    look like a task failure."""
    for name, kind in config.gpud.kinds.items():
        for target in kind.hosts:
            if not target.key:
                continue
            key = Path(target.key).expanduser()
            if not key.is_file():
                raise ConfigError(f"gpud.kinds.{name}: no private key at {key} for {target.host}")
            if key.stat().st_mode & 0o077:
                raise ConfigError(f"gpud.kinds.{name}: {key} can be read by others, so ssh refuses it; "
                                  f"`chmod 600 {key}`")


async def serve(config: Config, project: Path, port: int | None = None) -> None:
    """Run the broker until interrupted."""
    if not config.gpud.kinds:
        raise ConfigError("gpud has no device kinds: add gpud.kinds to the configuration")
    check_keys(config)
    await backends.sweep()  # devices an earlier broker still holds are nobody's
    service = Service(Pool(config.gpud), token_of(config, project))
    bound = await service.start(config.gpud.host, config.gpud.port if port is None else port)
    print(f"gpud on http://{config.gpud.host}:{bound} serving {', '.join(sorted(config.gpud.kinds))}",
          file=sys.stderr, flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await service.stop()
