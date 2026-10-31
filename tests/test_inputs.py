from pathlib import Path
import json
import sys
import asyncio
import pytest
from conftest import FIXTURES, make_config
from trajevo.inputs import check_feedback, run_collect, run_feedback
from trajevo.scenarios import feedback_problems, parse_scenarios


async def test_feedback_and_collect_commands(tmp_path: Path, upstream) -> None:
    url, _ = upstream
    config = make_config(tmp_path, url, out=tmp_path / 'inputs', prepare_inputs=False,
                         leakage={'benchmark_labels':['ReferenceSuite']})
    out = config.feedback
    record = await run_feedback(config, prompt=str(FIXTURES / 'results'))
    text = out.read_text(encoding='utf-8')
    assert record['ok'] and 'Read 1 result files' in text
    assert 'ReferenceSuite' in text and 'https://' in text
    assert 'stages' not in record and not (Path(record['run_dir']) / 'exploration.md').exists()
    materials = tmp_path / 'inputs' / 'materials'
    result = await run_collect(config, out, materials, 2)
    assert [c['ok'] for c in result['collectors']] == [True, True]
    assert sorted(p.name for p in materials.iterdir()) == ['c0', 'c1']
    assert (materials / 'c1' / 'verify' / 'notes-2.md').exists()
    resumed = await run_collect(config, out, materials, 2)
    assert all(c['ok'] and c['skipped'] for c in resumed['collectors'])


async def test_feedback_from_source_writes_task_texts(tmp_path: Path, upstream) -> None:
    url, _ = upstream
    source = tmp_path / 'tasks.jsonl'
    source.write_text('{"task": "Reconcile the invoices."}\n', encoding='utf-8')
    config = make_config(tmp_path, url, out=tmp_path / 'prepared', prepare_inputs=False)
    out, texts = config.feedback, config.benchmark_texts_dir
    record = await run_feedback(config, prompt=str(source))
    assert record['ok'] and (texts / 'bench-a.txt').exists() and out.exists()


@pytest.mark.parametrize('kind', ['file', 'directory'])
async def test_feedback_cli_delivers_raw_source(tmp_path, capsys, kind):
    from trajevo.cli import main
    source = tmp_path / '输入 数据.jsonl'
    if kind == 'directory':
        source = tmp_path / '输入 数据'
        source.mkdir()
        (source / 'tasks.jsonl').write_text('raw-source-evidence', encoding='utf-8')
    elif kind == 'file':
        source.write_text('raw-source-evidence', encoding='utf-8')
    script = tmp_path / 'inspect_input.py'
    script.write_text('''from pathlib import Path
import sys, json
Path('references.json').write_text(json.dumps({'status':'ready','reason':'provided source tasks'}))
request = sys.stdin.buffer.read().decode('utf-8')
files = [f for p in Path('.').glob('source*') for f in (p.rglob('*') if p.is_dir() else [p]) if f.is_file()]
evidence = '|'.join(p.read_text(encoding='utf-8') for p in files)
Path('feedback.md').write_text('### 场景 1：账目差异的复核\\n' + evidence + '\\n' + request, encoding='utf-8')
Path('task_texts').mkdir()
Path('task_texts/evidence.txt').write_text('Reconcile the invoice records and report every discrepancy in the final ledger.', encoding='utf-8')
''', encoding='utf-8')
    config = make_config(tmp_path, 'http://unused', prepare_inputs=False,
                agents={'command': [sys.executable, str(script)]})
    root = tmp_path / 'chosen-output'
    out = root / 'feedback.md'
    argv = ['feedback', '--config', str(tmp_path / 'config.yaml'), '--prompt', str(source), '--out', str(root)]
    code = await asyncio.to_thread(main, argv)
    result = json.loads(capsys.readouterr().out)
    assert code == 0 and result['ok'], result
    assert 'raw-source-evidence' in out.read_text(encoding='utf-8')
    assert result['out'] == str(root) and result['feedback'] == str(out)
    assert result['benchmark_texts'] == str(root / 'benchmark_texts')
    assert result['n_task_texts'] == 1 and (root / 'benchmark_texts/evidence.txt').is_file()
    assert not config.run_root.exists()  # The command, rather than the YAML, selected the output.
    saved = json.loads((Path(result['run_dir']) / 'result.json').read_text(encoding='utf-8'))
    assert str(source) in saved['inputs'].values()


async def test_feedback_reads_previous_stats(tmp_path: Path, upstream) -> None:
    url, _ = upstream
    config = make_config(tmp_path, url, prepare_inputs=False)
    stats = tmp_path / 'stats.json'
    stats.write_text('{}', encoding='utf-8')
    out = config.feedback
    record = await run_feedback(config, prompt=str(stats))
    assert record['ok'] and 'revised from stats.json' in out.read_text(encoding='utf-8')


