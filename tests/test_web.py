from __future__ import annotations

import json
import asyncio
import subprocess
import sys

import aiohttp
from aiohttp.test_utils import TestClient, TestServer
import pytest

from trajevo import __version__
from trajevo.config import load_config
from trajevo.fsutil import write_json
from trajevo.state import Store
from trajevo.threads import Thread
from trajevo.web import create_app, DASHBOARD


@pytest.fixture
async def dashboard(tmp_path):
    config = tmp_path / "configs/local.yaml"
    config.parent.mkdir()
    config.write_text('endpoints:\n  main:\n    upstream: https://example.invalid\n    api_key: example-private-model-key\n')
    app = create_app(tmp_path)
    client = TestClient(TestServer(app), cookie_jar=aiohttp.CookieJar(unsafe=True))
    await client.start_server()
    await client.get("/")
    yield client, app[DASHBOARD], tmp_path
    await client.close()


def saved_run(root, name="existing", target=1):
    return Store.create(root / "runs" / name, load_config(root / "configs/local.yaml"), "Audit original inventory", target)


async def test_dashboard_requires_local_session_and_same_origin(dashboard):
    client, _, root = dashboard
    response = await client.post('/api/runs', json={"out": "runs/rejected"}, headers={"Origin": "https://outside.example"})
    assert response.status == 403 and not (root / "runs/rejected").exists()
    client.session.cookie_jar.clear()
    assert (await client.get('/api/runs')).status == 403
    assert (await client.get('/', headers={"Host": "outside.example"})).status == 403


async def test_web_launch_preserves_prompt_target_cwd_and_output(dashboard, monkeypatch):
    client, manager, root = dashboard
    calls = []
    class Child:
        def __init__(self, argv, **options):
            # The CLI worker must be able to acquire its run lock immediately.
            with Store(root / 'runs/new-batch').lock():
                pass
            calls.append((argv, options))
        def poll(self):
            return None
    monkeypatch.setattr('trajevo.web.subprocess.Popen', Child)
    body = {"prompt": 'Use "datasets/sample" and invent new situations', "target": 7,
            "out": "runs/new-batch", "config": "configs/local.yaml"}
    response = await client.post('/api/runs', json=body)
    assert response.status == 201
    data = await response.json()
    store = Store(root / "runs/new-batch")
    assert store.data['prompt'] == body['prompt'] and store.data['target'] == 7
    assert store.data['cwd'] == str(root)
    assert calls[0][1]['cwd'] == root
    assert calls[0][0][-1] == str(store.root)
    assert 'example-private-model-key' not in json.dumps(data)
    assert (await client.post(f'/api/runs/{data["id"]}/resume', json={})).status == 409
    assert (await client.post('/api/runs', json=body)).status == 400
    assert len(calls) == 1
    await client.close()  # Closing the web server must not terminate the worker.
    assert manager.children[data['id']].poll() is None


async def test_files_are_text_only_and_do_not_expose_private_or_external_paths(dashboard):
    client, _, root = dashboard
    store = saved_run(root)
    write_json(store.root / "private/access.json", {"solver": "proxy-capability-private"})
    (store.root / "feedback.md").write_text('<script>alert(1)</script> proxy-capability-private')
    runs = await (await client.get('/api/runs')).json()
    base = f'/api/runs/{runs[0]["id"]}/files'
    listing = await (await client.get(base)).json()
    assert 'private' not in [item['name'] for item in listing['entries']]
    file = await (await client.get(base, params={"path": "feedback.md"})).json()
    assert file['content'] == '<script>alert(1)</script> [redacted]'
    for path in ('private/access.json', '../../configs/local.yaml', '.run.lock'):
        assert (await client.get(base, params={"path": path})).status == 403


async def test_attach_external_output_and_resolve_paths_from_launch_directory(dashboard):
    client, _, root = dashboard
    external = Store.create(root.parent / (root.name + '-outside'), load_config(root / 'configs/local.yaml'), 'New request', 2)
    response = await client.post('/api/attach', json={"out": str(external.root)})
    assert response.status == 200
    detail = await (await client.get(f'/api/runs/{external.data["id"]}')).json()
    assert detail['out'] == str(external.root) and detail['target'] == 2
    settings = await (await client.get('/api/settings')).json()
    assert settings['cwd'] == str(root)
    assert 'example-private-model-key' not in json.dumps(settings)


async def test_console_masks_upstream_and_proxy_credentials(dashboard):
    client, _, root = dashboard
    store = saved_run(root)
    write_json(store.root / 'private/issued.json', {'solver/job': 'scope-private-token'})
    write_json(store.root / 'private/gateway-config/gateway.json', {'endpoints': {'solver': {'api_key': 'upstream-private-key'}}})
    (store.root / 'private/web-console.log').write_text('Failure scope-private-token upstream-private-key: bad output')
    await client.get('/api/runs')
    result = await (await client.get(f'/api/runs/{store.data["id"]}/console')).json()
    assert result['text'] == 'Failure [redacted] [redacted]: bad output'


