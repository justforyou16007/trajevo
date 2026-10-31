from pathlib import Path
import json
import sys
import yaml

from conftest import REPO, make_config, exec_config
from trajevo.agent import host_env
from trajevo.config import INVOCATION_DIR_ENV, load_config
from trajevo.trajectory import execute


def test_paths_follow_invocation_not_yaml_location(tmp_path, monkeypatch):
    definitions = tmp_path / 'definitions'
    definitions.mkdir()
    make_config(definitions, 'http://unused')
    path = definitions / 'config.yaml'
    data = yaml.safe_load(path.read_text(encoding='utf-8'))
    data.update(run_root='output', prompts_dir='templates', feedback='input/feedback.md',
                results_dir='evaluations', benchmark_texts_dir='references', sandbox_root='scratch')
    data.pop('model')
    data['agents']['roles']['feedback']['skills'] = ['tools/feedback']
    data['export']['tokenizer'] = './tokens'
    data['executor']['config'] = 'runtime/exec.yaml'
    path.write_text(yaml.safe_dump(data), encoding='utf-8')
    invocation = tmp_path / 'launch'
    invocation.mkdir()
    monkeypatch.chdir(invocation)
    config = load_config(path)
    assert config.run_root == invocation / 'output'
    assert config.prompts_dir == invocation / 'templates'
    assert config.feedback == invocation / 'input/feedback.md'
    assert config.benchmark_texts_dir == invocation / 'references'
    assert config.results_dir == invocation / 'evaluations'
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