async def test_feedback_creates_corpus_and_retains_each_run(tmp_path, upstream):
    url, _ = upstream
    config = make_config(tmp_path, url, prepare_inputs=False)
    out, texts = config.feedback, config.benchmark_texts_dir
    assert not texts.exists()
    first = await run_feedback(config, prompt=str(FIXTURES / 'results'))
    assert first['n_task_texts'] == 1 and texts.is_dir()
    second = await run_feedback(config, prompt=str(FIXTURES / 'results'))
    assert first['ok'] and second['ok'] and first['run_dir'] != second['run_dir']
    for record in (first, second):
        saved = json.loads((Path(record['run_dir']) / 'result.json').read_text(encoding='utf-8'))
        assert saved['ok'] and saved['published'] and 'stages' not in saved


def test_free_scenario_prose_and_sources_are_allowed():
    text = '### 场景 1：缺货订单的替换与退款\n参考 Benchmark A 和 ReferenceSuite，https://example.org。\n先核实库存，再按用户选择处理。\n'
    assert not feedback_problems(text)
    scene, = parse_scenarios(text)
    assert scene.title == '缺货订单的替换与退款'
    assert feedback_problems(text.replace('缺货订单的替换与退款', 'ReferenceSuite 式任务'), ['ReferenceSuite'])
    assert any('unique' in p for p in feedback_problems(text + text))
    malformed = text + '\n场景 2：账单差异的复核\n需要交叉检查记录。\n'
    assert not feedback_problems(malformed)


def test_optional_delivery_hints_do_not_restrict_free_prose():
    text = '### 场景 1：改签时的信息核实\n用户逐步提供信息。\n| 交互 | 多轮 |\n| 是否带 MCP | 是 |\n'
    scene, = parse_scenarios(text)
    assert '| 交互 | 多轮 |' in scene.text
    ambiguous = text.replace('多轮 |', '单轮或多轮 |').replace('是 |', '视情况 |')
    assert not feedback_problems(ambiguous)
    scene, = parse_scenarios(ambiguous)
    assert '| 交互 | 单轮或多轮 |' in scene.text


def test_scenes_accept_arbitrary_language_and_keep_nested_details():
    text = '## Expense review\nexpected_trajectories: 12\nCheck discrepancies.\n### Evidence\nCompare invoices.\n## 售后退款\nexpected_trajectories: 4\n核对政策。\n'
    scenes = parse_scenarios(text)
    assert [s.title for s in scenes] == ['Expense review', '售后退款']
    assert [s.expected_trajectories for s in scenes] == [12, 4]
    assert '### Evidence' in scenes[0].text


def test_numbered_scenes_are_not_replaced_by_overview_or_appendix_headings():
    text = '# Analysis\n\n## Overview\nShared instruction.\n\n## Business scenes\n### Scenario 1: Expense approvals\nReview records.\n### 场景 2：售后退款\n核对政策。\n## Lessons\nNot another scene.\n'
    scenes = parse_scenarios(text)
    assert [s.title for s in scenes] == ['Expense approvals', '售后退款']
    assert 'Shared instruction.' in scenes[0].context
    assert 'Not another scene.' not in scenes[1].text
    assert 'Not another scene.' in scenes[0].context
    assert parse_scenarios('## 场景 3D 打印订单\n检查规格。\n')[0].title == '场景 3D 打印订单'
    assert feedback_problems('## A heading without any scenario description')


def test_interleaved_shared_constraints_and_fenced_examples_preserve_intent():
    text = '## 场景1：退款\n核对政策。\n```text\nexpected_trajectories: 99\n```\n## 通用约束\n所有回复必须使用中文。\n## 场景 2 - 对账\nexpected_trajectories: 3\n复核差异。\n'
    scenes = parse_scenarios(text)
    assert [s.title for s in scenes] == ['退款', '对账']
    assert [s.expected_trajectories for s in scenes] == [None, 3]
    assert all('所有回复必须使用中文。' in s.context for s in scenes)


async def test_feedback_cannot_overwrite_a_handwritten_source(tmp_path):
    from trajevo.config import ConfigError
    source = tmp_path / 'notes/feedback.md'
    source.parent.mkdir()
    source.write_text('original business requirements', encoding='utf-8')
    config = make_config(tmp_path, 'http://unused', out=source.parent, prepare_inputs=False)
    with pytest.raises(ConfigError, match='must not overlap feedback source inputs'):
        await run_feedback(config, str(source))
    assert source.read_text(encoding='utf-8') == 'original business requirements'


