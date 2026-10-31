from pathlib import Path
import asyncio
import json
import pytest
from conftest import FIXTURES, RUN_PY, make_config
from trajevo.calibrate import ACCEPTED, TOO_EASY, TOO_HARD, ORACLE_FAILED, verdict, Calibrator, Limits, IncompleteRound
from trajevo.fsutil import read_json, iter_jsonl
from trajevo.hub import Hub
from trajevo.scenarios import parse_scenarios, scenario_problems
from trajevo.service import ScenarioLayout, ScenarioService
from trajevo.leakage import index_for
from test_exec_local import make_task
FEEDBACK = """# Feedback

### 场景 1：账本核对（真实账本）

正文。

| 字段 | 内容 |
|---|---|
| 领域 | 财务运营 |
| 能力缺口 | 核对来源与输出的一致性 |
| 场景 | 账本合并与交付 |
| 验收目标 | 输出准确且未改变无关记录 |
| 变化维度 | 业务背景、记录结构、边界条件 |
| 证据类型 | 假设：根据任务设计推导 |
| 交互 | 单轮 |
| 是否带 skills | 是。测评题都带方法 skill |
| 是否带 MCP | 否 |
| 数据 | csv |
| 运行环境 | python3 |

### 场景 2（低优先级）：客服对话

| 字段 | 内容 |
|---|---|
| 领域 | 客户服务 |
| 能力缺口 | 主动澄清并应用政策 |
| 场景 | 信息逐步披露的服务请求 |
| 验收目标 | 合规完成请求且正确沟通 |
| 变化维度 | 领域、政策条件、披露顺序 |
| 证据类型 | 假设：根据任务设计推导 |
| 交互 | 多轮。模拟用户是来电客户 |
| 是否带 skills | 否 |
| 是否带 MCP | 是，后台工具 |
| 数据 | json |

#### 上一轮的教训

不属于任何场景。
"""



def solve_command(tmp):
    return ["{python}", str(RUN_PY), "solve", "--config", str(tmp / "exec.yaml"), "--solution", "{solution}",
            "{handoff}", "{out}"]

def test_scenarios_and_strict_calibration(tmp_path):
    config = make_config(tmp_path, "http://unused")
    scenarios = parse_scenarios(FEEDBACK)
    assert scenario_problems(scenarios) == [] and len(scenarios) == 2
    assert verdict(config, True, 1.0, [1, .99, 1, .99], [True,False,True,False])[0] == ACCEPTED
    assert verdict(config, True, 0, [1]*4, [True]*4)[0] == TOO_EASY
    assert verdict(config, True, 0, [.99]*4, [False]*4)[0] == TOO_HARD
    assert verdict(config, False, 0, [], [])[0] == ORACLE_FAILED


def test_export_preserves_results_and_reports_reference_drift(tmp_path):
    from trajevo.preparation import prepared_inputs
    config = make_config(tmp_path, 'http://unused')
    hub = Hub(config)
    hub._inputs = prepared_inputs(config)
    hub.index()
    for path in config.benchmark_texts_dir.rglob('*.txt'):
        path.unlink()
    summary = hub.export(hub.scenarios())
    assert summary['references']['status'] == 'ready'
    assert summary['reference_corpus_changed']
    assert (config.run_root / 'export/summary.json').is_file()


async def test_optional_task_budget_allows_more_than_eight_tasks(tmp_path, monkeypatch):
    config = make_config(tmp_path, 'http://unused', hub={'target_trajectories': 16})
    lay = ScenarioLayout(tmp_path / 'scene')
    make_task(lay.tasks, 'ninth-task')
    limits = Limits(asyncio.Semaphore(1), asyncio.Semaphore(1), asyncio.Semaphore(1))
    service = ScenarioService(config, parse_scenarios(FEEDBACK)[0], lay, Calibrator(config, limits),
                              lambda: index_for(config.leakage, FIXTURES / 'task_texts'))
    service.state['tasks'] = {f'prior-{i}': {'status': 'rejected', 'rounds': [], 'submissions': 1}
                              for i in range(8)}
    launched = []
    monkeypatch.setattr(service, '_start', lambda *args: launched.append(args))
    result = await service.calibrate('ninth-task')
    assert 'job' in result and launched and 'problems' not in result

