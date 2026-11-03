"""Local dashboard over the existing CLI; workers survive browser/server closure."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
import webbrowser

from aiohttp import web
from filelock import FileLock, Timeout as LockTimeout

from trajevo.config import ConfigError, load_config
from trajevo.deployment import ASSETS, author_connection
from trajevo.fsutil import is_link, read_json, write_json
from trajevo.process import host_env
from trajevo.state import Store
from trajevo.threads import Thread, user_body


class Dashboard:
    def __init__(self, cwd: Path, config: str):
        self.cwd = cwd.resolve()
        self.config = str(self.path(config))
        self.roots: dict[str, Path] = {}
        self.children: dict[str, subprocess.Popen] = {}

    def path(self, value: str) -> Path:
        path = Path(value).expanduser()
        return (self.cwd / path).resolve() if not path.is_absolute() else path.resolve()

    def register(self, path: Path) -> Store:
        store = Store(path)
        existing = self.roots.get(store.data["id"])
        if existing and existing != store.root:
            raise ConfigError("two output directories have the same run identity")
        self.roots[store.data["id"]] = store.root
        return store

    def discover(self) -> None:
        for path in (self.cwd / "runs").glob("*/run.json"):
            if not is_link(path.parent):
                try:
                    self.register(path.parent)
                except (OSError, ValueError, KeyError):
                    pass

    def store(self, identity: str) -> Store:
        if identity not in self.roots:
            raise web.HTTPNotFound(text="unknown run")
        return Store(self.roots[identity])

    def busy(self, store: Store) -> bool:
        child = self.children.get(store.data["id"])
        if child and child.poll() is None:
            return True
        try:
            with store.lock():
                return False
        except LockTimeout:
            return True

    def redact(self, store: Store, text: str) -> str:
        values = []
        for name in ("access.json", "issued.json"):
            path = store.root / "private" / name
            if path.is_file():
                values.extend(read_json(path).values())
        values.extend(read_json(path).get("password") for path in (store.root / "private").glob("*-connection.json"))
        gateway = store.root / "private/gateway-config/gateway.json"
        if gateway.is_file():
            values.extend(e.get("api_key") for e in read_json(gateway).get("endpoints", {}).values())
        for value in values:
            if value:
                text = text.replace(value, "[redacted]")
        return text

    def describe(self, store: Store, *, detail: bool = False) -> dict:
        data = store.data
        summary = store.root / "export/summary.json"
        meta = store.root / "private/web.json"
        child = self.children.get(data["id"])
        active = self.busy(store)
        saved = read_json(meta) if meta.exists() else {}
        elapsed = data.get("elapsed_s", 0)
        if child and child.poll() is None and saved.get("started_at"):
            elapsed = max(elapsed, saved.get("elapsed_at_start", 0) + time.time() - saved["started_at"])
        result = {"id": data["id"], "name": store.root.name, "out": str(store.root),
            "prompt": self.redact(store, data["prompt"]), "created_at": data["created_at"],
            "status": data["status"], "active": active, "target": data["target"],
            "elapsed_s": elapsed, "returncode": child.poll() if child else None,
            "summary": read_json(summary) if summary.exists() else None,
            "config_path": saved.get("config", self.config)}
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

    def launch(self, store: Store, config_path: str, target: int | None = None, extra: tuple[str, ...] = ()) -> None:
        """Run `trajevo start` for this run in a detached worker that outlives the dashboard."""
        if self.busy(store):
            raise web.HTTPConflict(text="this run is already active")
        config_path = str(self.path(config_path))
        config = load_config(config_path)
        store.check_config(config)
        args = [sys.executable, "-u", "-m", "trajevo.cli", "start", "--config", config_path, "--out", str(store.root), *extra]
        if store.data["target"] is None and store.data["status"] == "prepared":
            if isinstance(target, bool) or not isinstance(target, int) or target < 1:
                raise ConfigError("prepared feedback requires a positive trajectory target")
            args += ["--target", str(target)]
        with FileLock(str(store.root / ".web-launch.lock"), timeout=0):
            if self.busy(store):
                raise web.HTTPConflict(text="this run is already active")
            write_json(store.root / "private/web.json", {"config": config_path, "started_at": time.time(),
                                                        "elapsed_at_start": store.data.get("elapsed_s", 0)})
            log = store.root / "private/web-console.log"
            with log.open("ab", buffering=0) as stream:
                stream.write(f"\n--- start {' '.join(extra)} {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n".encode())
                options = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
                child = subprocess.Popen(args, cwd=self.cwd, env=host_env({"PYTHONUNBUFFERED": "1"}),
                    stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT, **options)
            self.children[store.data["id"]] = child

    def saved_config(self, store: Store) -> str:
        meta = store.root / "private/web.json"
        return (read_json(meta).get("config") if meta.exists() else None) or self.config


DASHBOARD = web.AppKey("dashboard", Dashboard)


def create_app(cwd: Path, config: str = "configs/local.yaml") -> web.Application:
    dashboard = Dashboard(cwd, config)
    token = secrets.token_urlsafe(32)

    @web.middleware
    async def local_only(request, handler):
        if request.remote not in ("127.0.0.1", "::1") or request.url.host not in ("127.0.0.1", "localhost", "::1"):
            raise web.HTTPForbidden(text="localhost only")
        origin = request.headers.get("Origin")
        if origin and origin != f"{request.scheme}://{request.host}":
            raise web.HTTPForbidden(text="cross-origin requests are not allowed")
        if request.path.startswith("/api/") and not secrets.compare_digest(request.cookies.get("trajevo_web", ""), token):
            raise web.HTTPForbidden(text="open the dashboard before using its API")
        try:
            response = await handler(request)
        except LockTimeout:
            # filelock's Timeout is an OSError, so it must be caught first.
            return web.json_response({"error": "该运行正被其他进程使用。"}, status=409)
        except (ConfigError, ValueError, KeyError, OSError) as exc:
            # Config validation errors can contain user-supplied values; keep the
            # original traceback off the browser API.
            message = "配置无法读取或不匹配，请检查配置文件。" if isinstance(exc, ConfigError) else str(exc)
            return web.json_response({"error": message}, status=400)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
        return response

    app = web.Application(middlewares=[local_only], client_max_size=1024 * 1024)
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

    async def settings(request):
        result = {"cwd": str(dashboard.cwd), "config": dashboard.config}
        try:
            current = load_config(dashboard.path(request.query.get("config", dashboard.config)))
            result.update(model=current.role("solver").model, solver=current.role("solver").harness)
        except ConfigError:
            result["config_error"] = "请选择可用的 local.yaml 配置。"
        return web.json_response(result)

    async def runs(request):
        dashboard.discover()
        items = [dashboard.describe(Store(path)) for path in dashboard.roots.values() if (path / "run.json").exists()]
        return web.json_response(sorted(items, key=lambda item: item["created_at"], reverse=True))

    async def create(request):
        body = await request.json()
        prompt, out, target = body.get("prompt", ""), body.get("out", ""), body.get("target")
        if not isinstance(prompt, str) or not prompt.strip() or not isinstance(out, str) or not out.strip():
            raise ValueError("请填写 prompt 和输出目录。")
        if isinstance(target, bool) or not isinstance(target, int) or target < 1:
            raise ValueError("目标轨迹数量必须为正整数。")
        config_path = str(dashboard.path(body.get("config") or dashboard.config))
        current = load_config(config_path)
        store = Store.create(dashboard.path(out), current, prompt, target)
        store.data["cwd"] = str(dashboard.cwd)
        store.save()
        dashboard.register(store.root)
        dashboard.launch(store, config_path)
        return web.json_response(dashboard.describe(store), status=201)

    async def attach(request):
        body = await request.json()
        return web.json_response(dashboard.describe(dashboard.register(dashboard.path(body["out"]))))

    async def detail(request):
        return web.json_response(dashboard.describe(dashboard.store(request.match_info["id"]), detail=True))

    async def action(request):
        store = dashboard.store(request.match_info["id"])
        body = await request.json()
        name = request.match_info["action"]
        if name == "resume":
            dashboard.launch(store, body.get("config") or dashboard.saved_config(store), body.get("target"))
        elif name == "rewind":
            scene = body.get("scene")
            if not isinstance(scene, str) or scene not in {s["id"] for s in store.data["scenes"]}:
                raise ValueError("请选择要重开的场景。")
            extra = ("--rewind-scene", scene, *(("--reset-workspace",) if body.get("reset_workspace") is True else ()))
            dashboard.launch(store, body.get("config") or dashboard.saved_config(store), extra=extra)
        elif name == "fork":
            from trajevo.cli import fork_run
            out, target = body.get("out"), body.get("target")
            if not isinstance(out, str) or not out.strip():
                raise ValueError("请填写新的输出目录。")
            if isinstance(target, bool) or not isinstance(target, int) or target < 1:
                raise ValueError("目标轨迹数量必须为正整数。")
            config_path = str(dashboard.path(body.get("config") or dashboard.saved_config(store)))
            config = load_config(config_path)
            try:
                forked = fork_run(store.root, dashboard.path(out), config, target)
            except ConfigError as exc:  # run-state errors, not configuration values: safe to show
                raise ValueError(str(exc)) from exc
            forked.data["cwd"] = str(dashboard.cwd)
            forked.save()
            dashboard.register(forked.root)
            dashboard.launch(forked, config_path)
            return web.json_response(dashboard.describe(forked), status=201)
        else:
            # Use exactly the CLI stop semantics, including draining paid trials.
            from argparse import Namespace
            from trajevo.cli import dispatch
            await dispatch(Namespace(command="stop", out=store.root))
        return web.json_response(dashboard.describe(Store(store.root)))

    async def thread(request):
        store = dashboard.store(request.match_info["id"])
        actor_id = request.match_info["actor"]
        actor = store.data["actors"].get(actor_id)
        if actor is None:
            raise web.HTTPNotFound()
        if request.method == "POST":
            body = await request.json()
            if not isinstance(body.get("text"), str):
                raise ValueError("请输入要发给作者的内容。")
            Thread(store.root, actor_id).queue("user", user_body(dashboard.redact(store, body["text"])), actor.get("epoch", 1))
        messages = [{**{k: m.get(k) for k in ("seq", "kind", "ts", "epoch", "phase", "delivered_at")},
                     "body": dashboard.redact(store, m.get("body") or "")[-4000:]}
                    for m in Thread(store.root, actor_id).history()]
        declared = actor.get("declared")
        return web.json_response({"messages": messages, "waiting_permission": bool(actor.get("waiting_permission")),
                                  "declared": {**declared, "note": dashboard.redact(store, declared.get("note", ""))} if declared else None})

    def public_path(store, value):
        path = store.root / value
        resolved = path.resolve()
        if not resolved.is_relative_to(store.root) or resolved.is_relative_to(store.root / "private"):
            raise web.HTTPForbidden(text="private or external paths are not served")
        if any(is_link(parent) for parent in (path, *path.parents) if parent.is_relative_to(store.root)):
            raise web.HTTPForbidden(text="linked paths are not served")
        if any(part.startswith(".") for part in Path(value).parts):
            raise web.HTTPForbidden(text="hidden paths are not served")
        return resolved

    async def files(request):
        store = dashboard.store(request.match_info["id"])
        relative = request.query.get("path", "")
        path = public_path(store, relative)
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
        return web.json_response({"path": relative, "content": dashboard.redact(store, data[:512 * 1024].decode("utf-8", errors="replace")),
                                  "truncated": len(data) > 512 * 1024})

    async def console(request):
        store = dashboard.store(request.match_info["id"])
        path = store.root / "private/web-console.log"
        if not path.exists():
            return web.json_response({"text": "该运行尚无网页启动日志，可查看产物中的 Harbor 评估日志。"})
        # Redact before truncating so a boundary cannot expose half a key.
        return web.json_response({"text": dashboard.redact(store, path.read_text(encoding="utf-8", errors="replace"))[-64000:]})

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
        from trajevo.config import Config
        from trajevo.paseo import Paseo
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
            text = dashboard.redact(store, items)
            timeline_cache[key] = (time.monotonic(), text[-512 * 1024:])
            return web.json_response({"text": timeline_cache[key][1]})

    app.add_routes([web.get("/", index), web.get("/assets/{name}", assets), web.get("/api/settings", settings),
        web.get("/api/runs", runs), web.post("/api/runs", create), web.post("/api/attach", attach),
        web.get("/api/runs/{id}", detail), web.post("/api/runs/{id}/{action:resume|stop|rewind|fork}", action),
        web.get("/api/runs/{id}/files", files), web.get("/api/runs/{id}/console", console),
        web.get("/api/runs/{id}/actors/{actor}/connection", connection),
        web.get("/api/runs/{id}/actors/{actor}/thread", thread), web.post("/api/runs/{id}/actors/{actor}/thread", thread),
        web.get("/api/runs/{id}/actors/{actor}/timeline", timeline)])
    return app


async def serve(cwd: Path, config: str, port: int, open_browser: bool = True) -> None:
    if not 0 <= port <= 65535:
        raise ValueError("port must be between 0 and 65535")
    runner = web.AppRunner(create_app(cwd, config))
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", port)
        await site.start()
        actual = site._server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{actual}"
        print(f"TrajEvo: {url}\nWorking directory: {cwd.resolve()}", flush=True)
        if open_browser:
            await asyncio.to_thread(webbrowser.open, url)
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
