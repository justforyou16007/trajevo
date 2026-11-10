import shutil
import sys

import pytest

from conftest import REPO, config, run_at
from trajevo.core.config import Config, ConfigError, Endpoint
from trajevo.evaluation.harbor import Harbor
from trajevo.production.submit import Submission

pytestmark = pytest.mark.native_harbor


def task_at(root):
    shutil.copytree(REPO / "examples/harbor/order-audit", root)
    return root


@pytest.mark.skipif(shutil.which("harbor") is None, reason="Harbor CLI is not installed")
async def test_harbor_lint_findings_make_the_submission_invalid_before_anything_is_bought(tmp_path):
    store = run_at(tmp_path)
    task = task_at(store.workspace("ops") / "tasks/audit")
    assert await Harbor(store, config(), None).lint(task) == []
    (task / "environment/docker-compose.yaml").write_text("services:\n  main:\n    build: .\n    privileged: true\n", encoding="utf-8")
    with pytest.raises(ConfigError, match=r"compose-privileged \(environment/docker-compose.yaml"):
        await Submission(store, config()).submit("ops", task)
    assert store.submissions() == {}


async def test_harbor_lint_that_reports_no_findings_list_is_an_infrastructure_failure(tmp_path):
    cfg = config(harbor={"command": [sys.executable, "-c", "print('lint crashed'); raise SystemExit(3)"]})
    store = run_at(tmp_path, cfg)
    with pytest.raises(RuntimeError, match="lint crashed"):
        await Harbor(store, cfg, None).lint(tmp_path)


async def test_ignored_lint_rules_are_passed_to_harbor(tmp_path):
    script = "import sys, json; print(json.dumps([] if sys.argv[-3:-1] == ['--ignore', 'root-agent'] else [{'rule': 'x', 'message': 'y'}]))"
    cfg = config(harbor={"command": [sys.executable, "-c", script], "lint_ignore": ["root-agent"]})
    store = run_at(tmp_path, cfg)
    assert await Harbor(store, cfg, None).lint(tmp_path) == []


def test_isolation_lint_rules_cannot_be_ignored():
    with pytest.raises(ValueError, match="isolation rules"):
        Config(endpoints={"main": Endpoint(upstream="https://example.invalid")},
               harbor={"lint_ignore": ["compose-privileged", "unpinned-python-dependency"]})
    Config(endpoints={"main": Endpoint(upstream="https://example.invalid")}, harbor={"lint_ignore": ["root-agent"]})