async def test_data_end_to_end(tmp_path, upstream):
    url, _ = upstream
    feedback = tmp_path / "runs/feedback.md"
    feedback.parent.mkdir(parents=True)
    feedback.write_text(FEEDBACK, encoding="utf-8")
    config = make_config(tmp_path, url, feedback_source=feedback, executor={"solve_command":solve_command(tmp_path)},
                         hub={"tasks_per_scenario":1,"max_rounds":1,"session_restarts":0,"local_session":True},
                         export={"pairs":True})
    result = await Hub(config, only=["1"]).run()
    root = config.run_root
    d = root / "scenarios/s01"
    assert result["ended"]["s01"]["tasks"] == {"flaky-ledger":ACCEPTED,"easy-ledger":"rejected"}, (d / "work/session.log").read_text(encoding="utf-8")
    state=read_json(d / "state.json")["tasks"]
    report=read_json(d / "rounds/flaky-ledger/r0/cal/calibration.json")
    assert report["oracle"]["passed"] and report["nop"]["ratio"] == .5
    assert report["pass_rate"] == .5
    assert [a["passed"] for a in report["attempts"]] == [True,False,True,False]
    assert not state["flaky-ledger"]["rounds"][0]["materials"]  # no material requirement
    sft=list(iter_jsonl(root / "export/sft.jsonl"))
    assert len(sft) == 2 and {r["meta"]["attempt"] for r in sft} == {"a0","a2"}
    assert {r["meta"]["task_id"] for r in sft} == {"s01-flaky-ledger"}
    assert all("iter" not in r["meta"] for r in sft)
    assert "iteration" not in result and "iteration" not in result["export"]
    assert "iteration" not in read_json(root / "export/stats.json")
    assert len(list(iter_jsonl(root / "export/pairs.jsonl"))) == 2
    exported=root / "export/tasks/s01-flaky-ledger"
    snapshot=d / "rounds/flaky-ledger/r0/snapshot"
    assert (exported / "tests/test.sh").read_bytes() == (snapshot / "tests/test.sh").read_bytes()
    assert not list(root.rglob("task.json"))
    assert len(list(iter_jsonl(root / "export/rollouts.jsonl"))) == 12
    before=(d / "rounds/flaky-ledger/r0/cal/calibration.json").stat().st_mtime_ns
    await Hub(config, only=["1"], resume=True).run()
    assert (d / "rounds/flaky-ledger/r0/cal/calibration.json").stat().st_mtime_ns == before
    from trajevo.config import ConfigError
    with pytest.raises(ConfigError, match="--resume"):
        await Hub(config, only=["1"]).run()
    with pytest.raises(ConfigError, match="changed feedback or scenario"):
        await Hub(config, only=["2"], resume=True).run()
    feedback.write_text(FEEDBACK + "\nChanged evidence.", encoding="utf-8")
    with pytest.raises(ConfigError, match="changed feedback or scenario"):
        await Hub(config, only=["1"], resume=True).run()
    assert (d / "rounds/flaky-ledger/r0/cal/calibration.json").stat().st_mtime_ns == before


