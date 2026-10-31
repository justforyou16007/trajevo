"""Runtime policy without pulling or building arbitrary task images."""
from pathlib import Path
import pytest
from conftest import REPO


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / 'skills/exec-docker/scripts'))
    import run_docker
    return run_docker


def test_author_prompt_uses_the_execution_configs_approved_images(runtime, tmp_path):
    import json
    from types import SimpleNamespace
    from conftest import make_config
    from trajevo.hub import Hub
    docker = {'bases': {'company-runtime:1': str(tmp_path / 'Dockerfile')}, 'default_base': 'company-runtime:1'}
    config = make_config(tmp_path, 'http://unused', exec_overrides={'docker': docker})
    hub = Hub(config)
    service = SimpleNamespace(total_trajectories=lambda: 0, n_trajectories=lambda: 0,
                              expected_trajectories=None)
    prompt = hub.prompt(hub.scenarios()[0], service, 0)
    actual = runtime.DockerSection(**docker)
    assert f'approved base images: {json.dumps(list(actual.bases))}; default: {actual.default_base}' in prompt


@pytest.mark.parametrize('dockerfile', [
    'FROM ubuntu:24.04\n',
    'FROM python:3.12\n',
    'ARG BASE=python:3.12\nFROM $BASE\n',
    'FROM trajevo-runtime:24.04\nCOPY --from=python:3.12 /usr /usr\n',
    '# syntax=some/external:latest\nFROM trajevo-runtime:24.04\n',
    'FROM trajevo-runtime:24.04\nFROM 0\n',
    'FROM trajevo-runtime:24.04\nCOPY \\  \n--from=python:3.12 /usr /usr\n',
    'FROM trajevo-runtime:24.04\nCOPY \\\n# comment\n--from=python:3.12 /usr /usr\n',
    'FROM trajevo-runtime:24.04\nCOPY \\\n\n--from=python:3.12 /usr /usr\n',
    'FROM trajevo-runtime:24.04\nRUN --mount=type=bind,from=python:3.12,target=/x cp /x/a /a\n',
    '\ufeffFROM python:3.12\nFROM trajevo-runtime:24.04\nCOPY --from=0 / /\n',
])
def test_unapproved_images_are_rejected_before_build(runtime, monkeypatch, tmp_path, dockerfile):
    monkeypatch.setattr(runtime, 'harness_image', lambda cfg, base: 'prepared' if base in cfg.bases else
                        (_ for _ in ()).throw(runtime.ExecError('unsupported base')))
    monkeypatch.setattr(runtime, '_build', lambda *a: pytest.fail('must reject before building'))
    with pytest.raises(runtime.ExecError):
        runtime.task_image(runtime.DockerSection(), dockerfile, tmp_path / 'context')


def test_approved_multistage_build_uses_cached_runtime(runtime, monkeypatch, tmp_path):
    built=[]
    monkeypatch.setattr(runtime, 'harness_image', lambda cfg, base: 'trajevo-harness:pinned')
    monkeypatch.setattr(runtime, '_build', lambda tag, dockerfile, context: built.append(dockerfile.read_text()) or tag)
    runtime.task_image(runtime.DockerSection(),
        'FROM trajevo-runtime:24.04 AS tools\nRUN echo ready >/marker\n'
        'FROM tools AS final\nCOPY --from=tools /marker /copied\n', tmp_path / 'context')
    assert built and 'FROM trajevo-harness:pinned AS tools' in built[0]
    assert 'FROM tools AS final' in built[0]


def test_prebuilt_image_does_not_run_docker_build(runtime, monkeypatch, tmp_path):
    monkeypatch.setattr(runtime, '_image_exists', lambda tag: True)
    monkeypatch.setattr(runtime, '_docker', lambda *a, **kw: pytest.fail('cached image must not build'))
    assert runtime._build('already-built', tmp_path / 'Dockerfile', tmp_path) == 'already-built'


def test_missing_runtime_requires_explicit_preparation(runtime, monkeypatch):
    monkeypatch.setattr(runtime, '_image_exists', lambda tag: False)
    monkeypatch.setattr(runtime, '_build', lambda *a: pytest.fail('must not build during a task'))
    with pytest.raises(runtime.ExecError,match='images --config'):
        runtime.harness_image(runtime.DockerSection(), 'trajevo-runtime:24.04')


def test_native_codex_requires_a_real_adapter(runtime):
    from run import HarnessConfig
    with pytest.raises(ValueError,match='native Codex harness adapter'):
        HarnessConfig(endpoint='main',command=['codex','exec'])
