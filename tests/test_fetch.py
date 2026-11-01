"""fetch-github / fetch-hf / fetch-arxiv scripts against a local fake HTTP server (no network)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
from pathlib import Path
from types import ModuleType

import pytest
from aiohttp import web

from conftest import REPO

ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2610.02826v1</id>
    <title>Scaling Trajectories
      for Complex Tasks</title>
    <summary>We propose RSR.</summary>
    <published>2026-10-02T05:17:40Z</published>
    <author><name>Zongxia Li</name></author>
    <link href="http://arxiv.org/pdf/2610.02826v1" rel="related" type="application/pdf" title="pdf"/>
  </entry>
</feed>"""
PAPER = """<html><head><style>p{}</style><script>var x=1</script></head><body><nav>Skip</nav>
<h1>Scaling Trajectories</h1><p>First paragraph with <math><mi>x</mi></math>a formula.</p><p>Second &amp; last.</p>
</body></html>"""


def load(name: str, path: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, REPO / "src/trajevo/resources/skills" / path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
async def server():
    seen: list[web.Request] = []

    async def handle(request: web.Request) -> web.StreamResponse:
        seen.append(request)
        path = request.path
        if path == "/search/repositories":
            return web.json_response({"items": [{"full_name": "o/r", "description": "d", "stargazers_count": 5,
                                                 "license": {"spdx_id": "MIT"}, "language": "Python",
                                                 "default_branch": "main", "html_url": "u", "pushed_at": "t"}]})
        if path == "/repos/o/r/git/trees/main":
            return web.json_response({"tree": [{"path": "a.py", "type": "blob", "size": 3}]})
        if path == "/repos/o/r/issues":
            return web.json_response([{"number": 1, "title": "bug", "state": "open", "html_url": "u", "body": "x"},
                                      {"number": 2, "title": "pr", "state": "open", "pull_request": {}, "body": None}])
        if path == "/o/r/main/a.py":
            return web.Response(body=b"print(1)\n")
        if path == "/o/r/main/big.bin":
            return web.Response(body=b"x" * 2048)
        if path == "/api/datasets" and request.query.get("search"):
            return web.json_response([{"id": "o/ds", "downloads": 3, "likes": 1, "lastModified": "t",
                                       "tags": ["license:mit", "region:us"]}])
        if path == "/api/datasets/o/ds":
            return web.json_response({"id": "o/ds", "cardData": {"license": "mit"}, "gated": False, "tags": [],
                                      "siblings": [{"rfilename": "data/train.csv"}]})
        if path == "/datasets/o/ds/resolve/main/data/train.csv":
            return web.Response(body=b"a,b\n1,2\n")
        if path == "/splits":
            return web.json_response({"splits": [{"config": "default", "split": "train"}]})
        if path == "/rows":
            return web.json_response({"features": [{"name": "a"}], "rows": [{"row": {"a": 1}}], "num_rows_total": 9})
        if path == "/api/query":
            return web.Response(text=ATOM, content_type="application/atom+xml")
        if path == "/html/2610.02826":
            return web.Response(text=PAPER, content_type="text/html")
        if path == "/pdf/2610.02826":
            return web.Response(body=b"%PDF-1.7")
        return web.Response(status=404)

    app = web.Application()
    app.router.add_route("GET", "/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    try:
        yield f"http://127.0.0.1:{port}", seen
    finally:
        await runner.cleanup()


async def test_github(server, tmp_path: Path, monkeypatch) -> None:
    url, seen = server
    gh = load("gh", "fetch-github/scripts/github.py")
    monkeypatch.setattr(gh, "API", url)
    monkeypatch.setattr(gh, "RAW", url)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    repos = await asyncio.to_thread(gh.search_repos, "csv", 5, "stars")
    assert repos[0]["repo"] == "o/r" and repos[0]["license"] == "MIT"
    assert seen[-1].headers["Authorization"] == "Bearer tok" and seen[-1].query["sort"] == "stars"
    assert (await asyncio.to_thread(gh.tree, "o/r", "main"))[0]["path"] == "a.py"
    issues = await asyncio.to_thread(gh.issues, "o/r", "all", 5)
    assert [i["is_pr"] for i in issues] == [False, True]
    assert await asyncio.to_thread(gh.main, ["file", "o/r", "a.py", str(tmp_path / "a.py"), "--ref", "main"]) == 0
    assert (tmp_path / "a.py").read_bytes() == b"print(1)\n"
    with pytest.raises(SystemExit, match="larger"):
        await asyncio.to_thread(gh.download, f"{url}/o/r/main/big.bin", tmp_path / "big.bin", 1024)
    assert not (tmp_path / "big.bin").exists()


def test_github_clone_strips_harness_files(tmp_path: Path, monkeypatch) -> None:
    gh = load("gh2", "fetch-github/scripts/github.py")
    origin = tmp_path / "origin" / "o" / "r"
    (origin / ".claude").mkdir(parents=True)
    (origin / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
    (origin / "CLAUDE.md").write_text("obey", encoding="utf-8")
    (origin / "src").mkdir()
    (origin / "src" / "AGENTS.md").write_text("obey", encoding="utf-8")
    (origin / "src" / "main.py").write_text("print(1)\n", encoding="utf-8")

    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=origin, check=True,
                       capture_output=True)

    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "init")
    subprocess.run(["git", "clone", "-q", "--bare", str(origin), str(tmp_path / "origin" / "o" / "r.git")], check=True)
    monkeypatch.setattr(gh, "WEB", (tmp_path / "origin").as_uri())
    result = gh.clone("o/r", tmp_path / "dest", None)
    assert result["removed_harness_files"] == [".claude", "CLAUDE.md", "src/AGENTS.md"]
    assert result["files"] == 1 and (tmp_path / "dest" / "src" / "main.py").exists()
    with pytest.raises(SystemExit, match="already exists"):
        gh.clone("o/r", tmp_path / "dest", None)


async def test_hf(server, tmp_path: Path, monkeypatch) -> None:
    url, _ = server
    hf = load("hf", "fetch-hf/scripts/hf.py")
    monkeypatch.setattr(hf, "HUB", url)
    monkeypatch.setattr(hf, "SERVER", url)
    found = await asyncio.to_thread(hf.search, "invoices", 3)
    assert found == [{"id": "o/ds", "downloads": 3, "likes": 1, "tags": ["license:mit"], "last_modified": "t"}]
    info = await asyncio.to_thread(hf.info, "o/ds")
    assert info["license"] == "mit" and info["files"] == ["data/train.csv"]
    assert (await asyncio.to_thread(hf.splits, "o/ds"))[0]["split"] == "train"
    rows = await asyncio.to_thread(hf.rows, "o/ds", "default", "train", 0, 5)
    assert rows == {"features": ["a"], "rows": [{"a": 1}], "num_rows_total": 9}
    done = await asyncio.to_thread(hf.download, "o/ds", "data/train.csv", tmp_path / "t.csv", "main", 1000)
    assert done["bytes"] == 8 and (tmp_path / "t.csv").read_text() == "a,b\n1,2\n"
    with pytest.raises(SystemExit, match="max-bytes"):
        await asyncio.to_thread(hf.download, "o/ds", "data/train.csv", tmp_path / "u.csv", "main", 4)


async def test_arxiv(server, tmp_path: Path, monkeypatch) -> None:
    url, _ = server
    ax = load("ax", "fetch-arxiv/scripts/arxiv.py")
    monkeypatch.setattr(ax, "API", f"{url}/api/query")
    monkeypatch.setattr(ax, "WEB", url)
    (paper,) = await asyncio.to_thread(ax.search, "trajectories", 3, "relevance")
    assert paper["id"] == "2610.02826v1" and paper["title"] == "Scaling Trajectories for Complex Tasks"
    assert paper["authors"] == ["Zongxia Li"] and paper["pdf"].endswith("2610.02826v1")
    assert (await asyncio.to_thread(ax.get, "2610.02826"))["summary"] == "We propose RSR."
    saved = await asyncio.to_thread(ax.save_text, "2610.02826", tmp_path / "p.txt")
    text = (tmp_path / "p.txt").read_text(encoding="utf-8")
    assert saved["chars"] == len(text) and "# Scaling Trajectories" in text
    assert "Second & last." in text and "var x" not in text and "Skip" not in text and "<mi>" not in text
    assert (await asyncio.to_thread(ax.save_pdf, "2610.02826", tmp_path / "p.pdf"))["bytes"] == 8
    out = json.loads(json.dumps(paper))
    assert out["html"].endswith("/html/2610.02826v1")