@pytest.mark.parametrize('existing_feedback', [False, 'prepared', 'business'])
async def test_fresh_cli_chain_generates_its_own_inputs(tmp_path, upstream, capsys, existing_feedback):
    """The public entry point accepts raw datasets without prepared feedback or a corpus."""
    from trajevo.cli import main
    url, _ = upstream
    feedback = tmp_path / 'runs/feedback.md'
    texts = tmp_path / 'runs/benchmark_texts'
    config = make_config(tmp_path, url, prepare_inputs=False,
        leakage={'benchmark_labels': ['ReferenceSuite']},
        executor={'solve_command': solve_command(tmp_path)},
        calibrate={'attempts': 1, 'low': None, 'high': None} if existing_feedback == 'business' else {},
        hub={'local_session': True, 'target_trajectories': 2, 'max_rounds': 0, 'session_restarts': 0})
    source = tmp_path / 'datasets'
    source.mkdir()
    (source / 'tasks.jsonl').write_text('{"task": "Reconcile invoices with duplicate entries."}\n', encoding='utf-8')
    if existing_feedback is True:
        feedback.parent.mkdir(parents=True)
        feedback.write_text('### 场景 1：旧的占位反馈\n查重库缺失时应重新准备这两项。\n', encoding='utf-8')
    assert feedback.exists() == (existing_feedback is True) and not texts.exists()
    prompt = 'BUSINESS_ONLY: procurement policy scenarios' if existing_feedback == 'business' else str(source)
    argv = ['data', '--config', str(tmp_path / 'config.yaml'), '--prompt', prompt, '--out', str(config.run_root)]
    prepared = None
    if existing_feedback == 'prepared':
        code = await asyncio.to_thread(main, ['feedback', *argv[1:]])
        record = json.loads(capsys.readouterr().out)
        assert code == 0 and record['ok'] and record['out'] == str(config.run_root)
        prepared = {p: p.stat().st_mtime_ns for p in [feedback, *texts.glob('*.txt')]}
        argv = ['data', '--config', str(tmp_path / 'config.yaml'), '--out', str(config.run_root)]
    code = await asyncio.to_thread(main, argv)
    result = json.loads(capsys.readouterr().out)
    assert code == 0 and result['ok']
    if prepared is not None:
        assert 'feedback_run' not in result
        assert {p: p.stat().st_mtime_ns for p in prepared} == prepared
    else:
        assert result['feedback_run']['ok']
        assert result['feedback_run']['benchmark_texts'] == str(texts)
        assert result['feedback_run']['n_task_texts'] == (0 if existing_feedback == 'business' else 1)
    assert result['feedback'] == str(feedback)
    assert 'Read 0 result files' in feedback.read_text(encoding='utf-8')
    assert (texts / 'bench-a.txt').is_file() == (existing_feedback != 'business')
    assert result['references']['status'] == ('not_applicable' if existing_feedback == 'business' else 'ready')
    assert result['export']['target_reached'] and result['export']['n_sft'] == 2
    assert len(list(iter_jsonl(config.run_root / 'export/sft.jsonl'))) == 2
    exported = config.run_root / 'export/tasks/s01-flaky-ledger'
    assert (exported / 'instruction.md').is_file()
    assert (exported / 'tests/test.sh').is_file() and (exported / 'environment').is_dir()
    attempts = list(feedback.parent.glob('feedback.runs/*/result.json'))
    assert len(attempts) == 1 and read_json(attempts[0])['published']
    before = {p: p.stat().st_mtime_ns for p in [feedback, *texts.glob('*.txt'),
        *config.run_root.glob('scenarios/*/rounds/*/r*/cal/calibration.json')]}
    code = await asyncio.to_thread(main, [*argv, '--resume'])
    resumed = json.loads(capsys.readouterr().out)
    assert code == 0 and 'feedback_run' not in resumed
    assert resumed['ended']['s01']['sessions'] == 0
    assert {p: p.stat().st_mtime_ns for p in before} == before
    code = await asyncio.to_thread(main, ['data', '--config', str(tmp_path / 'config.yaml'),
                                        '--out', str(config.run_root), '--resume', '--prompt', 'new intent'])
    changed = json.loads(capsys.readouterr().out)
    assert code == 2 and 'input prompt' in changed['error']


