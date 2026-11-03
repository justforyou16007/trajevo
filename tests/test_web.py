"""The dashboard is read-only: it shows runs, results, files, threads and live author sessions."""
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


def saved_run(root, name="existing", target=1):
    return Store.create(root / "runs" / name, load_config(root / "configs/local.yaml"), "Audit original inventory", target)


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
    write_json(store.root / "private/access.json", {"solver": "proxy-capability-private"})
    (store.root / "feedback.md").write_text('<script>alert(1)</script> proxy-capability-private')
    base = f'/api/runs/{(await runs_of(client))[0]["id"]}/files'
    listing = await (await client.get(base)).json()
    assert 'private' not in [item['name'] for item in listing['entries']]
    file = await (await client.get(base, params={"path": "feedback.md"})).json()
    assert file['content'] == '<script>alert(1)</script> [redacted]'
    for path in ('private/access.json', '../../configs/local.yaml', '.run.lock'):
        assert (await client.get(base, params={"path": path})).status == 403


async def test_listing_reports_the_working_directory_and_hides_secrets(dashboard):
    client, root = dashboard
    store = saved_run(root, target=2)
    data = await (await client.get('/api/runs')).json()
    assert data['cwd'] == str(root) and 'example-private-model-key' not in json.dumps(data)
    detail = await (await client.get(f'/api/runs/{store.data["id"]}')).json()
    assert detail['out'] == str(store.root) and detail['target'] == 2 and detail['active'] is False


async def test_console_masks_upstream_and_proxy_credentials(dashboard):
    client, root = dashboard
    store = saved_run(root)
    write_json(store.root / 'private/issued.json', {'solver/job': 'scope-private-token'})
    write_json(store.root / 'private/gateway-config/gateway.json', {'endpoints': {'solver': {'api_key': 'upstream-private-key'}}})
    (store.root / 'private/console.log').write_text('Failure scope-private-token upstream-private-key: bad output')
    await client.get('/api/runs')
    result = await (await client.get(f'/api/runs/{store.data["id"]}/console')).json()
    assert result['text'] == 'Failure [redacted] [redacted]: bad output'


async def test_threads_are_shown_redacted(dashboard):
    client, root = dashboard
    store = saved_run(root)
    store.data['actors']['s1'] = {'workspace': str(store.root / 'work/s1'), 'epoch': 2,
                                  'declared': {'status': 'blocked', 'note': 'token issued-gateway-token?'}}
    store.save()
    write_json(store.root / 'private/access.json', {'author': 'issued-gateway-token'})
    Thread(store.root, 's1').queue('report', 'solver used issued-gateway-token', 2)
    await client.get('/api/runs')
    base = f'/api/runs/{store.data["id"]}/actors'
    data = await (await client.get(base + '/s1/thread')).json()
    (report,) = data['messages']
    assert report['kind'] == 'report' and 'issued-gateway-token' not in json.dumps(data)
    assert data['declared']['status'] == 'blocked'
    assert (await client.get(base + '/s9/thread')).status == 404


async def test_background_worker_module_really_invokes_cli():
    process = await asyncio.create_subprocess_exec(sys.executable, '-m', 'trajevo.cli', '--version',
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, error = await process.communicate()
    assert process.returncode == 0, error.decode()
    assert out.decode().strip() == __version__


async def test_a_released_author_is_reported_plainly_not_as_an_error(dashboard, monkeypatch):
    client, root = dashboard
    store = saved_run(root)
    store.data['actors']['s1'] = {'container': 'gone', 'location': 'container'}
    store.save()
    async def inspect(name):
        return None
    monkeypatch.setattr('trajevo.agents.deployment.inspect', inspect)
    await client.get('/api/runs')
    response = await client.get(f'/api/runs/{store.data["id"]}/actors/s1/connection')
    assert response.status == 200 and await response.json() == {'released': True}


async def test_author_connection_is_automatic_and_requires_dashboard_session(dashboard, monkeypatch):
    client, root = dashboard
    store = saved_run(root)
    store.data['actors']['s1'] = {'url': 'http://127.0.0.1:19001', 'workspace': str(store.root / 'work/s1'), 'session': 'session-one'}
    store.save()
    calls = []
    async def connect(current, actor):
        calls.append((current.root, actor))
        return 'http://127.0.0.1:19001/trajevo-connect.html#private-bootstrap'
    monkeypatch.setattr('trajevo.interfaces.web.author_connection', connect)
    await client.get('/api/runs')
    base = f'/api/runs/{store.data["id"]}/actors'
    response = await client.get(base + '/s1/connection')
    assert response.status == 200
    assert (await response.json())['url'].endswith('#private-bootstrap')
    assert response.headers['Cache-Control'] == 'no-store'
    assert calls == [(store.root, 's1')]
    assert (await client.get(base + '/unknown/connection')).status == 404
    public = await (await client.get(f'/api/runs/{store.data["id"]}')).json()
    assert 'private-bootstrap' not in json.dumps(public)
    client.session.cookie_jar.clear()
    assert (await client.get(base + '/s1/connection')).status == 403
    assert len(calls) == 1


async def test_external_host_timeline_is_authenticated_cached_and_redacted(dashboard, monkeypatch):
    client, root = dashboard
    store = saved_run(root)
    store.data['actors']['analysis'] = {'location':'host', 'external':True, 'role':'analysis',
        'workspace':str(store.root/'work/analysis'), 'session':'own-session'}
    write_json(store.root / 'private/issued.json', {'analysis/job':'scope-private-token'})
    store.save()
    calls = []
    async def logs(current):
        calls.append(current.actor['session'])
        return 'Read file -> wrote feedback; scope-private-token'
    monkeypatch.setattr('trajevo.agents.paseo.Paseo.logs', logs)
    await client.get('/api/runs')
    base = f'/api/runs/{store.data["id"]}/actors/analysis'
    connection = await (await client.get(base + '/connection')).json()
    assert connection == {'timeline':base + '/timeline'}
    for _ in range(2):
        response = await client.get(connection['timeline'])
        assert response.status == 200 and response.headers['Cache-Control'] == 'no-store'
        assert (await response.json())['text'] == 'Read file -> wrote feedback; [redacted]'
    assert calls == ['own-session']
    client.session.cookie_jar.clear()
    assert (await client.get(connection['timeline'])).status == 403
