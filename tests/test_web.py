"""The dashboard is read-only: it shows runs, results, files, threads and producer sessions."""
from __future__ import annotations

import json
import asyncio
import sys

import aiohttp
from aiohttp.test_utils import TestClient, TestServer
import pytest

from trajevo import __version__
from trajevo.core.config import load_config
from trajevo.core.fsutil import write_json
from trajevo.core.state import Store
from trajevo.agents.threads import Thread
from trajevo.interfaces.web import create_app


@pytest.fixture
async def dashboard(tmp_path):
    config = tmp_path / "configs/local.yaml"
    config.parent.mkdir()
    config.write_text('endpoints:\n  main:\n    upstream: https://example.invalid\n    api_key: example-private-model-key\n')
    app = create_app(tmp_path)
    client = TestClient(TestServer(app), cookie_jar=aiohttp.CookieJar(unsafe=True))
    await client.start_server()
    await client.get("/")
    yield client, tmp_path
    await client.close()


def saved_run(root, name="existing"):
    store = Store.create(root / "runs" / name, load_config(root / "configs/local.yaml"), "Audit original inventory")
    write_json(store.layout.directions, [{"id": "s1", "title": "Inventory", "brief": "b", "count": 1}])
    write_json(store.layout.target, {"target": 1})
    return store


async def runs_of(client):
    return (await (await client.get('/api/runs')).json())['runs']


async def test_dashboard_requires_local_session_and_offers_no_write_actions(dashboard):
    client, root = dashboard
    store = saved_run(root)
    assert (await runs_of(client))[0]['id'] == store.data['id']
    for path in ('/api/runs', f'/api/runs/{store.data["id"]}/stop', f'/api/runs/{store.data["id"]}/actors/s1/thread'):
        assert (await client.post(path, json={})).status == 405
    assert (await client.get('/api/runs', headers={"Origin": "https://outside.example"})).status == 403
    client.session.cookie_jar.clear()
    assert (await client.get('/api/runs')).status == 403
    assert (await client.get('/', headers={"Host": "outside.example"})).status == 403


async def test_files_are_text_only_and_do_not_expose_private_or_external_paths(dashboard):
    client, root = dashboard
    store = saved_run(root)
    write_json(store.layout.access, {"solver": "proxy-capability-private"})
    (store.root / "feedback.md").write_text('<script>alert(1)</script> proxy-capability-private')
    base = f'/api/runs/{(await runs_of(client))[0]["id"]}/files'
    listing = await (await client.get(base)).json()
    assert 'private' not in [item['name'] for item in listing['entries']]
    file = await (await client.get(base, params={"path": "feedback.md"})).json()
    assert file['content'] == '<script>alert(1)</script> [redacted]'
    for path in ('private/access.json', '../../configs/local.yaml', '.hidden'):
        assert (await client.get(base, params={"path": path})).status == 403


async def test_listing_reports_the_working_directory_and_hides_secrets(dashboard):
    client, root = dashboard
    store = saved_run(root)
    data = await (await client.get('/api/runs')).json()
    assert data['cwd'] == str(root) and 'example-private-model-key' not in json.dumps(data)
    detail = await (await client.get(f'/api/runs/{store.data["id"]}')).json()
    assert detail['out'] == str(store.root) and detail['target'] == 1 and detail['active'] is False


async def test_a_derived_task_sits_under_the_assignment_whose_task_it_derives_from(dashboard):
    from trajevo.production import ledger
    client, root = dashboard
    store = saved_run(root)
    store.data["assignments"] = {
        "s1-a001": {"id": "s1-a001", "direction": "s1", "kind": "build", "status": "accepted", "created_at": 1},
        "s1-a002": {"id": "s1-a002", "direction": "s1", "kind": "derive", "status": "running", "created_at": 2,
                    "parent": "s1-root-1", "parent_task": "root"}}
    store.save()
    store.save_submission("s1-root-1", {"key": "s1-root-1", "direction": "s1", "task": "root", "track": "harness",
                                        "status": "accepted", "assignment": "s1-a001", "submitted_at": 1,
                                        "attempts": [{"graded": True, "passed": True, "agent_tool_calls": 9}]})
    ledger.record(store, "s1-root-1", "submission", store.layout.submissions / "s1-root-1.json")
    store.save_submission("s1-child-1", {"key": "s1-child-1", "direction": "s1", "task": "child", "track": "harness",
                                         "status": "rejected", "assignment": "s1-a002", "submitted_at": 2,
                                         "attempts": [{"graded": True, "passed": False, "problem": "wrong total"}]})
    await runs_of(client)
    detail = await (await client.get(f'/api/runs/{store.data["id"]}')).json()
    # The overview, polled every few seconds, has the progress only; the tree comes with the tasks tab.
    assert "nodes" not in detail and detail["live"] == 1 and detail["accepted_nodes"] == 1
    tree = await (await client.get(f'/api/runs/{store.data["id"]}/tree')).json()
    nodes = {node["id"]: node for node in tree["nodes"]}
    assert nodes["s1-a002"]["parent"] == "s1-a001" and nodes["s1-a001"]["accepted"] and not nodes["s1-a002"]["accepted"]
    assert nodes["s1-a001"]["revisions"][0]["attempts"][0]["tool_calls"] == 9 and "wrong total" in nodes["s1-a002"]["revisions"][0]["why"]
    assert tree["directions"] == detail["directions"]
    (direction,) = detail["directions"]
    assert direction["accepted"] == 1 and direction["parents"] == 1 and direction["live"]["derive"] == 1 and direction["rejected"] == 1