async def test_bare_path_uses_preserved_invocation_directory(tmp_path, upstream, monkeypatch):
    from trajevo.config import INVOCATION_DIR_ENV
    launch = tmp_path / 'launch'
    worker = tmp_path / 'worker'
    launch.mkdir()
    worker.mkdir()
    (launch / 'brief.txt').write_text('the original launch input')
    (worker / 'brief.txt').write_text('wrong worker input')
    url, _ = upstream
    config = make_config(tmp_path, url, prepare_inputs=False)
    monkeypatch.chdir(worker)
    monkeypatch.setenv(INVOCATION_DIR_ENV, str(launch))
    record = await run_feedback(config, 'brief.txt')
    assert record['ok'] and record['inputs']['source.txt'] == str(launch / 'brief.txt')


def test_feedback_rejects_invalid_utf8(tmp_path):
    (tmp_path / 'feedback.md').write_bytes(b'### \xff')
    assert check_feedback(tmp_path) == ['feedback.md must exist and be valid UTF-8']


async def test_feedback_uses_configured_labels_for_publication(tmp_path, upstream):
    url, _ = upstream
    script = tmp_path/'feedback_cli.py'
    text = '### 场景 1：ProjectCaseSuite 风格任务\n分析材料中的问题。\n'
    script.write_text('from pathlib import Path\nimport json\n'
        + "Path('references.json').write_text(json.dumps({'status':'ready','reason':'source tasks'}))\n"
        + f'Path("feedback.md").write_text({text!r},encoding="utf-8")\n'
        + "Path('task_texts').mkdir()\nPath('task_texts/task.txt').write_text('Reconcile the invoice records and report discrepancies in the final ledger.')\n", encoding='utf-8')
    config = make_config(tmp_path,url,leakage={'benchmark_labels':['ProjectCaseSuite']},
                         prepare_inputs=False,
                         agents={'command':[sys.executable,str(script)]})
    out = config.feedback
    out.parent.mkdir(parents=True)
    out.write_text('prior feedback',encoding='utf-8')
    result = await run_feedback(config,prompt=str(FIXTURES/'results'))
    assert not result['ok'] and any('benchmark/style label' in p for p in result['problems'])
    assert out.read_text(encoding='utf-8') == 'prior feedback'


@pytest.mark.parametrize('missing', ['feedback', 'task_texts'])
async def test_feedback_publishes_neither_artifact_when_one_is_missing(tmp_path, missing):
    out, texts = tmp_path / 'published/feedback.md', tmp_path / 'published/benchmark_texts'
    out.parent.mkdir()
    out.write_text('previous feedback', encoding='utf-8')
    texts.mkdir()
    (texts / 'previous.txt').write_text('previous task text', encoding='utf-8')
    source = tmp_path / 'source.jsonl'
    source.write_text('{"task": "Reconcile invoice entries."}', encoding='utf-8')
    body = "from pathlib import Path\nimport json\nPath('references.json').write_text(json.dumps({'status':'ready','reason':'provided source tasks'}))\n"
    if missing != 'feedback':
        body += "Path('feedback.md').write_text('### 场景 1：账目差异复核\\n检查遗漏。', encoding='utf-8')\n"
    body += "Path('task_texts').mkdir()\n"
    if missing != 'task_texts':
        body += "Path('task_texts/task.txt').write_text('Reconcile every invoice record and report all discrepancies in the final ledger.')\n"
    else:
        body += "Path('task_texts/not-a-file.txt').mkdir()\n"
    script = tmp_path / 'incomplete_agent.py'
    script.write_text(body, encoding='utf-8')
    config = make_config(tmp_path, 'http://unused', out=out.parent, prepare_inputs=False,
                         agents={'command': [sys.executable, str(script)]})
    result = await run_feedback(config, prompt=str(source))
    assert not result['ok'] and not result['published'] and result['n_task_texts'] == 0
    assert out.read_text(encoding='utf-8') == 'previous feedback'
    assert {p.name: p.read_text(encoding='utf-8') for p in texts.iterdir()} == {'previous.txt': 'previous task text'}


async def test_feedback_requires_output_directory_before_agent(tmp_path, monkeypatch):
    from trajevo.config import ConfigError, load_config
    import trajevo.inputs as inputs
    prepared = make_config(tmp_path, 'http://unused', prepare_inputs=False)
    config = load_config(tmp_path / 'config.yaml')

    async def no_agent(*args, **kwargs):
        pytest.fail('invalid output config must fail before a paid session')

    monkeypatch.setattr(inputs, 'run_agent', no_agent)
    with pytest.raises(ConfigError, match='pass --out DIR'):
        await run_feedback(config, prompt=str(FIXTURES / 'results'))
    assert not prepared.run_root.exists()


async def test_corpus_output_cannot_replace_source_data(tmp_path):
    from trajevo.config import ConfigError
    source = tmp_path / 'datasets'
    source.mkdir()
    raw = source / 'original.jsonl'
    raw.write_text('{"task": "Preserve these original records."}', encoding='utf-8')
    config = make_config(tmp_path, 'http://unused', out=source, prepare_inputs=False)
    with pytest.raises(ConfigError, match='must not overlap feedback source inputs'):
        await run_feedback(config, prompt=str(source))
    assert raw.read_text(encoding='utf-8') == '{"task": "Preserve these original records."}'


