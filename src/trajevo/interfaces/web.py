"""Read-only local dashboard: progress, results, files, threads and producer sessions.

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
from trajevo.agents.deployment import ASSETS
from trajevo.core.fsutil import is_link, read_json, read_jsonl
from trajevo.core.secrets import run_secrets, scrub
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
        try:
            return Store(self.roots[identity])
        except ValueError:  # run.json caught while the supervisor replaced it: read it again
            time.sleep(0.2)
            return Store(self.roots[identity])

    def describe(self, store: Store, *, detail: bool = False) -> dict:
        data = store.data
        summary = store.root / "export/summary.json"
        result = {"id": data["id"], "name": store.root.name, "out": str(store.root),
            "prompt": runs.redact(store, data["prompt"]), "created_at": data["created_at"],
            "status": data["status"], "active": runs.active(store), "target": store.target() or None,
            "elapsed_s": runs.elapsed(store), "summary": read_json(summary) if summary.exists() else None}
        if detail:
            result.update(production(store))
            result["load"] = read_json(store.root / "load.json") if (store.root / "load.json").is_file() else None
            reports = [event for event in read_jsonl(store.root / "events.jsonl") if event.get("kind") == "report"]
            result["report"] = {"ts": reports[-1]["ts"], "text": runs.redact(store, reports[-1]["text"])} if reports else None
        return result


def production(store: Store) -> dict:
    """What the page shows of production: each direction's progress, and its assignments as a
    tree, a derived task under the assignment whose task it derives from, each with its revisions."""
    import math
    from trajevo.production import assignments as planner
    submissions, work = store.submissions(), store.assignments()
    members = planner.pool(store)
    counted = {key for items in members.values() for key, item in items if not item.get("uncounted")}
    over_share = ((store.data.get("config") or {}).get("assignments") or {}).get("over_share", 2.0)
    actors = store.data.get("actors", {})
    held = run_secrets(store.root)  # read once: every revision is redacted with them

    def clean(text: str) -> str:
        return scrub(text, held)
    revisions: dict[str, list[dict]] = {}
    for key, item in submissions.items():
        attempts = item.get("attempts") or []
        revisions.setdefault(item.get("assignment") or f"desk:{key}", []).append({
            "key": key, "task": item.get("task"), "direction": item.get("direction"), "status": item.get("status"), "counted": key in counted,
            "seed": bool(item.get("seed")), "why": clean(planner.trouble(item)) if item.get("status") == "rejected" else clean(item.get("uncounted") or ""),
            "student_pass_rate": (item.get("student") or {}).get("pass_rate"),
            "tool_calls": attempts[0].get("agent_tool_calls") if attempts else None,
            "error": clean(item.get("error") or "")[:300]})
    nodes = []
    for name, item in [*work.items(), *((ident, {"id": ident, "direction": items[0]["direction"], "kind": "desk"})
                                         for ident, items in revisions.items() if ident.startswith("desk:"))]:
        own = revisions.get(name, [])
        parent_key = item.get("parent")
        nodes.append({
            "id": name, "direction": item.get("direction"), "kind": item.get("kind"), "status": item.get("status"),
            "parent": (submissions.get(parent_key) or {}).get("assignment") if parent_key else None,
            "parent_task": item.get("parent_task"), "seed": item.get("seed"), "note": clean(item.get("note") or ""),
            "task": next((r["task"] for r in reversed(own)), None) or item.get("seed_task"),
            "accepted": any(r["counted"] for r in own), "revisions": own, "session": bool((actors.get(name) or {}).get("session")),
            "workspace": (actors.get(name) or {}).get("workspace"), "created_at": item.get("created_at", 0),
            "minutes_left": round((item["deadline"] - time.time()) / 60) if item.get("deadline") and item.get("status") in ("running", "blocked") else None})
    directions = []
    for direction in store.directions():
        mine = [node for node in nodes if node["direction"] == direction["id"]]
        own = planner.made(store, members.get(direction["id"], []))
        directions.append({
            "id": direction["id"], "title": direction.get("title"), "count": direction["count"],
            "cap": direction.get("cap") or math.ceil(direction["count"] * over_share), "accepted": len(own),
            "parents": sum(node["accepted"] and node["kind"] in ("build", "adopt") for node in mine),
            "rejected": sum(r["status"] == "rejected" for node in mine for r in node["revisions"]),
            "live": {kind: sum(node["kind"] == kind and node["status"] in planner.LIVE for node in mine) for kind in ("build", "derive", "adopt")},
            "saturated": ((store.data.get("saturated") or {}).get(direction["id"]) or {}).get("reason"),
            "paused": ((store.data.get("paused") or {}).get(direction["id"]) or {}).get("reason")})
    finished = [item.get("finished_at") or 0 for items in members.values() for _, item in planner.made(store, items)]
    return {"directions": directions, "nodes": sorted(nodes, key=lambda node: node["created_at"]),
            "pace": pace(finished, runs.elapsed(store), store.target(), runs.active(store))}


PACE_WINDOW_S = 2 * 3600


def pace(finished: list[float], elapsed_s: float, target: int, active: bool, now: float | None = None) -> dict:
    """How fast tasks are accepted lately (the last two hours, or the run so far when it is younger)
    and, while the run produces, how long the rest of the target takes at that pace."""
    now = time.time() if now is None else now
    window = min(PACE_WINDOW_S, elapsed_s) if elapsed_s else PACE_WINDOW_S
    recent = sum(now - window <= at <= now for at in finished)
    per_hour = recent / (window / 3600) if window else 0.0
    left = max(0, (target or 0) - len(finished))
    return {"window_h": round(window / 3600, 1), "recent": recent, "per_hour": round(per_hour, 1),
            "left": left, "eta_s": round(left / per_hour * 3600) if active and left and per_hour else None}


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
        # Off the event loop: a large run takes a second, and the page polls other endpoints meanwhile.
        store = dashboard.store(request.match_info["id"])
        return web.json_response(await asyncio.to_thread(dashboard.describe, store, detail=True))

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
        return web.json_response({"messages": messages,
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

    timeline_cache, timeline_locks = {}, {}

    async def timeline(request):
        from trajevo.agents.local import transcript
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
            if cached and time.monotonic() - cached[0] < 3:
                return web.json_response({"text": cached[1]})
            text = runs.redact(store, transcript(store.root / "private/sessions" / actor_id))
            timeline_cache[key] = (time.monotonic(), text[-512 * 1024:])
            return web.json_response({"text": timeline_cache[key][1]})

    app.add_routes([web.get("/", index), web.get("/assets/{name}", assets), web.get("/api/runs", listing),
        web.get("/api/runs/{id}", detail), web.get("/api/runs/{id}/files", files), web.get("/api/runs/{id}/console", console),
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
