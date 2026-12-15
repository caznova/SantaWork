"""Tests for dashboard/svc_chat.py backend."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from unittest import mock

import pytest

# Ensure dashboard is importable
DASHBOARD_DIR = Path(__file__).resolve().parents[1] / "dashboard"
if str(DASHBOARD_DIR) not in sys.path:
    sys.path.insert(0, str(DASHBOARD_DIR))

import svc_chat


@pytest.fixture(autouse=True)
def setup_test_env(tmp_path, monkeypatch):
    """Isolate environment and state for every test."""
    test_home = tmp_path / "home"
    claude_projects = test_home / ".claude" / "projects"
    projects_dir = test_home / "projects"
    state_dir = test_home / ".santaclaude" / "chat"
    plans_dir = test_home / "work" / "demoapp-work" / "plans"
    record_dir = tmp_path / "records"

    claude_projects.mkdir(parents=True, exist_ok=True)
    projects_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    plans_dir.mkdir(parents=True, exist_ok=True)
    record_dir.mkdir(parents=True, exist_ok=True)

    fake_bin = tmp_path / "fake_claude.py"
    fake_code = f"""#!{sys.executable}
import sys, os, json, time

record_dir = os.environ.get("FAKE_RECORD_DIR")
if record_dir:
    with open(os.path.join(record_dir, "argv.json"), "w") as f:
        json.dump(sys.argv, f)
    with open(os.path.join(record_dir, "argvs.jsonl"), "a") as f:
        f.write(json.dumps({{"pid": os.getpid(), "argv": sys.argv}}) + "\\n")
    with open(os.path.join(record_dir, "cwd.txt"), "w") as f:
        f.write(os.getcwd())
    with open(os.path.join(record_dir, "env.json"), "w") as f:
        json.dump(dict(os.environ), f)

session_id = None
for i, arg in enumerate(sys.argv):
    if arg in ("--session-id", "--resume") and i + 1 < len(sys.argv):
        session_id = sys.argv[i + 1]
        break

if session_id:
    sys.stdout.write(json.dumps({{"type": "system", "subtype": "init", "session_id": session_id}}) + "\\n")
    sys.stdout.flush()

stdin_lines = []
turn_idx = 0

while True:
    if record_dir and os.path.exists(os.path.join(record_dir, f"hold_read_{{turn_idx + 1}}")):
        deadline = time.time() + 5.0
        while time.time() < deadline and os.path.exists(os.path.join(record_dir, f"hold_read_{{turn_idx + 1}}")):
            time.sleep(0.01)

    line = sys.stdin.readline()
    if not line:
        break

    turn_idx += 1
    stdin_lines.append(line)
    if record_dir:
        with open(os.path.join(record_dir, "stdin.txt"), "w") as f:
            f.write("".join(stdin_lines))
        with open(os.path.join(record_dir, "stdin_lines.json"), "w") as f:
            json.dump(stdin_lines, f)
        # every stdin line of every process, in order (stdin_lines.json is per process)
        with open(os.path.join(record_dir, "inputs.jsonl"), "a") as f:
            f.write(json.dumps({{"pid": os.getpid(), "line": line}}) + "\\n")

    if "__EXIT_CODE_3__" in line:
        sys.stderr.write("Fatal error: simulated failure in fake claude\\n")
        sys.stderr.flush()
        sys.exit(3)

    if "__SLEEP_10__" in line:
        time.sleep(10)
        sys.exit(0)

    if "__LIVE_TEST__" in line:
        def send(ev):
            sys.stdout.write(json.dumps(ev) + "\\n")
            sys.stdout.flush()

        send({{"type": "stream_event", "parent_tool_use_id": None, "event": {{"type": "message_start"}}}})
        send({{"type": "stream_event", "parent_tool_use_id": None, "event": {{"type": "content_block_start", "index": 0, "content_block": {{"type": "thinking", "thinking": "Let "}}}}}})
        send({{"type": "stream_event", "parent_tool_use_id": None, "event": {{"type": "content_block_delta", "index": 0, "delta": {{"type": "thinking_delta", "thinking": "me think"}}}}}})
        send({{"type": "stream_event", "parent_tool_use_id": None, "event": {{"type": "content_block_start", "index": 1, "content_block": {{"type": "text", "text": "Hello "}}}}}})
        send({{"type": "stream_event", "parent_tool_use_id": None, "event": {{"type": "content_block_delta", "index": 1, "delta": {{"type": "text_delta", "text": "world"}}}}}})
        send({{"type": "stream_event", "parent_tool_use_id": None, "event": {{"type": "content_block_start", "index": 2, "content_block": {{"type": "tool_use", "name": "Bash"}}}}}})
        send({{"type": "stream_event", "parent_tool_use_id": None, "event": {{"type": "content_block_delta", "index": 2, "delta": {{"type": "input_json_delta", "partial_json": '{{"cmd":"ls"}}'}}}}}})
        time.sleep(0.4)

        send({{"type": "stream_event", "parent_tool_use_id": "sub-123", "event": {{"type": "content_block_start", "index": 0, "content_block": {{"type": "text", "text": "sub text"}}}}}})
        time.sleep(0.1)

        send({{"type": "assistant", "parent_tool_use_id": None, "message": {{}}}})
        time.sleep(0.1)
        sys.exit(0)

    try:
        parsed = json.loads(line)
        msg_obj = parsed.get("message", {{"role": "user", "content": line}})
        user_content = msg_obj.get("content", line)
    except Exception:
        msg_obj = {{"role": "user", "content": line}}
        user_content = line

    if "--replay-user-messages" in sys.argv:
        sys.stdout.write(json.dumps({{
            "type": "user",
            "message": msg_obj,
            "session_id": session_id,
            "parent_tool_use_id": None,
            "uuid": f"u-{{turn_idx}}",
            "timestamp": "2026-10-05T12:00:00.000Z",
            "isReplay": True,
        }}) + "\\n")
        sys.stdout.flush()

    if record_dir:
        with open(os.path.join(record_dir, f"replayed_{{turn_idx}}"), "w") as f:
            f.write("1")

    if "__MID_TURN_STEER__" in line:
        # CLI 2.1.301: queued attachment, replay at tool boundary, ONE result.
        steer_line = sys.stdin.readline()
        stdin_lines.append(steer_line)
        with open(os.path.join(record_dir, "stdin_lines.json"), "w") as f:
            json.dump(stdin_lines, f)
        steer_msg = json.loads(steer_line)["message"]
        proj_dir = os.path.join(os.environ["TEST_CLAUDE_PROJECTS"], "test_proj")
        os.makedirs(proj_dir, exist_ok=True)
        with open(os.path.join(proj_dir, f"{{session_id}}.jsonl"), "a") as f:
            f.write(json.dumps({{
                "type": "attachment", "uuid": "attachment-2", "isSidechain": False,
                "sessionId": session_id, "timestamp": "2026-10-29T04:25:15.118Z",
                "attachment": {{"type": "queued_command", "prompt": steer_msg["content"],
                               "source_uuid": "u-2", "delivery_id": "delivery-2", "commandMode": "prompt"}},
                "renderedRole": "system",
            }}) + "\\n")
        with open(os.path.join(record_dir, "queued_2"), "w") as f:
            f.write("1")
        deadline = time.time() + 5.0
        while time.time() < deadline and os.path.exists(os.path.join(record_dir, "hold_ack")):
            time.sleep(0.01)
        sys.stdout.write(json.dumps({{
            "type": "user", "message": steer_msg, "session_id": session_id,
            "parent_tool_use_id": None, "uuid": "u-2",
            "timestamp": "2026-10-29T04:25:15.118Z", "isReplay": True,
        }}) + "\\n")
        sys.stdout.flush()
        with open(os.path.join(proj_dir, f"{{session_id}}.jsonl"), "a") as f:
            f.write(json.dumps({{"type": "queue-operation", "operation": "remove",
                                "commandUuid": "u-2", "reason": "absorbed_mid_turn"}}) + "\\n")

    if "__EMIT_TOOL_RESULT_BEFORE_RESULT__" in line:
        sys.stdout.write(json.dumps({{
            "type": "user",
            "message": {{"role": "user", "content": [{{"type": "tool_result", "tool_use_id": "call_1", "content": "ok", "is_error": False}}]}},
            "parent_tool_use_id": None,
            "session_id": session_id,
            "uuid": f"tr-{{turn_idx}}",
            "timestamp": "2026-10-05T12:00:00.500Z",
            "tool_use_result": {{"stdout": "", "stderr": "", "interrupted": False}},
        }}) + "\\n")
        sys.stdout.flush()

    if "__HOLD_BEFORE_RESULT__" in line and record_dir:
        deadline = time.time() + 5.0
        while time.time() < deadline and os.path.exists(os.path.join(record_dir, "hold_result")):
            time.sleep(0.01)

    if session_id:
        claude_projects = os.environ.get("TEST_CLAUDE_PROJECTS")
        if claude_projects:
            proj_dir = os.path.join(claude_projects, "test_proj")
            os.makedirs(proj_dir, exist_ok=True)
            t_path = os.path.join(proj_dir, f"{{session_id}}.jsonl")
            if isinstance(user_content, list):
                plain_text = "\\n".join(b.get("text", "") for b in user_content if isinstance(b, dict) and b.get("type") == "text")
            else:
                plain_text = str(user_content)
            user_line = {{
                "type": "user",
                "uuid": f"u-{{turn_idx}}",
                "timestamp": "2026-10-05T12:00:00.000Z",
                "sessionId": session_id,
                "cwd": os.getcwd(),
                "isSidechain": False,
                "message": {{"content": user_content}},
            }}
            asst_line = {{
                "type": "assistant",
                "uuid": f"a-{{turn_idx}}",
                "timestamp": "2026-10-05T12:00:01.000Z",
                "sessionId": session_id,
                "cwd": os.getcwd(),
                "isSidechain": False,
                "message": {{"content": [{{"type": "text", "text": "Answer for " + plain_text}}]}},
            }}
            with open(t_path, "a") as f:
                f.write(json.dumps(user_line) + "\\n")
                f.write(json.dumps(asst_line) + "\\n")

        sys.stdout.write(json.dumps({{"type": "result", "is_error": False, "duration_ms": 50, "num_turns": turn_idx, "total_cost_usd": 0.001}}) + "\\n")
        sys.stdout.flush()

    if "__EXIT_GATE__" in line and record_dir:
        # The real CLI needs ~0.6 s from `result` to its exit: hold that window open while hold_exit exists.
        with open(os.path.join(record_dir, "at_exit_gate"), "w") as f:
            f.write(str(os.getpid()))
        deadline = time.time() + 10.0
        while time.time() < deadline and os.path.exists(os.path.join(record_dir, "hold_exit")):
            time.sleep(0.01)
