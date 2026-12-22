import json

from conftest import config, run_at
from test_submit import PASS, accepted_with_tries
from test_trajectory import MARKERS, SYS, call, say, tool, user, write_log
from trajevo.core.secrets import Credentials
from trajevo.data.export import export_run, make_record
from trajevo.data.session import restore_session


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]


def test_nested_agent_and_compactions_replay_without_original_log(tmp_path):
    cfg = config(export={'compaction_markers': MARKERS})
    store = run_at(tmp_path, cfg)
    accepted_with_tries(store, tmp_path, 'nested', 1, [PASS])
    start = call('Agent', {'prompt': 'inspect source'}, 'a')
    fork = call('Task', {'prompt': 'check types'}, 'b')
    leaf = call('sh', {'cmd': 'ls'}, 'c')
    summary = 'The directory contains a single C++ file.'
    second = 'The single source file has been checked.'
    before = [SYS, user('check types'), leaf, tool('src.cpp')]
    after = [SYS, user(summary), leaf, tool('src.cpp')]
    log = write_log(tmp_path / 'solver.jsonl', [
        ([SYS, user('root')], start, True),
        ([SYS, user('inspect source')], fork, True),
        ([SYS, user('check types')], leaf, True),
        ([*before, user('summarize the conversation')], say(f'<summary>{summary}</summary>'), False),
        (after, say('checked'), True),
        ([*after, say('checked'), user('summarize the conversation')], say(second), False),
        ([SYS, user(second)], say('valid'), True),
        ([SYS, user('inspect source'), fork, tool('valid', 'b')], say('fine'), True),
        ([SYS, user('root'), start, tool('fine', 'a')], say('done'), True),
    ])
    expected = rows(log)[:-1]
    result = export_run(store, cfg, final=True)
    log.unlink()
    assert result['sessions'] == result['n_trajectories'] == 1
    assert result['sft_records'] == 5 and result['summary_records'] == 2
    out = store.layout.export
    train, summaries = rows(out / 'sft.jsonl'), rows(out / 'summaries.jsonl')
    assert train[2]['messages'] == before and train[2]['tools']
    assert train[3]['messages'] == [*after, say('checked')]
    assert all(row['meta']['kind'] != 'compaction' for row in train)
    for row, seq in zip(summaries, (3, 5), strict=True):
        assert row['meta']['kind'] == 'compaction'
        assert row['messages'] == [*expected[seq]['request']['messages'], expected[seq]['response']['message']]
        assert not row['tools']
    for name in ('sft', 'summaries', 'trajectories', 'sessions'):
        exported = (out / f'{name}.jsonl').read_text(encoding='utf-8')
        assert 'loss_masked_turns' not in exported and '"weight"' not in exported
    assert len({s['meta']['trajectory_id'] for s in train + summaries}) == 7
    root = train[0]['meta']['root_trajectory_id']
    session = restore_session(out / 'sessions.jsonl', root)
    segments = session['segments']
    assert [s['agent_depth'] for s in segments] == [0, 1, 2, 2, 2, 2, 2]
    assert segments[2]['spawn_seq'] == 1 and segments[2]['spawn_tool_call_id'] == 'b'
    assert segments[2]['agent_status'] == 'unknown'
    assert all(s['agent_id'] == segments[2]['agent_id'] for s in segments[2:])
    assert [s['parent_trajectory_id'] for s in segments[1:]] == [s['trajectory_id'] for s in segments[:-1]]
    assert [e['segment'] for e in session['events']] == [0, 1, 2, 3, 4, 5, 6, 1, 0]
    for event, raw in zip(session['events'], expected, strict=True):
        assert event['request'] == {'tools': [], **raw['request']}
        assert event['response'] == raw['response']['message']


def test_standalone_summary_and_sensitive_aux(tmp_path):
    cfg = config(export={'compaction_markers': MARKERS})
    text = 'A standalone summary of the first operation.'
    entries = [([SYS, user('root')], say('step'), True),
               ([user('summarize the conversation: step')], say(text), False),
               ([SYS, user(text), say('step'), user('continue')], say('done'), True)]
    path = tmp_path / 'solver.jsonl'
    def make(extra):
        write_log(path, entries + extra)
        return make_record({'log': str(path)}, cfg, Credentials({'sensitive-value'}), None, 'harness')
    record, problems = make([])
    assert not problems and record is not None
    assert [s['kind'] for s in record['segments']] == ['main', 'compaction', 'continuation']
    assert [s['agent'] for s in record['segments']] == [0, 0, 0]
    assert make([([user('title')], say('sensitive-value'), False)]) == (None, ['credential in model context'])
