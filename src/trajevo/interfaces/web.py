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
from trajevo.core.secrets import credentials, run_secrets
from trajevo.core.state import Store
from trajevo.agents.threads import Thread


class Dashboard:
    def __init__(self, cwd: Path):
        self.cwd = cwd.resolve()
        self.roots: dict[str, Path] = {}
        # Each run's submission texts, kept between requests: a request reads again only the
        # verdicts that changed, and has a Store (one state of the run) of its own.
        self.texts: dict[str, dict] = {}

    def discover(self) -> None:
        for store in runs.runs(self.cwd):
            existing = self.roots.get(store.data["id"])
            if existing and existing != store.root:
                continue  # two directories claim one run identity; keep the first
            self.roots[store.data["id"]] = store.root

    def store(self, identity: str) -> Store:
        if identity not in self.roots:
            raise web.HTTPNotFound(text="unknown run")
        cache = self.texts.setdefault(identity, {})
        try:
            return Store(self.roots[identity], texts_cache=cache)
        except ValueError:  # run.json caught while the supervisor replaced it: read it again
            time.sleep(0.2)
            return Store(self.roots[identity], texts_cache=cache)

    def describe(self, store: Store, *, detail: bool = False, tree: bool = False) -> dict:
        data = store.data
        summary = store.layout.export / "summary.json"
        result = {"id": data["id"], "name": store.root.name, "out": str(store.root),
            "prompt": runs.redact(store, data["prompt"]), "created_at": data["created_at"],
            "status": data["status"], "active": runs.active(store), "target": store.target() or None,
            "elapsed_s": runs.elapsed(store), "summary": read_json(summary) if summary.exists() else None}
        if detail:
            result.update(production(store, tree))
            result["load"] = read_json(store.layout.load) if (store.layout.load).is_file() else None
            reports = [event for event in read_jsonl(store.layout.events) if event.get("kind") == "report"]
            result["report"] = {"ts": reports[-1]["ts"], "text": runs.redact(store, reports[-1]["text"])} if reports else None
        return result


def _serialize_revision(key: str, item: dict, counted: set[str], clean, trouble) -> dict:
    attempts = item.get("attempts") or []
    return {
        "key": key, "task": item.get("task"), "direction": item.get("direction"), "status": item.get("status"),
        "counted": key in counted, "seed": bool(item.get("seed")),
        "why": clean(trouble(item)) if item.get("status") == "rejected" else clean(item.get("uncounted") or ""),
        "passed": (item.get("difficulty") or {}).get("passed"), "tries": (item.get("difficulty") or {}).get("tries"),
        "reused": bool(item.get("reused")), "golden": (item.get("oracle") or {}).get("agent_tool_calls"),
        "attempts": [{"passed": attempt.get("passed"), "graded": attempt.get("graded"), "score": attempt.get("score"),
                      "tool_calls": attempt.get("agent_tool_calls"), "stop_reason": attempt.get("stop_reason"),
                      "reasoning_chars": attempt.get("reasoning_chars"), "assistant_turns": attempt.get("assistant_turns"),
                      "transcript": f"evidence/evaluations/{key}/solver-{index + 1:03}.md"}
                     for index, attempt in enumerate(attempts)],
        "error": clean(item.get("error") or "")[:300],
    }


def _build_node(name: str, item: dict, own: list[dict], submissions: dict, actors: dict, clean) -> dict:
    parent_key = item.get("parent")
    kind = "reuse" if item.get("kind") == "desk" and any(r["reused"] for r in own) else item.get("kind")
    host_id = item.get("session_host") or name
    return {
        "id": name, "direction": item.get("direction"), "kind": kind, "status": item.get("status"),
        "parent": (submissions.get(parent_key) or {}).get("assignment") if parent_key else None,
        "parent_task": item.get("parent_task"), "seed": item.get("seed"),
        "salvage_from": item.get("salvage_from"), "session_actor": host_id,
        "note": clean(item.get("note") or ""),
        "task": next((r["task"] for r in reversed(own)), None) or item.get("seed_task") or item.get("salvage_task"),
        "accepted": any(r["counted"] for r in own), "revisions": own, "session": bool((actors.get(host_id) or {}).get("session")),
        "workspace": (actors.get(host_id) or {}).get("workspace"), "created_at": item.get("created_at", 0),
        "minutes_left": round((item["deadline"] - time.time()) / 60) if item.get("deadline") and item.get("status") in ("running", "blocked") else None,
    }