"""
    fake_bin.write_text(fake_code, encoding="utf-8")
    st = fake_bin.stat()
    fake_bin.chmod(st.st_mode | stat.S_IEXEC)

    monkeypatch.setenv("HOME", str(test_home))
    monkeypatch.delenv("SANTACLAUDE_PLANS_DIR", raising=False)
    config = tmp_path / "santaclaude.json"
    config.write_text(json.dumps({"engine_policy": {"default_cli": "claude"}}))
    monkeypatch.setattr(svc_chat, "CONFIG_PATH", config)
    monkeypatch.setattr(svc_chat, "CHAT_HIDDEN_MODELS_PATH", tmp_path / "hidden.json")
    monkeypatch.setattr(svc_chat, "PI_SESSIONS", tmp_path / "pi_sessions")
    monkeypatch.setattr(svc_chat, "PI_AGENT_DIR", tmp_path / "pi_agent")
    monkeypatch.setattr(svc_chat, "PI_BIN", None)
    monkeypatch.setattr(svc_chat, "MAKI_BIN", None)
    monkeypatch.setattr(svc_chat, "MAKI_PROMPT_ENRICH", False, raising=False)
    monkeypatch.setattr(svc_chat, "CLAUDE_PROJECTS", claude_projects)
    monkeypatch.setattr(svc_chat, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(svc_chat, "STATE_DIR", state_dir)
    monkeypatch.setattr(svc_chat, "CLAUDE_BIN", str(fake_bin))
    monkeypatch.setattr(svc_chat, "BOSS_MODE", True)
    monkeypatch.setenv("FAKE_RECORD_DIR", str(record_dir))
    monkeypatch.setenv("TEST_CLAUDE_PROJECTS", str(claude_projects))

    svc_chat._reset_memory_state()
    svc_chat._reset_models_cache()

    yield {
        "home": test_home,
        "claude_projects": claude_projects,
        "projects_dir": projects_dir,
        "state_dir": state_dir,
        "plans_dir": plans_dir,
        "record_dir": record_dir,
        "fake_bin": fake_bin,
    }

    svc_chat._reset_memory_state()
    svc_chat._reset_models_cache()


@pytest.fixture
def fake_pi(setup_test_env, monkeypatch, tmp_path):
    exe = tmp_path / 'pi'
    exe.write_text(f'#!{sys.executable}\n' + r'''
import json, sys, os
from pathlib import Path
record = Path(os.environ['FAKE_RECORD_DIR'])
args = sys.argv[1:]
(record / 'pi-argv').write_text(json.dumps(args))
(record / 'pi-env.json').write_text(json.dumps({k: os.environ.get(k) for k in ('SANTA_DASHBOARD_CHAT', 'SANTA_NO_SPAWN_DAEMONS')}))
sid = args[args.index('--session-id') + 1]
folder = Path(args[args.index('--session-dir') + 1]); folder.mkdir(parents=True, exist_ok=True)
def emit(kind, **fields):
    print(json.dumps(dict(type=kind, **fields)), flush=True)
def entry(kind, **fields):
    with (folder / ('date_' + sid + '.jsonl')).open('a') as file:
        print(json.dumps(dict(type=kind, **fields)), file=file)
def message(role, content, **fields):
    msg = dict(role=role, content=content, **fields)
    entry('message', message=msg, id=role, timestamp='now')
    emit('message_start', message=msg)
    emit('message_end', message=msg)
call = dict(type='toolCall', id='tool1', name='read', arguments={'path':'note'})
for line in sys.stdin:
    req = json.loads(line)
    with (record / 'pi-stdin').open('a') as file:
        print(line.strip(), file=file)
    kind = req['type']
    if kind == 'prompt':
        prompt = req['message']
        if prompt in ('handled', 'fail'):
            emit('response', command='prompt', success=prompt=='handled', error='bad prompt', data={'disposition':'handled'})
            continue
        message('user', [dict(type='text', text=prompt), *req.get('images', [])])
        if not prompt.startswith('interactive'):
            emit('agent_settled'); continue
        entry('custom_message', content='hidden'); message('system', 'hidden')
        emit('message_start', message={'role':'assistant'})
        for idx, block, text in [(1, 'text', 'hello'), (0, 'thinking', 'hmm'), (2, 'toolcall', '{')]:
            for phase in ('start', 'delta', 'end'):
                emit('message_update', assistantMessageEvent=dict(type=block+'_'+phase, contentIndex=idx, delta=text, toolCall=call))
        emit('extension_ui_request', method='confirm', id='confirm')
    elif kind == 'extension_ui_response' and req['id']=='confirm':
        emit('extension_ui_request', method='select', id='select')
    elif kind == 'steer':
        message('user', req['message']); message('assistant', [call], stopReason='stop', usage={'cost':{'total':0.25}})
        message('toolResult', [dict(type='text',text='done')], toolCallId='tool1', isError=True)
        emit('agent_settled')
    elif kind == 'abort':
        break
    elif kind == 'get_state':
        emit('response', command=kind, id=req['id'], success=True, data={'isStreaming':False, 'pendingMessageCount':0})
''')
    exe.chmod(0o755)
    monkeypatch.setattr(svc_chat, 'PI_BIN', str(exe))
    svc_chat.CONFIG_PATH.write_text('{"engine_policy":{"default_cli":"pi"}}')
    return setup_test_env['record_dir']


def test_pi_rpc_interactive(fake_pi, setup_test_env):
    cwd = str(setup_test_env['projects_dir'])
    svc_chat.PI_AGENT_DIR.mkdir()
    (svc_chat.PI_AGENT_DIR / 'models.json').write_text('{"providers":{"9router":{}}}')
    status, res = svc_chat.handle_post_send(dict(cwd=cwd, prompt='interactive', model='cc/test', effort='high', attachments=[_attachment()]))
    assert status == 200 and res['cli'] == 'pi'
    sid = res['session_id']; query = {'session_id': [sid]}
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            path = fake_pi / 'pi-stdin'
            records = [json.loads(s) for s in path.read_text().splitlines()] if path.exists() else []
            if len(records) >= 3:
                break
            time.sleep(.02)
        assert records[0]['type'] == 'prompt' and records[0]['images'][0]['mimeType'] == 'image/png'
        assert records[1:] == [dict(type='extension_ui_response', id=i, cancelled=True) for i in ('confirm', 'select')]
        argv = json.loads((fake_pi / 'pi-argv').read_text())
        assert argv == ['--mode', 'rpc', '--session-id', sid, '--session-dir', str(svc_chat.PI_SESSIONS / svc_chat._pi_encoded_cwd(cwd)),
                        '--no-mcp', '-e', str(svc_chat.PI_MOD_EXT), '--skill', str(svc_chat.PI_MOD_SKILLS),
                        '--thinking', 'high', '--provider', '9router', '--model', 'cc/test',
                        '--append-system-prompt', svc_chat.boss_policy(False, cwd, harness='pi')]
        assert '--no-context-files' not in argv
        pi_env = json.loads((fake_pi / 'pi-env.json').read_text())
        assert pi_env == {'SANTA_DASHBOARD_CHAT': '1', 'SANTA_NO_SPAWN_DAEMONS': '1'}
        tail = svc_chat.handle_get('tail', query)[1]
        assert tail['inputs_acked'] == 1 and tail['live']['blocks'] == [
            dict(type='thinking', text='hmm'), dict(type='text', text='hello'),
            dict(type='tool_use', name='read', input_json=json.dumps({'path':'note'}))]
        assert svc_chat.handle_post_steer(dict(session_id=sid, prompt='continue'))[1]['steered']
        tail = _wait_idle(sid)
        assert not tail['busy'] and not tail['error'] and tail['inputs_acked'] == 2
        assert json.loads(path.read_text().splitlines()[-1])['type'] == 'steer'
        assert tail['result']['num_turns'] == 1 and tail['result']['total_cost_usd'] == .25
        history = svc_chat.handle_get('history', query)[1]
        assert history['cli'] == svc_chat.handle_get('sessions', {})[1]['sessions'][0]['cli'] == 'pi'
        msgs = history['messages']
        assert msgs == tail['messages'] and [m['uuid'] for m in msgs] == ['user', 'user', 'assistant', 'toolResult']
        assert msgs[0]['blocks'][1]['url'] and msgs[0]['blocks'][1]['media_type'] == 'image/png'
        assert msgs[2]['blocks'] == [dict(type='tool_use', id='tool1', name='read', input={'path':'note'})]
        assert msgs[3]['sender'] == 'user' and not msgs[3]['meta']
        assert msgs[3]['blocks'] == [dict(type='tool_result', text='done', tool_use_id='tool1', is_error=True)]
    finally:
        svc_chat.handle_post_stop({'session_id':sid})
    svc_chat.CONFIG_PATH.write_text('{}')
    assert svc_chat.handle_post_send(dict(session_id=sid, prompt='again'))[1]['cli'] == 'pi'
    assert not _wait_idle(sid)['busy']


def test_pi_stop(fake_pi):
    sid = svc_chat.handle_post_send({'prompt':'interactive'})[1]['session_id']
    deadline = time.monotonic() + 5
    while not svc_chat.handle_get('tail', {'session_id':[sid]})[1]['inputs_acked'] and time.monotonic() < deadline:
        time.sleep(.02)
    assert svc_chat.handle_post_stop({'session_id':sid})[1]['stopped']
    tail = _wait_idle(sid)
    assert not tail['busy'] and not tail['error']
    assert json.loads((fake_pi / 'pi-stdin').read_text().splitlines()[-1]) == {'type':'abort'}


@pytest.mark.parametrize('prompt,error', [('handled', None), ('fail', 'bad prompt')])
def test_pi_no_run_responses(fake_pi, prompt, error):
    sid = svc_chat.handle_post_send({'prompt':prompt})[1]['session_id']
    tail = _wait_idle(sid)
    assert not tail['busy'] and tail['error'] == error
    if prompt == 'handled':
        assert json.loads((fake_pi / 'pi-stdin').read_text().splitlines()[-1]) == dict(type='get_state', id='idle-check')


def test_pi_selection_and_fallback(fake_pi, monkeypatch):
    overview = svc_chat.handle_get('overview', {})[1]
    assert overview['pi_found'] and overview['effective_cli'] == overview['default_cli'] == 'pi'
    pi_sid = svc_chat.handle_post_send({'prompt':'hello'})[1]['session_id']
    assert not _wait_idle(pi_sid)['busy']
    pi_bin = svc_chat.PI_BIN
    monkeypatch.setattr(svc_chat, 'PI_BIN', None)
    overview = svc_chat.handle_get('overview', {})[1]
    assert not overview['pi_found'] and overview['default_cli'] == 'pi' and overview['effective_cli'] == 'claude'
    assert svc_chat.handle_post_send({'prompt':'again', 'session_id':pi_sid}) == (500, {'status':'error', 'message':'the pi binary cannot be found'})
    res = svc_chat.handle_post_send({'prompt':'fallback'})[1]
    assert res['cli'] == 'claude' and not _wait_idle(res['session_id'])['busy']
    registry = svc_chat._load_registry(); del registry[res['session_id']]['cli']; svc_chat._save_registry(registry)
    monkeypatch.setattr(svc_chat, 'PI_BIN', pi_bin)
    assert svc_chat.handle_post_send({'prompt':'again','session_id':res['session_id']})[1]['cli'] == 'claude'
    assert not _wait_idle(res['session_id'])['busy']


def test_1_sessions(setup_test_env):
    """1. sessions: only registry chats are listed; newest updated first; q works; cwd filter works; total."""
    env = setup_test_env
    # Create an unregistered transcript in CLAUDE_PROJECTS
    unreg_dir = env["claude_projects"] / "other_proj"
    unreg_dir.mkdir(parents=True, exist_ok=True)
    (unreg_dir / "unreg-001.jsonl").write_text('{"type":"user","message":{"content":"hi"}}\n')

    # Register 3 chats directly in chats.json
    alpha_dir = env["projects_dir"] / "Alpha"
    beta_dir = env["projects_dir"] / "Beta"
    alpha_dir.mkdir(parents=True, exist_ok=True)
    beta_dir.mkdir(parents=True, exist_ok=True)

    chats = {
        "s1": {
            "session_id": "s1",
            "title": "Build website",
            "cwd": str(alpha_dir),
            "model": "",
            "permission_mode": "bypassPermissions",
            "created": 10.0,
            "updated": 100.0,
        },
        "s2": {
            "session_id": "s2",
            "title": "Fix database bug",
            "cwd": str(beta_dir),
            "model": "claude-3-5-sonnet",
            "permission_mode": "bypassPermissions",
            "created": 20.0,
            "updated": 300.0,
        },
        "s3": {
            "session_id": "s3",
            "title": "Build mobile app",
            "cwd": str(alpha_dir),
            "model": "",
            "permission_mode": "bypassPermissions",
            "created": 30.0,
            "updated": 200.0,
        },
    }
    svc_chat._save_registry(chats)

    # 1. Check all sessions
    code, res = svc_chat.handle_get("sessions", {})
    assert code == 200
    assert res["total"] == 3
    # Newest updated first: s2 (300), s3 (200), s1 (100)
    assert [s["session_id"] for s in res["sessions"]] == ["s2", "s3", "s1"]
    assert res["sessions"][0]["project"] == "Beta"
    assert res["sessions"][1]["project"] == "Alpha"

    # 2. Check q filter (case-insensitive on title + cwd)
    code, res_q = svc_chat.handle_get("sessions", {"q": ["database"]})
    assert code == 200
    assert res_q["total"] == 1
    assert res_q["sessions"][0]["session_id"] == "s2"

    code, res_q2 = svc_chat.handle_get("sessions", {"q": ["alpha"]})
    assert code == 200
    assert res_q2["total"] == 2
    assert {s["session_id"] for s in res_q2["sessions"]} == {"s1", "s3"}

    # 3. Check cwd filter (compare real paths)
    code, res_cwd = svc_chat.handle_get("sessions", {"cwd": [str(alpha_dir)]})
    assert code == 200
    assert res_cwd["total"] == 2
    assert {s["session_id"] for s in res_cwd["sessions"]} == {"s1", "s3"}

    code, res_cwd2 = svc_chat.handle_get("sessions", {"cwd": [str(beta_dir)]})
    assert code == 200
    assert res_cwd2["total"] == 1
    assert res_cwd2["sessions"][0]["session_id"] == "s2"


def test_2_history_normalization(setup_test_env):
    """2. history: normalisation of every block type, truncation, skipping invalid, 404, pending."""
    env = setup_test_env
    # 1. Chat not in registry -> 404 (with valid hex UUID)
    code, res = svc_chat.handle_get("history", {"session_id": ["ffffffff-0000-0000-0000-000000000000"]})
    assert code == 404
    assert res["status"] == "error"

    # Malformed session_id -> 400
    code, res = svc_chat.handle_get("history", {"session_id": ["bad-non-hex!"]})
    assert code == 400
    assert res["status"] == "error"

    # 2. Registered chat without transcript -> 200, pending: True
    sid = "12345678-aaaa-bbbb-cccc-1234567890ab"
    chats = {
        sid: {
            "session_id": sid,
            "title": "Test Chat",
            "cwd": str(env["projects_dir"]),
            "model": "m1",
            "permission_mode": "bypassPermissions",
            "created": 1.0,
            "updated": 1.0,
        }
    }
    svc_chat._save_registry(chats)

    code, res = svc_chat.handle_get("history", {"session_id": [sid]})
    assert code == 200
    assert res["pending"] is True
    assert res["messages"] == []
    assert res["start"] == 0
    assert res["end"] == 0
    assert res["has_more"] is False

    # 3. Create transcript file with every block type & edge cases
    proj_dir = env["claude_projects"] / "proj_norm"
    proj_dir.mkdir(parents=True, exist_ok=True)
    t_file = proj_dir / f"{sid}.jsonl"

    lines = [
        "not a json line\n",
        json.dumps({"type": "system", "text": "system notice"}) + "\n",
        json.dumps({"type": "assistant", "uuid": "sc1", "isSidechain": True, "message": {"content": "hidden"}}) + "\n",
        # string content
        json.dumps({"type": "user", "uuid": "u1", "timestamp": "2026-10-05T12:00:00.000Z", "isSidechain": False, "message": {"content": "Plain text prompt"}}) + "\n",
        # user text starting with "<" -> meta True
        json.dumps({"type": "user", "uuid": "u2", "timestamp": "2026-10-05T12:00:01.000Z", "message": {"content": "<system-reminder>reminder</system-reminder>"}}) + "\n",
        # isMeta True
        json.dumps({"type": "assistant", "uuid": "a1", "timestamp": "2026-10-05T12:00:02.000Z", "isMeta": True, "message": {"content": "Meta message"}}) + "\n",
        # empty text dropped, thinking kept (even empty), normal text kept
        json.dumps({"type": "assistant", "uuid": "a2", "timestamp": "2026-10-05T12:00:03.000Z", "message": {"content": [
            {"type": "text", "text": ""},
            {"type": "thinking", "thinking": "Let me ponder"},
            {"type": "thinking", "thinking": ""},
            {"type": "text", "text": "Valid text block"},
        ]}}) + "\n",
        # tool_use
        json.dumps({"type": "assistant", "uuid": "a3", "timestamp": "2026-10-05T12:00:04.000Z", "message": {"content": [
            {"type": "tool_use", "id": "call-1", "name": "Bash", "input": {"command": "echo hi"}},
        ]}}) + "\n",
        # tool_result with string
        json.dumps({"type": "user", "uuid": "u3", "timestamp": "2026-10-05T12:00:05.000Z", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "call-1", "content": "hi\n", "is_error": False},
        ]}}) + "\n",
        # tool_result with list content and image part -> "[image]"
        json.dumps({"type": "user", "uuid": "u4", "timestamp": "2026-10-05T12:00:06.000Z", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "call-2", "content": [{"type": "text", "text": "Diagram: "}, {"type": "image", "data": "abc"}, {"type": "text", "text": " ok"}], "is_error": True},
        ]}}) + "\n",
        # 30000 char text -> cut to 20000 with truncated: True
        json.dumps({"type": "assistant", "uuid": "a4", "timestamp": "2026-10-05T12:00:07.000Z", "message": {"content": "A" * 30000}}) + "\n",
        # message left with no blocks (only empty text) -> dropped
        json.dumps({"type": "assistant", "uuid": "a5", "timestamp": "2026-10-05T12:00:08.000Z", "message": {"content": [{"type": "text", "text": ""}]}}) + "\n",
    ]
    t_file.write_text("".join(lines), encoding="utf-8")

    code, res = svc_chat.handle_get("history", {"session_id": [sid]})
    assert code == 200
    assert res["pending"] is False
    msgs = res["messages"]
    # We expect exactly 8 valid messages (u1, u2, a1, a2, a3, u3, u4, a4)
    assert len(msgs) == 8

    # u1: string content -> one text block
    assert msgs[0]["uuid"] == "u1"
    assert msgs[0]["sender"] == "user"
    assert msgs[0]["meta"] is False
    assert msgs[0]["blocks"] == [{"type": "text", "text": "Plain text prompt"}]

    # u2: user text starting with '<' -> meta True
    assert msgs[1]["uuid"] == "u2"
    assert msgs[1]["meta"] is True

    # a1: isMeta True -> meta True
    assert msgs[2]["uuid"] == "a1"
    assert msgs[2]["sender"] == "assistant"
    assert msgs[2]["meta"] is True

    # a2: empty text dropped, thinking with text kept, thinking with empty text kept
    assert msgs[3]["uuid"] == "a2"
    assert len(msgs[3]["blocks"]) == 3
    assert msgs[3]["blocks"][0] == {"type": "thinking", "text": "Let me ponder"}
    assert msgs[3]["blocks"][1] == {"type": "thinking", "text": ""}
    assert msgs[3]["blocks"][2] == {"type": "text", "text": "Valid text block"}

    # a3: tool_use
    assert msgs[4]["uuid"] == "a3"
    assert msgs[4]["blocks"][0] == {
        "type": "tool_use",
        "id": "call-1",
        "name": "Bash",
        "input": {"command": "echo hi"},
    }

    # u3: tool_result with string
    assert msgs[5]["uuid"] == "u3"
    assert msgs[5]["blocks"][0] == {
        "type": "tool_result",
        "tool_use_id": "call-1",
        "text": "hi\n",
        "is_error": False,
    }

    # u4: tool_result with image part -> "[image]"
    assert msgs[6]["uuid"] == "u4"
    assert msgs[6]["blocks"][0] == {
        "type": "tool_result",
        "tool_use_id": "call-2",
        "text": "Diagram: [image] ok",
        "is_error": True,
    }

    # a4: 30000 char truncated to 20000
    assert msgs[7]["uuid"] == "a4"
    assert len(msgs[7]["blocks"][0]["text"]) == 20000
    assert msgs[7]["blocks"][0]["truncated"] is True


def test_3_history_paging(setup_test_env):
    """3. history paging: 200 messages, limit 50 -> the last 50 in order, has_more true; before=start; walking back."""
    env = setup_test_env
    sid = "33333333-1111-2222-3333-444455556666"
    chats = {
        sid: {
            "session_id": sid,
            "title": "Paging Chat",
            "cwd": str(env["projects_dir"]),
            "model": "",
            "permission_mode": "bypassPermissions",
            "created": 1.0,
            "updated": 1.0,
        }
    }
    svc_chat._save_registry(chats)

    proj_dir = env["claude_projects"] / "proj_paging"
    proj_dir.mkdir(parents=True, exist_ok=True)
    t_file = proj_dir / f"{sid}.jsonl"

    lines = []
    for i in range(1, 201):
        lines.append(json.dumps({
            "type": "user",
            "uuid": f"msg-{i:03d}",
            "timestamp": f"2026-10-05T00:{i // 60:02d}:{i % 60:02d}.000Z",
            "isSidechain": False,
            "message": {"content": f"Message {i}"},
        }) + "\n")
    t_file.write_text("".join(lines), encoding="utf-8")

    # Page 1: last 50 (messages 151..200)
    code, p1 = svc_chat.handle_get("history", {"session_id": [sid], "limit": ["50"]})
    assert code == 200
    assert len(p1["messages"]) == 50
    assert p1["messages"][0]["blocks"][0]["text"] == "Message 151"
    assert p1["messages"][-1]["blocks"][0]["text"] == "Message 200"
    assert p1["has_more"] is True
    start1 = p1["start"]

    # Page 2: 50 before start1 (messages 101..150)
    code, p2 = svc_chat.handle_get("history", {"session_id": [sid], "limit": ["50"], "before": [str(start1)]})
    assert code == 200
    assert len(p2["messages"]) == 50
    assert p2["end"] == start1
    assert p2["messages"][0]["blocks"][0]["text"] == "Message 101"
    assert p2["messages"][-1]["blocks"][0]["text"] == "Message 150"
    assert p2["has_more"] is True
    start2 = p2["start"]

    # Page 3: 50 before start2 (messages 51..100)
    code, p3 = svc_chat.handle_get("history", {"session_id": [sid], "limit": ["50"], "before": [str(start2)]})
    assert code == 200
    assert len(p3["messages"]) == 50
    assert p3["end"] == start2
    assert p3["messages"][0]["blocks"][0]["text"] == "Message 51"
    assert p3["messages"][-1]["blocks"][0]["text"] == "Message 100"
    assert p3["has_more"] is True
    start3 = p3["start"]

    # Page 4: 50 before start3 (messages 1..50)
    code, p4 = svc_chat.handle_get("history", {"session_id": [sid], "limit": ["50"], "before": [str(start3)]})
    assert code == 200
    assert len(p4["messages"]) == 50
    assert p4["end"] == start3
    assert p4["messages"][0]["blocks"][0]["text"] == "Message 1"
    assert p4["messages"][-1]["blocks"][0]["text"] == "Message 50"
    assert p4["has_more"] is False
    assert p4["start"] == 0


def test_4_tail(setup_test_env):
    """4. tail: appended complete lines returned once with larger end; partial last line not consumed; restart on truncate."""
    env = setup_test_env
    sid = "44444444-1111-2222-3333-444455556666"
    chats = {
        sid: {
            "session_id": sid,
            "title": "Tail Chat",
            "cwd": str(env["projects_dir"]),
            "model": "",
            "permission_mode": "bypassPermissions",
            "created": 1.0,
            "updated": 1.0,
        }
    }
    svc_chat._save_registry(chats)

    proj_dir = env["claude_projects"] / "proj_tail"
    proj_dir.mkdir(parents=True, exist_ok=True)
    t_file = proj_dir / f"{sid}.jsonl"

    l1 = json.dumps({"type": "user", "uuid": "u1", "message": {"content": "Line 1"}}) + "\n"
    l2 = json.dumps({"type": "assistant", "uuid": "a1", "message": {"content": "Line 2"}}) + "\n"
    t_file.write_text(l1 + l2, encoding="utf-8")

    # 1. Initial tail from 0 -> returns line 1 and 2
    code, r1 = svc_chat.handle_get("tail", {"session_id": [sid], "offset": ["0"]})
    assert code == 200
    assert len(r1["messages"]) == 2
    offset1 = r1["end"]
    assert offset1 > 0

    # 2. Append partial line (without trailing newline)
    with open(t_file, "a", encoding="utf-8") as f:
        f.write('{"type":"user","message":{"content":"Incomplete')

    # Tail at offset1 -> partial line NOT consumed
    code, r2 = svc_chat.handle_get("tail", {"session_id": [sid], "offset": [str(offset1)]})
    assert code == 200
    assert len(r2["messages"]) == 0
    assert r2["end"] == offset1

    # 3. Complete the line with newline
    with open(t_file, "a", encoding="utf-8") as f:
        f.write(' Line"}}\n')

    # Tail at offset1 -> consumes completed line
    code, r3 = svc_chat.handle_get("tail", {"session_id": [sid], "offset": [str(offset1)]})
    assert code == 200
    assert len(r3["messages"]) == 1
    assert r3["messages"][0]["blocks"][0]["text"] == "Incomplete Line"
    offset2 = r3["end"]
    assert offset2 > offset1

    # 4. Truncate file so length is smaller than offset2
    t_file.write_text(json.dumps({"type": "user", "uuid": "u-new", "message": {"content": "New start"}}) + "\n", encoding="utf-8")
    assert t_file.stat().st_size < offset2

    # Tail at offset2 -> restarts from 0
    code, r4 = svc_chat.handle_get("tail", {"session_id": [sid], "offset": [str(offset2)]})
    assert code == 200
    assert len(r4["messages"]) == 1
    assert r4["messages"][0]["blocks"][0]["text"] == "New start"


def test_5_send_new_chat(setup_test_env, monkeypatch):
    """5. send (new chat): validation, argv flags, stdin prompt, child env, boss mode flag, sessions & tail result."""
    env = setup_test_env
    outside_dir = env["home"] / "outside_project"
    outside_dir.mkdir(parents=True, exist_ok=True)

    # Missing cwd now starts a NO-PROJECT chat (see test_17_no_project_chat), so only a
    # given-but-non-existing cwd is rejected here
    # Non-existing cwd -> 400
    code, res = svc_chat.handle_post("send", {"prompt": "hello", "cwd": "/non/existing/path/xyz"})
    assert code == 400

    # Empty prompt -> 400
    code, res = svc_chat.handle_post("send", {"prompt": "   ", "cwd": str(outside_dir)})
    assert code == 400

    # Unknown permission mode -> 400
    code, res = svc_chat.handle_post("send", {"prompt": "hello", "cwd": str(outside_dir), "permission_mode": "default"})
    assert code == 400

    # Set parent env with SANTA_SWARM to verify it is removed from child env
    monkeypatch.setenv("SANTA_SWARM", "1")
    monkeypatch.setenv("SANTA_TASK_ID", "task-999")
    monkeypatch.setenv("SANTA_ROLE", "worker")

    # Prompt starting with "--help" to test that prompt is passed on STDIN and NOT in argv
    prompt_text = "--help please explain the project"
    code, res = svc_chat.handle_post("send", {
        "prompt": prompt_text,
        "cwd": str(outside_dir),
        "permission_mode": "bypassPermissions",
    })
    assert code == 200
    sid = res["session_id"]
    assert res["busy"] is True

    # Wait for the turn to complete
    for _ in range(50):
        time.sleep(0.05)
        _, t_check = svc_chat.handle_get("tail", {"session_id": [sid]})
        if not t_check["busy"]:
            break

    # Read captured records from fake CLI
    rec_dir = env["record_dir"]
    argv = json.loads((rec_dir / "argv.json").read_text(encoding="utf-8"))
    stdin_content = (rec_dir / "stdin.txt").read_text(encoding="utf-8")
    child_cwd = (rec_dir / "cwd.txt").read_text(encoding="utf-8")
    child_env = json.loads((rec_dir / "env.json").read_text(encoding="utf-8"))

    # Assertions on child execution
    assert json.loads(stdin_content) == {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": prompt_text}]},
    }
    assert stdin_content.endswith("\n")
    assert prompt_text not in argv
    assert child_cwd == str(outside_dir)

    # Argv checks
    assert "--input-format" in argv
    assert argv[argv.index("--input-format") + 1] == "stream-json"
    assert "--replay-user-messages" in argv
    assert "--permission-mode" in argv
    idx = argv.index("--permission-mode")
    assert argv[idx + 1] == "bypassPermissions"
    assert "--session-id" in argv
    assert argv[argv.index("--session-id") + 1] == sid
    assert "--disallowedTools" not in argv

    assert "--append-system-prompt" in argv
    boss_prompt = argv[argv.index("--append-system-prompt") + 1]
    assert "[SantaClaude Free Session]" in boss_prompt
    assert "Swarm flow" not in boss_prompt
    assert svc_chat._load_registry()[sid]["project"] == ""

    # Child env checks: SWARM keys removed, timeout keys set
    assert "SANTA_SWARM" not in child_env
    assert "SANTA_TASK_ID" not in child_env
    assert "SANTA_ROLE" not in child_env
    assert child_env["BASH_DEFAULT_TIMEOUT_MS"] == "3600000"
    assert child_env["BASH_MAX_TIMEOUT_MS"] == "7200000"

    # Chat appears in sessions with prompt-derived title
    code, s_list = svc_chat.handle_get("sessions", {})
    assert code == 200
    match = next(s for s in s_list["sessions"] if s["session_id"] == sid)
    assert match["title"] == prompt_text[:60]

    # Tail reports busy false, result object and fake's messages
    code, tail_res = svc_chat.handle_get("tail", {"session_id": [sid]})
    assert code == 200
    assert tail_res["busy"] is False
    assert tail_res["result"] is not None
    assert tail_res["result"]["duration_ms"] == 50
    assert len(tail_res["messages"]) == 2

    # Now test with BOSS_MODE = False
    monkeypatch.setattr(svc_chat, "BOSS_MODE", False)
    code2, res2 = svc_chat.handle_post("send", {"prompt": "boss off prompt", "cwd": str(outside_dir)})
    assert code2 == 200
    sid2 = res2["session_id"]
    for _ in range(50):
        time.sleep(0.05)
        _, tc = svc_chat.handle_get("tail", {"session_id": [sid2]})
        if not tc["busy"]:
            break
    argv2 = json.loads((rec_dir / "argv.json").read_text(encoding="utf-8"))
    assert "--append-system-prompt" not in argv2


def test_6_send_continue(setup_test_env):
    """6. send (continue): --resume <id>, runs in registry cwd ignoring body cwd; 404 unknown; 400 malformed."""
    env = setup_test_env
    reg_dir = env["projects_dir"] / "OriginalDir"
    other_dir = env["projects_dir"] / "OtherDir"
    reg_dir.mkdir(parents=True, exist_ok=True)
    other_dir.mkdir(parents=True, exist_ok=True)

    sid = "66666666-1111-2222-3333-444455556666"
    chats = {
        sid: {
            "session_id": sid,
            "title": "Existing Chat",
            "cwd": str(reg_dir),
            "model": "old-model",
            "permission_mode": "manual",
            "created": 1.0,
            "updated": 1.0,
        }
    }
    svc_chat._save_registry(chats)

    # Malformed session_id -> 400
    code, res = svc_chat.handle_post("send", {"session_id": "bad!", "prompt": "hi"})
    assert code == 400

    # Unknown session_id -> 404
    code, res = svc_chat.handle_post("send", {"session_id": "00000000-0000-0000-0000-000000000000", "prompt": "hi"})
    assert code == 404

    # Continue existing: pass other_dir in body to verify it is IGNORED
    code, res = svc_chat.handle_post("send", {
        "session_id": sid,
        "prompt": "Continue prompt",
        "cwd": str(other_dir),
        "model": "new-model",
        "permission_mode": "bypassPermissions",
    })
    assert code == 200
    assert res["session_id"] == sid

    for _ in range(50):
        time.sleep(0.05)
        _, tc = svc_chat.handle_get("tail", {"session_id": [sid]})
        if not tc["busy"]:
            break

    rec_dir = env["record_dir"]
    argv = json.loads((rec_dir / "argv.json").read_text(encoding="utf-8"))
    child_cwd = (rec_dir / "cwd.txt").read_text(encoding="utf-8")

    assert "--resume" in argv
    assert argv[argv.index("--resume") + 1] == sid
    assert "--session-id" not in argv
    # Working directory came from registry, body's other_dir was ignored
    assert child_cwd == str(reg_dir)

    # Registry entry updated with new model and permission_mode
    reg = svc_chat._load_registry()
    assert reg[sid]["model"] == "new-model"
    assert reg[sid]["permission_mode"] == "bypassPermissions"


def test_7_busy_and_stop(setup_test_env):
    """7. busy: with a sleeping fake a second send -> 409 and sessions shows busy true; stop -> stopped true, busy false, error stays null; delete while busy -> 409."""
    env = setup_test_env
    work_dir = env["projects_dir"] / "BusyProject"
    work_dir.mkdir(parents=True, exist_ok=True)

    code, res = svc_chat.handle_post("send", {
        "prompt": "__SLEEP_10__ start sleeping",
        "cwd": str(work_dir),
    })
    assert code == 200
    sid = res["session_id"]

    # Sessions shows busy true
    code, s_list = svc_chat.handle_get("sessions", {})
    assert code == 200
    match = next(s for s in s_list["sessions"] if s["session_id"] == sid)
    assert match["busy"] is True

    # Second send -> 409
    code, res_busy = svc_chat.handle_post("send", {"session_id": sid, "prompt": "second prompt"})
    assert code == 409
    assert res_busy["status"] == "error"

    # Delete while busy -> 409
    code, res_del = svc_chat.handle_post("delete", {"session_id": sid})
    assert code == 409

    # Stop -> 200 stopped true
    code, res_stop = svc_chat.handle_post("stop", {"session_id": sid})
    assert code == 200
    assert res_stop["stopped"] is True

    # Poll briefly for process exit
    for _ in range(50):
        time.sleep(0.05)
        _, t_check = svc_chat.handle_get("tail", {"session_id": [sid]})
        if not t_check["busy"]:
            break

    # Busy becomes false, error stays null
    code, tail_res = svc_chat.handle_get("tail", {"session_id": [sid]})
    assert code == 200
    assert tail_res["busy"] is False
    assert tail_res["error"] is None
    assert svc_chat._load_registry()[sid]["stopped_by_user"]
    svc_chat._reset_memory_state()
    assert svc_chat.handle_post_send({"session_id": sid, "prompt": "wake"}, _bus={"pipeline": True})[0] == 409


def test_8_stderr_and_exit_code(setup_test_env):
    """8. a fake that exits 3 after writing to stderr -> tail error contains the stderr text."""
    env = setup_test_env
    work_dir = env["projects_dir"] / "ErrProject"
    work_dir.mkdir(parents=True, exist_ok=True)

    code, res = svc_chat.handle_post("send", {
        "prompt": "__EXIT_CODE_3__ please fail",
        "cwd": str(work_dir),
    })
    assert code == 200
    sid = res["session_id"]

    for _ in range(50):
        time.sleep(0.05)
        _, tc = svc_chat.handle_get("tail", {"session_id": [sid]})
        if not tc["busy"]:
            break

    code, tail_res = svc_chat.handle_get("tail", {"session_id": [sid]})
    assert code == 200
    assert tail_res["busy"] is False
    assert tail_res["error"] is not None
    assert "simulated failure in fake claude" in tail_res["error"]


def test_9_claude_bin_none(setup_test_env, monkeypatch):
    """9. CLAUDE_BIN None -> overview claude_found false and send -> 500."""
    env = setup_test_env
    monkeypatch.setattr(svc_chat, "CLAUDE_BIN", None)

    code, ov = svc_chat.handle_get("overview", {})
    assert code == 200
    assert ov["claude_found"] is False

    work_dir = env["projects_dir"] / "Proj"
    work_dir.mkdir(parents=True, exist_ok=True)

    code, res = svc_chat.handle_post("send", {"prompt": "hi", "cwd": str(work_dir)})
    assert code == 500
    assert res["status"] == "error"
    assert "claude binary cannot be found" in res["message"]


def test_10_live_blocks_and_stream_events(setup_test_env):
    """10. live: accumulated live blocks while busy; parent_tool_use_id not null ignored; assistant clears list."""
    env = setup_test_env
    work_dir = env["projects_dir"] / "LiveProj"
    work_dir.mkdir(parents=True, exist_ok=True)

    code, res = svc_chat.handle_post("send", {
        "prompt": "__LIVE_TEST__ start streaming",
        "cwd": str(work_dir),
    })
    assert code == 200
    sid = res["session_id"]

    # Poll while busy to catch the live blocks
    caught_live = False
    for _ in range(50):
        time.sleep(0.05)
        _, tc = svc_chat.handle_get("tail", {"session_id": [sid]})
        blocks = tc["live"]["blocks"]
        if len(blocks) == 3:
            assert blocks[0] == {"type": "thinking", "text": "Let me think"}
            assert blocks[1] == {"type": "text", "text": "Hello world"}
            assert blocks[2] == {"type": "tool_use", "name": "Bash", "input_json": '{"cmd":"ls"}'}
            caught_live = True
            break
        if not tc["busy"]:
            break

    assert caught_live, "Failed to capture the 3 live blocks while turn was busy"

    # Wait for turn to finish (assistant event cleared them)
    for _ in range(50):
        time.sleep(0.05)
        _, tc = svc_chat.handle_get("tail", {"session_id": [sid]})
        if not tc["busy"]:
            break

    code, tc_final = svc_chat.handle_get("tail", {"session_id": [sid]})
    assert code == 200
    assert tc_final["busy"] is False
    assert tc_final["live"]["blocks"] == []


def test_settings_saved_without_sending(setup_test_env):
    """Model / permission mode picked in Settings persist immediately, including going back to the default ('')."""
    env = setup_test_env
    work_dir = env["projects_dir"] / "SettingsProj"
    work_dir.mkdir(parents=True, exist_ok=True)
    code, res = svc_chat.handle_post("send", {"prompt": "hi", "cwd": str(work_dir), "model": "cx/gpt-6-sol[1m]"})
    assert code == 200
    sid = res["session_id"]

    def listed():
        _, s_list = svc_chat.handle_get("sessions", {})
        return next(s for s in s_list["sessions"] if s["session_id"] == sid)

    code, r = svc_chat.handle_post("settings", {"session_id": sid, "model": "vercel/google/gemini-3.5-flash", "permission_mode": "plan"})
    assert code == 200, r
    assert (listed()["model"], listed()["permission_mode"]) == ("vercel/google/gemini-3.5-flash", "plan")

    code, _ = svc_chat.handle_post("settings", {"session_id": sid, "model": ""})  # back to the CLI default
    assert code == 200
    assert listed()["model"] == ""

    assert svc_chat.handle_post("settings", {"session_id": sid, "model": "two words"})[0] == 400
    assert svc_chat.handle_post("settings", {"session_id": sid, "permission_mode": "yolo"})[0] == 400
    assert svc_chat.handle_post("settings", {"session_id": sid})[0] == 400
    assert svc_chat.handle_post("settings", {"session_id": str(uuid.uuid4()), "model": "x"})[0] == 404
    assert listed()["permission_mode"] == "plan"  # rejected calls changed nothing


def test_11_rename_and_delete(setup_test_env):
    """11. rename / delete: rename changes listed title (empty -> 400); delete removes chat from sessions, transcript preserved."""
    env = setup_test_env
    work_dir = env["projects_dir"] / "RenameProj"
    work_dir.mkdir(parents=True, exist_ok=True)

    code, res = svc_chat.handle_post("send", {"prompt": "Initial title prompt", "cwd": str(work_dir)})
    assert code == 200
    sid = res["session_id"]

    for _ in range(50):
        time.sleep(0.05)
        _, tc = svc_chat.handle_get("tail", {"session_id": [sid]})
        if not tc["busy"]:
            break

    # Rename with empty title -> 400
    code, r_err = svc_chat.handle_post("rename", {"session_id": sid, "title": "   "})
    assert code == 400

    # Rename with new title -> 200
    code, r_ok = svc_chat.handle_post("rename", {"session_id": sid, "title": "Renamed Title"})
    assert code == 200

    code, s_list = svc_chat.handle_get("sessions", {})
    match = next(s for s in s_list["sessions"] if s["session_id"] == sid)
    assert match["title"] == "Renamed Title"

    # Verify transcript exists
    transcript_path = svc_chat._find_transcript_path(sid)
    assert transcript_path is not None
    assert transcript_path.is_file()

    # Delete session -> 200
    code, d_ok = svc_chat.handle_post("delete", {"session_id": sid})
    assert code == 200

    # Removed from sessions
    code, s_list_after = svc_chat.handle_get("sessions", {})
    assert not any(s["session_id"] == sid for s in s_list_after["sessions"])

    # Transcript still exists!
    assert transcript_path.is_file()


def test_12_persistence(setup_test_env):
    """12. persistence: after finished turn, reset in-memory state -> sessions still lists chat and history returns messages."""
    env = setup_test_env
    work_dir = env["projects_dir"] / "PersistProj"
    work_dir.mkdir(parents=True, exist_ok=True)

    code, res = svc_chat.handle_post("send", {"prompt": "Persistent prompt", "cwd": str(work_dir)})
    assert code == 200
    sid = res["session_id"]

    for _ in range(50):
        time.sleep(0.05)
        _, tc = svc_chat.handle_get("tail", {"session_id": [sid]})
        if not tc["busy"]:
            break

    # Reset in-memory state (as a dashboard restart would)
    svc_chat._reset_memory_state()

    # Sessions still lists the chat
    code, s_list = svc_chat.handle_get("sessions", {})
    assert code == 200
    match = next((s for s in s_list["sessions"] if s["session_id"] == sid), None)
    assert match is not None
    assert match["busy"] is False
    assert match["title"] == "Persistent prompt"

    # History returns its messages
    code, h_res = svc_chat.handle_get("history", {"session_id": [sid]})
    assert code == 200
    assert h_res["pending"] is False
    assert len(h_res["messages"]) == 2
    assert h_res["messages"][0]["blocks"][0]["text"] == "Persistent prompt"
    assert "Answer for Persistent prompt" in h_res["messages"][1]["blocks"][0]["text"]


def test_13_server_dispatch_integration(setup_test_env):
    """Verify server.py svc_dispatch routes to svc_chat correctly."""
    import server
    code, res = server.svc_dispatch("GET", "/api/svc/chat/overview", {})
    assert code == 200
    assert "permission_modes" in res
    assert res["claude_found"] is True

    code, res_unknown = server.svc_dispatch("GET", "/api/svc/chat/unknown_sub", {})
    assert code == 404


# ════════════════════════════════════════════════════════════════════════
# webui-qa additions: distinct integration / negative-path coverage
# (concurrency race, UTF-8 chunk boundary, partial-line history, registry
#  crash resilience, session-id validation before glob)
# ════════════════════════════════════════════════════════════════════════


def test_qa1_concurrent_send_busy_race(setup_test_env):
    """QA: two simultaneous sends on one idle chat -> exactly one 200 and one 409.

    Both racers use a marker prompt so the winner holds busy for seconds,
    making the outcome deterministic rather than timing-dependent.
    """
    env = setup_test_env
    work_dir = env["projects_dir"] / "RaceProj"
    work_dir.mkdir(parents=True, exist_ok=True)

    code, res = svc_chat.handle_post("send", {"prompt": "__SLEEP_10__ seed", "cwd": str(work_dir)})
    assert code == 200
    sid = res["session_id"]

    # Stop the seed turn and wait until the chat is idle again
    code, r_stop = svc_chat.handle_post("stop", {"session_id": sid})
    assert code == 200
    for _ in range(100):
        _, tc = svc_chat.handle_get("tail", {"session_id": [sid]})
        if not tc["busy"]:
            break
        time.sleep(0.05)
    assert tc["busy"] is False

    barrier = threading.Barrier(2)
    codes: list[int] = []

    def _racer():
        barrier.wait()
        c, _ = svc_chat.handle_post("send", {"session_id": sid, "prompt": "__SLEEP_10__ racer"})
        codes.append(c)

    threads = [threading.Thread(target=_racer) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert sorted(codes) == [200, 409], f"busy race: expected one 200 + one 409, got {codes}"

    # Cleanup: stop the winning sleeper so no process lingers
    svc_chat.handle_post("stop", {"session_id": sid})
    for _ in range(100):
        _, tc = svc_chat.handle_get("tail", {"session_id": [sid]})
        if not tc["busy"]:
            break
        time.sleep(0.05)
    assert tc["busy"] is False


def test_qa2_thai_multibyte_chunk_boundary(setup_test_env):
    """QA: Thai (3-byte UTF-8) text survives the backward history reader when a
    single line is longer than one 256 KiB chunk (raw reads cut mid-codepoint and
    the line is reassembled through the leftover path), plus truncation flag.
    """
    env = setup_test_env
    sid = "77777777-1111-2222-3333-444455556666"
    svc_chat._save_registry({
        sid: {
            "session_id": sid,
            "title": "Thai Chat",
            "cwd": str(env["projects_dir"]),
            "model": "",
            "permission_mode": "bypassPermissions",
            "created": 1.0,
            "updated": 1.0,
        }
    })

    proj_dir = env["claude_projects"] / "proj_thai"
    proj_dir.mkdir(parents=True, exist_ok=True)
    t_file = proj_dir / f"{sid}.jsonl"

    thai_small = "สวัสดีครับ Thai ทดสอบขอบเขต chunk 🎅 ของ SantaClaude"
    thai_big = "สวัสดีครับต้น" * 45000  # 3 bytes/char → ~405 KB, well over the 256 KiB chunk
    assert len(thai_big.encode("utf-8")) > 256 * 1024

    lines = [
        json.dumps({"type": "user", "uuid": "u-en", "isSidechain": False,
                    "message": {"content": "plain ascii line"}}) + "\n",
        json.dumps({"type": "user", "uuid": "u-th", "isSidechain": False,
                    "message": {"content": thai_small}}) + "\n",
        json.dumps({"type": "assistant", "uuid": "a-th", "isSidechain": False,
                    "message": {"content": thai_big}}) + "\n",
    ]
    t_file.write_text("".join(lines), encoding="utf-8")
    assert t_file.stat().st_size > 256 * 1024

    code, res = svc_chat.handle_get("history", {"session_id": [sid], "limit": ["10"]})
    assert code == 200
    msgs = res["messages"]
    assert [m["uuid"] for m in msgs] == ["u-en", "u-th", "a-th"]

    # ASCII line intact
    assert msgs[0]["blocks"][0]["text"] == "plain ascii line"
    # Small Thai line: byte-exact round-trip
    assert msgs[1]["blocks"][0]["text"] == thai_small
    # Huge Thai line spanning chunk boundaries: cut to 20000 chars, no mojibake,
    # prefix/suffix are complete Thai characters (no replacement chars)
    big = msgs[2]["blocks"][0]
    assert big["truncated"] is True
    assert len(big["text"]) == 20000
    assert big["text"] == thai_big[:20000]
    assert "�" not in big["text"]

    # Page back with before= across the huge line's start offset: the reader must
    # walk the >256KiB line backwards and still return the earlier Thai line intact
    code, p1 = svc_chat.handle_get("history", {"session_id": [sid], "limit": ["1"]})
    assert code == 200
    assert [m["uuid"] for m in p1["messages"]] == ["a-th"]
    code, p2 = svc_chat.handle_get("history", {"session_id": [sid], "limit": ["1"], "before": [str(p1["start"])]})
    assert code == 200
    assert p2["end"] == p1["start"]
    assert [m["uuid"] for m in p2["messages"]] == ["u-th"]
    assert p2["messages"][0]["blocks"][0]["text"] == thai_small


def test_qa3_history_partial_last_line(setup_test_env):
    """QA: history must only return complete lines; a last line without a
    trailing newline is excluded and end stops before it (tail's rule, history side).
    """
    env = setup_test_env
    sid = "88888888-1111-2222-3333-444455556666"
    svc_chat._save_registry({
        sid: {
            "session_id": sid,
            "title": "Partial Line Chat",
            "cwd": str(env["projects_dir"]),
            "model": "",
            "permission_mode": "bypassPermissions",
            "created": 1.0,
            "updated": 1.0,
        }
    })

    proj_dir = env["claude_projects"] / "proj_partial"
    proj_dir.mkdir(parents=True, exist_ok=True)
    t_file = proj_dir / f"{sid}.jsonl"

    l1 = json.dumps({"type": "user", "uuid": "p1", "isSidechain": False, "message": {"content": "one"}}) + "\n"
    l2 = json.dumps({"type": "user", "uuid": "p2", "isSidechain": False, "message": {"content": "two"}}) + "\n"
    l3 = json.dumps({"type": "user", "uuid": "p3", "isSidechain": False, "message": {"content": "three"}}) + "\n"
    partial = '{"type":"user","uuid":"p4","isSidechain":false,"message":{"content":"half-writ'
    t_file.write_text(l1 + l2 + l3 + partial, encoding="utf-8")

    code, res = svc_chat.handle_get("history", {"session_id": [sid], "limit": ["10"]})
    assert code == 200
    assert [m["uuid"] for m in res["messages"]] == ["p1", "p2", "p3"]
    assert res["end"] == len((l1 + l2 + l3).encode("utf-8"))
    assert res["has_more"] is False
    assert res["pending"] is False

    # Complete the partial line -> now it appears and end moves to EOF
    rest = 'ten"}}\n'
    with open(t_file, "a", encoding="utf-8") as f:
        f.write(rest)
    code, res2 = svc_chat.handle_get("history", {"session_id": [sid], "limit": ["10"]})
    assert code == 200
    assert [m["uuid"] for m in res2["messages"]] == ["p1", "p2", "p3", "p4"]
    assert res2["messages"][3]["blocks"][0]["text"] == "half-written"
    assert res2["end"] == t_file.stat().st_size

    # before= the previous end pages the same complete prefix, end == before
    code, res3 = svc_chat.handle_get("history", {"session_id": [sid], "limit": ["2"], "before": [str(res["end"])]})
    assert code == 200
    assert [m["uuid"] for m in res3["messages"]] == ["p2", "p3"]
    assert res3["end"] == res["end"]


def test_qa4_registry_crash_resilience(setup_test_env):
    """An unreadable registry is not an empty registry."""
    env = setup_test_env
    state_dir = Path(env["state_dir"])
    chats_json = state_dir / "chats.json"

    assert svc_chat._load_registry() == {}
    chats_json.write_text('{"sessions": {"deadbeef-1111-2222-3333-444455556666": {"sessi', encoding="utf-8")
    with pytest.raises(OSError):
        svc_chat._load_registry()
    assert svc_chat.handle_get("sessions", {})[0] == 503

    # 2. A stray tmp file from a crashed save is ignored by the API surface
    stray = state_dir / "chats.999.1234567890.123.tmp"
    stray.write_text("garbage", encoding="utf-8")
    sid = "99999999-1111-2222-3333-444455556666"
    reg = {
        sid: {
            "session_id": sid,
            "title": "After Crash",
            "cwd": str(env["projects_dir"]),
            "model": "",
            "permission_mode": "bypassPermissions",
            "created": 1.0,
            "updated": 1.0,
        }
    }
    svc_chat._save_registry(reg)

    # Atomic replace: chats.json is complete JSON; the save creates no NEW tmp
    # leftovers (the pre-existing stray is untouched and harmless - the loader
    # only ever reads chats.json)
    data = json.loads(chats_json.read_text(encoding="utf-8"))
    assert list(data["sessions"].keys()) == [sid]
    assert list(state_dir.glob("*.tmp")) == [stray]
    assert svc_chat._load_registry() == reg
    backup = chats_json.with_suffix('.backup')
    chats_json.rename(backup)
    with pytest.raises(FileNotFoundError):
        svc_chat._load_registry()
    assert svc_chat.handle_get('sessions', {})[0] == 503
    backup.rename(chats_json)

    # And the API sees the recovered registry
    code, res2 = svc_chat.handle_get("sessions", {})
    assert code == 200
    assert res2["total"] == 1
    assert res2["sessions"][0]["session_id"] == sid


def test_qa5_session_id_validated_before_glob(setup_test_env, monkeypatch):
    """QA: path-traversal / malformed session ids are rejected with 400 before any
    transcript glob runs, and _find_transcript_path never sees them."""
    env = setup_test_env

    def _boom(self, pattern):
        raise AssertionError(f"glob reached with unvalidated session id: {pattern!r}")

    monkeypatch.setattr(type(Path()), "glob", _boom)

    bad_ids = ["../../etc/passwd", "a/../..", "!.!", "short", "x" * 100, ""]
    for bad in bad_ids:
        assert svc_chat._find_transcript_path(bad) is None
        code, res = svc_chat.handle_get("history", {"session_id": [bad]})
        assert code == 400, f"history should 400 on {bad!r}, got {code}"
        code, res = svc_chat.handle_get("tail", {"session_id": [bad]})
        assert code == 400, f"tail should 400 on {bad!r}, got {code}"
    for bad in ["../../etc/passwd", "x" * 100]:
        code, _ = svc_chat.handle_post("stop", {"session_id": bad})
        assert code == 400
        code, _ = svc_chat.handle_post("rename", {"session_id": bad, "title": "t"})
        assert code == 400
        code, _ = svc_chat.handle_post("delete", {"session_id": bad})
        assert code == 400


def test_qa6_send_cwd_is_a_file_rejected(setup_test_env):
    """QA: new chat with a cwd that exists but is not a directory -> 400."""
    env = setup_test_env
    not_a_dir = env["home"] / "not_a_dir.txt"
    not_a_dir.write_text("just a file", encoding="utf-8")
    code, res = svc_chat.handle_post("send", {"prompt": "hi", "cwd": str(not_a_dir)})
    assert code == 400
    assert res["status"] == "error"
    # Nothing was registered by the rejected send
    code, res2 = svc_chat.handle_get("sessions", {})
    assert res2["total"] == 0


# ════════════════════════════════════════════════════════════════════════
# Regression tests for Defects 1 - 5
# ════════════════════════════════════════════════════════════════════════


def test_defect1_child_env_sanitization(setup_test_env, monkeypatch, caplog):
    """Defect 1: Host env vars (ANTHROPIC_BASE_URL, ANTHROPIC_AUTH_TOKEN, CLAUDECODE,
    CLAUDE_CODE_*, CLAUDE_PID) stripped when settings.json sets ANTHROPIC_BASE_URL;
    settings-defined CLAUDE_CODE_* kept; missing settings keeps auth; invalid settings does not crash."""
    env = setup_test_env
    work_dir = env["projects_dir"] / "EnvProj"
    work_dir.mkdir(parents=True, exist_ok=True)
    rec_dir = env["record_dir"]

    # 1. Fake settings file with ANTHROPIC_BASE_URL and a defined CLAUDE_CODE_CUSTOM key
    settings_file = env["home"] / "settings.json"
    settings_file.write_text(json.dumps({
        "env": {
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:20128",
            "CLAUDE_CODE_CUSTOM": "keep_this_val",
        }
    }), encoding="utf-8")
    monkeypatch.setattr(svc_chat, "CLAUDE_SETTINGS", settings_file)

    # Set parent env with desktop / host variables
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "desktop-host-token-xyz")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_PID", "99999")
    monkeypatch.setenv("CLAUDE_EFFORT", "high")
    monkeypatch.setenv("CLAUDE_AGENT_SDK_VERSION", "1.0.0")
    monkeypatch.setenv("CLAUDE_PREVIEW_CLASSIFIER_FLOOR", "0.5")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "claude-desktop")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "host-session-123")
    monkeypatch.setenv("CLAUDE_CODE_CUSTOM", "keep_this_val")
    monkeypatch.setenv("SANTA_SWARM", "1")

    # Real send path
    code, res = svc_chat.handle_post("send", {"prompt": "test env prompt", "cwd": str(work_dir)})
    assert code == 200
    sid = res["session_id"]
    for _ in range(50):
        time.sleep(0.05)
        _, tc = svc_chat.handle_get("tail", {"session_id": [sid]})
        if not tc["busy"]:
            break

    child_env_data = json.loads((rec_dir / "env.json").read_text(encoding="utf-8"))

    # Assert none of the host/desktop variables reach the child
    assert "ANTHROPIC_BASE_URL" not in child_env_data
    assert "ANTHROPIC_AUTH_TOKEN" not in child_env_data
    assert "CLAUDECODE" not in child_env_data
    assert "CLAUDE_PID" not in child_env_data
    assert "CLAUDE_EFFORT" not in child_env_data
    assert "CLAUDE_AGENT_SDK_VERSION" not in child_env_data
    assert "CLAUDE_PREVIEW_CLASSIFIER_FLOOR" not in child_env_data
    assert "CLAUDE_CODE_ENTRYPOINT" not in child_env_data
    assert "CLAUDE_CODE_SESSION_ID" not in child_env_data
    assert "SANTA_SWARM" not in child_env_data

    # A CLAUDE_CODE_* key defined in settings env is kept
    assert child_env_data.get("CLAUDE_CODE_CUSTOM") == "keep_this_val"

    # Timeouts set
    assert child_env_data.get("BASH_DEFAULT_TIMEOUT_MS") == "3600000"
    assert child_env_data.get("BASH_MAX_TIMEOUT_MS") == "7200000"

    missing_settings = env["home"] / "nonexistent_settings.json"
    monkeypatch.setattr(svc_chat, "CLAUDE_SETTINGS", missing_settings)
    base_in = {"ANTHROPIC_BASE_URL": "https://api.anthropic.com", "ANTHROPIC_AUTH_TOKEN": "tok123"}
    c_env = svc_chat.child_env(base_in)
    assert c_env["ANTHROPIC_BASE_URL"] == "https://api.anthropic.com"
    assert "ANTHROPIC_AUTH_TOKEN" not in c_env

    bad_settings = env["home"] / "bad_settings.json"
    bad_settings.write_text("{this is not valid json", encoding="utf-8")
    monkeypatch.setattr(svc_chat, "CLAUDE_SETTINGS", bad_settings)
    caplog.clear()
    code_bad, res_bad = svc_chat.handle_post("send", {"prompt": "bad json settings prompt", "cwd": str(work_dir)})
    assert code_bad == 200
    assert any(
        record.levelname == "WARNING" and str(bad_settings) in record.message
        for record in caplog.records
    )

    caplog.clear()
    c_env_bad = svc_chat.child_env(base_in)
    assert c_env_bad["ANTHROPIC_BASE_URL"] == "https://api.anthropic.com"
    assert "ANTHROPIC_AUTH_TOKEN" not in c_env_bad
    assert any(
        record.levelname == "WARNING" and str(bad_settings) in record.message
        for record in caplog.records
    )


def test_defect2_stop_and_delete_turn_lock(setup_test_env, monkeypatch):
    """Defect 2: stop and delete must acquire _turn_lock for check-and-mutate of state,
    and must NOT hold _turn_lock while signalling/waiting on process or doing file I/O."""
    env = setup_test_env
    work_dir = env["projects_dir"] / "LockProj"
    work_dir.mkdir(parents=True, exist_ok=True)

    # Start a sleeping chat
    code, res = svc_chat.handle_post("send", {"prompt": "__SLEEP_10__ lock test", "cwd": str(work_dir)})
    assert code == 200
    sid = res["session_id"]

    state = svc_chat._session_states[sid]
    assert state.busy is True

    lock_held_during_stopped_flag = []
    lock_held_during_kill = []

    orig_killpg = os.killpg
    def spy_killpg(pid, sig):
        lock_held_during_kill.append(svc_chat._turn_lock.locked())
        return orig_killpg(pid, sig)
    monkeypatch.setattr(os, "killpg", spy_killpg)

    def get_stopped(self):
        return self.__dict__.get("stopped_by_user", False)
    def set_stopped(self, val):
        lock_held_during_stopped_flag.append(svc_chat._turn_lock.locked())
        self.__dict__["stopped_by_user"] = val
    monkeypatch.setattr(svc_chat.SessionState, "stopped_by_user", property(get_stopped, set_stopped), raising=False)

    # Stop the chat
    code, r_stop = svc_chat.handle_post("stop", {"session_id": sid})
    assert code == 200
    assert r_stop["stopped"] is True

    # Assert that _turn_lock was HELD when setting stopped_by_user
    assert lock_held_during_stopped_flag == [True], f"Expected _turn_lock held during stop mutate, got {lock_held_during_stopped_flag}"
    # Assert that _turn_lock was NOT held when calling os.killpg
    assert lock_held_during_kill == [False], f"Expected _turn_lock NOT held during killpg, got {lock_held_during_kill}"

    # Wait for chat to finish
    for _ in range(50):
        time.sleep(0.05)
        _, tc = svc_chat.handle_get("tail", {"session_id": [sid]})
        if not tc["busy"]:
            break

    # Now test delete:
    # 1) When busy, checking state.busy takes _turn_lock
    state.busy = True
    lock_held_during_busy_check = []
    def get_busy(self):
        lock_held_during_busy_check.append(svc_chat._turn_lock.locked())
        return self.__dict__.get("busy", False)
    def set_busy(self, val):
        self.__dict__["busy"] = val
    monkeypatch.setattr(svc_chat.SessionState, "busy", property(get_busy, set_busy), raising=False)

    code, r_del_busy = svc_chat.handle_post("delete", {"session_id": sid})
    assert code == 409
    assert lock_held_during_busy_check == [True], f"Expected _turn_lock held during delete busy check, got {lock_held_during_busy_check}"

    # 2) When idle, delete succeeds; file I/O (_save_registry) is NOT done under _turn_lock
    state.busy = False
    lock_held_during_save = []
    orig_save = svc_chat._save_registry
    def spy_save(reg):
        lock_held_during_save.append(svc_chat._turn_lock.locked())
        return orig_save(reg)
    monkeypatch.setattr(svc_chat, "_save_registry", spy_save)

    code, r_del = svc_chat.handle_post("delete", {"session_id": sid})
    assert code == 200
    assert lock_held_during_save == [False], f"Expected _turn_lock NOT held during _save_registry, got {lock_held_during_save}"


def test_defect3_send_busy_preserves_registry_and_omitted_permission_mode(setup_test_env):
    """Defect 3: send on existing chat writes model/permission_mode ONLY AFTER turn is accepted (not on 409),
    and omitted permission_mode keeps the stored mode (used in turn and kept in registry)."""
    env = setup_test_env
    work_dir = env["projects_dir"] / "ModeProj"
    work_dir.mkdir(parents=True, exist_ok=True)
    rec_dir = env["record_dir"]

    # Register an existing chat with manual permission mode
    sid = "33333333-aaaa-bbbb-cccc-333333333333"
    chat_entry = {
        "session_id": sid,
        "title": "Manual Chat",
        "cwd": str(work_dir),
        "model": "stored-model-v1",
        "permission_mode": "manual",
        "created": 1.0,
        "updated": 1.0,
    }
    svc_chat._save_registry({sid: chat_entry})

    # Start a sleeper turn on this chat
    code, res1 = svc_chat.handle_post("send", {"session_id": sid, "prompt": "__SLEEP_10__ seed turn"})
    assert code == 200

    # Part A: Send while busy, with new model and omitted permission_mode -> 409
    code, res_busy = svc_chat.handle_post("send", {
        "session_id": sid,
        "prompt": "prompt while busy",
        "model": "overwritten-model",
        # permission_mode omitted
    })
    assert code == 409

    # The registry must NOT have been updated while busy!
    reg = svc_chat._load_registry()
    assert reg[sid]["model"] == "stored-model-v1"
    assert reg[sid]["permission_mode"] == "manual"

    # Stop the sleeper and wait for idle
    svc_chat.handle_post("stop", {"session_id": sid})
    for _ in range(50):
        time.sleep(0.05)
        _, tc = svc_chat.handle_get("tail", {"session_id": [sid]})
        if not tc["busy"]:
            break

    # Part B: Send on idle chat with omitted permission_mode and new model
    code, res_idle = svc_chat.handle_post("send", {
        "session_id": sid,
        "prompt": "second turn prompt",
        "model": "new-model-v2",
        # permission_mode omitted!
    })
    assert code == 200

    for _ in range(50):
        time.sleep(0.05)
        _, tc = svc_chat.handle_get("tail", {"session_id": [sid]})
        if not tc["busy"]:
            break

    # Argv must use stored permission mode ("manual"), NOT DEFAULT_PERMISSION_MODE ("bypassPermissions")
    argv = json.loads((rec_dir / "argv.json").read_text(encoding="utf-8"))
    idx = argv.index("--permission-mode")
    assert argv[idx + 1] == "manual"

    # Registry must keep stored permission_mode ("manual") and update model ("new-model-v2")
    reg2 = svc_chat._load_registry()
    assert reg2[sid]["permission_mode"] == "manual"
    assert reg2[sid]["model"] == "new-model-v2"


def test_defect4_claude_bin_missing_and_popen_fail_no_phantom_chat(setup_test_env, monkeypatch):
    """Defect 4: When CLAUDE_BIN is missing or Popen raises, 500 does NOT leave a phantom chat in registry."""
    env = setup_test_env
    work_dir = env["projects_dir"] / "FailProj"
    work_dir.mkdir(parents=True, exist_ok=True)

    # 1. CLAUDE_BIN is None -> 500 and NOTHING is registered
    monkeypatch.setattr(svc_chat, "CLAUDE_BIN", None)
    code1, res1 = svc_chat.handle_post("send", {"prompt": "bin missing", "cwd": str(work_dir)})
    assert code1 == 500
    reg1 = svc_chat._load_registry()
    assert len(reg1) == 0, f"Expected 0 registered chats on CLAUDE_BIN missing, found {len(reg1)}"
    code, sessions1 = svc_chat.handle_get("sessions", {})
    assert sessions1["total"] == 0

    # Restore CLAUDE_BIN
    monkeypatch.setattr(svc_chat, "CLAUDE_BIN", str(env["fake_bin"]))

    # 2. Popen raises OSError -> 500 and new chat is unregistered (not left in /sessions)
    def _fail_popen(*args, **kwargs):
        raise OSError("Simulated Popen spawn failure")

    monkeypatch.setattr("subprocess.Popen", _fail_popen)
    code2, res2 = svc_chat.handle_post("send", {"prompt": "popen fail", "cwd": str(work_dir)})
    assert code2 == 500
    assert "failed to spawn claude" in res2["message"]

    reg2 = svc_chat._load_registry()
    assert len(reg2) == 0, f"Expected new chat to be unregistered when Popen fails, found {len(reg2)}"
    code, sessions2 = svc_chat.handle_get("sessions", {})
    assert sessions2["total"] == 0


# ════════════════════════════════════════════════════════════════════════
# Feature: model list from 9router (GET /api/svc/chat/models, cached 120s)
# ════════════════════════════════════════════════════════════════════════


def _start_models_server(payload: str, status: int = 200, delay: float = 0.0):
    """Tiny REAL HTTP server on 127.0.0.1:0 serving one GET path; records the
    Authorization header, the request paths and the hit count."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen = {"authorization": None, "paths": [], "hits": 0}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen["hits"] += 1
            seen["paths"].append(self.path)
            seen["authorization"] = self.headers.get("Authorization")
            if delay:
                time.sleep(delay)
            body = payload.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen


def _point_settings_at(tmp_home: Path, monkeypatch, port: int, with_v1: bool = True, token: str = "tok-secret-abc") -> Path:
    settings = tmp_home / "settings.json"
    base = f"http://127.0.0.1:{port}" + ("/v1" if with_v1 else "")
    settings.write_text(json.dumps({"env": {
        "ANTHROPIC_BASE_URL": base,
        "ANTHROPIC_AUTH_TOKEN": token,
    }}), encoding="utf-8")
    monkeypatch.setattr(svc_chat, "CLAUDE_SETTINGS", settings)
    return settings


MODELS_PAYLOAD = json.dumps({"data": [
    {"id": "zeta-model", "owned_by": "org-z"},
    {"id": "tts-1"},
    {"id": "emb/text-embed-3"},
    {"id": "Emb/large-multilingual"},
    {"id": "whisper-1"},
    {"id": "rerank-v2"},
    {"id": "image-gen-2"},
    {"id": "voice-handler"},
    {"id": "glm-5.3-flash"},
    {"id": "alpha-9"},
    "not-a-dict",
    {"no_id": True},
]})


@pytest.mark.parametrize("blocked", [
    "cx/gpt-daybreak-blue-latest", "mmf/mimo-auto", "vercel/alibaba/qwen3-max",
    "oc/jev-1.13-free", "vercel/typesafe-ai/jev", "other/JEV-2", "jev",
])
def test_filter_chat_models_hidden_and_decision_ids(tmp_path, monkeypatch, blocked):
    hidden = tmp_path / "chat_hidden_models.json"
    hidden.write_text(json.dumps({"hidden": [
        "cx/gpt-daybreak-blue-latest", "mmf/mimo-auto", "vercel/alibaba/qwen3-max",
    ]}))
    monkeypatch.setattr(svc_chat, "CHAT_HIDDEN_MODELS_PATH", hidden, raising=False)
    kept = [{"id": mid, "owned_by": "test"} for mid in [
        "cc/claude-opus-5.5", "normal/jeveux-chat", "vercel/openai/gpt-5.5",
    ]]
    assert svc_chat.filter_chat_models([{"id": blocked}, *reversed(kept)]) == kept


@pytest.mark.parametrize("contents", [None, "{", "[]", '{"hidden": "model"}', '{"hidden": ["model", 1]}'])
def test_filter_chat_models_unavailable_hidden_file(tmp_path, monkeypatch, caplog, contents):
    hidden = tmp_path / "chat_hidden_models.json"
    if contents is not None:
        hidden.write_text(contents)
    monkeypatch.setattr(svc_chat, "CHAT_HIDDEN_MODELS_PATH", hidden, raising=False)
    items = [{"id": "mmf/mimo-auto"}, {"id": "normal/model"}]
    assert svc_chat.filter_chat_models(items) == items
    assert "hidden models" in caplog.text.lower()


def test_filter_chat_models_reloads_hidden_file(tmp_path, monkeypatch):
    hidden = tmp_path / "chat_hidden_models.json"
    monkeypatch.setattr(svc_chat, "CHAT_HIDDEN_MODELS_PATH", hidden, raising=False)
    items = [{"id": "normal/model"}]
    hidden.write_text('{"hidden": ["normal/model"]}')
    assert svc_chat.filter_chat_models(items) == []
    hidden.write_text('{"hidden": []}')
    assert svc_chat.filter_chat_models(items) == items


def test_14_models_catalog_cache_and_auth(setup_test_env, monkeypatch):
    """14. /models: real gateway server — chat-only filter + sort, Bearer header,
    TTL cache (cached true, no extra hit), refresh=1, TTL expiry refetch,
    server down -> 200 + error + last good list kept, token never in responses."""
    env = setup_test_env
    srv, seen = _start_models_server(MODELS_PAYLOAD)
    try:
        port = srv.server_address[1]
        _point_settings_at(env["home"], monkeypatch, port, with_v1=True)
        svc_chat._reset_models_cache()

        # First call: fetch, filter, sort
        code, res = svc_chat.handle_get("models", {})
        assert code == 200
        assert res["error"] is None
        assert res["cached"] is False
        ids = [m["id"] for m in res["models"]]
        assert ids == sorted(ids)
        assert ids == ["alpha-9", "glm-5.3-flash", "zeta-model"]
        by_id = {m["id"]: m for m in res["models"]}
        assert by_id["zeta-model"]["owned_by"] == "org-z"
        assert "owned_by" not in by_id["alpha-9"]
        assert seen["hits"] == 1
        assert seen["paths"] == ["/v1/models"]
        assert seen["authorization"] == "Bearer tok-secret-abc"

        # Second call inside the TTL: served from cache, no server hit
        code, res2 = svc_chat.handle_get("models", {})
        assert code == 200
        assert res2["cached"] is True
        assert res2["error"] is None
        assert res2["models"] == res["models"]
        assert res2["fetched_at"] == res["fetched_at"]
        assert seen["hits"] == 1

        # refresh=1 forces a refetch even inside the TTL
        code, res3 = svc_chat.handle_get("models", {"refresh": ["1"]})
        assert code == 200
        assert res3["cached"] is False
        assert res3["error"] is None
        assert seen["hits"] == 2

        # TTL expiry -> refetch (shrink the TTL instead of sleeping 120s;
        # monkeypatch restores the original TTL after the test)
        monkeypatch.setattr(svc_chat, "MODELS_TTL_S", 0)
        code, res4 = svc_chat.handle_get("models", {})
        assert code == 200
        assert res4["cached"] is False
        assert seen["hits"] == 3

        # Server down -> 200 with error set and the last good list kept untouched
        srv.shutdown()
        srv.server_close()
        good_models = res["models"]
        good_ts = res4["fetched_at"]
        code, res5 = svc_chat.handle_get("models", {"refresh": ["1"]})
        assert code == 200
        assert res5["error"]
        assert "gateway" in res5["error"]
        assert res5["models"] == good_models
        assert res5["fetched_at"] == good_ts
        code, res6 = svc_chat.handle_get("models", {})
        assert code == 200
        assert res6["models"] == good_models

        # The token never appears in any response
        blob = json.dumps([res, res2, res3, res4, res5, res6])
        assert "tok-secret-abc" not in blob
    finally:
        srv.shutdown()
        srv.server_close()


def test_15_models_base_url_normalisation_and_errors(setup_test_env, monkeypatch):
    """15. /models: base URL with and without trailing /v1 both request /v1/models;
    bad JSON / non-200 / missing settings / no env block -> 200 with short error."""
    env = setup_test_env

    for with_v1 in (True, False):
        payload = json.dumps({"data": [{"id": "m-one"}, {"id": "m-two"}]})
        srv, seen = _start_models_server(payload)
        try:
            _point_settings_at(env["home"], monkeypatch, srv.server_address[1], with_v1=with_v1)
            svc_chat._reset_models_cache()
            code, res = svc_chat.handle_get("models", {"refresh": ["1"]})
            assert code == 200
            assert res["error"] is None, f"with_v1={with_v1}: {res['error']}"
            assert [m["id"] for m in res["models"]] == ["m-one", "m-two"]
            assert seen["paths"] == ["/v1/models"], f"with_v1={with_v1}"
        finally:
            srv.shutdown()
            srv.server_close()

    # Bad JSON payload
    srv, seen = _start_models_server("this is not json{")
    try:
        _point_settings_at(env["home"], monkeypatch, srv.server_address[1])
        svc_chat._reset_models_cache()
        code, res = svc_chat.handle_get("models", {"refresh": ["1"]})
        assert code == 200
        assert res["models"] == []
        assert "JSON" in res["error"]
    finally:
        srv.shutdown()
        srv.server_close()

    # Non-200 upstream
    srv, seen = _start_models_server("{}", status=503)
    try:
        _point_settings_at(env["home"], monkeypatch, srv.server_address[1])
        svc_chat._reset_models_cache()
        code, res = svc_chat.handle_get("models", {"refresh": ["1"]})
        assert code == 200
        assert res["models"] == []
        assert "503" in res["error"]
    finally:
        srv.shutdown()
        srv.server_close()

    # Missing settings file / settings without env block
    monkeypatch.setattr(svc_chat, "CLAUDE_SETTINGS", env["home"] / "nope.json")
    svc_chat._reset_models_cache()
    code, res = svc_chat.handle_get("models", {"refresh": ["1"]})
    assert code == 200
    assert res["models"] == []
    assert res["error"]

    bad_settings = env["home"] / "bad.json"
    bad_settings.write_text(json.dumps({"other": {}}), encoding="utf-8")
    monkeypatch.setattr(svc_chat, "CLAUDE_SETTINGS", bad_settings)
    code, res = svc_chat.handle_get("models", {"refresh": ["1"]})
    assert code == 200
    assert "env" in res["error"]


def test_16_models_single_flight(setup_test_env, monkeypatch):
    """16. /models: concurrent refreshes do not stampede — one thread fetches,
    the others get the current cache without extra server hits."""
    env = setup_test_env
    srv, seen = _start_models_server(MODELS_PAYLOAD, delay=0.4)
    try:
        _point_settings_at(env["home"], monkeypatch, srv.server_address[1])
        svc_chat._reset_models_cache()

        results: list[tuple[int, dict]] = []
        barrier = threading.Barrier(5)

        def _caller():
            barrier.wait()
            results.append(svc_chat.handle_get("models", {"refresh": ["1"]}))

        threads = [threading.Thread(target=_caller) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        assert len(results) == 5
        assert all(code == 200 for code, _ in results)
        assert seen["hits"] == 1, f"expected a single upstream fetch, got {seen['hits']}"
        winner = next(r for _, r in results if r["cached"] is False and r["error"] is None)
        assert [m["id"] for m in winner["models"]] == ["alpha-9", "glm-5.3-flash", "zeta-model"]
    finally:
        srv.shutdown()
        srv.server_close()


# ════════════════════════════════════════════════════════════════════════
# Feature: chat without a project (POST /send without cwd)
# ════════════════════════════════════════════════════════════════════════


def _wait_idle(sid: str) -> dict:
    for _ in range(100):
        time.sleep(0.05)
        _, tc = svc_chat.handle_get("tail", {"session_id": [sid]})
        if not tc["busy"]:
            break
    return tc


@pytest.mark.parametrize("initial", [{}, {"mcp": True}])
def test_chat_mcp_send_and_resume(setup_test_env, initial):
    sid = None
    expected = initial.get("mcp", False)
    for overrides in [initial, {}, {"mcp": True}, {}, {"mcp": False}, {}]:
        body = {"prompt": "hello", **overrides}
        if sid:
            body["session_id"] = sid
        code, result = svc_chat.handle_post("send", body)
        assert code == 200
        sid = result["session_id"]
        expected = overrides.get("mcp", expected)
        assert not _wait_idle(sid)["busy"]
        argv = json.loads((setup_test_env["record_dir"] / "argv.json").read_text())
        if expected:
            assert "--strict-mcp-config" not in argv
            assert "--mcp-config" not in argv
        else:
            start = argv.index("--strict-mcp-config")
            assert argv[start:start + 3] == ["--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']
        assert svc_chat._load_registry()[sid]["mcp"] is expected
        assert svc_chat.handle_get("sessions", {})[1]["sessions"][0]["mcp"] is expected
        assert svc_chat.handle_get("history", {"session_id": [sid]})[1]["mcp"] is expected


def test_chat_mcp_settings_and_pending_metadata(setup_test_env):
    sid = str(uuid.uuid4())
    svc_chat._save_registry({sid: {"session_id": sid, "cwd": str(setup_test_env["projects_dir"])}})
    assert svc_chat.handle_get("history", {"session_id": [sid]})[1]["mcp"] is False
    assert svc_chat.handle_get("sessions", {})[1]["sessions"][0]["mcp"] is False
    for value in [True, False]:
        code, result = svc_chat.handle_post("settings", {"session_id": sid, "mcp": value})
        assert code == 200
        assert result["mcp"] is value
        assert svc_chat._load_registry()[sid]["mcp"] is value
    for value in ["yes", None, 0, 1, [], {}]:
        for route in ["settings", "send"]:
            code, _ = svc_chat.handle_post(route, {"session_id": sid, "prompt": "hi", "mcp": value})
            assert code == 400
        assert svc_chat._load_registry()[sid]["mcp"] is False


@pytest.mark.parametrize("effort", ["", "low", "medium", "high", "xhigh", "max"])
def test_chat_effort_settings_and_metadata(setup_test_env, effort):
    sid = str(uuid.uuid4())
    with svc_chat._registry_lock:
        svc_chat._save_registry({sid: {"session_id": sid, "cwd": str(setup_test_env["projects_dir"])}})
    assert svc_chat.handle_get("sessions", {})[1]["sessions"][0]["effort"] == ""
    code, result = svc_chat.handle_post("settings", {"session_id": sid, "effort": effort})
    assert code == 200
    assert result["effort"] == effort
    assert svc_chat._load_registry()[sid]["effort"] == effort
    assert svc_chat.handle_get("sessions", {})[1]["sessions"][0]["effort"] == effort
    assert svc_chat.handle_get("history", {"session_id": [sid]})[1]["effort"] == effort


@pytest.mark.parametrize("effort", ["turbo", None, 1, [], {}, " medium"])
def test_chat_effort_rejects_invalid(setup_test_env, effort):
    sid = str(uuid.uuid4())
    for route in ("settings", "send"):
        code, _ = svc_chat.handle_post(route, {"session_id": sid, "prompt": "hi", "effort": effort})
        assert code == 400
    assert svc_chat._load_registry() == {}


def test_chat_effort_send_and_resume(setup_test_env):
    code, result = svc_chat.handle_post("send", {"prompt": "hello", "effort": "medium"})
    assert code == 200
    sid = result["session_id"]
    for overrides, expected in [({}, "medium"), ({"effort": ""}, ""), ({}, "")]:
        assert not _wait_idle(sid)["busy"]
        argv = json.loads((setup_test_env["record_dir"] / "argv.json").read_text())
        stored = svc_chat._load_registry()[sid]["effort"]
        if stored:
            assert argv[argv.index("--effort") + 1] == stored
        else:
            assert "--effort" not in argv
        assert svc_chat.handle_get("history", {"session_id": [sid]})[1]["effort"] == stored
        code, _ = svc_chat.handle_post("send", {"session_id": sid, "prompt": "next", **overrides})
        assert code == 200
        assert svc_chat._load_registry()[sid]["effort"] == expected
    assert not _wait_idle(sid)["busy"]
    argv = json.loads((setup_test_env["record_dir"] / "argv.json").read_text())
    assert "--effort" not in argv


@pytest.mark.parametrize("cli", ["claude", "pi", "maki"])
def test_launch_policy_checks_watcher_each_time(cli, setup_test_env, monkeypatch):
    for available in (False, True, False):
        monkeypatch.setattr(svc_chat, "_watcher_ready", lambda: available)
        args = svc_chat._turn_cmd(cli, cli=cli, perm_mode="default", add_dirs=[], mcp=False, effort="", model="",
                                  no_project=False, cwd=str(setup_test_env["projects_dir"]), session_id="s", is_new=False)
        policy = args[args.index("--append-system-prompt") + 1]
        assert ("END TURN" in policy) is available
        assert ("No watcher is available" in policy) is not available


def test_boss_policy_picks_defaults_instead_of_asking(setup_test_env):
    for no_project in (False, True):
        policy = svc_chat.boss_policy(no_project, setup_test_env["projects_dir"])
        assert "unrestricted full execution authority" in policy
        assert "Pick the simplest sensible default" in policy
        assert "destructive/hard-to-undo ops" in policy
        assert "SantaWork Network" in policy
        assert "execute without asking in chat" not in policy


def test_17_no_project_chat(setup_test_env):
    """17. send without cwd (omitted / null / '') runs in STATE_DIR/no-project,
    registry + sessions flag no_project with project '', no_project=1 filter,
    boss policy paragraph only for no-project chats, bad cwd still 400."""
    env = setup_test_env
    expected_dir = Path(env["state_dir"]) / "no-project"

    # A given but non-existing cwd is still 400
    code, res = svc_chat.handle_post("send", {"prompt": "hi", "cwd": "/non/existing/path/xyz"})
    assert code == 400
    code, res = svc_chat.handle_post("send", {"prompt": "hi", "cwd": 12345})
    assert code == 400

    # Policy: the paragraph is only appended for no-project chats
    assert "not bound to a project" not in svc_chat.boss_policy()
    assert "cd into it first" in svc_chat.boss_policy(True)
    assert "not bound to a project" in svc_chat.boss_policy(True)

    # Project chat first: its argv must NOT contain the no-project paragraph
    work_dir = env["projects_dir"] / "NoProjMix"
    work_dir.mkdir(parents=True, exist_ok=True)
    code, res_proj = svc_chat.handle_post("send", {"prompt": "project chat prompt", "cwd": str(work_dir)})
    assert code == 200
    _wait_idle(res_proj["session_id"])
    argv_proj = json.loads((env["record_dir"] / "argv.json").read_text(encoding="utf-8"))
    assert "not bound to a project" not in argv_proj[argv_proj.index("--append-system-prompt") + 1]

    # New chat with cwd omitted -> 200, child runs in the no-project dir
    code, res1 = svc_chat.handle_post("send", {"prompt": "no proj omitted cwd"})
    assert code == 200
    sid1 = res1["session_id"]
    _wait_idle(sid1)
    assert expected_dir.is_dir()
    assert (env["record_dir"] / "cwd.txt").read_text(encoding="utf-8") == str(expected_dir)
    argv_np = json.loads((env["record_dir"] / "argv.json").read_text(encoding="utf-8"))
    boss_prompt_np = argv_np[argv_np.index("--append-system-prompt") + 1]
    assert "not bound to a project" in boss_prompt_np
    assert "cd into it first" in boss_prompt_np

    # cwd null and "" also mean no project
    code, res2 = svc_chat.handle_post("send", {"prompt": "no proj null cwd", "cwd": None})
    assert code == 200
    sid2 = res2["session_id"]
    _wait_idle(sid2)
    code, res3 = svc_chat.handle_post("send", {"prompt": "no proj empty cwd", "cwd": ""})
    assert code == 200
    sid3 = res3["session_id"]
    _wait_idle(sid3)

    # Sessions: no_project true, project '', cwd = the no-project dir
    code, s_list = svc_chat.handle_get("sessions", {})
    assert code == 200
    by_sid = {s["session_id"]: s for s in s_list["sessions"]}
    for sid in (sid1, sid2, sid3):
        assert by_sid[sid]["no_project"] is True
        assert by_sid[sid]["project"] == ""
        assert by_sid[sid]["cwd"] == str(expected_dir)
    assert by_sid[res_proj["session_id"]]["no_project"] is False
    assert by_sid[res_proj["session_id"]]["project"] == "NoProjMix"

    # no_project=1 lists only no-project chats
    code, filt = svc_chat.handle_get("sessions", {"no_project": ["1"]})
    assert code == 200
    assert {s["session_id"] for s in filt["sessions"]} == {sid1, sid2, sid3}

    # Continue a no-project chat: still runs in the no-project dir (no cwd in body)
    code, res_cont = svc_chat.handle_post("send", {"session_id": sid1, "prompt": "continue no proj"})
    assert code == 200
    _wait_idle(sid1)
    assert (env["record_dir"] / "cwd.txt").read_text(encoding="utf-8") == str(expected_dir)

    # Registry entry persisted with the flags (fresh load, as a restart would)
    reg = svc_chat._load_registry()
    assert reg[sid1]["no_project"] is True
    assert reg[sid1]["project"] == ""


# ════════════════════════════════════════════════════════════════════════
# Feature: GET /api/svc/chat/ping (liveness/latency probe for the chat
# connection indicator; must stay I/O-free and lock-free)
# ════════════════════════════════════════════════════════════════════════


def test_18_ping(setup_test_env):
    """18. ping: 200 {"ok": true, "ts": server epoch float}, close to the local
    clock; dispatched through server.svc_dispatch too; unknown sub still 404."""
    code, res = svc_chat.handle_get("ping", {})
    assert code == 200
    assert res["ok"] is True
    assert isinstance(res["ts"], float)
    assert abs(res["ts"] - time.time()) < 5.0

    # A second call gets a fresh, non-decreasing timestamp
    code2, res2 = svc_chat.handle_get("ping", {})
    assert code2 == 200
    assert res2["ts"] >= res["ts"]

    # Real HTTP routing: server.py maps /api/svc/chat/ping -> handle_get("ping")
    import server
    code3, res3 = server.svc_dispatch("GET", "/api/svc/chat/ping", {})
    assert code3 == 200
    assert res3["ok"] is True
    assert isinstance(res3["ts"], float)


# ── Chat attachments ──

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/lXcAAAAASUVORK5CYII="
)


def _attachment(name="tiny.png", mime="image/png", data=TINY_PNG):
    return {"name": name, "mime": mime, "data_base64": base64.b64encode(data).decode("ascii")}


def _records(env):
    return (json.loads((env["record_dir"] / "argv.json").read_text()),
            (env["record_dir"] / "stdin.txt").read_text())


def test_19_attachment_validation(setup_test_env):
    work_dir = str(setup_test_env["projects_dir"])
    valid = _attachment()
    bad = [
        [valid] * 11,
        [_attachment(data=b"x" * (20 * 1024 * 1024 + 1))],
        [_attachment(data=b"x" * (18 * 1024 * 1024))] * 3,
        [{**valid, "data_base64": "abc!"}],
        [{**valid, "name": "../.."}],
    ]
    for attachments in bad:
        code, res = svc_chat.handle_post_send({"cwd": work_dir, "prompt": "hi", "attachments": attachments})
        assert code == 400, res
        assert not list((setup_test_env["state_dir"] / "uploads").glob("**/*"))
    assert svc_chat._load_registry() == {}


def test_20_image_payload_and_saved_paths(setup_test_env):
    code, res = svc_chat.handle_post_send({"cwd": str(setup_test_env["projects_dir"]), "prompt": "", "attachments": [
        _attachment("../tiny.png"), _attachment("tiny.png"),
        _attachment("../../report.csv", "text/csv", b"a,b\n1,2\n"),
    ]})
    assert code == 200, res
    sid = res["session_id"]
    _wait_idle(sid)
    argv, stdin = _records(setup_test_env)
    upload_dir = setup_test_env["state_dir"] / "uploads" / sid
    assert argv[argv.index("--input-format") + 1] == "stream-json"
    assert argv[argv.index("--add-dir") + 1] == str(upload_dir)
    assert sorted(p.read_bytes() for p in upload_dir.iterdir()) == sorted([TINY_PNG, TINY_PNG, b"a,b\n1,2\n"])
    assert all(p.name.endswith(("tiny.png", "report.csv")) for p in upload_dir.iterdir())
    payload = json.loads(stdin)
    assert payload["type"] == "user" and payload["message"]["role"] == "user"
    content = payload["message"]["content"]
    assert [b["type"] for b in content] == ["image", "image", "text"]
    assert content[0]["source"] == {"type": "base64", "media_type": "image/png", "data": base64.b64encode(TINY_PNG).decode()}
    assert content[2]["text"].startswith("Please analyze the attached file(s).\n\nAttached files")
    assert str(upload_dir) in content[2]["text"]
    assert "text/csv, 8 bytes" in content[2]["text"]
    assert stdin.endswith("\n")


def test_21_no_attachments_unchanged(setup_test_env):
    prompt = "  keep whitespace exactly  \n"
    code, res = svc_chat.handle_post_send({"cwd": str(setup_test_env["projects_dir"]), "prompt": prompt})
    assert code == 200, res
    _wait_idle(res["session_id"])
    argv, stdin = _records(setup_test_env)
    assert json.loads(stdin) == {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": prompt}]},
    }
    assert stdin.endswith("\n")
    assert argv[argv.index("--input-format") + 1] == "stream-json"
    assert "--replay-user-messages" in argv
    assert "--add-dir" not in argv
    assert not (setup_test_env["state_dir"] / "uploads").exists()


def test_22_upload_validation_and_history(setup_test_env):
    code, res = svc_chat.handle_post_send({"cwd": str(setup_test_env["projects_dir"]), "prompt": "look", "attachments": [
        _attachment(), _attachment("data.txt", "text/plain", b"hello")
    ]})
    assert code == 200, res
    sid = res["session_id"]
    _wait_idle(sid)
    files = sorted((setup_test_env["state_dir"] / "uploads" / sid).iterdir())
    assert len(files) == 2
    for path in files:
        code, result = svc_chat.handle_get("upload", {"session_id": [sid], "name": [path.name]})
        assert code == 200 and result[0] == path
    for bad in ("../tiny.png", "%2e%2e", "/etc/passwd", files[0].name + "/../" + files[1].name):
        assert svc_chat.handle_get_upload({"session_id": [sid], "name": [bad]})[0] == 400
    assert svc_chat.handle_get_upload({"session_id": ["../" + sid], "name": [files[0].name]})[0] == 400
    assert svc_chat.handle_get_upload({"session_id": [sid], "name": ["123-missing.txt"]})[0] == 404
    external = setup_test_env["state_dir"] / "elsewhere.png"
    external.write_bytes(TINY_PNG)
    symlink = files[0].parent / "456-link.png"
    symlink.symlink_to(external)
    assert svc_chat.handle_get_upload({"session_id": [sid], "name": [symlink.name]})[0] == 404

    text = "look\n\n" + svc_chat._ATTACHMENT_NOTE_HEADER + "\n" + "\n".join(
        f"- {f} ({'image/png' if f.suffix == '.png' else 'text/plain'}, {f.stat().st_size} bytes)" for f in files
    )
    msg = svc_chat._normalize_message({"type": "user", "sessionId": sid, "message": {"content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(TINY_PNG).decode()}},
        {"type": "text", "text": text},
    ]}})
    assert any(b["type"] == "image" and b.get("url", "").startswith("/api/svc/chat/upload?") for b in msg["blocks"])
    assert any(b["type"] == "file" and b["name"] == "data.txt" for b in msg["blocks"])
    assert msg["blocks"][-1]["type"] == "file"
    assert msg["blocks"][1] == {"type": "text", "text": "look"}


def test_large_inline_image_is_not_returned_in_history(setup_test_env):
    sid = "87654321-1111-2222-3333-444455556666"
    big_data = base64.b64encode(b"image" * 100_000).decode()
    msg = svc_chat._normalize_message({"type": "user", "sessionId": sid, "message": {"content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": big_data}},
        {"type": "text", "text": "what is here?"},
    ]}})
    assert msg["blocks"] == [{"type": "text", "text": "what is here?"}]
    tiny = svc_chat._normalize_message({"type": "user", "sessionId": sid, "message": {"content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(TINY_PNG).decode()}},
    ]}})
    assert tiny["blocks"][0]["type"] == "image"
    assert tiny["blocks"][0]["data"] == base64.b64encode(TINY_PNG).decode()