async def test_two_scenes_receive_expectations_and_export_in_balanced_order(tmp_path, upstream):
    url, _ = upstream
    feedback = tmp_path / 'feedback.md'
    feedback.write_text('### 场景 1：账目差异的复核\n核对来源。\n### 场景 2：交付记录的确认\n检查遗漏。\n', encoding='utf-8')
    config = make_config(tmp_path, url, feedback_source=feedback,
                         hub={'local_session': True, 'target_trajectories': 3, 'max_rounds': 0, 'session_restarts': 0})
    result = await Hub(config).run()
    assert result['expected_trajectories'] == {'s01': 2, 's02': 1}
    summary = result['export']
    assert summary['target_reached'] and summary['scenario_expectations_reached']
    assert [(s['expected_trajectories'], s['available_trajectories'], s['n_sft']) for s in summary['scenarios']] == [(2, 2, 2), (1, 2, 1)]
    records = list(iter_jsonl(config.run_root / 'export/sft.jsonl'))
    assert [r['meta']['scenario'] for r in records] == ['s01', 's02', 's01']
    stats = read_json(config.run_root / 'export/stats.json')
    assert sum(s['n_sft'] for s in stats['scenarios']) == len(records)
    for name, expected in [('s01', 2), ('s02', 1)]:
        prompt = (config.run_root / f'scenarios/{name}/session/prompt-0.md').read_text(encoding='utf-8')
        assert f'- expected_trajectories: {expected}' in prompt
        assert '- scenario_trajectories: 0' in prompt


@pytest.mark.parametrize('target,chars_per_token,expected',[(1,3.0,1),(5,3.0,2),(1,0.01,0)])
async def test_trajectory_goal_counts_only_exportable_records(tmp_path, upstream, capsys, target, chars_per_token, expected):
    from trajevo.cli import main
    url,_ = upstream
    feedback = tmp_path/'feedback.md'
    feedback.write_text(FEEDBACK,encoding='utf-8')
    config = make_config(tmp_path,url,feedback_source=feedback,
        executor={'solve_command':solve_command(tmp_path)},
        hub={'local_session':True,'target_trajectories':target,'tasks_per_scenario':1,'max_rounds':1,'session_restarts':0},
        export={'max_tokens':131072 if chars_per_token==3 else 256,'chars_per_token':chars_per_token})
    code = await asyncio.to_thread(main,['data','--config',str(tmp_path/'config.yaml'),'--out',str(config.run_root),'--scenarios','1'])
    result = json.loads(capsys.readouterr().out)
    summary = result['export']
    assert summary['n_sft'] == expected
    assert summary['target_trajectories'] == target
    assert summary['remaining_trajectories'] == target-expected
    assert summary['target_reached'] == (expected>=target)
    assert code == (0 if expected>=target else 1)
    assert summary['n_accepted'] == 1
    assert summary['scenarios'] == [{'id': 's01', 'title': '账本核对（真实账本）',
        'expected_trajectories': target, 'available_trajectories': 2 if chars_per_token == 3 else 0,
        'n_sft': expected, 'remaining_trajectories': target - expected, 'over_expected': 0}]
    assert summary['scenario_expectations_reached'] == (expected >= target)
    root = config.run_root
    assert len(list(iter_jsonl(root/'export/sft.jsonl'))) == expected
    # Initial environment sources are retained byte-for-byte for later expansion.
    snapshot = root/'scenarios/s01/rounds/flaky-ledger/r0/snapshot/environment'
    exported = root/'export/tasks/s01-flaky-ledger/environment'
    assert {p.relative_to(snapshot):p.read_bytes() for p in snapshot.rglob('*') if p.is_file()} == {
            p.relative_to(exported):p.read_bytes() for p in exported.rglob('*') if p.is_file()}
    state = read_json(root/'scenarios/s01/state.json')
    assert state['tasks']['flaky-ledger']['n_sft'] == (2 if chars_per_token==3 else 0)
    if expected >= target:
        calibration = root/'scenarios/s01/rounds/flaky-ledger/r0/cal/calibration.json'
        before = calibration.stat().st_mtime_ns
        again = await asyncio.to_thread(main,['data','--config',str(tmp_path/'config.yaml'),'--out',str(config.run_root),'--scenarios','1','--resume'])
        resumed = json.loads(capsys.readouterr().out)
        assert again == 0 and resumed['ended']['s01']['sessions'] == 0
        assert calibration.stat().st_mtime_ns == before  # Reaching the goal does not buy another execution on resume.

