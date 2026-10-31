"""Built-in process arguments. Configuration selects programs and backends, not protocols."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def claude_command(program: list[str], settings: str, *, mcp_config: str | None = None,
                   session_id: str | None = None) -> list[str]:
    argv = [*program, '-p', '--output-format', 'json', '--permission-mode', 'bypassPermissions',
            '--settings', settings, '--strict-mcp-config']
    if mcp_config is not None:
        argv += ['--mcp-config', mcp_config]
    if session_id is not None:
        argv += ['--resume', session_id]
    return argv


def executor_command(backend: str, config: Path, operation: str = 'run') -> list[str]:
    script = ROOT / 'skills' / ('exec-docker/scripts/run_docker.py' if backend == 'docker' else 'exec-local/scripts/run.py')
    argv = ['{python}', str(script)]
    if operation != 'run':
        argv.append(operation)
    argv += ['--config', str(config)]
    if operation == 'run':
        argv += ['--harness', '{harness}', '--model', '{model}', '--run-id', '{handoff_id}-{attempt}', '{handoff}', '{out}']
    elif operation == 'solve':
        argv += ['--solution', '{solution}', '{handoff}', '{out}']
    elif operation == 'check':
        argv += ['--dir', '{dir}', '--dockerfile', '{dockerfile}']
    return argv


def author_command(config: Path) -> list[str]:
    return ['{python}', str(ROOT / 'skills/exec-env/scripts/run_env.py'), '--config', str(config),
            '--work', '{work}', '--prompt', '{prompt}', '--model', '{model}', '--port', '{service_port}',
            '--token', '{token}', '--scenario', '{scenario}', '--skills', '{skills}', '--out', '{out}']