async def test_business_request_needs_no_invented_reference_tasks(tmp_path, upstream):
    from trajevo.preparation import prepared_index, prepared_inputs
    url, _ = upstream
    config = make_config(tmp_path, url, prepare_inputs=False)
    prompt = 'BUSINESS_ONLY: design procurement approval tasks with varied policies'
    record = await run_feedback(config, prompt)
    assert record['ok'] and record['references']['status'] == 'not_applicable'
    assert record['n_task_texts'] == 0 and not config.benchmark_texts_dir.exists()
    assert prepared_inputs(config, prompt)['request']['prompt'] == prompt
    assert not prepared_index(config).names


async def test_new_prompt_and_missing_corpus_cannot_silently_reuse_inputs(tmp_path, upstream, monkeypatch):
    from trajevo.config import ConfigError
    from trajevo.preparation import prepared_inputs
    url, _ = upstream
    config = make_config(tmp_path, url, prepare_inputs=False)
    prompt = 'analyze the supplied reference tasks'
    assert (await run_feedback(config, prompt))['ok']
    with pytest.raises(ConfigError, match='input prompt'):
        await run_feedback(config, 'a different request')
    (config.benchmark_texts_dir / 'bench-a.txt').unlink()
    with pytest.raises(ConfigError, match='corpus changed or is missing'):
        prepared_inputs(config)


async def test_interrupted_publication_invalidates_the_readiness_record(tmp_path, upstream, monkeypatch):
    import trajevo.inputs as inputs
    from trajevo.config import ConfigError
    from trajevo.preparation import prepared_inputs
    url, _ = upstream
    config = make_config(tmp_path, url, prepare_inputs=False)
    prompt = 'reference task input'
    assert (await run_feedback(config, prompt))['ok']
    def failed_copy(*args, **kwargs):
        raise OSError('simulated publication interruption')
    monkeypatch.setattr(inputs, 'copy_tree', failed_copy)
    with pytest.raises(OSError, match='publication interruption'):
        await run_feedback(config, prompt)
    assert not (config.run_root / 'inputs.json').exists()
    with pytest.raises(ConfigError, match='inputs.json'):
        prepared_inputs(config)


@pytest.mark.parametrize('status,write_texts', [('ready', False), ('not_applicable', True)])
async def test_reference_scope_must_match_actual_outputs(tmp_path, status, write_texts):
    script = tmp_path / 'scope.py'
    body = ("from pathlib import Path\nimport json\n"
            "Path('feedback.md').write_text('## Procurement approvals\\nCheck policy compliance.')\n"
            f"Path('references.json').write_text(json.dumps({{'status':{status!r},'reason':'scope assertion'}}))\n")
    if write_texts:
        body += "Path('task_texts').mkdir()\nPath('task_texts/a.txt').write_text('A source task exists and must be included in contamination checks for generated tasks.')\n"
    script.write_text(body, encoding='utf-8')
    config = make_config(tmp_path, 'http://unused', prepare_inputs=False,
                         agents={'command': [sys.executable, str(script)]})
    result = await run_feedback(config, 'procurement tasks')
    assert not result['ok'] and not (config.run_root / 'inputs.json').exists()
    assert not config.feedback.exists()


async def test_mixed_prompt_can_reference_multiple_paths_from_invocation_directory(tmp_path, monkeypatch):
    invocation = tmp_path / 'launch'
    invocation.mkdir()
    (invocation / 'brief.md').write_text('procurement rules', encoding='utf-8')
    (invocation / 'history.json').write_text('{"failures": 3}', encoding='utf-8')
    script = tmp_path / 'inspect_mixed.py'
    script.write_text('''from pathlib import Path
import sys, re, json
request = sys.stdin.buffer.read().decode('utf-8')
base = Path(re.search(r'Invocation directory for relative paths in the request: (.+)', request)[1])
assert '参考 brief.md 和 history.json' in request
assert (base / 'brief.md').read_text() == 'procurement rules'
assert json.loads((base / 'history.json').read_text())['failures'] == 3
Path('feedback.md').write_text('## Procurement approvals\\nDesign policy boundary tasks.')
Path('references.json').write_text(json.dumps({'status':'not_applicable','reason':'business brief and aggregate history only'}))
''', encoding='utf-8')
    config = make_config(tmp_path, 'http://unused', prepare_inputs=False,
                         agents={'command': [sys.executable, str(script)]})
    monkeypatch.chdir(invocation)
    result = await run_feedback(config, '参考 brief.md 和 history.json，设计采购审批任务')
    assert result['ok'] and result['references']['status'] == 'not_applicable'
