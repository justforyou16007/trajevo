"""The Harbor environment a provider starts for us: it runs in Harbor's interpreter, not ours."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import sys

from conftest import config

from trajevo.evaluation.harbor import leased_environment

LEASED = Path(__file__).resolve().parents[1] / "src/trajevo/resources/harbor/leased_env.py"


def provider(**sandbox):
    return config(kernel={"sandbox": {"url": "https://sandbox.invalid/api", "image": "cann:8", **sandbox}})


def test_without_a_provider_harbor_keeps_its_own_docker():
    spec, env = leased_environment(config())
    assert spec == {"type": "docker"} and env == {}


def test_harbor_is_pointed_at_the_environment_by_import_path():
    """Harbor's registry of environment types is a closed dict, but it loads a class by name, so
    this needs no patched Harbor."""
    spec, env = leased_environment(provider())
    assert spec == {"import_path": "leased_env:LeasedEnvironment"}
    assert str(LEASED.parent) in env["PYTHONPATH"].split(":")


def test_the_settings_cross_into_harbors_process_as_variables(tmp_path):
    """Harbor runs beside TrajEvo rather than inside it, so a class attribute would never reach it."""
    key = tmp_path / "npu.pem"
    key.write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    _, env = leased_environment(provider(key=str(key), token="secret-token",
                                         install=["npm i -g @anthropic-ai/claude-code@2.1.153",
                                                  "node --version"],
                                         ssh_options=["-o", "StrictHostKeyChecking=accept-new"],
                                         create_fields={"pool": "ascend-910b"}))
    assert env["TRAJEVO_SANDBOX_URL"] == "https://sandbox.invalid/api"
    assert env["TRAJEVO_SANDBOX_IMAGE"] == "cann:8"
    assert env["TRAJEVO_SANDBOX_TOKEN"] == "secret-token"
    assert env["TRAJEVO_SANDBOX_KEY"] == str(key)
    assert env["TRAJEVO_SANDBOX_SSH_OPTS"] == "-o StrictHostKeyChecking=accept-new"
    assert json.loads(env["TRAJEVO_SANDBOX_CREATE"]) == {"pool": "ascend-910b"}
    # One command per line: the agent is installed in every environment, at this run's version.
    assert env["TRAJEVO_SANDBOX_INSTALL"].splitlines() == [
        "npm i -g @anthropic-ai/claude-code@2.1.153", "node --version"]


def test_the_environment_module_depends_on_nothing_of_trajevo():
    """It is imported by Harbor's interpreter, which has Harbor's packages and not TrajEvo's."""
    tree = ast.parse(LEASED.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module.split(".")[0])
    assert "trajevo" not in imported
    outside = imported - set(sys.stdlib_module_names) - {"harbor"}
    assert not outside, f"only the standard library and Harbor itself: {sorted(outside)}"


def test_the_whole_rest_api_is_three_calls_in_one_place():
    """It is a placeholder; replacing it must mean editing one class and nothing else."""
    tree = ast.parse(LEASED.read_text(encoding="utf-8"))
    provider_class = next(n for n in ast.walk(tree)
                          if isinstance(n, ast.ClassDef) and n.name == "Provider")
    methods = {n.name for n in provider_class.body if isinstance(n, ast.FunctionDef)}
    assert methods == {"call", "create", "destroy", "wait_ready"}
    # Nothing else in the file talks HTTP.
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "urlopen"]
    assert len(calls) == 1


def test_every_environment_is_emptied_and_the_agent_installed():
    """Preparing rather than trusting is what makes two runs of one task the same run twice: an
    agent the image happens to hold is not the version this run records against."""
    source = LEASED.read_text(encoding="utf-8")
    assert "rm -rf" in source and "mkdir -p" in source
    prepared = source[source.index("async def prepare"):source.index("async def stop")]
    assert "the workspace could not be emptied" in prepared
    assert 'setting("INSTALL")' in prepared


def test_ssh_never_prompts_and_never_talks_over_the_command():
    """A password prompt would hang a job until its deadline, and ssh's own notices share the
    stream that tells a failed build from a good one."""
    source = LEASED.read_text(encoding="utf-8")
    ssh = source[source.index("def ssh(self"):source.index("async def run(")]
    assert '"-o", "BatchMode=yes"' in ssh
    assert ssh.index("BatchMode=yes") < ssh.index("SSH_OPTS")  # cannot be overridden
    assert ssh.index("SSH_OPTS") < ssh.index("LogLevel=ERROR")  # this one can
