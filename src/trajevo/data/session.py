"""Session replay from normalized gateway calls. Never execute recorded tools."""
from __future__ import annotations

import json
from pathlib import Path

from trajevo.data.compact import Recent, expand
from trajevo.data.trajectory import (COMPACTION, CONTINUATION, MAIN, SUBAGENT, Call, _contains_summary,
                                     _summary_of, agent_spawns, spawn_prompt, text_of)


def split_compactions(segments: list[dict], calls: list[Call]) -> list[dict]:
    """Separate the summarizer's exact request from the preceding agent's own tools and turns."""
    result = []
    for segment in segments:
        seqs = segment['call_seqs']
        if segment['compacted'] and len(seqs) == 1:
            segment.update(kind=COMPACTION, compacted=False)
        if segment['compacted'] and len(seqs) > 1:
            summary = calls[seqs[-1]]
            previous = next((calls[i] for i in reversed(seqs[:-1]) if calls[i].response), None)
            if previous and summary.response:
                # Include tool results observed before the summary instruction, not the
                # summarizer's system prompt or its (often empty) tool definitions.
                messages = [*previous.messages, previous.response]
                ids = {tc.get('id') for tc in previous.response.get('tool_calls') or []}
                messages.extend(m for m in summary.messages
                                if m.get('role') == 'tool' and m.get('tool_call_id') in ids)
                result.append({**segment, 'messages': messages, 'tools': previous.tools, 'model': previous.model,
                               'last_seq': seqs[-2], 'n_calls': len(seqs) - 1, 'call_seqs': seqs[:-1]})
                segment = {**segment, 'kind': COMPACTION, 'compacted': False, 'first_seq': summary.seq,
                           'n_calls': 1, 'call_seqs': (summary.seq,), 'source_seq': previous.seq}
        result.append(segment)
    result.sort(key=lambda s: s['first_seq'])
    for index, segment in enumerate(result):
        segment['index'] = index
    return result


def annotate(segments: list[dict], calls: list[Call], failed: set[str] | None) -> None:
    """Use observed prompt/tool IDs, not the order in which parallel children finished."""
    owners = {seq: s for s in segments for seq in s['call_seqs']}
    pending = [(c.seq, tc) for c in calls if c.seq in owners for tc in agent_spawns(c)]
    summaries = []
    for s in segments:
        first = calls[s['first_seq']]
        kind = s['kind']
        parent = None
        if kind == SUBAGENT:
            text = '\n'.join(text_of(m.get('content')) for m in first.messages if m.get('role') == 'user')
            available = [(seq, tc) for seq, tc in pending if seq < first.seq]
            if first.parent_tool_use_id:
                matches = [(seq, tc) for seq, tc in available if tc.get('id') == first.parent_tool_use_id]
            else:
                matches = [(seq, tc) for seq, tc in available if spawn_prompt(tc) and spawn_prompt(tc) in text]
                exact = [(seq, tc) for seq, tc in matches if spawn_prompt(tc) == text.strip()]
                matches = exact or matches
            if len(matches) == 1:
                seq, tc = matches[0]
                pending.remove(matches[0])
                parent = owners[seq]
                s.update(spawn_seq=seq, spawn_tool_call_id=tc.get('id'), link='tool_id' if first.parent_tool_use_id else 'prompt')
        elif kind == COMPACTION:
            parent = owners.get(s.get('source_seq'))
            if parent is None:
                candidates = [p for p in segments if p['kind'] != COMPACTION and p['last_seq'] < first.seq
                              and not p.get('compacted')]
                if len(candidates) == 1:
                    parent = candidates[0]
                    parent['compacted'] = True
                    s['link'] = 'single_candidate'
            else:
                s['link'] = 'history'
            summaries.append(s)
        elif kind == CONTINUATION:
            matches = [p for p in summaries if _contains_summary(first, [_summary_of(calls[p['last_seq']])])]
            if len(matches) == 1:
                parent = matches[0]
                s['link'] = 'summary'
                summaries.remove(parent)
        if parent is not None:
            s['parent_segment'] = parent['index']
        elif kind != MAIN:
            s['link'] = 'unresolved'
        if parent and kind != SUBAGENT:
            s.update(agent=parent['agent'], agent_depth=parent['agent_depth'], agent_status=parent['agent_status'])
        else:
            depth = parent.get('agent_depth') if parent else None
            status = 'passed' if kind == MAIN else 'unknown'
            if failed and s.get('spawn_tool_call_id') in failed:
                status = 'failed'
            s.update(agent=s['index'], agent_depth=0 if kind == MAIN else None if depth is None else depth + 1,
                     agent_status=status)
        # Existing assistant messages copied into a new context are input only.
        prefix = len(s['messages']) - 1 if kind == COMPACTION else len(first.messages)
        # Copy rather than mutating messages shared with the replay events.
        s['messages'] = [{**m, 'weight': 0} if i < prefix and m.get('role') == 'assistant' else m
                         for i, m in enumerate(s['messages'])]


def recording(calls: list[Call], segments: list[dict]) -> list[dict]:
    owners = {seq: s['index'] for s in segments for seq in s['call_seqs']}
    recent = Recent()
    events = []
    for c in calls:
        request, delta = recent.compact('session', c.seq, {'messages': list(c.messages), 'tools': list(c.tools)})
        events.append({'seq': c.seq, 'segment': owners.get(c.seq), 'kind': c.kind, 'ts': c.ts,
                       'parent_tool_use_id': c.parent_tool_use_id, 'latency_s': c.latency_s, 'model': c.model, 'status': c.status, 'request': request,
                       **({'delta': delta} if delta else {}), 'response': c.response, 'finish_reason': c.finish_reason})
    return events


def restore_session(path: Path | str, root_trajectory_id: str) -> dict:
    """Read one exported session, expanding all requests in gateway start order."""
    with Path(path).open(encoding='utf-8') as stream:
        for line in stream:
            session = json.loads(line)
            if session['id'] != root_trajectory_id:
                continue
            events = session['events']
            expand(events)
            if any(e.get('missing_request_base') or e['seq'] != i for i, e in enumerate(events)):
                raise ValueError('incomplete session')
            return session
    raise KeyError(root_trajectory_id)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sessions', type=Path)
    parser.add_argument('root_trajectory_id')
    args = parser.parse_args()
    print(json.dumps(restore_session(args.sessions, args.root_trajectory_id), ensure_ascii=False, indent=2))
