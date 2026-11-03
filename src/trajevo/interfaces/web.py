"""Read-only local dashboard: progress, results, files, threads and live author sessions.

Runs are started and steered through the desk (`trajevo`); this page only shows them."""
from __future__ import annotations

import asyncio
from pathlib import Path
import secrets
import time
import webbrowser

from aiohttp import web

from trajevo.interfaces import runs
from trajevo.core.config import ConfigError
from trajevo.agents.deployment import ASSETS, author_connection
from trajevo.core.fsutil import is_link, read_json
from trajevo.core.state import Store
from trajevo.agents.threads import Thread


class Dashboard:
    def __init__(self, cwd: Path):
        self.cwd = cwd.resolve()
        self.roots: dict[str, Path] = {}

    def discover(self) -> None:
        for store in runs.runs(self.cwd):
            existing = self.roots.get(store.data["id"])
            if existing and existing != store.root:
                continue  # two directories claim one run identity; keep the first
            self.roots[store.data["id"]] = store.root

    def store(self, identity: str) -> Store:
        if identity not in self.roots:
            raise web.HTTPNotFound(text="unknown run")
        return Store(self.roots[identity])

    def describe(self, store: Store, *, detail: bool = False) -> dict:
        data = store.data
        summary = store.root / "export/summary.json"
        result = {"id": data["id"], "name": store.root.name, "out": str(store.root),
            "prompt": runs.redact(store, data["prompt"]), "created_at": data["created_at"],
            "status": data["status"], "active": runs.active(store), "target": data["target"],
            "elapsed_s": runs.elapsed(store), "summary": read_json(summary) if summary.exists() else None}
        if detail:
            result["actors"] = [{"id": name, "url": actor.get("url"), "workspace": actor.get("workspace"),
                "session": actor.get("session"), "location": actor.get("location", "container"),
                "epoch": actor.get("epoch", 1), "declared": (actor.get("declared") or {}).get("status"),
                "waiting_permission": bool(actor.get("waiting_permission"))} for name, actor in data["actors"].items()]
            result["scenes"] = data["scenes"]
            result["submissions"] = [{"id": name, "scene": item["scene"], "check": item.get("check"),
                "status": item.get("status"),
                "accepted": item.get("evaluation", {}).get("accepted", False),
                "attempts": [{k: a.get(k) for k in ("graded", "passed", "score", "elapsed_s", "trajectory_problems")}
                    for a in item.get("evaluation", {}).get("attempts", [])]} for name, item in data["submissions"].items()]
        return result


DASHBOARD = web.AppKey("dashboard", Dashboard)


