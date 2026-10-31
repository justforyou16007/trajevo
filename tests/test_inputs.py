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
    out = tmp_path / 'inputs' / 'feedback.md'
    config = make_config(tmp_path, url, feedback=str(out), benchmark_texts_dir=str(tmp_path / 'texts'),
                         leakage={'benchmark_labels':['ReferenceSuite']})
    record = await run_feedback(config, results=FIXTURES / 'results')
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
    out, texts = tmp_path / 'in' / 'feedback.md', tmp_path / 'texts'
    config = make_config(tmp_path, url, feedback=str(out), benchmark_texts_dir=str(texts))
    record = await run_feedback(config, source=source)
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
import sys
request = sys.stdin.buffer.read().decode('utf-8')
files = [f for p in Path('.').glob('source*') for f in (p.rglob('*') if p.is_dir() else [p]) if f.is_file()]
evidence = '|'.join(p.read_text(encoding='utf-8') for p in files)
Path('feedback.md').write_text('### 场景 1：账目差异的复核\\n' + evidence + '\\n' + request, encoding='utf-8')
Path('task_texts').mkdir()
Path('task_texts/evidence.txt').write_text('Reconcile the invoice records and report every discrepancy in the final ledger.', encoding='utf-8')
''', encoding='utf-8')
    make_config(tmp_path, 'http://unused', results_dir=None, feedback=str(tmp_path / 'feedback.md'),
                benchmark_texts_dir=str(tmp_path / 'texts'),
                agents={'command': [sys.executable, str(script)]})
    out = tmp_path / 'feedback.md'
    argv = ['feedback', '--config', str(tmp_path / 'config.yaml'), '--source', str(source)]
    code = await asyncio.to_thread(main, argv)
    result = json.loads(capsys.readouterr().out)
    assert code == 0 and result['ok'], result
    assert 'raw-source-evidence' in out.read_text(encoding='utf-8')
    assert result['out'] == str(out) and result['texts_out'] == str(tmp_path / 'texts')
    assert result['n_task_texts'] == 1 and (tmp_path / 'texts/evidence.txt').is_file()
    saved = json.loads((Path(result['run_dir']) / 'result.json').read_text(encoding='utf-8'))
    assert str(source) in saved['inputs'].values()


async def test_feedback_reads_previous_stats(tmp_path: Path, upstream) -> None:
    url, _ = upstream
    config = make_config(tmp_path, url, feedback=str(tmp_path / 'f.md'), benchmark_texts_dir=str(tmp_path / 'texts'))
    stats = tmp_path / 'stats.json'
    stats.write_text('{}', encoding='utf-8')
    out = tmp_path / 'f.md'
    record = await run_feedback(config, previous_stats=stats)
    assert record['ok'] and 'revised from stats.json' in out.read_text(encoding='utf-8')


async def test_feedback_creates_corpus_and_retains_each_run(tmp_path, upstream):
    url, _ = upstream
    out = tmp_path / 'feedback.md'
    texts = tmp_path / 'texts'
    config = make_config(tmp_path, url, feedback=str(out), benchmark_texts_dir=str(texts))
    assert not texts.exists()
    first = await run_feedback(config, results=FIXTURES / 'results')
    assert first['n_task_texts'] == 1 and texts.is_dir()
    second = await run_feedback(config, results=FIXTURES / 'results')
    assert first['ok'] and second['ok'] and first['run_dir'] != second['run_dir']
    for record in (first, second):
        saved = json.loads((Path(record['run_dir']) / 'result.json').read_text(encoding='utf-8'))
        assert saved['ok'] and saved['published'] and 'stages' not in saved


def test_free_scenario_prose_and_sources_are_allowed():
    text = '### 场景 1：缺货订单的替换与退款\n参考 Benchmark A 和 ReferenceSuite，https://example.org。\n先核实库存，再按用户选择处理。\n'
    assert not feedback_problems(text)
    scene, = parse_scenarios(text)
    assert scene.mode is None and scene.with_skills is None and scene.with_mcp is None
    assert feedback_problems(text.replace('缺货订单的替换与退款', 'ReferenceSuite 式任务'), ['ReferenceSuite'])
    assert any('unique' in p for p in feedback_problems(text + text))
    malformed = text + '\n场景 2：账单差异的复核\n需要交叉检查记录。\n'
    assert any('heading' in p for p in feedback_problems(malformed))


def test_optional_delivery_hints_do_not_restrict_free_prose():
    text = '### 场景 1：改签时的信息核实\n用户逐步提供信息。\n| 交互 | 多轮 |\n| 是否带 MCP | 是 |\n'
    scene, = parse_scenarios(text)
    assert scene.mode == 'multi' and scene.with_mcp is True
    ambiguous = text.replace('多轮 |', '单轮或多轮 |').replace('是 |', '视情况 |')
    assert not feedback_problems(ambiguous)
    scene, = parse_scenarios(ambiguous)
    assert scene.mode is None and scene.with_mcp is None


def test_feedback_rejects_invalid_utf8(tmp_path):
    (tmp_path / 'feedback.md').write_bytes(b'### \xff')
    assert check_feedback(tmp_path) == ['feedback.md must exist and be valid UTF-8']


async def test_feedback_uses_configured_labels_for_publication(tmp_path, upstream):
    url, _ = upstream
    script = tmp_path/'feedback_cli.py'
    text = '### 场景 1：ProjectCaseSuite 风格任务\n分析材料中的问题。\n'
    script.write_text('from pathlib import Path\n'+f'Path("feedback.md").write_text({text!r},encoding="utf-8")\n'
        + "Path('task_texts').mkdir()\nPath('task_texts/task.txt').write_text('Reconcile the invoice records and report discrepancies in the final ledger.')\n", encoding='utf-8')
    config = make_config(tmp_path,url,leakage={'benchmark_labels':['ProjectCaseSuite']},
                         feedback=str(tmp_path / 'published.md'), benchmark_texts_dir=str(tmp_path / 'texts'),
                         agents={'command':[sys.executable,str(script)]})
    out = tmp_path/'published.md'
    out.write_text('prior feedback',encoding='utf-8')
    result = await run_feedback(config,results=FIXTURES/'results')
    assert not result['ok'] and any('benchmark/style label' in p for p in result['problems'])
    assert out.read_text(encoding='utf-8') == 'prior feedback'


@pytest.mark.parametrize('missing', ['feedback', 'task_texts'])
async def test_feedback_publishes_neither_artifact_when_one_is_missing(tmp_path, missing):
    out, texts = tmp_path / 'published/feedback.md', tmp_path / 'texts'
    out.parent.mkdir()
    out.write_text('previous feedback', encoding='utf-8')
    texts.mkdir()
    (texts / 'previous.txt').write_text('previous task text', encoding='utf-8')
    source = tmp_path / 'source.jsonl'
    source.write_text('{"task": "Reconcile invoice entries."}', encoding='utf-8')
    body = 'from pathlib import Path\n'
    if missing != 'feedback':
        body += "Path('feedback.md').write_text('### 场景 1：账目差异复核\\n检查遗漏。', encoding='utf-8')\n"
    body += "Path('task_texts').mkdir()\n"
    if missing != 'task_texts':
        body += "Path('task_texts/task.txt').write_text('Reconcile every invoice record and report all discrepancies in the final ledger.')\n"
    else:
        body += "Path('task_texts/not-a-file.txt').mkdir()\n"
    script = tmp_path / 'incomplete_agent.py'
    script.write_text(body, encoding='utf-8')
    config = make_config(tmp_path, 'http://unused', feedback=str(out), benchmark_texts_dir=str(texts),
                         agents={'command': [sys.executable, str(script)]})
    result = await run_feedback(config, source=source)
    assert not result['ok'] and not result['published'] and result['n_task_texts'] == 0
    assert out.read_text(encoding='utf-8') == 'previous feedback'
    assert {p.name: p.read_text(encoding='utf-8') for p in texts.iterdir()} == {'previous.txt': 'previous task text'}


@pytest.mark.parametrize('missing', ['feedback', 'benchmark_texts_dir'])
async def test_feedback_requires_both_configured_outputs_before_agent(tmp_path, monkeypatch, missing):
    from trajevo.config import ConfigError
    import trajevo.inputs as inputs
    paths = {'feedback': str(tmp_path / 'feedback.md'), 'benchmark_texts_dir': str(tmp_path / 'texts')}
    paths[missing] = None
    config = make_config(tmp_path, 'http://unused', **paths)

    async def no_agent(*args, **kwargs):
        pytest.fail('invalid output config must fail before a paid session')

    monkeypatch.setattr(inputs, 'run_agent', no_agent)
    with pytest.raises(ConfigError, match='feedback and benchmark_texts_dir'):
        await run_feedback(config, results=FIXTURES / 'results')
    assert not (tmp_path / 'texts').exists() and not config.run_root.exists()


async def test_corpus_output_cannot_replace_source_data(tmp_path):
    from trajevo.config import ConfigError
    source = tmp_path / 'datasets'
    source.mkdir()
    raw = source / 'original.jsonl'
    raw.write_text('{"task": "Preserve these original records."}', encoding='utf-8')
    config = make_config(tmp_path, 'http://unused', feedback=str(tmp_path / 'feedback.md'), benchmark_texts_dir=str(source))
    with pytest.raises(ConfigError, match='must not overlap feedback source inputs'):
        await run_feedback(config, source=source)
    assert raw.read_text(encoding='utf-8') == '{"task": "Preserve these original records."}'