async def test_stopped_run_uses_existing_cli_stop_semantics(dashboard, monkeypatch):
    client, _, root = dashboard
    store = saved_run(root)
    calls = []
    async def stopped(current, terminate_evaluations=False):
        calls.append(current.root)
        assert terminate_evaluations  # the dashboard's stop is the CLI's hard stop
    monkeypatch.setattr('trajevo.cli.stop', stopped)
    await client.get('/api/runs')
    response = await client.post(f'/api/runs/{store.data["id"]}/stop', json={})
    assert response.status == 200
    assert calls == [store.root] and Store(store.root).data['status'] == 'stopped'


async def test_prepared_feedback_can_start_with_target(dashboard, monkeypatch):
    client, _, root = dashboard
    store = saved_run(root, target=None)
    store.data['status'] = 'prepared'
    store.save()
    calls = []
    class Child:
        def __init__(self, argv, **kwargs): calls.append(argv)
        def poll(self): return None
    monkeypatch.setattr('trajevo.web.subprocess.Popen', Child)
    await client.get('/api/runs')
    response = await client.post(f'/api/runs/{store.data["id"]}/resume', json={'target': 4})
    assert response.status == 200
    assert 'start' in calls[0] and calls[0][-2:] == ['--target', '4']


async def test_concurrent_launch_is_a_conflict_not_a_bad_request(dashboard, monkeypatch):
    from filelock import FileLock
    client, _, root = dashboard
    store = saved_run(root)
    monkeypatch.setattr('trajevo.web.subprocess.Popen', lambda *args, **kwargs: pytest.fail("no second worker"))
    await client.get('/api/runs')
    with FileLock(str(store.root / '.web-launch.lock')):
        response = await client.post(f'/api/runs/{store.data["id"]}/resume', json={})
    assert response.status == 409 and (await response.json())['error'] == '该运行正被其他进程使用。'


async def test_operator_messages_join_the_agent_thread_until_it_is_idle(dashboard):
    client, _, root = dashboard
    store = saved_run(root)
    store.data['actors']['s1'] = {'workspace': str(store.root / 'work/s1'), 'epoch': 2}
    store.save()
    write_json(store.root / 'private/access.json', {'author': 'issued-gateway-token'})
    Thread(store.root, 's1').queue('report', 'solver used issued-gateway-token', 2)
    await client.get('/api/runs')
    base = f'/api/runs/{store.data["id"]}/actors'
    response = await client.post(base + '/s1/thread', json={'text': 'Please add a harder variant'})
    assert response.status == 200
    report, message = (await response.json())['messages']
    assert message['kind'] == 'user' and message['epoch'] == 2 and message['phase'] is None
    assert 'harder variant' in message['body'] and 'issued-gateway-token' not in report['body']
    assert (await client.post(base + '/s1/thread', json={'text': '   '})).status == 400
    assert (await client.post(base + '/s9/thread', json={'text': 'hello'})).status == 404
    client.session.cookie_jar.clear()
    assert (await client.post(base + '/s1/thread', json={'text': 'hello'})).status == 403
    assert len(Thread(store.root, 's1').history()) == 2


async def test_rewind_and_fork_run_through_start(dashboard, monkeypatch):
    client, manager, root = dashboard
    store = saved_run(root)
    store.data.update(scenes=[{'id': 's1', 'title': 'Orders', 'prompt': 'Audit orders', 'materials': []}],
                      references={'status': 'not_applicable', 'reason': 'business request'}, materials={'s1': {}})
    store.save()
    (store.root / 'feedback.md').write_text('Order findings')
    calls = []
    class Child:
        def __init__(self, argv, **kwargs): calls.append(argv)
        def poll(self): return None
    monkeypatch.setattr('trajevo.web.subprocess.Popen', Child)
    await client.get('/api/runs')
    url = f'/api/runs/{store.data["id"]}'
    assert (await client.post(url + '/rewind', json={'scene': 's9'})).status == 400
    response = await client.post(url + '/rewind', json={'scene': 's1', 'reset_workspace': True})
    assert response.status == 200 and calls[-1][-3:] == ['--rewind-scene', 's1', '--reset-workspace'] and 'start' in calls[-1]
    manager.children.clear()
    response = await client.post(url + '/fork', json={'out': 'runs/forked', 'target': 3})
    assert response.status == 201
    forked = await response.json()
    assert forked['id'] != store.data['id'] and forked['target'] == 3 and forked['status'] == 'prepared'
    assert calls[-1][calls[-1].index('--out') + 1] == str(root / 'runs/forked') and 'start' in calls[-1]
    assert Store(root / 'runs/forked').data['forked_from']['id'] == store.data['id']
    duplicate = await client.post(url + '/fork', json={'out': 'runs/forked', 'target': 3})
    assert duplicate.status == 400 and 'must be empty' in (await duplicate.json())['error']