def production(store: Store, tree: bool = True) -> dict:
    """What the page shows of production: each direction's progress and, with `tree`, its
    assignments as a tree, a derived task under the assignment whose task it derives from, each
    with its revisions and the model's tries. The overview, polled every few seconds, asks for the
    progress only."""
    import math
    from trajevo.production import assignments as planner
    submissions, work = store.submissions(), store.assignments()
    members = planner.pool(store)
    counted = {key for items in members.values() for key, item in items if not item.get("uncounted")}
    over_share = ((store.data.get("config") or {}).get("assignments") or {}).get("over_share", 2.0)

    # Lightweight per-assignment and per-direction tallies shared by both overview and tree views.
    accepted_owners: set[str] = set()
    rejected_by_dir: dict[str, int] = {}
    for key, item in submissions.items():
        owner = item.get("assignment") or f"desk:{key}"
        if key in counted:
            accepted_owners.add(owner)
        if item.get("status") == "rejected" and item.get("direction"):
            rejected_by_dir[item["direction"]] = rejected_by_dir.get(item["direction"], 0) + 1

    work_by_dir: dict[str, list[dict]] = {}
    for item in work.values():
        work_by_dir.setdefault(item.get("direction") or "", []).append(item)

    directions = []
    for direction in store.directions():
        did = direction["id"]
        mine = work_by_dir.get(did, [])
        own = planner.made(store, members.get(did, []))
        directions.append({
            "id": did, "title": direction.get("title"), "count": direction["count"],
            "cap": direction.get("cap") or math.ceil(direction["count"] * over_share), "accepted": len(own),
            "parents": sum(item["id"] in accepted_owners and item.get("kind") in ("build", "adopt") for item in mine),
            "rejected": rejected_by_dir.get(did, 0),
            "live": {kind: sum(item.get("kind") == kind and item.get("status") in planner.LIVE for item in mine)
                     for kind in ("build", "derive", "salvage", "adopt")},
            "saturated": ((store.data.get("saturated") or {}).get(did) or {}).get("reason"),
            "paused": ((store.data.get("paused") or {}).get(did) or {}).get("reason"),
        })

    finished = [item.get("finished_at") or 0 for items in members.values() for _, item in planner.made(store, items)]
    found = {"directions": directions, "pace": pace(finished, runs.elapsed(store), store.target(), runs.active(store)),
             "live": sum(item.get("status") in planner.LIVE for item in work.values()),
             "accepted_nodes": len(accepted_owners)}
    if not tree:
        return found

    actors = store.data.get("actors", {})
    clean = credentials(run_secrets(store.root)).scrub  # read once for every revision
    revisions: dict[str, list[dict]] = {}
    for key, item in submissions.items():
        revisions.setdefault(item.get("assignment") or f"desk:{key}", []).append(
            _serialize_revision(key, item, counted, clean, planner.trouble)
        )
    entries = [*work.items(), *((ident, {"id": ident, "direction": items[0]["direction"], "kind": "desk"})
                                for ident, items in revisions.items() if ident.startswith("desk:"))]
    nodes = [_build_node(name, item, revisions.get(name, []), submissions, actors, clean) for name, item in entries]
    return {**found, "nodes": sorted(nodes, key=lambda node: node["created_at"])}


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

    async def tree(request):
        store = dashboard.store(request.match_info["id"])
        found = await asyncio.to_thread(production, store, True)
        return web.json_response({"nodes": found["nodes"], "directions": found["directions"]})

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
                if item.name.startswith(".") or is_link(item) or item == store.layout.private:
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
        path = store.layout.supervisor_log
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
            text = runs.redact(store, transcript(store.layout.sessions / actor_id))
            timeline_cache[key] = (time.monotonic(), text[-512 * 1024:])
            return web.json_response({"text": timeline_cache[key][1]})

    app.add_routes([web.get("/", index), web.get("/assets/{name}", assets), web.get("/api/runs", listing),
        web.get("/api/runs/{id}", detail), web.get("/api/runs/{id}/tree", tree), web.get("/api/runs/{id}/files", files), web.get("/api/runs/{id}/console", console),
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