def test_23_upload_body_limit_http(setup_test_env):
    from http.client import HTTPConnection
    from http.server import ThreadingHTTPServer
    import server

    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.SantaDashboardHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        connection = HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        connection.request("POST", "/api/svc/chat/send", body=b"{}",
                           headers={"Content-Length": str(server.CHAT_SEND_MAX_BODY_BYTES + 1)})
        response = connection.getresponse()
        assert response.status == 413
        assert "70 MB" in response.read().decode()
        connection.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_24_delete_chat_removes_only_its_uploads(setup_test_env):
    work_dir = str(setup_test_env["projects_dir"])
    uploads = setup_test_env["state_dir"] / "uploads"
    code, res = svc_chat.handle_post_send({"cwd": work_dir, "prompt": "hi", "attachments": [_attachment("gone.txt", "text/plain", b"gone")]})
    assert code == 200, res
    gone_sid = res["session_id"]
    _wait_idle(gone_sid)
    code, res = svc_chat.handle_post_send({"cwd": work_dir, "prompt": "hi", "attachments": [_attachment("kept.txt", "text/plain", b"kept")]})
    assert code == 200, res
    kept_sid = res["session_id"]
    _wait_idle(kept_sid)
    assert (uploads / gone_sid).is_dir() and (uploads / kept_sid).is_dir()

    code, out = svc_chat.handle_post_delete({"session_id": gone_sid})
    assert code == 200, out
    assert not (uploads / gone_sid).exists()
    assert [p.name for p in (uploads / kept_sid).iterdir()] and (uploads / kept_sid).is_dir()

    code, out = svc_chat.handle_post_delete({"session_id": kept_sid})
    assert code == 200, out
    assert not (uploads / kept_sid).exists()