async def test_failed_verifier_does_not_consume_round(tmp_path, upstream):
    url,_=upstream
    config=make_config(tmp_path,url,executor={"solve_command":solve_command(tmp_path)},execution={"infra_retries":1})
    lay=ScenarioLayout(tmp_path / "s01")
    t=make_task(lay.tasks,"native-task")
    original = (t / "tests/test.sh").read_text(encoding="utf-8")
    (t / "tests/test.sh").write_text("exit 3\n")
    limits=Limits(asyncio.Semaphore(2),asyncio.Semaphore(2),asyncio.Semaphore(2))
    service=ScenarioService(config,parse_scenarios(FEEDBACK)[0],lay,Calibrator(config,limits),
                             lambda:index_for(config.leakage,FIXTURES / "task_texts"))
    result=await service.calibrate("native-task")
    assert "job" in result,result
    await service.wait_idle()
    assert service.job(result["job"])["state"] == "failed"
    assert service.state["tasks"]["native-task"]["rounds"] == []
    # A completed reference script that exits with an error is an authoring failure,
    # distinct from a verifier/infrastructure failure and visible in the report.
    (t / "tests/test.sh").write_text(original, encoding="utf-8", newline="\n")
    (t / "solution/solve.sh").write_text("exit 9\n", encoding="utf-8", newline="\n")
    second = await service.calibrate("native-task")
    await service.wait_idle()
    assert service.job(second["job"])["verdict"] == ORACLE_FAILED
    assert (lay.reports / "native-task/r0/oracle.solve.log").is_file()

async def test_data_refuses_missing_execution_isolation(tmp_path,upstream):
    from trajevo.config import ConfigError
    url,_=upstream
    f=tmp_path / "feedback.md";f.write_text(FEEDBACK,encoding="utf-8")
    c=make_config(tmp_path,url,feedback_source=f,execution={'local_verifier':False})
    with pytest.raises(ConfigError,match="local_verifier"):
        await Hub(c).run()
    c=make_config(tmp_path,url,feedback_source=f,executor={"solve_command":solve_command(tmp_path)})
    with pytest.raises(ConfigError,match="local_session"):
        await Hub(c).run()
    empty = tmp_path / 'empty-corpus'
    empty.mkdir()
    c = make_config(tmp_path, url, feedback_source=f, corpus_source=empty,
                    executor={"solve_command":solve_command(tmp_path)}, hub={"local_session":True})
    with pytest.raises(ConfigError, match='no checkable task texts'):
        await Hub(c).run()
    assert not (c.run_root / 'scenarios').exists()  # No author session before the guard is ready.


async def test_incomplete_round_keeps_paid_attempts_and_has_a_budget(tmp_path, upstream):
    from dataclasses import replace
    url, _ = upstream
    config = make_config(tmp_path, url, executor={"solve_command":solve_command(tmp_path)},
                         execution={"infra_retries":1}, hub={"max_tasks_per_scenario":1})
    lay = ScenarioLayout(tmp_path / "s01")
    t = make_task(lay.tasks, "flaky-task")
    (t / "instruction.md").write_text("[FLAKY] Create result.txt with the word that means finished.\n")
    check = t / "tests/check.py"
    check.write_text(check.read_text().replace("ok = p.is_file()", "if p.is_file() and p.read_text().strip() == 'wrong': raise SystemExit(3)\nok = p.is_file()"))
    scenario = parse_scenarios(FEEDBACK)[0]
    service = ScenarioService(config, scenario, lay,
        Calibrator(config, Limits(asyncio.Semaphore(2),asyncio.Semaphore(2),asyncio.Semaphore(2))),
        lambda:index_for(config.leakage,FIXTURES / "task_texts"))
    first = await service.calibrate("flaky-task")
    await service.wait_idle()
    assert service.job(first["job"])["state"] == "failed"
    files = list((lay.round("flaky-task",0)/"cal/attempts").glob("*/exec.json"))
    assert len(files) == 4
    before = {str(p):p.stat().st_mtime_ns for p in files}
    second = await service.calibrate("flaky-task")
    await service.wait_idle()
    assert service.job(second["job"])["state"] == "failed"
    assert before == {str(p):p.stat().st_mtime_ns for p in files}
    assert (await service.calibrate("flaky-task")).get("problems")
    make_task(lay.tasks,"new-task")
    assert "at most" in (await service.calibrate("new-task"))["problems"][0]


