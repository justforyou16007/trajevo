from pathlib import Path
import json
import sys
import yaml
import pytest

from conftest import REPO, make_config, exec_config
from trajevo.agent import host_env
from trajevo.config import ConfigError, INVOCATION_DIR_ENV, load_config
from trajevo.trajectory import execute


def test_default_policy_accepts_useful_easy_tasks_and_can_filter_difficulty(tmp_path):
    from trajevo.calibrate import ACCEPTED, TOO_EASY, NO_SUCCESS, verdict
    config = load_config(REPO / 'configs/default.yaml', out=tmp_path / 'out')
    assert config.calibrate.attempts == 1
    assert config.hub.max_tasks_per_scenario is None
    assert config.calibrate.low is None and config.calibrate.high is None
    assert verdict(config, True, 0, [1], [True])[0] == ACCEPTED
    assert verdict(config, True, 0, [0], [False])[0] == NO_SUCCESS
    filtered = config.model_copy(update={'calibrate': config.calibrate.model_copy(update={'high': 0.75})})
    assert verdict(filtered, True, 0, [1], [True])[0] == TOO_EASY


def test_cli_owns_output_paths_and_keeps_sandbox_separate(tmp_path):
    make_config(tmp_path, 'http://unused', prepare_inputs=False)
    path = tmp_path / 'config.yaml'
    config = load_config(path)
    with pytest.raises(ConfigError, match='pass --out DIR'):
        _ = config.feedback
    first = config.with_output(tmp_path / 'first')
    second = config.with_output(tmp_path / 'second')
    assert first.feedback == tmp_path / 'first/feedback.md'
    assert first.benchmark_texts_dir == tmp_path / 'first/benchmark_texts'
    assert second.feedback == tmp_path / 'second/feedback.md'
    assert not first.run_root.exists() and not second.run_root.exists()
    for out in (config.sandbox_root, config.sandbox_root / 'nested', config.sandbox_root.parent):
        with pytest.raises(ConfigError, match='sandbox_root must not overlap'):
            config.with_output(out)
    for field in ('run_root', 'feedback', 'benchmark_texts_dir'):
        data = yaml.safe_load(path.read_text(encoding='utf-8'))
        data[field] = 'old-output'
        path.write_text(yaml.safe_dump(data), encoding='utf-8')
        with pytest.raises(ValueError, match='Extra inputs are not permitted'):
            load_config(path, out=tmp_path / 'chosen')
        data.pop(field)
        path.write_text(yaml.safe_dump(data), encoding='utf-8')


def test_paths_follow_invocation_not_yaml_location(tmp_path, monkeypatch):
    definitions = tmp_path / 'definitions'
    definitions.mkdir()
    make_config(definitions, 'http://unused')
    path = definitions / 'config.yaml'
    data = yaml.safe_load(path.read_text(encoding='utf-8'))
    data.update(prompts_dir='templates', sandbox_root='scratch')
    data.pop('model')
    data['agents']['roles']['feedback']['skills'] = ['tools/feedback']
    data['export']['tokenizer'] = './tokens'
    data['executor']['config'] = 'runtime/exec.yaml'
    path.write_text(yaml.safe_dump(data), encoding='utf-8')
    invocation = tmp_path / 'launch'
    invocation.mkdir()
    monkeypatch.chdir(invocation)
    config = load_config(path, out='output')
    assert config.run_root == invocation / 'output'
    assert config.prompts_dir == invocation / 'templates'
    assert config.feedback == invocation / 'output/feedback.md'
    assert config.benchmark_texts_dir == invocation / 'output/benchmark_texts'
    assert config.sandbox_root == invocation / 'scratch'
    assert config.agents.role('feedback').skills == [invocation / 'tools/feedback']
    assert config.model == 'deepseek-v4.1-flash-1017'
    assert config.export.tokenizer == str(invocation / 'tokens')
    assert config.executor.config == invocation / 'runtime/exec.yaml'
    monkeypatch.chdir(definitions)
    assert host_env(config)[INVOCATION_DIR_ENV] == str(invocation)
    assert str(invocation / 'runtime/exec.yaml') in config.executor.command


def test_execution_config_retains_host_base_in_worker(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / 'skills/exec-docker/scripts'))
    from run_docker import load_exec_config, DockerExecConfig
    config_dir = tmp_path / 'config'
    config_dir.mkdir()
    path = exec_config(config_dir, 'http://unused', scratch_root='scratch', docker={
        'copy_in': {'support/cli.py':'/opt/cli.py'}, 'bases':{'custom:latest':'images/custom.Dockerfile'}})
    worker = tmp_path / 'worker'
    worker.mkdir()
    monkeypatch.chdir(worker)
    monkeypatch.setenv(INVOCATION_DIR_ENV, str(tmp_path))
    config = load_exec_config(path.relative_to(tmp_path), DockerExecConfig)
    assert config.scratch_root == tmp_path / 'scratch'
    assert config.docker.copy_in == {str(tmp_path / 'support/cli.py'):'/opt/cli.py'}
    assert config.docker.bases == {'custom:latest':str(tmp_path / 'images/custom.Dockerfile')}


async def test_executor_subprocess_keeps_original_path_base(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    wrapper = tmp_path / 'executor.py'
    wrapper.write_text('import sys,json\nfrom pathlib import Path\n'
        f'sys.path.insert(0,{str(REPO / "skills/exec-local/scripts")!r})\n'
        'from run import load_exec_config\n'
        'c=load_exec_config(Path(sys.argv[1]))\n'
        '(Path(sys.argv[2])/"path.json").write_text(json.dumps(str(c.scratch_root)))\n',encoding='utf-8')
    cfg = make_config(tmp_path, 'http://unused', exec_overrides={'scratch_root':'relative-scratch'},
        executor={'command':['{python}',str(wrapper),str(tmp_path/'exec.yaml'),'{out}']})
    result = await execute(cfg, tmp_path/'handoff', 'test', tmp_path/'worker/attempt', 'a0')
    assert result['returncode'] == 0
    assert json.loads((tmp_path/'worker/attempt/out/path.json').read_text()) == str(tmp_path/'relative-scratch')