async def test_invalid_config_does_not_return_secrets_in_validation_error(dashboard):
    client, _, root = dashboard
    file = root / 'configs/invalid.yaml'
    file.write_text('endpoints: {main: {upstream: example}}\nroles: {solver: {harness: example-private-model-key}}')
    response = await client.post('/api/runs', json={'prompt':'Create tasks','out':'runs/invalid','target':1,'config':'configs/invalid.yaml'})
    assert response.status == 400 and 'example-private-model-key' not in await response.text()
    assert not (root / 'runs/invalid').exists()


async def test_background_worker_module_really_invokes_cli():
    process = await asyncio.create_subprocess_exec(sys.executable, '-m', 'trajevo.cli', '--version',
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, error = await process.communicate()
    assert process.returncode == 0, error.decode()
    assert out.decode().strip() == __version__


async def test_real_worker_survives_web_server_closure(dashboard, monkeypatch):
    client, manager, root = dashboard
    popen = subprocess.Popen
    def worker(argv, **kwargs):
        script = "import time,pathlib; time.sleep(.5); pathlib.Path('worker-finished.txt').write_text('done')"
        return popen([sys.executable, '-c', script], **kwargs)
    monkeypatch.setattr('trajevo.web.subprocess.Popen', worker)
    response = await client.post('/api/runs', json={'prompt':'Create fresh tasks','out':'runs/detached','target':1})
    identity = (await response.json())['id']
    await client.close()
    process = manager.children[identity]
    await asyncio.to_thread(process.wait, timeout=10)
    assert (root / 'worker-finished.txt').read_text() == 'done'


async def test_a_released_author_is_reported_plainly_not_as_an_error(dashboard, monkeypatch):
    client, _, root = dashboard
    store = saved_run(root)
    store.data['actors']['s1'] = {'container': 'gone', 'location': 'container'}
    store.save()
    async def inspect(name):
        return None
    monkeypatch.setattr('trajevo.deployment.inspect', inspect)
    await client.get('/api/runs')
    response = await client.get(f'/api/runs/{store.data["id"]}/actors/s1/connection')
    assert response.status == 200 and await response.json() == {'released': True}


async def test_author_connection_is_automatic_and_requires_dashboard_session(dashboard, monkeypatch):
    client, _, root = dashboard
    store = saved_run(root)
    store.data['actors']['s1'] = {'url': 'http://127.0.0.1:19001', 'workspace': str(store.root / 'work/s1'), 'session': 'session-one'}
    store.save()
    calls = []
    async def connect(current, actor):
        calls.append((current.root, actor))
        return 'http://127.0.0.1:19001/trajevo-connect.html#private-bootstrap'
    monkeypatch.setattr('trajevo.web.author_connection', connect)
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


async def test_interrupted_host_feedback_can_resume_without_a_target(dashboard, monkeypatch):
    client, _, root = dashboard
    store = saved_run(root, target=None)
    store.data['status'] = 'interrupted'
    store.data['actors']['analysis'] = {'location':'host', 'url':'http://127.0.0.1:19001',
                                      'workspace':str(store.root/'work/analysis')}
    store.save()
    calls = []
    class Child:
        def __init__(self, argv, **kwargs): calls.append(argv)
        def poll(self): return None
    monkeypatch.setattr('trajevo.web.subprocess.Popen', Child)
    await client.get('/api/runs')
    detail = await (await client.get(f'/api/runs/{store.data["id"]}')).json()
    assert detail['actors'][0]['location'] == 'host'
    response = await client.post(f'/api/runs/{store.data["id"]}/resume', json={})
    assert response.status == 200 and 'start' in calls[0] and '--target' not in calls[0]


async def test_external_host_timeline_is_authenticated_cached_and_redacted(dashboard, monkeypatch):
    client, _, root = dashboard
    store = saved_run(root)
    store.data['actors']['analysis'] = {'location':'host', 'external':True, 'role':'analysis',
        'workspace':str(store.root/'work/analysis'), 'session':'own-session'}
    write_json(store.root / 'private/issued.json', {'analysis/job':'scope-private-token'})
    store.save()
    calls = []
    async def logs(current):
        calls.append(current.actor['session'])
        return 'Read file -> wrote feedback; scope-private-token'
    monkeypatch.setattr('trajevo.paseo.Paseo.logs', logs)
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