def test_25_upload_serves_the_original_filename(setup_test_env):
    import urllib.parse
    from http.client import HTTPConnection
    from http.server import ThreadingHTTPServer
    import server

    code, res = svc_chat.handle_post_send({"cwd": str(setup_test_env["projects_dir"]), "prompt": "see attached",
                                          "attachments": [_attachment("quarterly report.csv", "text/csv", b"a,b\n1,2\n")]})
    assert code == 200, res
    sid = res["session_id"]
    _wait_idle(sid)
    stored = next((setup_test_env["state_dir"] / "uploads" / sid).iterdir())
    assert stored.name.split("-", 2)[-1] == "quarterly_report.csv"

    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.SantaDashboardHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        connection = HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        connection.request("GET", "/api/svc/chat/upload?" + urllib.parse.urlencode({"session_id": sid, "name": stored.name}))
        response = connection.getresponse()
        assert response.status == 200
        assert response.getheader("Content-Disposition") == 'attachment; filename="quarterly_report.csv"'
        assert response.getheader("X-Content-Type-Options") == "nosniff"
        assert response.read() == b"a,b\n1,2\n"
        connection.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_26a_plans_dir_for(setup_test_env, monkeypatch):
    env = setup_test_env
    home = env["home"]
    projects = env["projects_dir"]

    sc_dir = projects / "SantaClaude"
    demo_assets = projects / "DemoApp" / "Assets"
    wt_dir = projects / "SantaClaude" / ".worktrees" / "x"
    outside = home / ".santaclaude" / "chat" / "no-project"
    weird_dir = projects / "My Cool@App 2.0"
    for d in (sc_dir, demo_assets, wt_dir, outside, weird_dir):
        d.mkdir(parents=True, exist_ok=True)

    assert svc_chat.plans_dir_for(sc_dir) == home / "work" / "santaclaude-work" / "plans"
    assert svc_chat.plans_dir_for(demo_assets) == home / "work" / "demoapp-work" / "plans"
    assert svc_chat.plans_dir_for(wt_dir) == home / "work" / "santaclaude-work" / "plans"
    assert svc_chat.plans_dir_for(outside) == home / "work" / "misc-work" / "plans"
    assert svc_chat.plans_dir_for(projects) == home / "work" / "misc-work" / "plans"
    assert svc_chat.plans_dir_for(weird_dir) == home / "work" / "my-cool-app-2.0-work" / "plans"

    monkeypatch.setenv("SANTACLAUDE_PLANS_DIR", "~/custom-plans")
    assert svc_chat.plans_dir_for(sc_dir) == Path(os.path.realpath(str(home / "custom-plans")))
    monkeypatch.delenv("SANTACLAUDE_PLANS_DIR")


