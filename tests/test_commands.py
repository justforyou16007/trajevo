from pathlib import Path
from trajevo.commands import claude_command
from trajevo.config import load_config
from conftest import REPO


def test_claude_flags_follow_task_features_and_session_state():
    plain = claude_command(['claude'], '/config/settings.json')
    assert '--mcp-config' not in plain and '--resume' not in plain
    assert '--strict-mcp-config' in plain
    tools = claude_command(['claude'], '/config/settings.json', mcp_config='/config/mcp.json')
    assert tools[tools.index('--mcp-config') + 1] == '/config/mcp.json'
    resumed = claude_command(['claude'], '/config/settings.json', session_id='session-1')
    assert resumed[resumed.index('--resume') + 1] == 'session-1'


def test_default_config_builds_all_backend_commands_from_one_path(monkeypatch):
    monkeypatch.chdir(REPO)
    config = load_config('configs/default.yaml')
    assert config.executor.backend == 'docker'
    for argv in [config.executor.command, config.executor.solve_command,
                 config.execution.runtime_command, config.hub.env_command]:
        assert str((REPO / 'configs/exec.yaml').resolve()) in argv
        assert Path(argv[1]).is_file()
    assert 'solve' in config.executor.solve_command and 'check' in config.execution.runtime_command