async def test_console_masks_upstream_and_proxy_credentials(dashboard):
    client, root = dashboard
    store = saved_run(root)
    write_json(store.layout.private / 'issued.json', {'solver/job': 'scope-private-token'})
    write_json(store.layout.gateway_config / 'gateway.json', {'endpoints': {'solver': {'api_key': 'upstream-private-key'}}})
    store.layout.logs.mkdir()
    store.layout.supervisor_log.write_text('Failure scope-private-token upstream-private-key: bad output')
    await client.get('/api/runs')
    result = await (await client.get(f'/api/runs/{store.data["id"]}/console')).json()
    assert result['text'] == 'Failure [redacted] [redacted]: bad output'


async def test_threads_are_shown_redacted(dashboard):
    client, root = dashboard
    store = saved_run(root)
    store.data['actors']['s1'] = {'workspace': str(store.root / 'work/s1'), 'epoch': 2,
                                  'declared': {'status': 'blocked', 'note': 'token issued-gateway-token?'}}
    store.save()
    write_json(store.layout.access, {'author': 'issued-gateway-token'})
    Thread(store.root, 's1').queue('nudge', 'solver used issued-gateway-token', 2)
    await client.get('/api/runs')
    base = f'/api/runs/{store.data["id"]}/actors'
    data = await (await client.get(base + '/s1/thread')).json()
    (report,) = data['messages']
    assert report['kind'] == 'nudge' and 'issued-gateway-token' not in json.dumps(data)
    assert data['declared']['status'] == 'blocked'
    assert (await client.get(base + '/s9/thread')).status == 404


async def test_background_worker_module_really_invokes_cli():
    process = await asyncio.create_subprocess_exec(sys.executable, '-m', 'trajevo.cli', '--version',
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, error = await process.communicate()
    assert process.returncode == 0, error.decode()
    assert out.decode().strip() == __version__


async def test_a_session_timeline_is_authenticated_and_redacted(dashboard, monkeypatch):
    client, root = dashboard
    store = saved_run(root)
    store.data['actors']['s1'] = {'location':'local', 'external':True, 'role':'producer',
        'workspace':str(store.root / 'work/s1'), 'session':'own-session'}
    write_json(store.layout.private / 'issued.json', {'producer/job':'scope-private-token'})
    turn = store.layout.sessions / 's1/turn-001.jsonl'
    turn.parent.mkdir(parents=True)
    turn.write_text(json.dumps({'type': 'assistant', 'message': {'content': [
        {'type': 'text', 'text': 'wrote feedback; scope-private-token'}]}}) + '\n', encoding='utf-8')
    store.save()
    await client.get('/api/runs')
    base = f'/api/runs/{store.data["id"]}/actors/s1'
    response = await client.get(base + '/timeline')
    assert response.status == 200 and response.headers['Cache-Control'] == 'no-store'
    text = (await response.json())['text']
    assert '[assistant] wrote feedback; [redacted]' in text and 'scope-private-token' not in text
    assert (await client.get(f'/api/runs/{store.data["id"]}/actors/nobody/timeline')).status == 404
    client.session.cookie_jar.clear()
    assert (await client.get(base + '/timeline')).status == 403


def test_the_recent_pace_and_the_time_left():
    from trajevo.interfaces.web import pace
    now = 100_000.0
    finished = [now - 9 * 3600, now - 5 * 3600, now - 1800, now - 600, now - 60]  # three in the last two hours
    result = pace(finished, 10 * 3600, 20, True, now)
    assert result["recent"] == 3 and result["per_hour"] == 1.5 and result["left"] == 15 and result["eta_s"] == 36000
    assert pace(finished, 3600, 20, True, now)["window_h"] == 1.0  # a young run: its whole time so far
    assert pace(finished, 10 * 3600, 20, False, now)["eta_s"] is None  # not producing: no estimate
    assert pace([now - 5 * 3600], 10 * 3600, 20, True, now)["eta_s"] is None  # nothing lately: no estimate


async def test_tree_exposes_salvage_and_session_actor_fields(dashboard):
    client, root = dashboard
    store = saved_run(root)
    store.data["actors"]["s1-a001"] = {"session": "sess-1", "workspace": str(store.root / "work/s1/s1-a001")}
    store.data["assignments"] = {
        "s1-a001": {"id": "s1-a001", "direction": "s1", "kind": "derive", "status": "accepted", "created_at": 1},
        "s1-a002": {"id": "s1-a002", "direction": "s1", "kind": "derive", "status": "running", "created_at": 2,
                    "session_host": "s1-a001"},
        "s1-a003": {"id": "s1-a003", "direction": "s1", "kind": "salvage", "status": "running", "created_at": 3,
                    "salvage_from": "s1-a000", "salvage_task": "broken-task"},
    }
    store.save()
    await runs_of(client)
    tree = await (await client.get(f'/api/runs/{store.data["id"]}/tree')).json()
    nodes = {node["id"]: node for node in tree["nodes"]}
    assert nodes["s1-a002"]["session_actor"] == "s1-a001" and nodes["s1-a002"]["session"] is True
    assert nodes["s1-a003"]["salvage_from"] == "s1-a000" and nodes["s1-a003"]["task"] == "broken-task"
    assert tree["directions"][0]["live"]["salvage"] == 1