async def test_unchanged_submission_recovers_after_exhausted_infra_attempts(tmp_path, upstream):
    from dataclasses import replace
    url, _ = upstream
    flag = tmp_path / "upstream-recovered"
    gate = tmp_path / "executor_gate.py"
    gate.write_text("import subprocess,sys\nfrom pathlib import Path\n"
                    "if not Path(sys.argv[1]).exists(): raise SystemExit(3)\n"
                    "raise SystemExit(subprocess.run([sys.executable,*sys.argv[2:]]).returncode)\n")
    config = make_config(tmp_path, url, calibrate={"attempts":2}, execution={"infra_retries":1},
        executor={"solve_command":solve_command(tmp_path), "command":["{python}",str(gate),str(flag),str(RUN_PY),
                  "--config",str(tmp_path / "exec.yaml"),"--model","{model}","--run-id","{handoff_id}-{attempt}",
                  "{handoff}","{out}"]})
    lay = ScenarioLayout(tmp_path / "s01")
    t = make_task(lay.tasks,"recoverable-task")
    (t / "instruction.md").write_text("[FLAKY] Create result.txt with the word that means finished.\n")
    service = ScenarioService(config,parse_scenarios(FEEDBACK)[0],lay,
        Calibrator(config,Limits(asyncio.Semaphore(2),asyncio.Semaphore(2),asyncio.Semaphore(2))),
        lambda:index_for(config.leakage,FIXTURES / "task_texts"))
    first=await service.calibrate("recoverable-task")
    await service.wait_idle()
    assert service.job(first["job"])["state"] == "failed"
    oracle=lay.round("recoverable-task",0)/"cal/oracle/out/solve.log"
    before=oracle.stat().st_mtime_ns
    flag.touch()
    second=await service.calibrate("recoverable-task")
    await service.wait_idle()
    assert service.job(second["job"])["verdict"] == ACCEPTED
    assert oracle.stat().st_mtime_ns == before


async def test_reference_wrapper_failure_cannot_reuse_stale_files(tmp_path, upstream):
    from dataclasses import replace
    url, _ = upstream
    marker = tmp_path / "first-solve-started"
    wrapper = tmp_path / "solve_wrapper.py"
    wrapper.write_text('''import json,sys
from pathlib import Path
marker,out = Path(sys.argv[1]),Path(sys.argv[2])
(out/'workspace').mkdir(parents=True,exist_ok=True)
if not marker.exists():
    marker.touch()
    (out/'workspace/result.txt').write_text('done')
    (out/'solve.log').write_text('script ran, but wrapper failed while collecting')
    raise SystemExit(3)
# Deliberately leave result.txt absent on the successful second collection.
(out/'solve.log').write_text('second run completed')
(out/'solve.result.json').write_text(json.dumps({'returncode':0}))
''')
    config=make_config(tmp_path,url,execution={"infra_retries":1},
        executor={"solve_command":["{python}",str(wrapper),str(marker),"{out}"]})
    lay=ScenarioLayout(tmp_path / "s01")
    make_task(lay.tasks,"reference-task")
    service=ScenarioService(config,parse_scenarios(FEEDBACK)[0],lay,
        Calibrator(config,Limits(asyncio.Semaphore(2),asyncio.Semaphore(2),asyncio.Semaphore(2))),
        lambda:index_for(config.leakage,FIXTURES / "task_texts"))
    first=await service.calibrate("reference-task")
    await service.wait_idle()
    assert service.job(first["job"])["state"] == "failed"
    assert not service.state["tasks"]["reference-task"]["rounds"]
    second=await service.calibrate("reference-task")
    await service.wait_idle()
    assert service.job(second["job"])["verdict"] == ORACLE_FAILED
    assert not (lay.round("reference-task",0)/"cal/oracle/out/workspace/result.txt").exists()