def test_26b_per_project_boss_prompt(setup_test_env):
    env = setup_test_env
    home = env["home"]
    sc_dir = env["projects_dir"] / "SantaClaude"
    sc_dir.mkdir(parents=True, exist_ok=True)

    code, res = svc_chat.handle_post("send", {"prompt": "check plans dir", "cwd": str(sc_dir)})
    assert code == 200
    _wait_idle(res["session_id"])
    argv = json.loads((env["record_dir"] / "argv.json").read_text(encoding="utf-8"))
    boss_prompt = argv[argv.index("--append-system-prompt") + 1]
    assert str(home / "work" / "santaclaude-work" / "plans") in boss_prompt
    assert "demoapp-work" not in boss_prompt


# ════════════════════════════════════════════════════════════════════════
# Feature: Chat Steer (POST /api/svc/chat/steer + stream-json stdin queue)
# ════════════════════════════════════════════════════════════════════════


def test_steer_a_plain_text_stream_json_and_flags(setup_test_env):
    """(a) Plain-text send writes a stream-json user line and command has --input-format stream-json and --replay-user-messages."""
    env = setup_test_env
    work_dir = env["projects_dir"] / "SteerA"
    work_dir.mkdir(parents=True, exist_ok=True)

    code, res = svc_chat.handle_post("send", {"prompt": "plain text prompt", "cwd": str(work_dir)})
    assert code == 200
    sid = res["session_id"]
    tc = _wait_idle(sid)
    assert tc["busy"] is False

    argv, stdin_raw = _records(env)
    assert "--input-format" in argv
    assert argv[argv.index("--input-format") + 1] == "stream-json"
    assert "--replay-user-messages" in argv
    lines = [line for line in stdin_raw.splitlines() if line.strip()]
    assert len(lines) == 1
    assert json.loads(lines[0]) == {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": "plain text prompt"}]},
    }


def test_steer_b_running_turn_receives_second_message_and_attachments(setup_test_env):
    """(b) /steer during a running turn returns 200 and the fake process receives the second message on stdin."""
    import server
    env = setup_test_env
    work_dir = env["projects_dir"] / "SteerB"
    work_dir.mkdir(parents=True, exist_ok=True)
    rec_dir = env["record_dir"]

    hold_result = rec_dir / "hold_result"
    hold_result.write_text("1", encoding="utf-8")

    code, res = svc_chat.handle_post("send", {
        "prompt": "__HOLD_BEFORE_RESULT__ first turn message",
        "cwd": str(work_dir),
    })
    assert code == 200
    sid = res["session_id"]

    # Wait for first message to be replayed while turn 1 is still running
    for _ in range(100):
        if (rec_dir / "replayed_1").exists():
            break
        time.sleep(0.02)
    assert (rec_dir / "replayed_1").exists()

    # Also test old->new session ID resolution on steer
    old_alias = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    with svc_chat._turn_lock:
        svc_chat._old_to_new_session_id[old_alias] = sid

    code_steer, res_steer = server.svc_dispatch("POST", "/api/svc/chat/steer", {
        "session_id": old_alias,
        "prompt": "second steered message",
        "attachments": [_attachment("extra.png", "image/png", TINY_PNG)],
    })
    assert code_steer == 200
    assert res_steer["status"] == "ok" and res_steer["steered"] is True
    assert res_steer["input_seq"] == 2
    assert res_steer["input_pid"] == svc_chat._session_states[sid].process.pid

    # Release turn 1 result; fake process will read message 2, replay it, and emit result #2
    hold_result.unlink(missing_ok=True)
    tc = _wait_idle(sid)
    assert tc["busy"] is False
    assert tc["result"]["num_turns"] == 2

    stdin_lines = json.loads((rec_dir / "stdin_lines.json").read_text(encoding="utf-8"))
    assert len(stdin_lines) == 2
    msg1 = json.loads(stdin_lines[0])
    msg2 = json.loads(stdin_lines[1])
    assert msg1["message"]["content"] == [{"type": "text", "text": "__HOLD_BEFORE_RESULT__ first turn message"}]
    assert [b["type"] for b in msg2["message"]["content"]] == ["image", "text"]
    assert msg2["message"]["content"][1]["text"].startswith("second steered message\n\nAttached files")


@pytest.mark.parametrize("attachments", [[], [_attachment("steer.png", "image/png", TINY_PNG)]])
def test_steer_mid_turn_transcript_and_ack(setup_test_env, attachments):
    env = setup_test_env
    hold_ack = env["record_dir"] / "hold_ack"
    hold_ack.write_text("1")
    code, res = svc_chat.handle_post("send", {
        "prompt": "__MID_TURN_STEER__ __EMIT_TOOL_RESULT_BEFORE_RESULT__",
        "cwd": str(env["projects_dir"]),
    })
    assert code == 200
    sid = res["session_id"]
    state = svc_chat._session_states[sid]
    pid = state.process.pid
    try:
        code, accepted = svc_chat.handle_post("steer", {
            "session_id": sid, "prompt": "steer survives reload", "attachments": attachments,
        })
        assert code == 200
        for _ in range(200):
            if (env["record_dir"] / "queued_2").exists():
                break
            time.sleep(0.01)
        assert (env["record_dir"] / "queued_2").exists()
        code, queued = svc_chat.handle_get("tail", {"session_id": [sid]})
    finally:
        hold_ack.unlink(missing_ok=True)
        done = _wait_idle(sid)
    assert code == 200
    # The transcript attachment is visible before the delayed replay ack.
    assert [m["uuid"] for m in queued["messages"]] == ["u-2"]
    assert queued["inputs_acked"] == 1 and queued["inputs_sent"] == 2
    assert accepted["input_seq"] == 2 and accepted["input_pid"] == pid
    assert done["inputs_acked"] == done["inputs_sent"] == 2
    assert done["input_pid"] == pid  # survives process cleanup for the final poll
    assert done["error"] is None and done["result"]["num_turns"] == 1
    for endpoint in ("tail", "history"):
        code, body = svc_chat.handle_get(endpoint, {"session_id": [sid]})
        steers = [m for m in body["messages"] if m["uuid"] == "u-2"]
        assert code == 200 and len(steers) == 1
        assert steers[0]["sender"] == "user" and steers[0]["steer"] is True
        assert steers[0]["blocks"][0]["type"] == ("image" if attachments else "text")
        assert any(b.get("text") == "steer survives reload" for b in steers[0]["blocks"])
    svc_chat._reset_memory_state()
    code, reloaded = svc_chat.handle_get("history", {"session_id": [sid]})
    assert code == 200 and sum(m["uuid"] == "u-2" for m in reloaded["messages"]) == 1


@pytest.mark.parametrize("prompt", ["plain steer", [{"type": "text", "text": "plain steer"}]])
def test_queued_command_normalization(prompt):
    record = {"type": "attachment", "uuid": "envelope", "attachment": {
        "type": "queued_command", "source_uuid": "source", "prompt": prompt,
    }}
    msg = svc_chat._normalize_message(record)
    assert msg["uuid"] == "source" and msg["sender"] == "user" and msg["steer"] is True
    assert msg["blocks"] == [{"type": "text", "text": "plain steer"}]
    assert svc_chat._normalize_message({**record, "isSidechain": True}) is None
    assert svc_chat._normalize_message({**record, "attachment": {"type": "other", "prompt": prompt}}) is None
    assert svc_chat._normalize_message({**record, "attachment": {"type": "queued_command", "prompt": None}}) is None


def test_steer_c_idle_unknown_malformed_and_validation(setup_test_env):
    """(c) /steer on an idle or unknown session returns 409/404 and malformed ids 400."""
    env = setup_test_env
    work_dir = env["projects_dir"] / "SteerC"
    work_dir.mkdir(parents=True, exist_ok=True)

    # Malformed session_id -> 400
    for bad_id in ("", "not-hex!", "../../etc/passwd", 123):
        code, res = svc_chat.handle_post("steer", {"session_id": bad_id, "prompt": "hi"})
        assert code == 400, f"expected 400 for {bad_id!r}, got {code}"

    # Unknown session_id -> 404
    unknown_sid = "00000000-1111-2222-3333-444455556666"
    code, res = svc_chat.handle_post("steer", {"session_id": unknown_sid, "prompt": "hi"})
    assert code == 404
    assert res["status"] == "error"

    # Register an idle session -> 409
    idle_sid = "11111111-2222-3333-4444-555566667777"
    svc_chat._save_registry({
        idle_sid: {
            "session_id": idle_sid,
            "title": "Idle Chat",
            "cwd": str(work_dir),
            "created": 1.0,
            "updated": 1.0,
        }
    })
    code, res = svc_chat.handle_post("steer", {"session_id": idle_sid, "prompt": "steer while idle"})
    assert code == 409
    assert res == {"status": "error", "steered": False, "message": "no running turn to steer"}

    # Empty prompt and no attachments -> 400
    code, res = svc_chat.handle_post("steer", {"session_id": idle_sid, "prompt": "   "})
    assert code == 400

    # Invalid attachment -> 400
    code, res = svc_chat.handle_post("steer", {
        "session_id": idle_sid,
        "prompt": "hi",
        "attachments": [{"name": "../bad.png", "mime": "image/png", "data_base64": "not-base64!"}],
    })
    assert code == 400


def test_steer_d_unacked_keeps_stdin_open_and_ignores_tool_result(setup_test_env):
    """(d) Process exits (busy -> False) after result when all inputs are acked, and does NOT
    close stdin when result arrives while a steered message is still un-acked (even if a
    tool_result user event was emitted before that result)."""
    env = setup_test_env
    work_dir = env["projects_dir"] / "SteerD"
    work_dir.mkdir(parents=True, exist_ok=True)
    rec_dir = env["record_dir"]

    hold_result = rec_dir / "hold_result"
    hold_read_2 = rec_dir / "hold_read_2"
    hold_result.write_text("1", encoding="utf-8")
    hold_read_2.write_text("1", encoding="utf-8")

    code, res = svc_chat.handle_post("send", {
        "prompt": "__HOLD_BEFORE_RESULT__ __EMIT_TOOL_RESULT_BEFORE_RESULT__ turn 1",
        "cwd": str(work_dir),
    })
    assert code == 200
    sid = res["session_id"]

    for _ in range(100):
        if (rec_dir / "replayed_1").exists():
            break
        time.sleep(0.02)
    assert (rec_dir / "replayed_1").exists()

    # Steer message 2 while turn 1 hasn't emitted result #1 yet and message 2 read is held
    code_s, res_s = svc_chat.handle_post("steer", {"session_id": sid, "prompt": "turn 2 steered"})
    assert code_s == 200
    assert res_s["steered"] is True

    state = svc_chat._session_states[sid]
    with svc_chat._turn_lock:
        assert state.inputs_sent == 2
        assert state.inputs_acked == 1
        assert state.input_closed is False

    # Release result #1 while message 2 is still un-read/un-acked (hold_read_2 exists).
    # Note: a tool_result user event was emitted before result #1; it MUST NOT count toward inputs_acked!
    hold_result.unlink(missing_ok=True)
    for _ in range(100):
        with svc_chat._turn_lock:
            if state.result is not None and state.result.get("num_turns") == 1:
                break
        time.sleep(0.02)

    with svc_chat._turn_lock:
        assert state.result is not None and state.result.get("num_turns") == 1
        assert state.inputs_acked == 1
        assert state.inputs_sent == 2
        assert state.input_closed is False
        assert state.busy is True

    # Now let fake claude read and replay message 2; result #2 will have inputs_acked == 2 == inputs_sent
    hold_read_2.unlink(missing_ok=True)
    tc = _wait_idle(sid)
    assert tc["busy"] is False
    assert tc["result"]["num_turns"] == 2
    with svc_chat._turn_lock:
        assert state.inputs_acked == 2
        assert state.inputs_sent == 2
        assert state.input_closed is True


def test_steer_e_stop_sets_input_closed_rejects_following_steer(setup_test_env):
    """(e) /stop during a turn sets input_closed so a following /steer returns 409."""
    env = setup_test_env
    work_dir = env["projects_dir"] / "SteerE"
    work_dir.mkdir(parents=True, exist_ok=True)

    code, res = svc_chat.handle_post("send", {"prompt": "__SLEEP_10__ long turn", "cwd": str(work_dir)})
    assert code == 200
    sid = res["session_id"]

    state = svc_chat._session_states[sid]
    with svc_chat._turn_lock:
        assert state.busy is True
        assert state.input_closed is False

    code_stop, res_stop = svc_chat.handle_post("stop", {"session_id": sid})
    assert code_stop == 200
    assert res_stop["stopped"] is True
    with svc_chat._turn_lock:
        assert state.input_closed is True

    # Even if called immediately after /stop, /steer sees input_closed == True and returns 409
    code_steer, res_steer = svc_chat.handle_post("steer", {"session_id": sid, "prompt": "too late"})
    assert code_steer == 409
    assert res_steer == {"status": "error", "steered": False, "message": "no running turn to steer"}

    tc = _wait_idle(sid)
    assert tc["busy"] is False


