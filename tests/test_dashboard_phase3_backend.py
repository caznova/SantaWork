"""Phase 3 wire contracts against isolated harness, pipeline and service state."""
import json
from unittest.mock import Mock

import pytest

from hierarchy_fixture import load_server


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('SANTAWORK_HOME', raising=False)
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(tmp_path / '.pi/agent'))
    return load_server(tmp_path)


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj))


def get(server, path):
    handler = Mock(path=path)
    server.SantaDashboardHandler._get(handler)
    code, body = handler._json.call_args.args
    assert code == 200
    return body


@pytest.mark.parametrize('harness', ['codex', 'zcode'])
def test_rollout(harness, tmp_path, server, monkeypatch):
    import agent_watcher
    from v2 import serve_v2 as v2
    codex, zcode = tmp_path / 'codex', tmp_path / 'zcode'
    for module in (server, v2):
        monkeypatch.setattr(module, 'CODEX_SESSIONS_DIR', codex)
        monkeypatch.setattr(module, 'ZCODE_ROLLOUT_DIR', zcode)
    sid = '23adf7fd-686a-43a9-839e-a01e93756669'
    if harness == 'codex':
        path = codex / '2026/11/12' / f'rollout-2026-11-12T12-00-00-{sid}.jsonl'
        records = [{'type': 'session_meta', 'payload': {'id': sid}},
                   {'type': 'turn_context', 'payload': {'model': 'test-model', 'effort': 'high'}}]
        for role, text in [('developer', 'system'), ('user', '<environment_context>'),
                           ('user', '# AGENTS.md instructions'), ('user', 'Implement history')]:
            records.append({'type': 'response_item', 'payload': {'role': role, 'type': 'message',
                            'content': [{'type': 'input_text', 'text': text}]}})
        records.extend({'type': 'response_item', 'payload': p} for p in [
            {'type': 'reasoning', 'summary': [{'type': 'summary_text', 'text': 'Plan'}]},
            {'type': 'function_call', 'name': 'lookup', 'arguments': '{"id":1}'},
            {'type': 'custom_tool_call', 'name': 'patch', 'input': 'update'},
            {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Done'}]}])
        records.append({'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': 'Done'}})
        expected = ['user', 'thinking', 'tool_use', 'tool_use', 'text']
    else:
        sid = 'sess_' + sid
        path = zcode / f'model-io-{sid}.jsonl'
        msgs = [{'role': 'system', 'content': 'system'},
                {'role': 'user', 'content': '<system-reminder> SessionStart hook context </system-reminder>'},
                {'role': 'user', 'content': 'Implement history'}]
        records = [{'type': 'model_io', 'startedAt': 100, 'completedAt': 101, 'model': {'modelId': 'test-model'},
                    'request': {'messages': msgs}, 'response': {'reasoningText': 'Plan', 'text': 'Initial',
                    'toolCalls': [{'name': 'lookup', 'arguments': {'id': 1}}]}},
                   {'type': 'model_io', 'completedAt': 102, 'request': {'messages': msgs}, 'response': {'text': 'Continued'}},
                   {'type': 'model_io', 'completedAt': 103, 'request': {'messages': msgs + [
                    {'role': 'assistant', 'content': 'x' * 550000},
                    {'role': 'user', 'content': '<system-reminder> <total_tokens>15000000</total_tokens> </system-reminder>'},
                    {'role': 'user', 'content': 'Implement history again'}]},
                    'response': {'text': 'Done', 'modelId': 'test-model'}}]
        expected = ['user', 'thinking', 'tool_use', 'text', 'text', 'user', 'text']
    path.parent.mkdir(parents=True)
    path.write_text('\n'.join(map(json.dumps, records)) + '\n')
    assert server._find_transcript(sid) == path
    assert server.session_harness(sid) == harness
    assert server.transcript_title(sid) == 'Implement history'
    for last in (True, False):
        assert server._model_from_file(path, last) == 'test-model'
    recap = agent_watcher.Watcher._transcript_recap(str(path))
    assert 'Implement history' in recap and 'Done' in recap
    code, log = v2.agent_log_response({'session_id': [sid]}, tmp_path)
    assert code == 200 and log['model'] == 'test-model' and log['source'] == path.name
    entries = log['entries']
    assert [e['kind'] for e in entries] == expected
    assert entries[0]['text'] == 'Implement history' and entries[-1]['text'] == 'Done'
    assert entries[1]['text'] == 'Plan' and entries[2]['tool'] == 'lookup'
    if harness == 'codex':
        assert entries[3]['value'] == 'update'
        assert v2.agent_log_response({'session_id': [sid], 'limit': ['1']}, tmp_path)[1]['model'] == 'test-model'
    if harness == 'zcode':
        assert [e['ts'] for e in entries] == [101] * 4 + [102, 103, 103]
        assert v2.agent_log_response({'session_id': [sid], 'since': ['102']}, tmp_path)[1]['entries'] == entries[-2:]


def test_maki_agent_log(tmp_path, server, monkeypatch):
    from v2 import serve_v2 as v2
    sid = '0f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a'
    S = 1797242070
    MS = S * 1000
    path = tmp_path / '.santawork/chat/maki-state/maki/sessions' / f'{v2._uuid_to_base58(sid)}.jsonl'
    records = [{'t': 'header', 'v': 3, 'id': sid, 'model': '9router/cx/gpt-6.1-terra[1m]', 'created_at': 100},
               {'t': 'msg', 'd': {'role': 'user', 'content': [{'type': 'text', 'text': 'Do it'}], 'created_at': MS + 1000}},
               {'t': 'msg', 'd': {'role': 'assistant', 'created_at': MS + 2000, 'content': [
                   {'type': 'thinking', 'thinking': 'Plan'},
                   {'type': 'tool_use', 'name': 'bash', 'input': {'cmd': 'ls'}}]}},
               {'t': 'msg', 'd': {'role': 'user', 'created_at': MS + 3000,
                                  'content': [{'type': 'tool_result', 'tool_use_id': 'x', 'content': 'ok'}]}},
               {'t': 'msg', 'd': {'role': 'assistant', 'content': 'Done', 'created_at': MS + 4000}},
               {'t': 'meta', 'title': 'Maki', 'updated_at': 105}]
    write_json(path, {})
    path.write_text('\n'.join(map(json.dumps, records)) + '\n')
    code, log = v2.agent_log_response({'session_id': [sid]}, tmp_path)
    assert code == 200 and log['model'] == 'cx/gpt-6.1-terra[1m]' and log['source'] == path.name
    assert [(e['kind'], e['ts']) for e in log['entries']] == [
        ('user', S + 1), ('thinking', S + 2), ('tool_use', S + 2), ('text', S + 4)]
    assert log['entries'][0]['text'] == 'Do it' and log['entries'][2]['tool'] == 'bash'
    assert v2.agent_log_response({'session_id': [sid], 'limit': ['1']}, tmp_path)[1]['model'] == 'cx/gpt-6.1-terra[1m]'
    assert [e['kind'] for e in v2.agent_log_response({'session_id': [sid], 'since': [str(S + 2)]}, tmp_path)[1]['entries']] == ['text']
    monkeypatch.setattr(v2, 'MAKI_SESSIONS_DIR', tmp_path / 'elsewhere')
    assert v2.agent_log_response({'session_id': [sid]}, tmp_path)[1]['available'] is False


def test_pipeline_history(server, tmp_path, monkeypatch):
    root = tmp_path / 'history'
    monkeypatch.setattr(server, 'PIPELINES_DIR', root)
    repo = tmp_path / 'repo'
    task = {'id': 'build', 'title': 'Build', 'dependsOn': ['plan'], 'attempts': [{}, {}], 'status': 'completed',
            'selectedModel': 'old', 'actualModel': 'new', 'workerCli': 'pi', 'worktreePath': str(repo),
            'startedAt': '2026-05-01T10:00:00Z', 'completedAt': '2026-05-01T10:01:00Z'}
    write_json(root / 'done.json', {'pipelineId': 'done', 'repoRoot': str(repo), 'tasks': [task], 'after': ['before'],
               'resumedFrom': 'other', 'launchHarness': 'codex', 'createdAt': '2026-05-01T10:00:00Z'})
    write_json(repo / '.worktrees/build.summary.json', {'headSha': 'abc', 'hasUncommittedChanges': False,
                                                       'finalAnswer': 'x' * 500})
    write_json(root / 'done.logs/build.log', {})
    for pid, statuses, year in [('bad', ['failed', 'skipped'], 2024), ('active', ['running', 'pending'], 2025)]:
        write_json(root / (pid + '.json'), {'updatedAt': f'{year}-11-01T00:00:00Z',
                   'tasks': [{'id': str(i), 'status': st} for i, st in enumerate(statuses)]})
    path = '/api/swarm/pipelines'
    pipelines = get(server, path)['pipelines']
    assert [p['status'] for p in pipelines] == ['completed', 'running', 'failed']
    assert pipelines[1]['counts']['total'] == 2 and pipelines[2]['counts']['skipped'] == 1
    p = pipelines[0]
    assert p['after'] == ['before'] and p['resumedFrom'] == 'other' and p['launch_harness'] == 'codex'
    t = p['tasks'][0]
    assert t['depends_on'] == ['plan'] and t['duration_ms'] == 60000 and t['model'] == 'new'
    assert t['attempt_count'] == 2 and t['relay_count'] == 1 and t['cli'] == 'pi'
    assert t['worktreeExists'] and t['logExists'] and t['headSha'] == 'abc' and not t['hasUncommittedChanges']
    assert t['finalAnswerPreview'] == 'x' * 280
    for query, ids in [('status=failed', ['bad']), ('q=Bui', ['done']), ('limit=0', ['done']), ('q=missing', [])]:
        assert [p['id'] for p in get(server, path + '?' + query)['pipelines']] == ids
    snapshot = {'projects': [{'bosses': [{'children': [dict(task, kind='swarm')]}], 'orphans': [{'kind': 'swarm'}]}]}
    monkeypatch.setattr(server, 'hierarchy_snapshot', lambda: snapshot)
    project = get(server, '/api/hierarchy')['projects'][0]
    assert project['bosses'][0]['children'][0]['depends_on'] == ['plan'] and project['orphans'][0]['depends_on'] == []


@pytest.fixture
def history(server, tmp_path, monkeypatch):
    root = tmp_path / '.santawork/pipelines'
    monkeypatch.setattr(server, 'PIPELINES_DIR', root)
    for pid, status, day in [('a', 'failed', 1), ('b', 'completed', 2), ('c', 'cancelled', 2),
                             ('other', 'running', 3)]:
        write_json(root / (pid + '.json'), {'createdAt': f'2026-05-0{day}T20:00:00Z',
                   'tasks': [{'id': 'build', 'title': 'Group' if pid != 'other' else '', 'status': status}]})
    for suffix in ('cancel', 'relay'):
        write_json(root / f'a.{suffix}.json', {'tasks': []})
    return lambda query: get(server, '/api/swarm/pipelines?' + query)


def test_pipeline_calendar(history):
    body = history('q=GROUP&status=failed&date=latest&tz_offset=0')
    assert body['total_all'] == 4 and body['running_count'] == 1
    assert body['days'] == [
        dict(date='2026-05-02', total=2, running=0, completed=1, failed=0, cancelled=1, matching=0),
        dict(date='2026-05-01', total=1, running=0, completed=0, failed=1, cancelled=0, matching=1)]
    assert body['status_counts'] == dict(all=1, running=0, completed=0, failed=1, cancelled=0)
    assert body['date'] == '2026-05-01' and [p['id'] for p in body['pipelines']] == ['a']
    assert history('q=group&status=running&date=latest&tz_offset=0')['date'] == '2026-05-02'
    assert history('q=missing&date=latest')['date'] is None
    for param in ('date', 'day'):
        assert [p['id'] for p in history(param + '=2026-05-02&tz_offset=0')['pipelines']] == ['c', 'b']
    for query in ('date=all', 'date=&day=2026-05-01'):
        body = history(query)
        assert body['date'] is None and len(body['pipelines']) == 4
        assert all(d['matching'] == d['total'] for d in body['days'])
    assert [p['id'] for p in history('status=cancelled')['pipelines']] == ['c']


def test_pipeline_calendar_30_days_across_months(server, tmp_path, monkeypatch):
    from datetime import date, timedelta
    root = tmp_path / '.santawork/pipelines'
    monkeypatch.setattr(server, 'PIPELINES_DIR', root)
    start = date(2026, 11, 7)
    expected_dates = [(start + timedelta(days=i)).isoformat() for i in range(30)]
    for day in expected_dates:
        write_json(root / f'pipe_{day}.json', {
            'pipelineId': f'pipe_{day}', 'name': f'Run {day}', 'createdAt': f'{day}T12:00:00Z',
            'tasks': [{'id': 't1', 'status': 'completed'}],
        })
    body = get(server, '/api/swarm/pipelines?date=latest&tz_offset=0')
    assert body['total_all'] == 30
    assert body['date'] == '2026-12-06'
    assert [d['date'] for d in body['days']] == list(reversed(expected_dates))
    older = get(server, '/api/swarm/pipelines?date=2026-11-07&tz_offset=0')
    assert [p['id'] for p in older['pipelines']] == ['pipe_2026-11-07']
    assert len(older['days']) == 30


def test_pipeline_timezone_and_logs(history, server):
    root = server.PIPELINES_DIR
    write_json(root.parent / 'runs/a/build.log', {})
    stamp = 1777665600  # 2026-05-01T20:00:00Z
    write_json(root / 'ms.json', {'updated_at': stamp * 1000, 'tasks': []})
    for offset, day in [(0, '2026-05-01'), (420, '2026-05-02')]:
        rows = history(f'date={day}&tz_offset={offset}')['pipelines']
        assert [(p['id'], p['timestamp'], p['day']) for p in rows] == [('ms', stamp, day), ('a', stamp, day)]
        assert rows[1]['tasks'][0]['logExists']


def test_pipeline_paging_and_cache(history, server, monkeypatch):
    read = Mock(wraps=server._read_json)
    harness = Mock(wraps=server._history_harness)
    task = Mock(wraps=server._history_task)
    for name, spy in [('_read_json', read), ('_history_harness', harness), ('_history_task', task)]:
        monkeypatch.setattr(server, name, spy)
    for page, ids in [(1, ['other', 'c']), (2, ['b', 'a']), (3, [])]:
        result = history(f'page={page}&limit=2')
        assert result['pagination'] == dict(page=page, limit=2, total=4, total_pages=2,
                                            has_prev=page > 1, has_next=page < 2)
        assert [p['id'] for p in result['pipelines']] == ids
        assert harness.call_count == task.call_count == len(ids)
        harness.reset_mock()
        task.reset_mock()
        assert read.call_count == 4
    (server.PIPELINES_DIR / 'b.json').unlink()
    write_json(server.PIPELINES_DIR / 'a.json', {'name': 'changed', 'tasks': []})
    result = history('q=changed')
    assert result['total_all'] == 3 and result['pipelines'][0]['id'] == 'a'
    assert read.call_count == 5


@pytest.mark.parametrize('key,value', [('limit', 'abc'), ('page', '0'), ('page', 'abc'), ('status', 'other'),
                                       ('date', '2026-02-30'), ('date', '2026-5-01'), ('tz_offset', 'abc'),
                                       ('tz_offset', '-721'), ('tz_offset', '841')])
def test_pipeline_invalid_query(server, key, value):
    handler = Mock(path=f'/api/swarm/pipelines?{key}={value}')
    server.SantaDashboardHandler._get(handler)
    handler._json.assert_called_once_with(400, {'status': 'error', 'message': 'invalid ' + key})


def test_purge(server, monkeypatch):
    import svc_codeindex as ci
    url = '/api/svc/codeindex/purge_stale'
    dispatch = lambda body: server.svc_dispatch('POST', url, body)
    rpc = Mock(return_value={'projects': [{'stale': {'x': 2, 'y': 3}, 'deleted_points': 4}]})
    monkeypatch.setattr(ci, 'svc_json', rpc)
    monkeypatch.setattr(ci, 'read_token', lambda path: '')
    assert dispatch({})[0] == 200
    rpc.assert_called_with(ci.CODE_INDEX_URL + '/api/v1/admin/purge_stale', {'dry_run': True}, token='', timeout=120)
    rpc.reset_mock()
    monkeypatch.setattr(ci, 'read_token', lambda path: 'secret')
    monkeypatch.setattr(ci, '_cache', {'sentinel': 1})
    epoch = ci._cache_epoch
    for body in [{'worktree_id': '/', 'project_id': 'ok'}, {'project_id': '../bad'}, {'dry_run': 'false'}]:
        assert dispatch(body)[0] == 400
    assert not rpc.called
    for body, expected in [({}, {}), ({'project_id': 'p'}, {'project': 'p::main'}),
                           ({'project_id': 'p', 'worktree_id': 'wt', 'dry_run': False}, {'project': 'p::wt'})]:
        code, result = dispatch(body)
        assert code == 200 and result['total_stale_points'] == 5 and result['total_deleted_points'] == 4
        assert ('sentinel' in ci._cache) == result['dry_run']
        rpc.assert_called_with(ci.CODE_INDEX_URL + '/api/v1/admin/purge_stale',
                               dict(expected, dry_run=body.get('dry_run', True)), token='secret', timeout=120)
    assert ci._cache_epoch == epoch + 1


def test_skills(server, tmp_path, monkeypatch):
    import svc_skills as skills
    monkeypatch.setenv('SANTAWORK_SCAN_HARNESS_SKILLS', '1')
    skills._reset_caches()
    root = tmp_path / '.zcode/skills/example'
    root.mkdir(parents=True)
    (root / 'SKILL.md').write_text('x' * 40000)
    write_json(root / 'helpers/tool.json', {})
    (root / '.hidden').touch()
    (root / 'link').symlink_to(root / '.hidden')
    monkeypatch.setattr(skills, '_inventory', lambda: ({'skills': [], 'client_id': 'local', 'generation': 1}, 0))
    monkeypatch.setattr(skills, '_fleet', lambda: ({}, 0))
    path = '/api/svc/skills/'
    roots = {r['root']: r for r in get(server, path + 'overview')['local']['roots_summary']}
    assert {'claude', 'antigravity', 'codex', 'pi', 'zcode', 'own', 'learned'} <= roots.keys()
    assert roots['zcode']['exists'] and roots['zcode']['skills_count'] == roots['zcode']['local_only_count'] == 1
    monkeypatch.setattr(skills, '_inventory', Mock(side_effect=skills.ServiceError(503, 'offline')))
    detail = get(server, path + 'detail?id=example')
    assert detail['local_found'] and detail['truncated'] and detail['content'] == 'x' * 32768
    assert detail['root'] == 'zcode' and detail['companions'] == ['helpers/tool.json']
    assert not get(server, path + 'detail?id=missing')['local_found']
    for sid in ('', '../bad', 'bad/path', '\x00'):
        assert server.svc_dispatch('GET', path + 'detail', {'id': [sid]})[0] == 400
    skills._reset_caches()


def test_attestation(server, monkeypatch):
    import svc_knowledge as knowledge
    items = [{'attestation': 'human_typed'}, {'attestation': {'kind': 'hook_attested'}},
             {'attestation': '{"kind":"hook_attested"}', 'actor_kind_claimed': 'human',
              'actor_kind_effective': 'worker', 'run_id': 'r', 'project': 'p'}, {'unknown': 'preserved'}]
    monkeypatch.setattr(knowledge, '_gw', lambda path: {'items': items} if 'queue?' in path else {})
    rows = get(server, '/api/svc/knowledge/overview?refresh=1')['queue']
    assert [r['attestation_summary']['kind'] for r in rows] == ['human_typed', 'hook_attested', 'hook_attested', 'unattested']
    assert rows[2]['attestation_summary'] == {'kind': 'hook_attested', 'downgraded': True, 'actor_effective': 'worker',
                                               'actor_claimed': 'human', 'run_id': 'r', 'project': 'p'}
    assert rows[3]['unknown'] == 'preserved' and not rows[3]['attestation_summary']['downgraded']