def create_app(cwd: Path) -> web.Application:
    dashboard = Dashboard(cwd)
    token = secrets.token_urlsafe(32)

    @web.middleware
    async def local_only(request, handler):
        if request.remote not in ("127.0.0.1", "::1") or request.url.host not in ("127.0.0.1", "localhost", "::1"):
            raise web.HTTPForbidden(text="localhost only")
        if request.method != "GET":
            raise web.HTTPMethodNotAllowed(request.method, ["GET"])
        origin = request.headers.get("Origin")
        if origin and origin != f"{request.scheme}://{request.host}":
            raise web.HTTPForbidden(text="cross-origin requests are not allowed")
        if request.path.startswith("/api/") and not secrets.compare_digest(request.cookies.get("trajevo_web", ""), token):
            raise web.HTTPForbidden(text="open the dashboard before using its API")
        try:
            response = await handler(request)
        except (ConfigError, ValueError, KeyError, OSError) as exc:
            # Keep tracebacks and configuration values off the browser API.
            message = "运行数据无法读取。" if isinstance(exc, ConfigError) else str(exc)
            return web.json_response({"error": message}, status=400)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
        return response

    app = web.Application(middlewares=[local_only], client_max_size=64 * 1024)
    app[DASHBOARD] = dashboard

    async def index(request):
        response = web.FileResponse(ASSETS / "web/index.html")
        response.set_cookie("trajevo_web", token, httponly=True, samesite="Strict")
        return response

    async def assets(request):
        name = request.match_info["name"]
        if name not in ("app.js", "style.css"):
            raise web.HTTPNotFound()
        return web.FileResponse(ASSETS / "web" / name)

    async def listing(request):
        dashboard.discover()
        items = [dashboard.describe(Store(path)) for path in dashboard.roots.values() if (path / "run.json").exists()]
        return web.json_response({"cwd": str(dashboard.cwd),
                                  "runs": sorted(items, key=lambda item: item["created_at"], reverse=True)})

    async def detail(request):
        return web.json_response(dashboard.describe(dashboard.store(request.match_info["id"]), detail=True))

    async def thread(request):
        store = dashboard.store(request.match_info["id"])
        actor_id = request.match_info["actor"]
        actor = store.data["actors"].get(actor_id)
        if actor is None:
            raise web.HTTPNotFound()
        messages = [{**{k: m.get(k) for k in ("seq", "kind", "ts", "epoch", "phase", "delivered_at")},
                     "body": runs.redact(store, m.get("body") or "")[-4000:]}
                    for m in Thread(store.root, actor_id).history()]
        declared = actor.get("declared")
        return web.json_response({"messages": messages, "waiting_permission": bool(actor.get("waiting_permission")),
                                  "declared": {**declared, "note": runs.redact(store, declared.get("note", ""))} if declared else None})

    async def files(request):
        store = dashboard.store(request.match_info["id"])
        relative = request.query.get("path", "")
        try:
            path = runs.public_path(store, relative)
        except PermissionError as exc:
            raise web.HTTPForbidden(text=str(exc)) from None
        if not path.exists():
            raise web.HTTPNotFound()
        if path.is_dir():
            entries = []
            for item in sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.casefold())):
                if item.name.startswith(".") or is_link(item) or item == store.root / "private":
                    continue
                entries.append({"name": item.name, "path": item.relative_to(store.root).as_posix(),
                    "directory": item.is_dir(), "size": item.stat().st_size if item.is_file() else None})
            return web.json_response({"path": relative, "entries": entries})
        # Serve authored content as text, never active HTML/JS from a task.
        with path.open("rb") as stream:
            data = stream.read(512 * 1024 + 1)
        if b"\x00" in data:
            raise ValueError("该文件为二进制格式，请在本地输出目录查看。")
        return web.json_response({"path": relative, "content": runs.redact(store, data[:512 * 1024].decode("utf-8", errors="replace")),
                                  "truncated": len(data) > 512 * 1024})

    async def console(request):
        store = dashboard.store(request.match_info["id"])
        path = store.root / "private/console.log"
        if not path.exists():
            return web.json_response({"text": "该运行尚无进程日志，可查看产物中的 Harbor 评估日志。"})
        # Redact before truncating so a boundary cannot expose half a key.
        return web.json_response({"text": runs.redact(store, path.read_text(encoding="utf-8", errors="replace"))[-64000:]})

    async def connection(request):
        store = dashboard.store(request.match_info["id"])
        actor = request.match_info["actor"]
        if actor not in store.data["actors"]:
            raise web.HTTPNotFound()
        if store.data["actors"][actor].get("external"):
            return web.json_response({"timeline": f"/api/runs/{store.data['id']}/actors/{actor}/timeline"})
        url = await author_connection(store, actor)
        return web.json_response({"url": url} if url else {"released": True})

    timeline_cache, timeline_locks = {}, {}

    async def timeline(request):
        from trajevo.core.config import Config
        from trajevo.agents.paseo import Paseo
        store = dashboard.store(request.match_info["id"])
        actor_id = request.match_info["actor"]
        actor = store.data["actors"].get(actor_id)
        if not actor or not actor.get("external"):
            raise web.HTTPNotFound()
        if not actor.get("session"):
            return web.json_response({"text": "会话正在启动…"})
        key = (store.data["id"], actor_id, actor["session"])
        async with timeline_locks.setdefault(key, asyncio.Lock()):
            cached = timeline_cache.get(key)
            if cached and time.monotonic() - cached[0] < 10:
                return web.json_response({"text": cached[1]})
            try:
                items = await Paseo(store, Config.model_validate(store.data["config"]), actor_id).logs()
            except (RuntimeError, asyncio.TimeoutError):
                return web.json_response({"error": "会话服务暂时不可用，请检查 Paseo 后重试。"}, status=503)
            text = runs.redact(store, items)
            timeline_cache[key] = (time.monotonic(), text[-512 * 1024:])
            return web.json_response({"text": timeline_cache[key][1]})

    app.add_routes([web.get("/", index), web.get("/assets/{name}", assets), web.get("/api/runs", listing),
        web.get("/api/runs/{id}", detail), web.get("/api/runs/{id}/files", files), web.get("/api/runs/{id}/console", console),
        web.get("/api/runs/{id}/actors/{actor}/connection", connection),
        web.get("/api/runs/{id}/actors/{actor}/thread", thread),
        web.get("/api/runs/{id}/actors/{actor}/timeline", timeline)])
    return app


async def serve(cwd: Path, port: int, open_browser: bool = True) -> None:
    if not 0 <= port <= 65535:
        raise ValueError("port must be between 0 and 65535")
    runner = web.AppRunner(create_app(cwd))
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", port)
        await site.start()
        actual = site._server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{actual}"
        print(f"TrajEvo dashboard (read-only): {url}\nWorking directory: {cwd.resolve()}", flush=True)
        if open_browser:
            await asyncio.to_thread(webbrowser.open, url)
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