def test_steer_f_concurrent_steer_vs_result_race(setup_test_env):
    """(f) Concurrent /steer vs result race: run many steers in threads right as the result
    arrives and assert every 200-steer was actually written to stdin (none lost) and every
    rejected one got 409."""
    env = setup_test_env
    work_dir = env["projects_dir"] / "SteerF"
    work_dir.mkdir(parents=True, exist_ok=True)
    rec_dir = env["record_dir"]

    hold_result = rec_dir / "hold_result"
    hold_result.write_text("1", encoding="utf-8")

    code, res = svc_chat.handle_post("send", {
        "prompt": "__HOLD_BEFORE_RESULT__ race seed",
        "cwd": str(work_dir),
    })
    assert code == 200
    sid = res["session_id"]

    for _ in range(100):
        if (rec_dir / "replayed_1").exists():
            break
        time.sleep(0.02)
    assert (rec_dir / "replayed_1").exists()

    num_threads = 24
    barrier = threading.Barrier(num_threads + 1)
    outcomes: list[tuple[int, int, dict]] = []
    outcomes_lock = threading.Lock()

    def _steer_worker(idx: int):
        barrier.wait()
        if idx % 3 == 0:
            time.sleep(0.002 * (idx // 3))
        c, r = svc_chat.handle_post("steer", {"session_id": sid, "prompt": f"race-steer-{idx}"})
        with outcomes_lock:
            outcomes.append((idx, c, r))

    threads = [threading.Thread(target=_steer_worker, args=(i,)) for i in range(num_threads)]
    for t in threads:
        t.start()

    # Release result #1 at the exact moment the steer threads fire
    barrier.wait()
    hold_result.unlink(missing_ok=True)

    for t in threads:
        t.join(timeout=10)

    tc = _wait_idle(sid)
    assert tc["busy"] is False

    assert len(outcomes) == num_threads
    accepted = [f"race-steer-{idx}" for idx, c, r in outcomes if c == 200]
    rejected = [(idx, c, r) for idx, c, r in outcomes if c != 200]

    # Every non-200 response must be 409
    for idx, c, r in rejected:
        assert c == 409, f"steer {idx} returned unexpected status {c}: {r}"
        assert r["steered"] is False

    # Every 200-steer must have been written to stdin exactly once (none lost). A steer that landed after the
    # result closed stdin is queued and arrives in the follow-up process, merged into its first message.
    inputs = _all_inputs(env)
    written_texts = [part for _, msg in inputs for part in _text_of(msg).split("\n\n")]
    assert written_texts[0] == "__HOLD_BEFORE_RESULT__ race seed"
    assert sorted(written_texts[1:]) == sorted(accepted)
    assert len(written_texts) == 1 + len(accepted)
    for idx, c, r in outcomes:
        if c == 200:
            assert r["steered"] is True or (r["queued"] is True and r["queued_id"]), r



# ── result -> exit window: queued follow-ups (RCA chat-steer-409-window) ──
# The real CLI emits `result`, then needs ~0.6 s to exit. Inside that window the turn is busy but its stdin is
# closed: /steer and /send both answered 409. The fake's __EXIT_GATE__ holds that window open while `hold_exit`
# exists, so every test below drives the real handlers inside it.


def _until(fn, timeout: float = 10.0, what: str = "condition"):
    deadline = time.monotonic() + timeout
    while True:
        value = fn()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"{what} not met in {timeout}s")
        time.sleep(0.01)


def _all_inputs(env) -> list[tuple[int, dict]]:
    """Every stdin line of every fake process, in arrival order: (pid, parsed stream-json user line)."""
    path = env["record_dir"] / "inputs.jsonl"
    if not path.exists():
        return []
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        rec = json.loads(raw)
        out.append((rec["pid"], json.loads(rec["line"])))
    return out


def _argvs(env) -> list[dict]:
    path = env["record_dir"] / "argvs.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _text_of(msg: dict) -> str:
    return "".join(b["text"] for b in msg["message"]["content"] if b["type"] == "text")


def _open_exit_window(env, prompt: str = "__EXIT_GATE__ first turn", **body) -> str:
    """Start a turn and return once its result is processed (stdin closed) while the process has not exited."""
    (env["record_dir"] / "hold_exit").write_text("1", encoding="utf-8")
    code, res = svc_chat.handle_post("send", {"prompt": prompt, **body})
    assert code == 200, res
    sid = res["session_id"]
    _until(lambda: (env["record_dir"] / "at_exit_gate").exists(), what="fake at its exit gate")
    state = svc_chat._session_states[sid]

    def in_window():
        with svc_chat._turn_lock:
            return state.busy and state.input_closed and state.result is not None and state.process is not None
    _until(in_window, what="result processed, process still alive")
    return sid


def _wait_idle_long(sid: str, timeout: float = 15.0) -> dict:
    def idle():
        _, tc = svc_chat.handle_get("tail", {"session_id": [sid]})
        return tc if not tc["busy"] else None
    return _until(idle, timeout, what=f"{sid} idle")


def test_window_steer_and_send_are_queued_and_start_one_followup_turn(setup_test_env):
    """Regression (double 409): /steer and its /send fallback in the result->exit window are accepted, and ONE
    follow-up process gets both prompts, in acceptance order, as its first stdin message."""
    env = setup_test_env
    sid = _open_exit_window(env, cwd=str(env["projects_dir"]))
    first_pid = svc_chat._session_states[sid].process.pid
    try:
        code_s, steer = svc_chat.handle_post("steer", {"session_id": sid, "prompt": "steer in window"})
        code_q, sent = svc_chat.handle_post("send", {"session_id": sid, "prompt": "send in window"})
        _, during = svc_chat.handle_get("tail", {"session_id": [sid]})
    finally:
        (env["record_dir"] / "hold_exit").unlink(missing_ok=True)
    assert code_s == 200, steer
    assert steer["status"] == "ok" and steer["steered"] is False and steer["queued"] is True
    assert code_q == 200, sent
    assert sent["status"] == "ok" and sent["steered"] is False and sent["queued"] is True
    assert sent["session_id"] == sid and sent["busy"] is True
    ids = [steer["queued_id"], sent["queued_id"]]
    assert all(isinstance(i, str) and i for i in ids) and ids[0] != ids[1]
    assert during["busy"] is True and during["dropped_inputs"] == 0
    assert [(f["id"], f["status"], f["input_pid"], f["input_seq"]) for f in during["followup_inputs"]] == \
        [(ids[0], "queued", None, None), (ids[1], "queued", None, None)]

    done = _wait_idle_long(sid)
    inputs = _all_inputs(env)
    pids = list(dict.fromkeys(pid for pid, _ in inputs))
    assert len(pids) == 2 and pids[0] == first_pid
    second = [msg for pid, msg in inputs if pid == pids[1]]
    assert len(second) == 1  # one aggregated first stdin message, not one process per prompt
    assert _text_of(second[0]) == "steer in window\n\nsend in window"
    argv2 = _argvs(env)[-1]["argv"]
    assert argv2[argv2.index("--resume") + 1] == sid and "--session-id" not in argv2
    assert done["error"] is None and done["dropped_inputs"] == 0
    assert done["input_pid"] == pids[1] and done["inputs_sent"] == done["inputs_acked"] == 1
    assert [(f["id"], f["status"], f["input_pid"], f["input_seq"]) for f in done["followup_inputs"]] == \
        [(ids[0], "delivered", pids[1], 1), (ids[1], "delivered", pids[1], 1)]

    # The acknowledgement is kept after yet another process begins (its own counters restart at 0).
    code, res = svc_chat.handle_post("send", {"session_id": sid, "prompt": "third turn"})
    assert code == 200, res
    later = _wait_idle_long(sid)
    assert later["input_pid"] not in pids
    assert [(f["id"], f["status"], f["input_pid"], f["input_seq"]) for f in later["followup_inputs"]] == \
        [(ids[0], "delivered", pids[1], 1), (ids[1], "delivered", pids[1], 1)]


def test_window_followup_keeps_images_nonimage_add_dir_and_registry_config(setup_test_env):
    env = setup_test_env
    work_dir = env["projects_dir"] / "FollowCfg"
    work_dir.mkdir()
    sid = "44444444-aaaa-bbbb-cccc-444444444444"
    svc_chat._save_registry({sid: {"session_id": sid, "title": "cfg", "cwd": str(work_dir), "model": "stored-m1",
                                   "effort": "high", "mcp": True, "permission_mode": "acceptEdits",
                                   "created": 1.0, "updated": 1.0}})
    _open_exit_window(env, session_id=sid)
    try:
        c1, r1 = svc_chat.handle_post("steer", {"session_id": sid, "prompt": "first",
                                                "attachments": [_attachment("pic.png", "image/png", TINY_PNG)]})
        c2, r2 = svc_chat.handle_post("send", {"session_id": sid, "prompt": "second", "model": "picked-m2",
                                               "attachments": [_attachment("data.csv", "text/csv", b"a,b\n1,2\n")]})
        c3, r3 = svc_chat.handle_post("steer", {"session_id": sid, "prompt": "third"})
    finally:
        (env["record_dir"] / "hold_exit").unlink(missing_ok=True)
    assert (c1, c2, c3) == (200, 200, 200), (r1, r2, r3)
    assert r1["queued"] and r2["queued"] and r3["queued"]
    done = _wait_idle_long(sid)
    assert done["error"] is None

    argv = _argvs(env)[-1]["argv"]
    upload_dir = env["state_dir"] / "uploads" / sid
    assert argv[argv.index("--resume") + 1] == sid
    assert argv[argv.index("--model") + 1] == "picked-m2"  # the queued /send's model choice
    assert argv[argv.index("--effort") + 1] == "high"
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert "--strict-mcp-config" not in argv  # mcp True kept from the registry
    assert argv[argv.index("--add-dir") + 1] == str(upload_dir)
    reg = svc_chat._load_registry()[sid]
    assert (reg["model"], reg["effort"], reg["mcp"], reg["permission_mode"]) == \
        ("picked-m2", "high", True, "acceptEdits")

    pids = list(dict.fromkeys(pid for pid, _ in _all_inputs(env)))
    follow = [msg for pid, msg in _all_inputs(env) if pid == pids[-1]]
    assert len(pids) == 2 and len(follow) == 1
    content = follow[0]["message"]["content"]
    assert [b["type"] for b in content] == ["image", "text"]
    assert content[0]["source"]["data"] == base64.b64encode(TINY_PNG).decode()
    text = content[1]["text"]
    assert text.startswith("first\n\nsecond\n\nthird\n\nAttached files")
    assert "(image/png, %d bytes)" % len(TINY_PNG) in text and "(text/csv, 8 bytes)" in text
    assert sorted(p.read_bytes() for p in upload_dir.iterdir()) == sorted([TINY_PNG, b"a,b\n1,2\n"])
    assert [f["status"] for f in done["followup_inputs"]] == ["delivered"] * 3


def test_stop_drops_queued_followups_and_never_sends_them(setup_test_env):
    env = setup_test_env
    sid = _open_exit_window(env, cwd=str(env["projects_dir"]))
    try:
        c1, r1 = svc_chat.handle_post("steer", {"session_id": sid, "prompt": "dropped one",
                                                "attachments": [_attachment("gone.png", "image/png", TINY_PNG)]})
        c2, r2 = svc_chat.handle_post("send", {"session_id": sid, "prompt": "dropped two"})
        assert (c1, c2) == (200, 200), (r1, r2)
        code, stop = svc_chat.handle_post("stop", {"session_id": sid})
        assert code == 200 and stop["stopped"] is True
        assert stop["dropped_inputs"] == 2 and stop["dropped_ids"] == [r1["queued_id"], r2["queued_id"]]
        # After Stop nothing more is accepted for this turn: steer and send stay 409 until it is idle.
        c3, r3 = svc_chat.handle_post("steer", {"session_id": sid, "prompt": "after stop"})
        assert c3 == 409 and r3 == {"status": "error", "steered": False, "message": "no running turn to steer"}
    finally:
        (env["record_dir"] / "hold_exit").unlink(missing_ok=True)
    done = _wait_idle_long(sid)
    time.sleep(0.5)  # a follow-up would have started by now
    assert len({pid for pid, _ in _all_inputs(env)}) == 1
    assert not any("dropped" in _text_of(m) for _, m in _all_inputs(env))
    assert len(_argvs(env)) == 1
    assert done["dropped_inputs"] == 2
    assert [(f["id"], f["status"]) for f in done["followup_inputs"]] == \
        [(r1["queued_id"], "dropped"), (r2["queued_id"], "dropped")]
    # the dropped steer's saved upload is removed (never shown in any transcript)
    upload_dir = env["state_dir"] / "uploads" / sid
    assert not upload_dir.exists() or not list(upload_dir.iterdir())


def test_stop_during_followup_handoff_drops_reserved_input(setup_test_env, monkeypatch):
    """Stop after the old process exited but before the follow-up process is installed: the reserved input is
    dropped, the spawned follow-up never receives it, and the chat goes idle."""
    import subprocess as sp
    env = setup_test_env
    real_popen = sp.Popen
    calls: list[int] = []
    at_spawn, release = threading.Event(), threading.Event()

    def gated_popen(*a, **kw):
        calls.append(1)
        if len(calls) == 2:
            at_spawn.set()
            release.wait(10)
        return real_popen(*a, **kw)
    monkeypatch.setattr(sp, "Popen", gated_popen)

    sid = _open_exit_window(env, cwd=str(env["projects_dir"]))
    code, queued = svc_chat.handle_post("steer", {"session_id": sid, "prompt": "reserved then stopped"})
    assert code == 200 and queued["queued"] is True, queued
    (env["record_dir"] / "hold_exit").unlink()
    try:
        assert at_spawn.wait(10), "follow-up spawn never started"
        _, mid = svc_chat.handle_get("tail", {"session_id": [sid]})
        assert mid["busy"] is True  # reserved: never idle between the turns
        code, stop = svc_chat.handle_post("stop", {"session_id": sid})
        assert code == 200 and stop["stopped"] is True
        assert stop["dropped_inputs"] == 1 and stop["dropped_ids"] == [queued["queued_id"]]
    finally:
        release.set()
    done = _wait_idle_long(sid)
    time.sleep(0.3)
    assert len({pid for pid, _ in _all_inputs(env)}) == 1
    assert not any("reserved then stopped" in _text_of(m) for _, m in _all_inputs(env))
    assert done["dropped_inputs"] == 1
    assert [(f["id"], f["status"]) for f in done["followup_inputs"]] == [(queued["queued_id"], "dropped")]
    code, res = svc_chat.handle_post("send", {"session_id": sid, "prompt": "fresh after stop"})
    assert code == 200 and not res.get("queued"), res
    _wait_idle_long(sid)
    assert _text_of(_all_inputs(env)[-1][1]) == "fresh after stop"


def test_idle_and_running_turns_keep_their_answers(setup_test_env):
    """Unchanged: steer on an idle chat is 409; send while a turn is still running (stdin open) is 409."""
    env = setup_test_env
    code, res = svc_chat.handle_post("send", {"prompt": "__SLEEP_10__ running", "cwd": str(env["projects_dir"])})
    assert code == 200
    sid = res["session_id"]
    try:
        code, busy = svc_chat.handle_post("send", {"session_id": sid, "prompt": "while running"})
        assert code == 409 and busy == {"status": "error", "message": "a turn is already running for this chat"}
    finally:
        svc_chat.handle_post("stop", {"session_id": sid})
    _wait_idle_long(sid)
    code, res = svc_chat.handle_post("steer", {"session_id": sid, "prompt": "idle"})
    assert code == 409 and res == {"status": "error", "steered": False, "message": "no running turn to steer"}


def test_followup_bus_tokens_ride_one_input_event_with_one_ack(setup_test_env, monkeypatch):
    import collections
    env = setup_test_env
    sink: collections.deque = collections.deque()
    monkeypatch.setattr(svc_chat, "_bus_sinks", (sink,))
    sid = _open_exit_window(env, cwd=str(env["projects_dir"]))
    try:
        c1, _ = svc_chat.handle_post_steer({"session_id": sid, "prompt": "mail one"}, _bus={"token": "tok-a"})
        c2, _ = svc_chat.handle_post("steer", {"session_id": sid, "prompt": "human"})
        c3, _ = svc_chat.handle_post_send({"session_id": sid, "prompt": "mail two"}, _bus={"token": "tok-b"})
        assert (c1, c2, c3) == (200, 200, 200)
    finally:
        (env["record_dir"] / "hold_exit").unlink(missing_ok=True)
    _wait_idle_long(sid)
    pids = list(dict.fromkeys(pid for pid, _ in _all_inputs(env)))
    assert len(pids) == 2
    evs = [e for e in sink if e.get("pid") == pids[1]]
    inputs = [e for e in evs if e["kind"] == "input"]
    assert len(inputs) == 1
    assert inputs[0]["seq"] == 1 and inputs[0]["tokens"] == ["tok-a", None, "tok-b"]
    assert inputs[0]["token"] == "tok-a"  # older readers still correlate the first one
    assert [e["acked"] for e in evs if e["kind"] == "ack"] == [1]
    first_exit = next(i for i, e in enumerate(sink) if e["kind"] == "exit" and e["pid"] == pids[0])
    assert first_exit < list(sink).index(inputs[0])  # the old turn ends before the follow-up starts


@pytest.mark.parametrize("round_", range(3))
def test_window_concurrent_steer_send_and_handoff_lose_nothing(setup_test_env, round_):
    """Steers and sends race the window, the exit, the hand-over and the follow-up's own running turn. Every 200
    reaches stdin exactly once; every refusal is a 409 that reached nothing; nothing is left queued."""
    env = setup_test_env
    sid = _open_exit_window(env, cwd=str(env["projects_dir"]))
    n = 16
    barrier = threading.Barrier(n + 1)
    outcomes: list[tuple[str, int, dict]] = []
    lock = threading.Lock()

    def racer(i: int):
        barrier.wait()
        time.sleep(0.003 * (i % 6))
        text = f"mix-{i}"
        if i % 2:
            c, r = svc_chat.handle_post("send", {"session_id": sid, "prompt": text})
        else:
            c, r = svc_chat.handle_post("steer", {"session_id": sid, "prompt": text})
        with lock:
            outcomes.append((text, c, r))

    threads = [threading.Thread(target=racer, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    barrier.wait()
    (env["record_dir"] / "hold_exit").unlink()
    for t in threads:
        t.join(10)
    done = _wait_idle_long(sid, timeout=30)
    assert len(outcomes) == n
    for text, c, r in outcomes:
        assert c in (200, 409), (text, c, r)
    written = [part for _, msg in _all_inputs(env)[1:] for part in _text_of(msg).split("\n\n")]
    accepted = sorted(t for t, c, _ in outcomes if c == 200)
    assert sorted(written) == accepted
    assert any(r.get("queued") for _, c, r in outcomes if c == 200)  # the window really was hit
    assert all(f["status"] == "delivered" for f in done["followup_inputs"]), done["followup_inputs"]
    assert done["dropped_inputs"] == 0 and done["error"] is None


# ==============================================================================
# Feature: Approach A — Reuse-Process Interrupt-and-Steer (Pi + Claude CLI)
# ==============================================================================

def _install_interrupt_pi(tmp_path, setup_test_env, monkeypatch):
    """Fake pi RPC binary supporting scripted mid-turn aborts, races, crashes, and multi-turn reuse."""
    record = setup_test_env["record_dir"]
    exe = tmp_path / "fake-pi-interrupt"
    exe.write_text(f'''#!{sys.executable}
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
sid = args[args.index('--session-id') + 1]
folder = Path(args[args.index('--session-dir') + 1]); folder.mkdir(parents=True, exist_ok=True)
record = Path({str(record)!r})
pid = os.getpid()

def emit(kind, **fields):
    print(json.dumps(dict(type=kind, **fields)), flush=True)

def entry(kind, **fields):
    with (folder / ('date_' + sid + '.jsonl')).open('a') as f:
        print(json.dumps(dict(type=kind, **fields)), file=f)

def msg(role, content, **fields):
    m = dict(role=role, content=content, **fields)
    entry('message', message=m, id=f'{{role}}-{{time.time_ns()}}', timestamp='now')
    emit('message_start', message=m)
    emit('message_end', message=m)

in_flight = False
current_prompt = ''
for line in sys.stdin:
    req = json.loads(line)
    with (record / 'pi-events.jsonl').open('a') as f:
        print(json.dumps(dict(pid=pid, req=req)), file=f)
    kind = req['type']
    if kind == 'prompt':
        current_prompt = req['message']
        msg('user', [dict(type='text', text=current_prompt), *req.get('images', [])])
        if current_prompt.startswith('hold'):
            in_flight = True
            emit('message_start', message={{'role': 'assistant'}})
            emit('message_update', assistantMessageEvent={{'type': 'text_delta', 'contentIndex': 0, 'delta': 'working...'}})
            if current_prompt == 'hold-settle-before-abort':
                # Wait until the test creates the release flag, then finish naturally BEFORE reading abort.
                flag = record / 'settle_now'
                deadline = time.monotonic() + 5
                while not flag.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                msg('assistant', [dict(type='text', text='natural finish')], stopReason='stop')
                emit('agent_settled', aborted=False)
                in_flight = False
        else:
            msg('assistant', [dict(type='text', text='reply:' + current_prompt)], stopReason='stop',
                usage={{'cost': {{'total': 0.05}}}})
            emit('agent_settled', aborted=False)
            in_flight = False
    elif kind == 'steer':
        msg('user', [dict(type='text', text=req['message'])])
        msg('assistant', [dict(type='text', text='steered:' + req['message'])], stopReason='stop')
        emit('agent_settled', aborted=False)
        in_flight = False
    elif kind == 'abort':
        if current_prompt == 'hold-crash-on-abort':
            sys.exit(1)
        if not req.get('id'):
            break
        if (record / 'hold_abort').exists():
            deadline = time.monotonic() + 5
            while (record / 'hold_abort').exists() and time.monotonic() < deadline:
                time.sleep(0.01)
        if in_flight:
            msg('assistant', [], stopReason='aborted', errorMessage='This operation was aborted')
            emit('agent_settled', aborted=True)
            in_flight = False
        emit('response', command='abort', id=req['id'], success=True)
''')
    exe.chmod(0o755)
    monkeypatch.setattr(svc_chat, "PI_BIN", str(exe))
    svc_chat.CONFIG_PATH.write_text('{"engine_policy":{"default_cli":"pi"}}')
    return record


def _install_interrupt_claude(tmp_path, setup_test_env, monkeypatch, *, order="ack_first", error_ack=False):
    """Fake claude stream-json binary supporting control_request(interrupt) + multi-turn reuse."""
    record = setup_test_env["record_dir"]
    projects_dir = setup_test_env["claude_projects"]
    exe = tmp_path / "fake-claude-interrupt"
    exe.write_text(f'''#!{sys.executable}
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
sid = args[args.index('--session-id') + 1] if '--session-id' in args else args[args.index('--resume') + 1]
record = Path({str(record)!r})
proj_dir = Path({str(projects_dir)!r}) / "interrupt-proj"
proj_dir.mkdir(parents=True, exist_ok=True)
transcript = proj_dir / f"{{sid}}.jsonl"
pid = os.getpid()
order = {order!r}
error_ack = {error_ack!r}

def emit(obj):
    print(json.dumps(obj), flush=True)

def append_t(obj):
    with transcript.open('a') as f:
        print(json.dumps(obj), file=f)

emit({{"type": "system", "subtype": "init", "session_id": sid}})
in_flight = False
turn_idx = 0
for line in sys.stdin:
    req = json.loads(line)
    with (record / 'claude-events.jsonl').open('a') as f:
        print(json.dumps(dict(pid=pid, req=req)), file=f)
    rtype = req.get('type')
    if rtype == 'user':
        turn_idx += 1
        content = req['message']['content']
        text = next((b['text'] for b in content if b.get('type') == 'text'), '') if isinstance(content, list) else str(content)
        append_t({{"type": "user", "uuid": f"u-{{pid}}-{{turn_idx}}", "message": {{"role": "user", "content": content}}}})
        emit({{"type": "user", "message": req['message'], "session_id": sid, "isReplay": True}})
        if text.startswith('hold'):
            in_flight = True
            emit({{"type": "stream_event", "event": {{"type": "content_block_start", "index": 0, "content_block": {{"type": "text", "text": ""}}}}}})
            emit({{"type": "stream_event", "event": {{"type": "content_block_delta", "index": 0, "delta": {{"type": "text_delta", "text": "thinking..."}}}}}})
        else:
            append_t({{"type": "assistant", "uuid": f"a-{{pid}}-{{turn_idx}}", "message": {{"role": "assistant", "content": [{{"type": "text", "text": "reply:" + text}}]}}}})
            emit({{"type": "assistant", "message": {{"role": "assistant", "stop_reason": "end_turn", "content": [{{"type": "text", "text": "reply:" + text}}]}}}})
            emit({{"type": "result", "is_error": False, "duration_ms": 10, "num_turns": 1, "total_cost_usd": 0.01}})
            in_flight = False
    elif rtype == 'control_request' and (req.get('request') or {{}}).get('subtype') == 'interrupt':
        rid = req['request_id']
        if error_ack:
            emit({{"type": "control_response", "response": {{"subtype": "error", "request_id": rid, "error": "unsupported"}}}})
            continue
        ack = {{"type": "control_response", "response": {{"subtype": "success", "request_id": rid}}}}
        res = {{"type": "result", "is_error": True, "duration_ms": 5, "num_turns": 1, "total_cost_usd": 0.0}}
        if order == 'result_first':
            if in_flight:
                emit(res)
                in_flight = False
            emit(ack)
        else:
            emit(ack)
            if in_flight:
                emit(res)
                in_flight = False
''')
    exe.chmod(0o755)
    monkeypatch.setattr(svc_chat, "CLAUDE_BIN", str(exe))
    svc_chat.CONFIG_PATH.write_text('{"engine_policy":{"default_cli":"claude"}}')
    return record


def _wait_acked(sid: str, target: int, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        tail = svc_chat.handle_get("tail", {"session_id": [sid]})[1]
        if tail["inputs_acked"] >= target:
            return tail
        time.sleep(0.02)
    raise AssertionError(f"inputs_acked did not reach {target}: {tail}")


def test_pi_interrupt_steer_reuses_process(tmp_path, setup_test_env, monkeypatch):
    record = _install_interrupt_pi(tmp_path, setup_test_env, monkeypatch)
    sink = []
    monkeypatch.setattr(svc_chat, "_bus_sinks", (sink,))
    cwd = str(setup_test_env["projects_dir"])
    status, res = svc_chat.handle_post_send({"cwd": cwd, "prompt": "hold-first"})
    assert status == 200 and res["cli"] == "pi"
    sid = res["session_id"]
    t1 = _wait_acked(sid, 1)
    first_pid = t1["input_pid"]

    code, steer = svc_chat.handle_post_steer({"session_id": sid, "prompt": "new-direction", "interrupt": True})
    assert code == 200 and steer["steered"] is True and steer["interrupted"] is True
    assert steer["input_seq"] == 2 and steer["input_pid"] == first_pid

    done = _wait_idle(sid)
    assert not done["busy"] and done["error"] is None and done["inputs_acked"] == 2
    assert done["interrupting"] is False

    events = [json.loads(l) for l in (record / "pi-events.jsonl").read_text().splitlines()]
    assert len({e["pid"] for e in events}) == 1 and events[0]["pid"] == first_pid
    assert [e["req"]["type"] for e in events] == ["prompt", "abort", "prompt"]
    assert events[1]["req"]["id"].startswith("int-")
    assert events[2]["req"]["message"] == "new-direction"
    # Aborted turn's result must be suppressed from bus; only the final turn emits result.
    bus_results = [e for e in sink if e["kind"] == "result"]
    assert len(bus_results) == 1 and bus_results[0]["is_error"] is False


def test_pi_interrupt_steer_race_turn_settled_before_abort(tmp_path, setup_test_env, monkeypatch):
    record = _install_interrupt_pi(tmp_path, setup_test_env, monkeypatch)
    cwd = str(setup_test_env["projects_dir"])
    sid = svc_chat.handle_post_send({"cwd": cwd, "prompt": "hold-settle-before-abort"})[1]["session_id"]
    first_pid = _wait_acked(sid, 1)["input_pid"]

    # Send interrupt while Turn 1 is still waiting on settle_now; Turn 1 then finishes naturally BEFORE reading abort.
    code, steer = svc_chat.handle_post_steer({"session_id": sid, "prompt": "after-race", "interrupt": True})
    assert code == 200 and steer["interrupted"] is True
    (record / "settle_now").write_text("go")

    done = _wait_idle(sid)
    assert not done["busy"] and done["error"] is None and done["inputs_acked"] == 2
    events = [json.loads(l) for l in (record / "pi-events.jsonl").read_text().splitlines()]
    assert len({e["pid"] for e in events}) == 1 and events[0]["pid"] == first_pid
    assert [e["req"]["type"] for e in events] == ["prompt", "abort", "prompt"]
    assert events[2]["req"]["message"] == "after-race"


def test_pi_interrupt_steer_twice_same_process(tmp_path, setup_test_env, monkeypatch):
    record = _install_interrupt_pi(tmp_path, setup_test_env, monkeypatch)
    cwd = str(setup_test_env["projects_dir"])
    sid = svc_chat.handle_post_send({"cwd": cwd, "prompt": "hold-1"})[1]["session_id"]
    first_pid = _wait_acked(sid, 1)["input_pid"]

    c1, r1 = svc_chat.handle_post_steer({"session_id": sid, "prompt": "hold-2", "interrupt": True})
    assert c1 == 200 and r1["interrupted"] is True and r1["input_seq"] == 2
    _wait_acked(sid, 2)

    c2, r2 = svc_chat.handle_post_steer({"session_id": sid, "prompt": "final-3", "interrupt": True})
    assert c2 == 200 and r2["interrupted"] is True and r2["input_seq"] == 3 and r2["input_pid"] == first_pid

    done = _wait_idle(sid)
    assert not done["busy"] and done["error"] is None and done["inputs_acked"] == 3
    events = [json.loads(l) for l in (record / "pi-events.jsonl").read_text().splitlines()]
    assert len({e["pid"] for e in events}) == 1
    assert [e["req"]["type"] for e in events] == ["prompt", "abort", "prompt", "abort", "prompt"]


def test_pi_interrupt_rapid_second_steer_queues_and_flushes_in_order(tmp_path, setup_test_env, monkeypatch):
    record = _install_interrupt_pi(tmp_path, setup_test_env, monkeypatch)
    (record / "hold_abort").write_text("1")
    cwd = str(setup_test_env["projects_dir"])
    sid = svc_chat.handle_post_send({"cwd": cwd, "prompt": "hold-1"})[1]["session_id"]
    first_pid = _wait_acked(sid, 1)["input_pid"]

    c1, r1 = svc_chat.handle_post_steer({"session_id": sid, "prompt": "hold-after-abort", "interrupt": True})
    assert c1 == 200 and r1["interrupted"] is True
    assert svc_chat.handle_get("tail", {"session_id": [sid]})[1]["interrupting"] is True

    # Rapid second steer while abort is still unwinding -> queued, then flushed strictly AFTER prompt 2 on same PID.
    c2, r2 = svc_chat.handle_post_steer({"session_id": sid, "prompt": "follow-on", "interrupt": True})
    assert c2 == 200 and r2["queued"] is True and r2["steered"] is False

    (record / "hold_abort").unlink()
    done = _wait_idle(sid)
    assert not done["busy"] and done["error"] is None and done["inputs_acked"] == 3
    events = [json.loads(l) for l in (record / "pi-events.jsonl").read_text().splitlines()]
    assert len({e["pid"] for e in events}) == 1 and events[0]["pid"] == first_pid
    assert [e["req"]["type"] for e in events] == ["prompt", "abort", "prompt", "steer"]
    assert events[2]["req"]["message"] == "hold-after-abort"
    assert events[3]["req"]["message"] == "follow-on"


def test_pi_interrupt_stop_drops_pending_and_unlinks_attachments(tmp_path, setup_test_env, monkeypatch):
    record = _install_interrupt_pi(tmp_path, setup_test_env, monkeypatch)
    (record / "hold_abort").write_text("1")
    cwd = str(setup_test_env["projects_dir"])
    sid = svc_chat.handle_post_send({"cwd": cwd, "prompt": "hold-1"})[1]["session_id"]
    _wait_acked(sid, 1)

    c1, r1 = svc_chat.handle_post_steer({
        "session_id": sid, "prompt": "cancel-me", "interrupt": True, "attachments": [_attachment("drop.png")],
    })
    assert c1 == 200 and r1["interrupted"] is True
    uploads = list(svc_chat._uploads_dir(sid).glob("*drop.png"))
    assert len(uploads) == 1

    code, stop_res = svc_chat.handle_post_stop({"session_id": sid})
    (record / "hold_abort").unlink(missing_ok=True)
    assert code == 200 and stop_res["stopped"] is True and stop_res["dropped_inputs"] == 1
    assert not uploads[0].exists()
    done = _wait_idle(sid)
    assert not done["busy"] and done["error"] is None and done["dropped_inputs"] >= 1


def test_pi_interrupt_unexpected_exit_rolls_over_to_followup(tmp_path, setup_test_env, monkeypatch):
    record = _install_interrupt_pi(tmp_path, setup_test_env, monkeypatch)
    cwd = str(setup_test_env["projects_dir"])
    sid = svc_chat.handle_post_send({"cwd": cwd, "prompt": "hold-crash-on-abort"})[1]["session_id"]
    first_pid = _wait_acked(sid, 1)["input_pid"]

    c1, r1 = svc_chat.handle_post_steer({"session_id": sid, "prompt": "survives-crash", "interrupt": True})
    assert c1 == 200 and r1["interrupted"] is True

    done = _wait_idle(sid)
    assert not done["busy"] and done["error"] is None
    events = [json.loads(l) for l in (record / "pi-events.jsonl").read_text().splitlines()]
    pids = list(dict.fromkeys(e["pid"] for e in events))
    assert len(pids) == 2 and pids[0] == first_pid
    second_proc_prompts = [e["req"]["message"] for e in events if e["pid"] == pids[1] and e["req"]["type"] == "prompt"]
    assert second_proc_prompts == ["survives-crash"]


@pytest.mark.parametrize("order", ["ack_first", "result_first"])
def test_claude_interrupt_steer_reuses_process(tmp_path, setup_test_env, monkeypatch, order):
    record = _install_interrupt_claude(tmp_path, setup_test_env, monkeypatch, order=order)
    sink = []
    monkeypatch.setattr(svc_chat, "_bus_sinks", (sink,))
    cwd = str(setup_test_env["projects_dir"])
    status, res = svc_chat.handle_post_send({"cwd": cwd, "prompt": "hold-claude"})
    assert status == 200 and res["cli"] == "claude"
    sid = res["session_id"]
    first_pid = _wait_acked(sid, 1)["input_pid"]

    code, steer = svc_chat.handle_post_steer({"session_id": sid, "prompt": "pivot-now", "interrupt": True})
    assert code == 200 and steer["steered"] is True and steer["interrupted"] is True
    assert steer["input_seq"] == 2 and steer["input_pid"] == first_pid

    done = _wait_idle(sid)
    assert not done["busy"] and done["error"] is None and done["inputs_acked"] == 2
    assert done["interrupting"] is False

    events = [json.loads(l) for l in (record / "claude-events.jsonl").read_text().splitlines()]
    assert len({e["pid"] for e in events}) == 1 and events[0]["pid"] == first_pid
    assert [e["req"]["type"] for e in events] == ["user", "control_request", "user"]
    assert events[1]["req"]["request"]["subtype"] == "interrupt"
    assert events[2]["req"]["message"]["content"][-1]["text"] == "pivot-now"
    # Only the final turn's result reaches agent_watcher.
    bus_results = [e for e in sink if e["kind"] == "result"]
    assert len(bus_results) == 1 and bus_results[0]["is_error"] is False


def test_claude_interrupt_steer_error_fallback(tmp_path, setup_test_env, monkeypatch):
    record = _install_interrupt_claude(tmp_path, setup_test_env, monkeypatch, error_ack=True)
    cwd = str(setup_test_env["projects_dir"])
    sid = svc_chat.handle_post_send({"cwd": cwd, "prompt": "hold-claude"})[1]["session_id"]
    first_pid = _wait_acked(sid, 1)["input_pid"]

    code, steer = svc_chat.handle_post_steer({"session_id": sid, "prompt": "fallback-prompt", "interrupt": True})
    assert code == 200 and steer["interrupted"] is True

    done = _wait_idle(sid)
    assert not done["busy"] and done["error"] is None and done["inputs_acked"] == 2
    events = [json.loads(l) for l in (record / "claude-events.jsonl").read_text().splitlines()]
    assert len({e["pid"] for e in events}) == 1 and events[0]["pid"] == first_pid
    assert [e["req"]["type"] for e in events] == ["user", "control_request", "user"]


def test_claude_interrupt_steer_twice_same_process(tmp_path, setup_test_env, monkeypatch):
    record = _install_interrupt_claude(tmp_path, setup_test_env, monkeypatch, order="ack_first")
    cwd = str(setup_test_env["projects_dir"])
    sid = svc_chat.handle_post_send({"cwd": cwd, "prompt": "hold-1"})[1]["session_id"]
    first_pid = _wait_acked(sid, 1)["input_pid"]

    assert svc_chat.handle_post_steer({"session_id": sid, "prompt": "hold-2", "interrupt": True})[1]["interrupted"] is True
    _wait_acked(sid, 2)
    assert svc_chat.handle_post_steer({"session_id": sid, "prompt": "done-3", "interrupt": True})[1]["interrupted"] is True

    done = _wait_idle(sid)
    assert not done["busy"] and done["error"] is None and done["inputs_acked"] == 3
    events = [json.loads(l) for l in (record / "claude-events.jsonl").read_text().splitlines()]
    assert len({e["pid"] for e in events}) == 1 and events[0]["pid"] == first_pid
    assert [e["req"]["type"] for e in events] == ["user", "control_request", "user", "control_request", "user"]


@pytest.mark.parametrize("cli", ["pi", "claude"])
def test_bus_mail_never_hard_interrupts(tmp_path, setup_test_env, monkeypatch, cli):
    if cli == "pi":
        record = _install_interrupt_pi(tmp_path, setup_test_env, monkeypatch)
        ev_file = record / "pi-events.jsonl"
    else:
        record = _install_interrupt_claude(tmp_path, setup_test_env, monkeypatch)
        ev_file = record / "claude-events.jsonl"
    cwd = str(setup_test_env["projects_dir"])
    sid = svc_chat.handle_post_send({"cwd": cwd, "prompt": "hold-work"})[1]["session_id"]
    _wait_acked(sid, 1)

    code, res = svc_chat.handle_post_steer(
        {"session_id": sid, "prompt": "mail-note", "interrupt": True},
        _bus={"token": "mail-tok-1"},
    )
    assert code == 200 and res["steered"] is True and not res.get("interrupted")
    done = _wait_idle(sid)
    assert not done["busy"] and done["error"] is None and done["inputs_acked"] == 2
    events = [json.loads(l) for l in ev_file.read_text().splitlines()]
    if cli == "pi":
        assert [e["req"]["type"] for e in events] == ["prompt", "steer"]
    else:
        assert [e["req"]["type"] for e in events] == ["user", "user"]


@pytest.fixture
def fake_maki(setup_test_env, monkeypatch, tmp_path):
    exe = tmp_path / 'maki'
    exe.write_text(f'#!{sys.executable}\n' + r'''
import json, os, sys, uuid
from pathlib import Path
record = Path(os.environ['FAKE_RECORD_DIR'])
args = sys.argv[1:]
sid = args[args.index('--session-id' if '--session-id' in args else '--resume') + 1]
pid = os.getpid()
keys = ('XDG_CONFIG_HOME', 'XDG_STATE_HOME', 'XDG_DATA_HOME', 'CLAUDE_CODE_SESSION_ID', 'SANTA_MAKI_GATEWAY_KEY', 'SANTA_MAKI_MODEL', 'SANTA_DASHBOARD_CHAT', 'SANTA_NO_SPAWN_DAEMONS')
def log(name, value):
    with (record / name).open('a') as f:
        print(json.dumps(value), file=f, flush=True)
log('maki-starts', dict(pid=pid, argv=args, env={k: os.environ.get(k) for k in keys}))
alphabet = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'
raw = uuid.UUID(sid).bytes
n = int.from_bytes(raw, 'big'); encoded = ''
while n:
    n, r = divmod(n, 58); encoded = alphabet[r] + encoded
encoded = '1' * (len(raw) - len(raw.lstrip(b'\0'))) + encoded
folder = Path(os.environ['XDG_STATE_HOME']) / 'maki' / 'sessions'
folder.mkdir(parents=True, exist_ok=True)
transcript = folder / (encoded + '.jsonl')
def entry(t, **fields):
    with transcript.open('a') as f:
        print(json.dumps(dict(t=t, **fields)), file=f, flush=True)
def msg(role, content, ident):
    entry('msg', id=ident, d=dict(role=role, id=ident, created_at='now', content=content))
def emit(kind, **fields):
    print(json.dumps(dict(type=kind, **fields)), flush=True)
def stream():
    emit('stream_event', event=dict(type='message_start'))
    emit('stream_event', event=dict(type='content_block_start', index=0, content_block=dict(type='text', text='')))
    emit('stream_event', event=dict(type='content_block_delta', index=0, delta=dict(type='text_delta', text='working')))
def finish(text, ident):
    blocks = [dict(type='thinking', thinking='considering'), dict(type='text', text='reply:' + text), dict(type='tool_use', id='tool1', name='read', input={'path':'note'})]
    msg('assistant', blocks, 'a' + ident)
    msg('user', [dict(type='tool_result', tool_use_id='tool1', content='done')], 'r' + ident)
    entry('frame', d={}); entry('meta', d={})
    emit('assistant', message=dict(role='assistant', content=blocks, stop_reason='end_turn'))
    emit('result', subtype='success', is_error=False, num_turns=1, duration_ms=10)
entry('header', v=3, d={'id':sid})
held = None
for line in sys.stdin:
    req = json.loads(line); log('maki-inputs', dict(pid=pid, req=req))
    if req['type'] == 'control_request':
        emit('control_response', response=dict(subtype='success', request_id=req['request_id']))
        emit('result', subtype='error_during_execution', is_error=True, result='cancelled')
        held = None
    elif req['type'] == 'user':
        content = req['message']['content']
        text = next((b['text'] for b in content if b.get('type') == 'text'), '') if isinstance(content, list) else content
        ident = str(len(text)) + '-' + str(pid)
        msg('user', content, 'u' + ident)
        if held is not None:
            finish(*held); held = None
        stream()
        if text.startswith('hold'):
            held = (text, ident)
        else:
            finish(text, ident)
''')
    exe.chmod(0o755)
    monkeypatch.setattr(svc_chat, 'MAKI_BIN', str(exe))
    svc_chat.CONFIG_PATH.write_text('{"engine_policy":{"default_cli":"maki"}}')
    settings = tmp_path / 'maki-settings.json'
    settings.write_text(json.dumps({'env': {'ANTHROPIC_BASE_URL': 'http://127.0.0.1:20128/v1', 'ANTHROPIC_AUTH_TOKEN': 'secret-maki-test'}, 'mcpServers': {'sample': {'command': 'node', 'args': ['server.js']}}}))
    monkeypatch.setattr(svc_chat, 'CLAUDE_SETTINGS', settings)
    return setup_test_env['record_dir']


def _maki_records(record, name):
    path = record / name
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_maki_selection_and_fallback(fake_maki, monkeypatch):
    overview = svc_chat.handle_get('overview', {})[1]
    assert overview['maki_found'] and overview['default_cli'] == overview['effective_cli'] == 'maki'
    sid = svc_chat.handle_post_send({'prompt': 'hello'})[1]['session_id']
    _wait_idle(sid)
    binary = svc_chat.MAKI_BIN
    monkeypatch.setattr(svc_chat, 'MAKI_BIN', None)
    overview = svc_chat.handle_get('overview', {})[1]
    assert not overview['maki_found'] and overview['default_cli'] == 'maki' and overview['effective_cli'] == 'claude'
    assert svc_chat.handle_post_send({'session_id': sid, 'prompt': 'again'}) == (500, {'status': 'error', 'message': 'the maki binary cannot be found'})
    fallback = svc_chat.handle_post_send({'prompt': 'fallback'})[1]
    assert fallback['cli'] == 'claude'
    _wait_idle(fallback['session_id'])
    monkeypatch.setattr(svc_chat, 'MAKI_BIN', binary)
    svc_chat.CONFIG_PATH.write_text('{"engine_policy":{"default_cli":"claude"}}')
    assert svc_chat.handle_post_send({'session_id': sid, 'prompt': 'again'})[1]['cli'] == 'maki'
    _wait_idle(sid)


def test_maki_config_codecs_mcp_and_secret_hygiene(fake_maki):
    res = svc_chat.handle_post_send({'prompt': 'hello', 'model': 'gpt-6-astra[1m]', 'effort': 'high', 'mcp': True})[1]
    sid = res['session_id']; _wait_idle(sid)
    start = _maki_records(fake_maki, 'maki-starts')[0]
    env = start['env']; cfg = Path(env['XDG_CONFIG_HOME']); maki = cfg / 'maki'
    init = (maki / 'init.lua').read_text()
    assert 'codec = "openai-responses"' in init and 'context_window = 1000000' in init
    assert 'always_thinking = "high"' in init and 'always_yolo = true' in init
    assert 'http://127.0.0.1:20128/v1' in (maki / 'providers.toml').read_text()
    assert env['SANTA_MAKI_GATEWAY_KEY'] == 'secret-maki-test'
    for action in ('run', 'status'):
        folder = maki / 'skills' / ('santa-' + action)
        assert not folder.is_symlink()
        skill = (folder / 'SKILL.md').read_text()
        assert 'SDK mode' in skill and 'via `bash`' not in skill and 'run_in_background' not in skill
    assert env['CLAUDE_CODE_SESSION_ID'] == sid and env['SANTA_MAKI_MODEL'] == 'gpt-6-astra[1m]'
    assert env['SANTA_DASHBOARD_CHAT'] == env['SANTA_NO_SPAWN_DAEMONS'] == '1'
    assert Path(env['XDG_STATE_HOME']).is_dir() and Path(env['XDG_DATA_HOME']).is_dir()
    assert (maki / 'lua' / 'santa_boss.lua').read_text() == svc_chat.MAKI_BOSS_PLUGIN.read_text()
    assert "require('santa_boss')" in init
    mcp = (maki / 'mcp.toml').read_text()
    assert '[mcp.sample]' in mcp and 'server.js' in mcp
    assert all(b'secret-maki-test' not in p.read_bytes() for p in cfg.rglob('*') if p.is_file())
    assert svc_chat.handle_post_send({'session_id': sid, 'prompt': 'again', 'model': 'glm/glm-5.3-flash', 'mcp': False})[0] == 200
    _wait_idle(sid)
    init = (maki / 'init.lua').read_text()
    assert 'codec = "anthropic"' in init and 'context_window = 200000' in init
    assert 'base_url = "http://127.0.0.1:20128"' in (maki / 'providers.toml').read_text()
    assert not (maki / 'mcp.toml').exists()
    assert all(b'secret-maki-test' not in p.read_bytes() for p in cfg.rglob('*') if p.is_file())
    assert svc_chat.handle_post_delete({'session_id': sid})[0] == 200
    assert not cfg.exists()


def test_maki_interactive_queued_steer_and_history(fake_maki, setup_test_env, monkeypatch):
    sink = []; monkeypatch.setattr(svc_chat, '_bus_sinks', (sink,))
    cwd = str(setup_test_env['projects_dir'])
    status, res = svc_chat.handle_post_send({'cwd': cwd, 'prompt': 'hold first', 'model': 'gpt-6-astra[1m]', 'attachments': [_attachment()]})
    assert status == 200 and res['cli'] == 'maki'
    sid = res['session_id']; query = {'session_id': [sid]}
    try:
        _wait_acked(sid, 1)
        _until(lambda: svc_chat.handle_get('tail', query)[1]['live']['blocks'], what='stream blocks')
        assert svc_chat.handle_get('tail', query)[1]['live']['blocks'] == [{'type': 'text', 'text': 'working'}]
        argv = _maki_records(fake_maki, 'maki-starts')[0]['argv']
        assert '--replay-user-messages' not in argv and '--yolo' in argv
        assert argv[argv.index('--disallowed-tools') + 1] == 'Task,task,task_stop,task_message'
        assert argv[argv.index('--model') + 1] == '9router/gpt-6-astra[1m]'
        assert argv[argv.index('--session-id') + 1] == sid
        policy = argv[argv.index('--append-system-prompt') + 1]
        assert 'No watcher is available' in policy and 'END TURN' not in policy
        assert svc_chat.handle_post_steer({'session_id': sid, 'prompt': 'second', 'interrupt': False})[1]['steered']
        tail = _wait_idle(sid)
        assert tail['inputs_acked'] == 2 and tail['error'] is None
        events = [e for e in sink if e['kind'] in ('ack', 'assistant')]
        assert [(e['kind'], e['acked']) for e in events] == [('ack', 1), ('assistant', 1), ('ack', 2), ('assistant', 2)]
        inputs = _maki_records(fake_maki, 'maki-inputs')
        assert len({e['pid'] for e in inputs}) == 1 and [e['req']['type'] for e in inputs] == ['user', 'user']
        history = svc_chat.handle_get('history', query)[1]
        assert history['messages'] == tail['messages']
        blocks = [b for m in history['messages'] for b in m['blocks']]
        assert any(b['type'] == 'image' and '/api/' in b.get('url', '') for b in blocks)
        assert any(b['type'] == 'thinking' and b['text'] == 'considering' for b in blocks)
        assert any(b['type'] == 'text' and 'reply:' in b['text'] for b in blocks)
        assert any(b['type'] == 'tool_use' and b['id'] == 'tool1' for b in blocks)
        assert any(b['type'] == 'tool_result' and b['text'] == 'done' for b in blocks)
        files = list((Path(_maki_records(fake_maki, 'maki-starts')[0]['env']['XDG_STATE_HOME']) / 'maki' / 'sessions').glob('*.jsonl'))
        assert len(files) == 1 and files[0].stem != sid
        assert {json.loads(line)['t'] for line in files[0].read_text().splitlines()} == {'header', 'msg', 'frame', 'meta'}
        assert svc_chat.handle_post_send({'session_id': sid, 'prompt': 'resume'})[0] == 200
        _wait_idle(sid)
        argv = _maki_records(fake_maki, 'maki-starts')[-1]['argv']
        assert argv[argv.index('--resume') + 1] == sid
    finally:
        svc_chat.handle_post_stop({'session_id': sid})


def test_maki_hard_interrupt_and_steer(fake_maki, monkeypatch):
    sink = []; monkeypatch.setattr(svc_chat, '_bus_sinks', (sink,))
    sid = svc_chat.handle_post_send({'prompt': 'hold long'})[1]['session_id']
    try:
        first = _wait_acked(sid, 1)
        status, res = svc_chat.handle_post_steer({'session_id': sid, 'prompt': 'new direction', 'interrupt': True})
        assert status == 200 and res['interrupted'] and res['input_pid'] == first['input_pid']
        tail = _wait_idle(sid)
        assert tail['inputs_acked'] == 2 and tail['error'] is None and not tail['interrupting']
        records = _maki_records(fake_maki, 'maki-inputs')
        assert len({e['pid'] for e in records}) == 1
        assert [e['req']['type'] for e in records] == ['user', 'control_request', 'user']
        assert records[1]['req']['request']['subtype'] == 'interrupt' and records[1]['req']['request_id']
        assert len(_maki_records(fake_maki, 'maki-starts')) == 1
        results = [e for e in sink if e['kind'] == 'result']
        assert len(results) == 1 and not results[0]['is_error']
    finally:
        svc_chat.handle_post_stop({'session_id': sid})


def test_worker_mail_hint_follows_fallback_backend(fake_pi, fake_maki, setup_test_env):
    sid = str(uuid.uuid4())
    line = svc_chat._PROMPTS['mailToolsLine']
    recap = '  peer recap\r\nงาน\n' + line
    bus = {'session_id': sid, 'token': 'first', 'spawn_kind': 'worker'}
    status, res = svc_chat.handle_post_send({'cwd': str(setup_test_env['projects_dir']), 'prompt': recap}, _bus=bus)
    assert status == 200 and res['cli'] == 'maki'
    _wait_idle(sid)
    first = _maki_records(fake_maki, 'maki-inputs')[0]['req']['message']['content'][-1]['text']
    assert first == recap + '\nIn Maki, use Bash, Read, Write and Edit directly.'
    registry = svc_chat._load_registry()
    registry[sid]['cli'] = 'pi'
    svc_chat._save_registry(registry)
    status, res = svc_chat.handle_post_send({'session_id': sid, 'prompt': recap, 'model': 'gw/test'},
                                            _bus={'token': 'retry', 'spawn_kind': 'worker'})
    assert status == 200 and res['cli'] == 'pi'
    _wait_idle(sid)
    assert svc_chat.handle_post_send({'session_id': sid, 'prompt': recap}, _bus={'token': 'peer'})[0] == 200
    _wait_idle(sid)
    messages = [r['message'] for r in _maki_records(fake_pi, 'pi-stdin') if r['type'] == 'prompt']
    assert messages == [recap + '\nIn Pi, use bash, read, write and edit directly.', recap]
    state = svc_chat.SessionState()
    svc_chat._queue_followup_locked(state, recap, [], 'retry', {}, worker_mail=True)
    svc_chat._queue_followup_locked(state, recap, [], 'peer', {})
    assert state.followups[0].prompt == recap
    frame = svc_chat._merged_stdin_bytes(state.followups, 'pi', 'prompt')
    assert json.loads(frame)['message'] == '\n\n'.join(messages)


@pytest.mark.parametrize('failure', ['timeout', 'malformed', 'nonzero', 'wrong_token', 'missing_token', 'takeover', 'write', 'zero', 'short', 'flush', 'slow_write', 'slow_flush'])
def test_maki_first_context_publication_and_recovery(setup_test_env, monkeypatch, failure):
    sid = str(uuid.uuid4())
    cwd = str(setup_test_env['projects_dir'])
    marker = setup_test_env['home'] / '.santaclaude' / 'sessions' / (hashlib.sha256(f'first-turn\0maki\0{sid}'.encode()).hexdigest() + '.seen')
    monkeypatch.setattr(svc_chat, 'MAKI_PROMPT_ENRICH', True)
    monkeypatch.setenv('SANTA_STUDIO_HOST', '127.0.0.1')
    monkeypatch.setenv('SANTA_WORKER_MEMORY_PORT', '1')
    run = svc_chat.subprocess.run

    def fault(args, **kwargs):
        result = run(args, **kwargs)
        if args[2] != 'prompt-submit':
            return result
        assert result.returncode == 0, result.stderr
        if json.loads(result.stdout).get('firstTurnToken'):
            assert json.loads(marker.read_text())['token'] == json.loads(kwargs['input'])['firstTurnToken']
        if failure == 'timeout':
            raise svc_chat.subprocess.TimeoutExpired(args, 6)
        if failure == 'malformed':
            result.stdout = result.stdout[:20]
        if failure == 'nonzero':
            result.returncode = 1
        if failure == 'missing_token':
            result.stdout = json.dumps({'hookSpecificOutput': json.loads(result.stdout)['hookSpecificOutput']})
        if failure == 'wrong_token':
            result.stdout = json.dumps({**json.loads(result.stdout), 'firstTurnToken': 'wrong'})
        return result

    def send(fail=None):
        proc = mock.Mock()
        proc.poll.return_value = None
        if fail == 'takeover':
            def poll():
                if marker.exists():
                    marker.write_text(json.dumps({'status': 'completed', 'token': 'replacement'}))
            proc.poll.side_effect = poll
        proc.stdin.write.side_effect = len
        if fail in ('write', 'flush'):
            getattr(proc.stdin, fail).side_effect = BrokenPipeError()
        if fail == 'zero':
            proc.stdin.write.side_effect = lambda data: 0
        if fail == 'short':
            proc.stdin.write.side_effect = lambda data: len(data) - 1
        if fail in ('slow_write', 'slow_flush'):
            def stalled(*args):
                current = json.loads(marker.read_text())
                assert current['status'] == 'publishing' and current['pid'] == os.getpid()
                preload = setup_test_env['home'] / 'advance.cjs'
                preload.write_text('const now = Date.now; Date.now = () => now() + 31_000;')
                with monkeypatch.context() as clock:
                    clock.setenv('NODE_OPTIONS', f'--require="{preload}"')
                    assert '[SantaClaude Policy:' not in send()
                assert json.loads(marker.read_text()) == current
                return len(args[0]) if args else None
            getattr(proc.stdin, fail[5:]).side_effect = stalled
        state = svc_chat.SessionState()
        state.queue.put(svc_chat._stdin_bytes('maki', 'hello', [], session_id=sid, cwd=cwd))
        state.queue.put(svc_chat._STDIN_CLOSE)
        svc_chat._stdin_writer(proc, state.queue, state)
        return json.loads(proc.stdin.write.call_args.args[0])['message']['content'][-1]['text']

    with mock.patch.object(svc_chat.subprocess, 'run', side_effect=fault):
        text = send(failure)
        if failure not in ('write', 'zero', 'short', 'flush', 'slow_write', 'slow_flush'):
            assert text == 'hello'
    if failure == 'takeover':
        assert json.loads(marker.read_text())['token'] == 'replacement'
        return
    if failure in ('slow_write', 'slow_flush', 'short', 'flush'):
        assert '[SantaClaude Policy:' in text
    else:
        assert not marker.exists()
        assert '[SantaClaude Policy:' in send()
    assert json.loads(marker.read_text())['status'] == 'completed'
    assert '[SantaClaude Policy:' not in send()


def test_maki_spawn_failure_never_consumes_first_context(fake_maki, setup_test_env, monkeypatch):
    monkeypatch.setattr(svc_chat, 'MAKI_PROMPT_ENRICH', True)
    monkeypatch.setenv('SANTA_STUDIO_HOST', '127.0.0.1')
    monkeypatch.setenv('SANTA_WORKER_MEMORY_PORT', '1')
    sid = str(uuid.uuid4())
    body = {'cwd': str(setup_test_env['projects_dir']), 'prompt': 'hello'}
    bus = {'session_id': sid, 'token': 'startup'}
    marker = setup_test_env['home'] / '.santaclaude' / 'sessions' / (hashlib.sha256(f'first-turn\0maki\0{sid}'.encode()).hexdigest() + '.seen')
    with mock.patch.object(svc_chat, '_popen_turn', side_effect=OSError('offline')):
        assert svc_chat.handle_post_send(body, _bus=bus)[0] == 500
    assert not marker.exists()
    assert svc_chat.handle_post_send(body, _bus=bus)[0] == 200
    _wait_idle(sid)
    assert '[SantaClaude Policy:' in _maki_records(fake_maki, 'maki-inputs')[0]['req']['message']['content'][-1]['text']
    assert json.loads(marker.read_text())['status'] == 'completed'


def test_maki_agent_mail_spawn(fake_maki, setup_test_env, monkeypatch):
    sink = []; monkeypatch.setattr(svc_chat, '_bus_sinks', (sink,))
    sid = str(uuid.uuid4())
    status, res = svc_chat.handle_post_send({'cwd': str(setup_test_env['projects_dir']), 'prompt': 'mail order', 'model': 'gpt-6-astra[1m]', 'effort': 'high'}, _bus={'session_id': sid, 'token': 'tok-1', 'origin': 'mail'})
    assert status == 200 and res['cli'] == 'maki'
    _wait_idle(res['session_id'])
    events = [e for e in sink if e['kind'] in ('input', 'ack', 'assistant', 'result', 'exit')]
    assert [e['kind'] for e in events] == ['input', 'ack', 'assistant', 'result', 'exit']
    assert events[1]['acked'] == 1 and events[1]['tokens'] == ['tok-1']
    assert events[2]['acked'] == events[4]['acked'] == 1 and not events[3]['is_error']


def test_maki_enriches_queued_steers_only_as_one_sent_frame(fake_maki, setup_test_env, monkeypatch):
    calls = []
    enrich = svc_chat._enrich_maki_prompt
    monkeypatch.setattr(svc_chat, '_enrich_maki_prompt', lambda prompt, *a, **kw: calls.append(prompt) or enrich(prompt, *a, **kw))
    _, res = svc_chat.handle_post_send({'cwd': str(setup_test_env['projects_dir']), 'prompt': 'hold first'})
    sid = res['session_id']
    try:
        _wait_acked(sid, 1)
        state = svc_chat._session_states[sid]
        with svc_chat._turn_lock:
            state.mail_fenced = True
        for prompt in ('second', 'third'):
            assert svc_chat.handle_post_steer({'session_id': sid, 'prompt': prompt}, _bus={'token': prompt})[1]['queued']
        assert calls == ['hold first']
        with svc_chat._turn_lock:
            state.mail_fenced = False
        svc_chat._flush_followups(sid, state, state.process)
        _wait_idle(sid)
        assert calls == ['hold first', 'second\n\nthird']
    finally:
        svc_chat.handle_post_stop({'session_id': sid})


def test_maki_old_core_skips_enrichment_before_prompt_submit(setup_test_env, monkeypatch, tmp_path, caplog):
    cli = tmp_path / 'm3.js'
    cli.write_text("""
if (process.argv[2] === 'prompt-submit') require('fs').writeFileSync(process.env.HOME + '/claimed', '1');
console.log(JSON.stringify({hookSpecificOutput:{hookEventName:'UserPromptSubmit', additionalContext:'old context'}}));
""")
    monkeypatch.setattr(svc_chat, 'SANTA_CLI', cli)
    monkeypatch.setattr(svc_chat, 'MAKI_PROMPT_ENRICH', True)
    home = setup_test_env['home']
    slot = home / '.santaclaude/agent-bus/deliver/old.json'
    slot.parent.mkdir(parents=True, exist_ok=True)
    slot.write_text(json.dumps(dict(v=1, session_id='old', items=[dict(id='1', text='untouched')])))
    with svc_chat._enrich_maki_prompt('hello', [], session_id='old', cwd=str(tmp_path)) as frame:
        assert frame == svc_chat._build_user_stdin_bytes('hello', [])
    assert 'Incompatible SantaClaude Core' in caplog.text
    assert not (home / 'claimed').exists() and 'untouched' in slot.read_text()


def test_maki_prompt_enrichment_rejects_stdout_noise(monkeypatch, tmp_path):
    cli = tmp_path / 'noise.js'
    cli.write_text('console.log("not hook context")')
    monkeypatch.setattr(svc_chat, 'SANTA_CLI', cli)
    monkeypatch.setattr(svc_chat, 'MAKI_PROMPT_ENRICH', True)
    with svc_chat._enrich_maki_prompt('hello', [], session_id='noise', cwd=str(tmp_path)) as frame:
        assert frame == svc_chat._build_user_stdin_bytes('hello', [])


@pytest.mark.parametrize('cli', ['claude', 'pi', 'maki'])
def test_boss_bypass_keeps_plan_mode(setup_test_env, cli):
    home = setup_test_env['home']
    (home / '.santaclaude').mkdir(exist_ok=True)
    (home / '.santaclaude' / 'boss-mode-off').touch()
    def command(mode):
        return svc_chat._turn_cmd(cli, cli=cli, perm_mode=mode, add_dirs=[], mcp=False, effort='', model='',
                                  no_project=False, cwd=str(home), session_id='abc', is_new=True)

    cmd = command('default')
    assert '--append-system-prompt' not in cmd and '--disallowed-tools' not in cmd
    cmd = command('plan')
    assert '--append-system-prompt' not in cmd
    if cli == 'maki':
        assert {'write', 'edit', 'bash', 'code_execution'} <= set(cmd[cmd.index('--disallowed-tools') + 1].split(','))
    else:
        assert cmd[cmd.index('--tools') + 1] == ('read,grep,find,ls' if cli == 'pi' else 'Read,Grep,Glob')


def test_maki_prompt_enrichment_code_index_skill_memory_and_ui_strip(fake_maki, setup_test_env, monkeypatch, tmp_path):
    monkeypatch.setattr(svc_chat, 'MAKI_PROMPT_ENRICH', True, raising=False)
    monkeypatch.delenv('SANTA_WORKER_MEMORY_TOKEN', raising=False)
    token = 'isolated-worker-memory-secret'
    token_file = setup_test_env['home'] / '.santaclaude' / 'worker-memory-token'
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(token)
    cli = tmp_path / 'enrich.js'
    cli.write_text(r'''
const fs = require('fs');
const assert = require('assert');
if (process.argv[2] === 'first-turn') { console.log('fenced-prompt-v2'); process.exit(0); }
assert.deepStrictEqual(process.argv.slice(2), ['prompt-submit']);
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
assert.strictEqual(input.harness, 'maki');
assert.ok(input.session_id);
assert.strictEqual(input.cwd, process.env.EXPECT_CWD);
assert.ok(['hold first', 'second'].includes(input.prompt));
assert.strictEqual(process.env.SANTA_DASHBOARD_CHAT, '1');
assert.strictEqual(process.env.SANTA_BUS, '0');
fs.appendFileSync(process.env.ENRICH_LOG, JSON.stringify(input) + '\n');
assert.strictEqual(process.env.SANTA_STRUCTURED_PROMPT_SUBMIT, '1');
const first = input.prompt === 'hold first' ? '[SantaClaude Policy: test]\n--- [SantaClaude Code Index: demo] ---\ncode-index\n' : '';
const additionalContext = first + '--- [SantaClaude Active Skill: demo-skill] ---\nSkill instructions\n--- [SantaClaude Memory: approved, relevant to this turn] ---\nApproved fact';
console.log(JSON.stringify({firstTurnToken: null, hookSpecificOutput: {hookEventName: 'UserPromptSubmit', additionalContext}}));
''')
    monkeypatch.setattr(svc_chat, 'SANTA_CLI', cli)
    monkeypatch.setenv('EXPECT_CWD', str(setup_test_env['projects_dir']))
    monkeypatch.setenv('ENRICH_LOG', str(tmp_path / 'enrich.log'))
    cwd = str(setup_test_env['projects_dir'])
    status, res = svc_chat.handle_post_send({'cwd': cwd, 'prompt': 'hold first', 'attachments': [_attachment()]})
    assert status == 200
    sid = res['session_id']
    query = {'session_id': [sid]}
    try:
        _wait_acked(sid, 1)
        assert svc_chat.handle_post_steer({'session_id': sid, 'prompt': 'second', 'interrupt': False})[1]['steered']
        _wait_idle(sid)
        calls = [json.loads(line) for line in (tmp_path / 'enrich.log').read_text().splitlines()]
        assert [c['prompt'] for c in calls] == ['hold first', 'second']
        assert all(c['session_id'] == sid for c in calls)
        inputs = _maki_records(fake_maki, 'maki-inputs')
        assert len(inputs) == 2 and inputs[0]['pid'] == inputs[1]['pid']
        texts = [e['req']['message']['content'] for e in inputs]
        texts = [next(b['text'] for b in x if b['type'] == 'text') if isinstance(x, list) else x for x in texts]
        assert texts[0].startswith('hold first') and 'Attached files (saved on disk' in texts[0]
        assert texts[1].startswith('second')
        for text in texts:
            assert '<santaclaude-context>\n' in text and '\n</santaclaude-context>' in text
            assert 'SantaClaude Active Skill: demo-skill' in text
            assert 'SantaClaude Memory: approved, relevant to this turn' in text
        assert 'SantaClaude Policy:' in texts[0] and 'SantaClaude Code Index: demo' in texts[0]
        assert 'SantaClaude Policy:' not in texts[1] and 'SantaClaude Code Index:' not in texts[1]
        transcript = svc_chat._find_maki_transcript(sid)
        assert transcript
        transcript_user_texts = [
            next((b['text'] for b in rec.get('d', {}).get('content', []) if isinstance(b, dict) and b.get('type') == 'text'), '')
            for rec in (json.loads(line) for line in transcript.read_text().splitlines())
            if rec.get('t') == 'msg' and rec.get('d', {}).get('role') == 'user' and isinstance(rec.get('d', {}).get('content'), list)
        ]
        assert all(text in transcript_user_texts for text in texts)
        for endpoint in ('history', 'tail'):
            result = svc_chat.handle_get(endpoint, query)[1]
            users = [m for m in result['messages'] if m['sender'] == 'user' and any(b['type'] == 'text' for b in m['blocks'])]
            assert [[b['text'] for b in m['blocks'] if b['type'] == 'text'] for m in users] == [['hold first'], ['second']]
            images = [b for m in users for b in m['blocks'] if b['type'] == 'image']
            uploaded = next((setup_test_env['state_dir'] / 'uploads' / sid).iterdir())
            assert len(images) == 1 and uploaded.name in images[0]['url']
        _, extra_env = svc_chat._prepare_maki_chat_env(session_id=sid, model='', effort='', mcp=False, perm_mode='bypassPermissions')
        assert extra_env['SANTA_WORKER_MEMORY_TOKEN'] == token
        cfg = setup_test_env['state_dir'] / 'maki-cfg'
        assert cfg.exists()
        assert all(token.encode() not in p.read_bytes() for p in cfg.rglob('*') if p.is_file())
    finally:
        svc_chat.handle_post_stop({'session_id': sid})


@pytest.mark.parametrize("mode", ["on", "off", "failure"])
@pytest.mark.parametrize("attached", [False, True])
def test_literal_context_history(setup_test_env, monkeypatch, mode, attached):
    sid = str(uuid.uuid4())
    body = "  quoted\r\n\n<santaclaude-context>\nliteral\n</santaclaude-context>"
    saved = svc_chat._save_attachments(sid, svc_chat._validate_attachments([_attachment()])) if attached else []
    transcript = svc_chat._maki_state_dir() / "maki" / "sessions" / (sid + ".jsonl")
    transcript.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(svc_chat, "MAKI_PROMPT_ENRICH", mode != "off")
    monkeypatch.setattr(svc_chat, "SANTA_CLI", Path(__file__))
    hook = dict(hookEventName="UserPromptSubmit", additionalContext="private")
    result = mock.Mock(stdout="invalid" if mode == "failure" else json.dumps(dict(firstTurnToken=None, hookSpecificOutput=hook)))
    monkeypatch.setattr(svc_chat.subprocess, "run", lambda args, **kw: mock.Mock(stdout='fenced-prompt-v2') if args[2] == 'first-turn' else result)
    with svc_chat._enrich_maki_prompt(body, saved, session_id=sid, cwd="") as data:
        content = json.loads(data)["message"]["content"]
        assert ("\nprivate\n" in content[-1]["text"]) == (mode == "on")
        line = json.dumps(dict(t="msg", d=dict(role="user", content=content))) + "\n"
        transcript.write_text(line)
    with transcript.open("a") as out:
        out.write(line)
    for messages in (svc_chat._read_history(transcript, session_id=sid)[0], svc_chat._read_tail(transcript, 0, sid)[0]):
        texts = [b["text"] for m in messages for b in m["blocks"] if b["type"] == "text"]
        assert texts == [body, content[-1]["text"] if mode == "on" else body]


def test_durable_chat_alias_chain(setup_test_env):
    original, middle, current = [str(uuid.uuid4()) for _ in range(3)]
    svc_chat._save_registry({original: {"session_id": original, "checker_agent_id": original}})
    svc_chat._handle_rekey(original, middle)
    svc_chat._handle_rekey(middle, current)
    svc_chat._reset_memory_state()
    assert svc_chat.handle_get("history", {"session_id": [original]})[1]["session_id"] == current
    assert svc_chat._load_registry()[current]["mail_sid"] == original
    assert svc_chat._old_to_new_session_id[middle] == current


def test_tail_pending_inputs_unacked_steer_cleared_by_ack(setup_test_env):
    """pending_inputs carries the steered prompt until its replay ack clears it."""
    env = setup_test_env
    work_dir = env["projects_dir"] / "PendingSteer"
    work_dir.mkdir(parents=True, exist_ok=True)
    rec_dir = env["record_dir"]
    (rec_dir / "hold_result").write_text("1")
    (rec_dir / "hold_read_2").write_text("1")

    code, res = svc_chat.handle_post("send", {"prompt": "__HOLD_BEFORE_RESULT__ first turn", "cwd": str(work_dir)})
    assert code == 200
    sid = res["session_id"]
    _until(lambda: (rec_dir / "replayed_1").exists(), what="turn 1 replayed")

    code_s, steer = svc_chat.handle_post("steer", {"session_id": sid, "prompt": "unacked steer text"})
    assert code_s == 200 and steer["steered"] is True

    _, during = svc_chat.handle_get("tail", {"session_id": [sid]})
    assert during["pending_inputs"] == [{"kind": "steer", "prompt": "unacked steer text",
                                        "input_pid": steer["input_pid"], "input_seq": steer["input_seq"],
                                        "interrupted": False}]

    (rec_dir / "hold_result").unlink()

    def result_one():
        _, t = svc_chat.handle_get("tail", {"session_id": [sid]})
        return t["result"] is not None and t["result"].get("num_turns") == 1
    _until(result_one, what="result 1 processed")
    _, unacked = svc_chat.handle_get("tail", {"session_id": [sid]})
    assert unacked["busy"] is True and unacked["inputs_acked"] == 1
    assert [p["prompt"] for p in unacked["pending_inputs"]] == ["unacked steer text"]

    (rec_dir / "hold_read_2").unlink()

    def acked():
        _, t = svc_chat.handle_get("tail", {"session_id": [sid]})
        return t["inputs_acked"] == 2 and t["pending_inputs"] == []
    _until(acked, what="steer ack clears pending_inputs")

def test_tail_pending_inputs_queued_followup_cleared_by_stop(setup_test_env):
    """pending_inputs carries queued follow-up prompts (with their queued ids) until Stop drops them."""
    env = setup_test_env
    sid = _open_exit_window(env, cwd=str(env["projects_dir"]))
    try:
        c1, r1 = svc_chat.handle_post("steer", {"session_id": sid, "prompt": "queued steer ask"})
        c2, r2 = svc_chat.handle_post("send", {"session_id": sid, "prompt": "queued send ask"})
        _, during = svc_chat.handle_get("tail", {"session_id": [sid]})
        assert (c1, c2) == (200, 200)
        assert r1["queued"] is True and r2["queued"] is True
        ids = [r1["queued_id"], r2["queued_id"]]
        assert during["pending_inputs"] == [
            {"kind": "followup", "id": ids[0], "prompt": "queued steer ask", "status": "queued",
             "input_pid": None, "input_seq": None},
            {"kind": "followup", "id": ids[1], "prompt": "queued send ask", "status": "queued",
             "input_pid": None, "input_seq": None},
        ]
        code_s, stop = svc_chat.handle_post("stop", {"session_id": sid})
        assert code_s == 200 and stop["dropped_ids"] == ids
        _, after = svc_chat.handle_get("tail", {"session_id": [sid]})
        assert after["pending_inputs"] == []
    finally:
        (env["record_dir"] / "hold_exit").unlink(missing_ok=True)
    done = _wait_idle_long(sid)
    assert done["pending_inputs"] == [] and done["dropped_inputs"] == 2
