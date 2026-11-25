import asyncio
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from server.more_agents import mount
from server.more_agents.kinds.acp.client import AcpConnection, AcpError, LINE_LIMIT
from server.more_agents.config import config_file
from server.more_agents.manager import MoreAgentsManager
from server.more_agents.store import MoreAgentsStore
from server.auth import Auth, COOKIE
from server.core import Core
from server.paths import DataDir


OPTIONS = [{'id': 'model', 'name': 'Model', 'category': 'model', 'type': 'select', 'currentValue': 'small',
            'options': [{'value': 'small', 'name': 'Small'}, {'value': 'large', 'name': 'Large'}]}]
MODES = {'currentModeId': 'ask', 'availableModes': [{'id': 'ask', 'name': 'Ask'}, {'id': 'auto', 'name': 'Auto'}]}


class Peer:
    def __init__(self):
        self.server = None
        self.writers = set()
        self.handlers = set()
        self.requests = []
        self.auth = []
        self.errors = []
        self.permissions = {}
        self.cancelled = {}
        self.sessions = set()
        self.serial = 0
        self.load_missing = False
        self.options = OPTIONS
        self.modes = MODES
        self.reject_values = set()
        self.capabilities = {'loadSession': True, 'promptCapabilities': {'image': True, 'embeddedContext': True},
                             'sessionCapabilities': {'list': True}}

    async def start(self):
        self.server = await asyncio.start_server(self.handle, '127.0.0.1', 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def close(self):
        self.server.close()
        await self.server.wait_closed()
        for writer in list(self.writers): writer.close()
        for task in list(self.handlers): task.cancel()
        await asyncio.gather(*self.handlers, return_exceptions=True)

    async def write(self, writer, message):
        writer.write((json.dumps({'jsonrpc': '2.0', **message})+'\n').encode())
        await writer.drain()

    async def update(self, writer, sid, update_kind, **fields):
        await self.write(writer, {'method': 'session/update', 'params': {'sessionId': sid, 'update': {'sessionUpdate': update_kind, **fields}}})

    async def turn(self, writer, message):
        params = message['params']
        sid = params['sessionId']
        prompt = params['prompt']
        text = next((b['text'] for b in prompt if b['type']=='text'), '')
        self.cancelled[sid] = asyncio.Event()
        try:
            await self.update(writer, sid, 'user_message_chunk', content={'type': 'text', 'text': text})
            if text=='disconnect':
                await self.update(writer, sid, 'agent_message_chunk', content={'type': 'text', 'text': 'partial'})
                writer.close()
                return
            if text=='rpc-error':
                await self.write(writer, {'id': message['id'], 'error': {'code': -32602, 'message': 'bad prompt'}})
                return
            if text.endswith('hold'):
                await self.cancelled[sid].wait()
            else:
                await self.update(writer, sid, 'agent_message_chunk', content={'type': 'text', 'text': 'Hello '})
                await self.update(writer, sid, 'agent_message_chunk', content={'type': 'text', 'text': text or 'upload'})
                await self.update(writer, sid, 'agent_thought_chunk', content={'type': 'text', 'text': 'think'})
                await self.update(writer, sid, 'agent_thought_chunk', content={'type': 'text', 'text': 'ing'})
                await self.update(writer, sid, 'tool_call', toolCallId='tool-1', title='Read', kind='read', status='pending', rawInput={'path': '/tmp/x'})
                await self.update(writer, sid, 'tool_call_update', toolCallId='tool-1', title='Read file', status='in_progress',
                                  content=[{'type': 'content', 'content': {'type': 'text', 'text': 'one'}},
                                           {'type': 'content', 'content': {'type': 'text', 'text': 'two'}},
                                           {'type': 'diff', 'path': '/tmp/x', 'oldText': 'old', 'newText': 'new'}])
                if text.splitlines()[-1]=='permission':
                    rid = 'agent-'+str(message['id'])
                    future = asyncio.get_running_loop().create_future()
                    self.permissions[rid] = future
                    await self.write(writer, {'id': rid, 'method': 'session/request_permission',
                        'params': {'sessionId': sid, 'toolCall': {'toolCallId': 'tool-1', 'title': 'Read file'},
                                   'options': [{'optionId': 'allow', 'name': 'Allow', 'kind': 'allow_once'},
                                               {'optionId': 'deny', 'name': 'Deny', 'kind': 'reject_once'}]}})
                    await future
                await self.update(writer, sid, 'tool_call_update', toolCallId='tool-1', status='completed')
                await self.update(writer, sid, 'plan', entries=[{'content': 'Do work', 'priority': 'high', 'status': 'pending'}])
                await self.update(writer, sid, 'plan', entries=[{'content': 'Do work', 'priority': 'high', 'status': 'completed'}])
                await self.update(writer, sid, 'available_commands_update', availableCommands=[{'name': 'help', 'description': 'Help'}])
                await self.update(writer, sid, 'current_mode_update', currentModeId='auto')
                await self.update(writer, sid, 'config_option_update', configOptions=OPTIONS)
                if text=='title': await self.update(writer, sid, 'session_info_update', title='Remote title')
                await self.update(writer, sid, 'usage_update', used=10, size=100)
                await self.update(writer, sid, 'future_update', ignored=True)
                await self.update(writer, sid, 'agent_message_chunk', content={'type': 'text', 'text': 'Done'})
            reason = 'cancelled' if self.cancelled[sid].is_set() else 'end_turn'
            await self.write(writer, {'id': message['id'], 'result': {'stopReason': reason}})
        except (ConnectionError, asyncio.CancelledError): pass

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.handlers.add(task)
        self.writers.add(writer)
        turns = set()
        current_opts = None
        try:
            line = await reader.readline()
            if line.startswith(b'AUTH '):
                self.auth.append(line.decode())
                line = await reader.readline()
            while line:
                message = json.loads(line)
                if 'method' not in message:
                    self.permissions[message['id']].set_result(message)
                else:
                    self.requests.append(message)
                    method, params = message['method'], message['params']
                    if method=='initialize':
                        assert params['protocolVersion']==1
                        assert params['clientCapabilities']=={'fs': {'readTextFile': False, 'writeTextFile': False}, 'terminal': False}
                        result = {'agentCapabilities': self.capabilities, 'agentInfo': {'name': 'fake', 'title': 'Fake ACP', 'version': '1'}}
                    elif method=='session/new':
                        assert isinstance(params['mcpServers'], list)
                        self.serial += 1
                        sid = str(self.serial)
                        self.sessions.add(sid)
                        current_opts = [dict(o) for o in self.options]
                        result = {'sessionId': sid, 'modes': self.modes, 'configOptions': current_opts}
                    elif method=='session/load':
                        if self.load_missing:
                            await self.write(writer, {'id': message['id'], 'error': {'code': -32602, 'message': 'Unknown session'}})
                            line = await reader.readline()
                            continue
                        await self.update(writer, params['sessionId'], 'agent_message_chunk', content={'type': 'text', 'text': 'REPLAY MUST NOT APPEAR'})
                        await self.update(writer, params['sessionId'], 'session_info_update', title='Replay title')
                        current_opts = [dict(o) for o in self.options]
                        result = {'modes': self.modes, 'configOptions': current_opts}
                    elif method=='session/set_config_option':
                        if params['value'] in self.reject_values:
                            await self.write(writer, {'id': message['id'], 'error': {'code': -32602, 'message': f"Unknown option value {params['value']}"}})
                            line = await reader.readline()
                            continue
                        base = current_opts if current_opts is not None else self.options
                        current_opts = [{**o, 'currentValue': params['value']} if o['id']==params['configId'] else o for o in base]
                        result = {'configOptions': current_opts}
                    elif method=='session/set_mode':
                        if params['modeId'] in self.reject_values:
                            await self.write(writer, {'id': message['id'], 'error': {'code': -32602, 'message': f"Unknown mode {params['modeId']}"}})
                            line = await reader.readline()
                            continue
                        result = {}
                    elif method=='malformed-error':
                        await self.write(writer, {'id': message['id'], 'error': {}})
                        line = await reader.readline()
                        continue
                    elif method=='session/list': result = {'sessions': [{'sessionId': sid, 'cwd': '/', 'title': sid, 'updatedAt': ''} for sid in self.sessions]}
                    elif method=='session/prompt':
                        turn = asyncio.create_task(self.turn(writer, message))
                        turns.add(turn)
                        turn.add_done_callback(turns.discard)
                        line = await reader.readline()
                        continue
                    elif method=='session/cancel':
                        assert 'id' not in message
                        self.cancelled[params['sessionId']].set()
                        line = await reader.readline()
                        continue
                    else:
                        await self.write(writer, {'id': message['id'], 'error': {'code': -32601, 'message': 'Method not found'}})
                        line = await reader.readline()
                        continue
                    await self.write(writer, {'id': message['id'], 'result': result})
                line = await reader.readline()
        except (asyncio.CancelledError, ConnectionError): pass
        except Exception as exc:
            self.errors.append(exc)
        finally:
            for turn in turns: turn.cancel()
            await asyncio.gather(*turns, return_exceptions=True)
            writer.close()
            await writer.wait_closed()
            self.writers.discard(writer)
            self.handlers.discard(task)


def make_app(tmp_path):
    paths = DataDir(tmp_path)
    paths.prepare()
    auth = Auth(paths, SimpleNamespace(config=SimpleNamespace(server=SimpleNamespace(password_hash='test-hash'))))
    events = []
    shared_groups = []
    def add_groups(names):
        for g in names:
            if g not in shared_groups: shared_groups.append(g)
    core = Core(paths, auth, auth.require_auth, events.append, lambda: None, version='test',
                modules={'raw_configs': {}, 'agents': SimpleNamespace(groups=lambda: list(shared_groups), add_groups=add_groups, _groups=shared_groups)})

    @asynccontextmanager
    async def lifespan(app):
        await core.start()
        try: yield
        finally: await core.stop()

    app = FastAPI(lifespan=lifespan)
    mount(app, core)
    return app, core, events


@pytest.fixture
async def acp(tmp_path):
    app, core, events = make_app(tmp_path)
    peer = Peer()
    await peer.start()
    manager = core.modules['more_agents']
    await manager.create_agent({'kind': 'acp', 'id': 'phone', 'name': 'Phone', 'host': '127.0.0.1', 'port': peer.port, 'token': 'secret', 'config_defaults': {'model': 'large'}})
    await core.start()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver', cookies={COOKIE: core.auth.token()}) as client:
        yield SimpleNamespace(app=app, core=core, manager=manager, peer=peer, http=client, events=events)
    await core.stop()
    await peer.close()
    assert not peer.errors


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate(): await asyncio.sleep(.005)


async def test_turn_mapping_persistence_and_restart(acp):
    m = acp.manager
    result = await asyncio.wait_for(m.run_turn('phone', 'first', cwd='/'), 3)
    sid = result['session_id']
    assert result=={'session_id': sid, 'text': 'Hello firstDone', 'stop_reason': 'end_turn', 'is_error': False, 'error': None}
    session = m.view(sid)
    assert (session['title'], session['preview'], session['turns'], session['unread'], session['state'])==('first', 'Done', 1, True, 'idle')
    items = m.items(sid)
    assert [i['kind'] for i in items]==['user', 'text', 'thinking', 'tool', 'plan', 'text', 'result']
    assert items[0]['pending'] is False
    assert items[1]['text']=='Hello first' and items[1]['streaming'] is False
    assert items[2]['text']=='thinking'
    assert items[3]['name']=='Read file' and items[3]['input']=={'path': '/tmp/x'}
    assert items[3]['result']=={'content': 'one\ntwo', 'is_error': False, 'images': [], 'diffs': [{'path': '/tmp/x', 'old_text': 'old', 'new_text': 'new'}]}
    assert items[4]['entries'][0]['status']=='completed'
    assert session['commands'][0]['name']=='help'
    assert acp.peer.auth==['AUTH secret\n']
    assert [r['method'] for r in acp.peer.requests[:4]]==['initialize', 'session/new', 'session/set_config_option', 'session/prompt']
    ring = list(m.runtime(sid).ring)
    first_text = next(e for e in ring if e.get('item', {}).get('kind')=='text')
    assert first_text['item']['text']=='Hello ' and first_text['item']['streaming'] is True
    assert any(e['type']=='delta' and e['text']=='first' for e in ring)
    assert m.store.load_items(sid)==items
    assert acp.core.hello[0]()['more_agents_sessions'][0]['id']==sid
    assert any(e.get('module')=='more_agents' and e['state']=='running' for e in acp.events)
    assert acp.core.modules['overview_more_agents']()=={'more_agents_agents': 1, 'sessions': 1}
    await m.close()
    restored = MoreAgentsManager(acp.core, m.config, MoreAgentsStore(acp.core.paths.root))
    assert restored.view(sid)['state']=='offline'
    assert restored.items(sid)==items
    assert not restored.runtimes[sid].worker
    await restored.close()


async def test_load_replay_missing_session_and_titles(acp):
    m = acp.manager
    sid = (await m.run_turn('phone', 'original', cwd='/'))['session_id']
    remote = m.view(sid)['remote_id']
    await m.sleep(sid)
    await m.run_turn('phone', 'title', session_id=sid)
    assert m.view(sid)['title']=='Remote title'
    assert m.view(sid)['remote_id']==remote
    assert 'REPLAY' not in json.dumps(m.items(sid))
    assert sum(r['method']=='session/set_config_option' for r in acp.peer.requests)==1
    await m.sleep(sid)
    acp.peer.load_missing = True
    await m.run_turn('phone', 'after', session_id=sid)
    assert m.view(sid)['remote_id']!=remote
    assert any(i['kind']=='notice' and i['level']=='warn' and 'Remote session was gone' in i['text'] for i in m.items(sid))
    assert sum(r['method']=='session/set_config_option' for r in acp.peer.requests)==2


async def test_connect_and_fresh_reconnect(acp):
    m = acp.manager
    sid = m.create_session('phone')['id']
    assert m.view(sid)['state']=='offline'
    session = await m.connect(sid)
    assert session['state']=='idle' and session['config_options']
    assert session['config_options'][0]['id']=='model'
    initialized = sum(r['method']=='initialize' for r in acp.peer.requests)
    await m.connect(sid, fresh=True)
    assert sum(r['method']=='initialize' for r in acp.peer.requests)==initialized+1
    task = asyncio.create_task(m.run_turn('phone', 'hold', session_id=sid))
    await until(lambda: m.view(sid)['state']=='running')
    with pytest.raises(HTTPException) as exc: await m.connect(sid, fresh=True)
    assert exc.value.status_code==409
    await m.stop(sid)
    await asyncio.wait_for(task, 3)


async def test_permission_queue_cancel_and_interrupt(acp):
    m = acp.manager
    sid = m.start_turn('phone', 'permission', cwd='/')
    runtime = m.runtime(sid)
    await until(lambda: runtime.permissions)
    assert m.view(sid)['origin']=='subagent' and m.agents()[0]['status']['pending']==1
    pid = next(iter(runtime.permissions))
    with pytest.raises(ValueError): runtime.reply_permission(pid, 'invalid')
    next_turn = asyncio.create_task(m.run_turn('phone', 'next', session_id=sid))
    await until(lambda: runtime.queued)
    dropped = runtime.enqueue('drop')
    await until(lambda: len(runtime.queued)==2)
    drop_id = runtime.queued[-1][0]['item']['id']
    assert runtime.queued[0][0]['item']['queued'] is True
    await runtime.submit('cancel_queued', drop_id)
    assert (await dropped)['stop_reason']=='cancelled'
    assert next(i for i in m.items(sid) if i['id']==drop_id)['cancelled']
    assert not next_turn.done()
    runtime.reply_permission(pid, 'allow')
    assert (await asyncio.wait_for(next_turn, 3))['text']=='Hello nextDone'
    assert next(iter(acp.peer.permissions.values())).result()['result']=={'outcome': {'outcome': 'selected', 'optionId': 'allow'}}
    task = asyncio.create_task(m.run_turn('phone', 'permission', session_id=sid))
    await until(lambda: runtime.permissions)
    await m.stop(sid)
    assert (await asyncio.wait_for(task, 3))['stop_reason']=='cancelled'
    assert not runtime.permissions
    assert list(acp.peer.permissions.values())[-1].result()['result']=={'outcome': {'outcome': 'cancelled'}}
    assert not any(r['params'].get('prompt', [{}])[0].get('text')=='drop' for r in acp.peer.requests if r['method']=='session/prompt')


async def test_disconnect_rpc_error_and_shutdown(acp):
    m = acp.manager
    result = await m.run_turn('phone', 'disconnect', cwd='/')
    sid = result['session_id']
    assert result['stop_reason']=='disconnected' and result['text']=='partial' and result['is_error']
    assert m.view(sid)['state']=='offline'
    assert m.items(sid)[-1]['stop_reason']=='disconnected'
    result = await m.run_turn('phone', 'rpc-error', session_id=sid)
    assert result['stop_reason']=='error' and result['error']=='bad prompt'
    task = asyncio.create_task(m.run_turn('phone', 'permission', session_id=sid))
    await until(lambda: m.runtime(sid).permissions)
    queued = asyncio.create_task(m.run_turn('phone', 'queued', session_id=sid))
    await until(lambda: m.runtime(sid).queued)
    with pytest.raises(HTTPException) as exc: await m.sleep(sid)
    assert exc.value.status_code==409
    await m.close()
    assert (await task)['stop_reason']=='disconnected'
    assert (await queued)['stop_reason']=='disconnected'
    assert not m.runtime(sid).permissions
    assert m.view(sid)['state']=='offline'


async def test_rest_config_sessions_uploads_and_auth(acp):
    c, m = acp.http, acp.manager
    agent = (await c.get('/api/more-agents/agents/phone')).json()
    assert agent['kind']=='acp' and agent['token']=='secret'
    assert (await c.patch('/api/more-agents/agents/phone', json={'token': None, 'name': 'New name'})).status_code==200
    assert m.agent('phone').token=='secret'
    assert (await c.patch('/api/more-agents/agents/phone', json={'token': ''})).json()['token']==''
    assert (await c.post('/api/more-agents/agents', json={'kind': 'acp', 'name': 'Phone', 'host': 'localhost', 'port': 1})).status_code==409
    for body in ({'id': '../bad', 'name': 'Bad', 'host': 'x', 'port': 1}, {'name': 'Bad', 'host': 'x', 'port': 0}, {'name': 'Bad', 'host': 'x', 'port': 1, 'token': 'x\ny'}):
        assert (await c.post('/api/more-agents/agents', json=body)).status_code==422
    assert (await c.patch('/api/more-agents/agents/phone', json={'id': 'new'})).status_code==400
    acp.core.modules['agents']._groups[:] = ['Work', 'Home']
    assert (await c.patch('/api/more-agents/agents/phone', json={'group': 'Nope'})).status_code==422
    assert (await c.patch('/api/more-agents/agents/phone', json={'group': 'Work'})).status_code==200
    m.sync_groups(['Renamed'], {'Work': 'Renamed'})
    assert m.agent('phone').group=='Renamed'
    m.sync_groups([], {})
    assert m.agent('phone').group==''
    assert (await c.patch('/api/more-agents/settings', json={'idle_timeout_min': 3})).json()=={'idle_timeout_min': 3}
    assert m.config.data.server.idle_timeout_min==3
    assert (await c.patch('/api/more-agents/settings', json={'idle_timeout_min': -1})).status_code==422
    await c.patch('/api/more-agents/settings', json={'idle_timeout_min': 10})
    assert (await c.post('/api/more-agents/agents/reorder', json={'ids': []})).status_code==400
    assert (await c.post('/api/more-agents/agents/reorder', json={'ids': ['phone']})).status_code==200
    assert (await c.post('/api/more-agents/agents/reorder', json={'orders': {'phone': 5}})).status_code==200
    assert m.agent('phone').order==5
    tested = (await c.post('/api/more-agents/agents/phone/test')).json()
    assert tested['ok'] and tested['config_options']==OPTIONS and tested['info']['name']=='fake'
    assert not m.store.sessions
    assert (await c.post('/api/more-agents/agents/phone/avatar', files={'file': ('x.svg', b'<svg/>', 'image/svg+xml')})).status_code==415
    assert (await c.post('/api/more-agents/agents/phone/avatar', files={'file': ('x.png', b'x'*(2*1024*1024+1), 'image/png')})).status_code==413
    assert (await c.post('/api/more-agents/agents/phone/avatar', files={'file': ('x.png', b'png', 'image/png')})).json()['avatar']=='file'
    assert (await c.get('/api/more-agents/agents/phone/avatar')).content==b'png'
    sid = (await c.post('/api/more-agents/agents/phone/sessions', json={})).json()['id']
    assert m.view(sid)['state']=='offline'
    response = await c.post(f'/api/more-agents/sessions/{sid}/uploads', files=[('files', ('note.txt', b'file text', 'text/plain')), ('files', ('pic.png', b'image', 'image/png'))])
    uploads = response.json()
    assert response.status_code==200 and len(uploads)==2
    assert (await c.get(uploads[0]['url'])).content==b'file text'
    other = m.create_session('phone')['id']
    assert (await c.get(f'/api/more-agents/uploads/{other}/{uploads[0]["id"]}')).status_code==404
    await m.runtime(sid).enqueue('files', uploads)
    prompt = [r['params']['prompt'] for r in acp.peer.requests if r['method']=='session/prompt'][-1]
    assert [b['type'] for b in prompt]==['text', 'resource', 'image']
    assert prompt[1]['resource']['text']=='file text' and prompt[2]['data']=='aW1hZ2U='
    from server.more_agents.kinds.acp.encode import prompt as encode_prompt
    fallback = encode_prompt('', uploads, {})
    assert [b['text'] for b in fallback]==['The user sent a file: note.txt', 'The user sent a file: pic.png']
    assert (await c.post(f'/api/more-agents/sessions/{sid}/read')).json()['unread'] is False
    assert (await c.patch(f'/api/more-agents/sessions/{sid}', json={'title': 'Changed'})).json()['title']=='Changed'
    items = (await c.get(f'/api/more-agents/sessions/{sid}/items', params={'limit': 2})).json()
    assert items['has_more'] and len(items['items'])==2
    previous = (await c.get(f'/api/more-agents/sessions/{sid}/items', params={'before': items['items'][0]['id'], 'limit': 2})).json()
    assert len(previous['items'])==2 and previous['items'][-1]['id']!=items['items'][0]['id']
    assert (await c.get('/api/more-agents/agents/phone/search', params={'q': 'HELLO files'})).json()[0]['session']['id']==sid
    assert (await c.post(f'/api/more-agents/sessions/{sid}/sleep')).json()['state']=='offline'
    assert acp.core.modules['raw_configs']['more_agents'] is m.config
    raw = m.config.path.read_text().replace('idle_timeout_min = 10', 'idle_timeout_min = 0')
    m.config.replace_raw(raw)
    await m.config.changed()
    assert m.config.data.server.idle_timeout_min==0
    assert (await c.delete('/api/more-agents/agents/phone')).json()=={'ok': True}
    assert not m.store.sessions and not (m.store.root/'items'/f'{sid}.jsonl').exists()
    assert not (m.store.root/'uploads'/sid).exists()
    assert not (m.store.avatars/'phone').exists()
    c.cookies.clear()
    assert (await c.get('/api/more-agents/agents')).status_code==401


def receive_until(ws, predicate):
    for _ in range(200):
        event = ws.receive_json()
        if predicate(event): return event
    raise AssertionError('Expected WebSocket event was not received')


def test_websocket_resume_permissions_and_disconnect(tmp_path):
    app, core, events = make_app(tmp_path)
    m = core.modules['more_agents']
    peer = Peer()
    with TestClient(app, base_url='http://testserver') as c:
        c.portal.call(peer.start)
        try:
            with pytest.raises(WebSocketDisconnect) as exc:
                with c.websocket_connect('/ws/more-agents/missing', headers={'origin': 'http://testserver'}) as ws: ws.receive_json()
            assert exc.value.code==4401
            c.cookies.set(COOKIE, core.auth.token())
            c.post('/api/more-agents/agents', json={'kind': 'acp', 'id': 'phone', 'name': 'Phone', 'host': '127.0.0.1', 'port': peer.port, 'token': 'secret'})
            sid = c.post('/api/more-agents/agents/phone/sessions', json={}).json()['id']
            path = f'/ws/more-agents/{sid}'
            with pytest.raises(WebSocketDisconnect) as exc:
                with c.websocket_connect(path, headers={'origin': 'http://elsewhere'}) as ws: ws.receive_json()
            assert exc.value.code==4403
            with pytest.raises(WebSocketDisconnect) as exc:
                with c.websocket_connect('/ws/more-agents/missing', headers={'origin': 'http://testserver'}) as ws: ws.receive_json()
            assert exc.value.code==4404
            with c.websocket_connect(path, headers={'origin': 'http://testserver'}) as ws:
                ws.send_json({'type': 'resume', 'seq': 0})
                assert ws.receive_json()['type']=='snapshot'
                assert ws.receive_json()['type']=='resumed'
                assert [r['method'] for r in peer.requests[:2]] == ['initialize', 'session/new']
                ws.send_json({'type': 'send', 'text': 'permission', 'client_id': 'one'})
                permission = receive_until(ws, lambda e: e['type']=='permission')['request']
                assert permission['options'][0]['option_id']=='allow'
                ws.send_json({'type': 'permission_reply', 'id': permission['id'], 'option_id': 'unknown', 'req_id': 'bad'})
                assert receive_until(ws, lambda e: e['type']=='error')['req_id']=='bad'
                assert c.post(f'/api/more-agents/sessions/{sid}/sleep').status_code==409
                ws.send_json({'type': 'send', 'text': 'drop', 'client_id': 'two'})
                queued = receive_until(ws, lambda e: e.get('item', {}).get('client_id')=='two')['item']
                assert queued['queued'] and queued['pending']
                ws.send_json({'type': 'cancel_queued', 'id': queued['id']})
                assert receive_until(ws, lambda e: e.get('patch', {}).get('cancelled'))['id']==queued['id']
                ws.send_json({'type': 'permission_reply', 'id': permission['id'], 'option_id': 'allow'})
                receive_until(ws, lambda e: e.get('item', {}).get('kind')=='result')
                session = receive_until(ws, lambda e: e['type']=='session' and e['session']['turns']==1)['session']
                assert session['unread'] is False
                ws.send_json({'type': 'set_config', 'config_id': 'model', 'value': 'large'})
                receive_until(ws, lambda e: e['type']=='session' and e['session']['config_options'][0]['currentValue']=='large')
                ws.send_json({'type': 'set_mode', 'mode_id': 'ask'})
                receive_until(ws, lambda e: e['type']=='session' and e['session']['modes']['currentModeId']=='ask')
                ws.send_json({'type': 'send', 'text': 'hold'})
                last = receive_until(ws, lambda e: e['type']=='state' and e['state']=='running')['seq']
            assert c.get(f'/api/more-agents/sessions/{sid}').json()['state']=='running'
            c.portal.call(m.stop, sid)
            c.portal.call(until, lambda: m.view(sid)['state']=='idle')
            assert m.view(sid)['unread'] is True
            with c.websocket_connect(path, headers={'origin': 'http://testserver'}) as ws:
                ws.send_json({'type': 'resume', 'seq': last})
                replay = []
                while True:
                    event = ws.receive_json()
                    if event['type']=='resumed': break
                    replay.append(event)
                assert replay and all(e['type']!='snapshot' and e['seq']>last for e in replay)
                assert [e['seq'] for e in replay]==sorted({e['seq'] for e in replay})
                assert any(e.get('item', {}).get('stop_reason')=='cancelled' for e in replay)
                ws.send_json({'type': 'resume', 'seq': 999999})
                assert ws.receive_json()['type']=='snapshot'
                assert ws.receive_json()['type']=='resumed'
                ws.send_json({'type': 'ping'})
                assert ws.receive_json()['type']=='pong'
                ws.send_json({'type': 'send', 'text': {'bad': 'input'}, 'req_id': 'invalid'})
                assert ws.receive_json()['req_id']=='invalid'
            assert not m.view(sid)['unread']
        finally:
            c.portal.call(m.close)
            c.portal.call(peer.close)
    assert not peer.errors


async def test_client_server_requests_errors_and_large_lines(acp):
    connection = AcpConnection()
    try:
        await connection.open('127.0.0.1', acp.peer.port, 'secret')
        await connection.initialize('test')
        assert (await connection.request('session/list', {}))=={'sessions': []}
        with pytest.raises(AcpError) as exc: await connection.request('unknown', {})
        assert exc.value.code==-32601
        writer = next(iter(acp.peer.writers))
        for method in ('fs/read_text_file', 'terminal/create'):
            future = asyncio.get_running_loop().create_future()
            acp.peer.permissions[method] = future
            await acp.peer.write(writer, {'id': method, 'method': method, 'params': {}})
            assert (await asyncio.wait_for(future, 2))['error']['code']==-32601
        await acp.peer.write(writer, {'method': 'session/update', 'params': {'large': 'x'*100000}})
        assert await connection.request('session/list', {})=={'sessions': []}
        writer.write(b'x'*(LINE_LIMIT+1)+b'\n')
        with pytest.raises((ConnectionError, BrokenPipeError)):
            await writer.drain()
            await asyncio.wait_for(connection.closed, 3)
            await connection.request('session/list', {})
        assert connection.closed.done()
    finally: await connection.close()


async def test_connection_test_failure_and_timeout(acp, monkeypatch):
    async def refused(*args): raise ConnectionRefusedError('refused')
    with monkeypatch.context() as patch:
        patch.setattr(AcpConnection, 'open', refused)
        response = await acp.http.post('/api/more-agents/agents/phone/test')
        assert response.status_code==200 and response.json()['ok'] is False and response.json()['error']=='refused'
    async def stalled(*args): await asyncio.Future()
    with monkeypatch.context() as patch:
        patch.setattr(AcpConnection, 'initialize', stalled)
        started = time.monotonic()
        response = await acp.http.post('/api/more-agents/agents/phone/test')
        assert 9<=time.monotonic()-started<12
        assert response.status_code==200 and response.json()['ok'] is False
    assert not acp.manager.store.sessions
    await until(lambda: not acp.peer.writers)


async def test_offline_config_connect_and_idle_reaper(acp, monkeypatch):
    m = acp.manager
    sid = m.create_session('phone')['id']
    runtime = m.runtime(sid)
    await runtime.submit('set_config', {'config_id': 'model', 'value': 'large'})
    assert runtime.state=='idle' and m.view(sid)['turns']==0
    assert m.view(sid)['config_options'][0]['currentValue']=='large'
    await m.prepare(sid)
    runtime.last_activity = time.monotonic()-1000
    import server.more_agents.manager as module
    original = asyncio.sleep
    async def tick(seconds): await original(.005)
    monkeypatch.setattr(module, 'asyncio', SimpleNamespace(**{**vars(asyncio), 'sleep': tick}))
    m.config.data.server.idle_timeout_min = 0
    task = asyncio.create_task(m.reaper())
    await original(.02)
    assert runtime.state=='idle'
    m.config.data.server.idle_timeout_min = 10
    await original(.05)
    assert runtime.state=='idle'  # ACP connections are kept alive
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_keepalive_reconnects_with_backoff(acp, monkeypatch):
    import server.more_agents.runtime as module
    m = acp.manager
    sid = m.create_session('phone')['id']
    runtime = m.runtime(sid)
    await m.prepare(sid)
    assert runtime.state=='idle'
    port = acp.peer.port
    acp.peer.server.close()
    for writer in list(acp.peer.writers): writer.close()
    await acp.peer.server.wait_closed()
    await until(lambda: runtime.state=='offline')
    await until(lambda: runtime.retry_delay>=2)
    assert runtime.retry_at is not None and runtime.retry_delay<=module.RETRY_MAX
    acp.peer.server = await asyncio.start_server(acp.peer.handle, '127.0.0.1', port)
    runtime.retry_at = time.monotonic()
    async with asyncio.timeout(5):
        while runtime.state!='idle': await asyncio.sleep(.02)
    assert runtime.retry_at is None
    await m.sleep(sid)
    assert runtime.state=='offline' and runtime.retry_at is None


async def test_malformed_peer_response_fails_pending_request(acp):
    connection = AcpConnection()
    try:
        await connection.open('127.0.0.1', acp.peer.port)
        await connection.initialize()
        with pytest.raises(ConnectionError, match='Invalid JSON-RPC error'):
            await asyncio.wait_for(connection.request('malformed-error', {}), 2)
        assert connection.closed.done() and not connection.pending
    finally: await connection.close()


async def test_session_cwd_is_fixed_and_launch_choices_use_categories(acp):
    m=acp.manager
    sid=m.create_session('phone',cwd='C:\\remote\\project')['id']
    await m.prepare(sid)
    assert next(r for r in acp.peer.requests if r['method']=='session/new')['params']['cwd']=='C:\\remote\\project'
    await m.patch_agent('phone',dict(cwd='/changed-default'))
    await m.sleep(sid)
    await m.run_turn('phone','settings',session_id=sid,model='small',effort='high')
    assert next(r for r in acp.peer.requests if r['method']=='session/load')['params']['cwd']=='C:\\remote\\project'
    choices=[r['params'] for r in acp.peer.requests if r['method']=='session/set_config_option']
    assert choices[-1]['configId']=='model' and choices[-1]['value']=='small'
    assert all(c['configId']!='effort' for c in choices)
    assert m.view(sid)['cwd']=='C:\\remote\\project'
    with pytest.raises(HTTPException): m.create_session('phone',cwd=' ')


async def test_send_now_interrupts_and_runs_queued_next(acp):
    m = acp.manager
    await m.patch_agent('phone', {'timestamp': True})
    sid = m.create_session('phone', cwd='/')['id']
    runtime = m.runtime(sid)
    first = runtime.enqueue('hold')
    await until(lambda: m.view(sid)['state']=='running')
    later = runtime.enqueue('Later')
    urgent = runtime.enqueue('Urgent')
    await until(lambda: len(runtime.queued)==2)
    item = next(i for i in runtime.items.items if i.get('text')=='Urgent')
    await runtime.submit('send_now', item['id'])
    assert (await asyncio.wait_for(first, 3))['stop_reason']=='cancelled'
    assert (await asyncio.wait_for(urgent, 3))['text'].endswith('UrgentDone')
    await asyncio.wait_for(later, 3)
    prompts = [next(b['text'] for b in r['params']['prompt'] if b['type']=='text') for r in acp.peer.requests if r['method']=='session/prompt']
    assert [p.split('\n', 1)[1] for p in prompts]==['hold', 'Urgent', 'Later'] and all(p.startswith('[system] 20') for p in prompts)
    with pytest.raises(ValueError): await runtime.submit('send_now', item['id'])


FAKE_STDIO_ACP = r"""
import json, os, sys

sessions = set()
serial = 0
OPTS = [
    {"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": "default-model",
     "options": [{"value": "default-model", "name": "Default"}, {"value": "flash", "name": "Flash"}]},
    {"id": "mode", "name": "Mode", "category": "mode", "type": "select", "currentValue": "default",
     "options": [{"value": "default", "name": "Default"}, {"value": "auto", "name": "Auto"}]},
]
MODES = {"currentModeId": "default", "availableModes": [{"id": "default", "name": "Default"}, {"id": "auto", "name": "Auto"}]}

def send(obj):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\n")
    sys.stdout.flush()

if os.environ.get("FAIL_STDERR"):
    sys.stderr.write("fatal startup error\n")
    sys.stderr.flush()
    sys.exit(2)

sys.stderr.write("stdio acp ready\n")
sys.stderr.flush()

current_opts = [dict(o) for o in OPTS]
for raw in sys.stdin:
    m = json.loads(raw)
    if "method" not in m:
        continue
    method, params = m["method"], m.get("params", {})
    if method == "initialize":
        send({"id": m["id"], "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"loadSession": True, "promptCapabilities": {"image": True, "embeddedContext": True}},
            "agentInfo": {"name": "fake-stdio", "version": "1.0"},
        }})
    elif method == "session/new":
        serial += 1
        sid = f"stdio-{serial}"
        sessions.add(sid)
        send({"id": m["id"], "result": {"sessionId": sid, "modes": MODES, "configOptions": OPTS}})
    elif method == "session/load":
        sid = params["sessionId"]
        send({"method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "REPLAY"}}}})
        send({"id": m["id"], "result": {"sessionId": sid, "modes": MODES, "configOptions": OPTS}})
    elif method == "session/set_config_option":
        cid, val = params["configId"], params["value"]
        current_opts = [{**o, "currentValue": val} if o["id"] == cid else o for o in current_opts]
        send({"id": m["id"], "result": {"configOptions": current_opts}})
    elif method == "session/set_mode":
        current_opts = [{**o, "currentValue": params["modeId"]} if o["id"] == "mode" else o for o in current_opts]
        send({"id": m["id"], "result": {}})
    elif method == "session/prompt":
        sid = params["sessionId"]
        model_val = next(o["currentValue"] for o in current_opts if o["id"] == "model")
        mode_val = next(o["currentValue"] for o in current_opts if o["id"] == "mode")
        send({"method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "usage_update", "used": 123, "size": 1000}}})
        send({"method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"{model_val}:{mode_val}:{os.environ.get('TEST_TAG','')}"}}}})
        send({"id": m["id"], "result": {"stopReason": "end_turn", "usage": {"inputTokens": 10, "cachedReadTokens": 2, "outputTokens": 5, "thoughtTokens": 3}}})
    elif method == "session/cancel":
        pass
    elif "id" in m:
        send({"id": m["id"], "error": {"code": -32601, "message": "Method not found"}})
"""


async def test_acp_stdio_lifecycle_usage_restore_and_reaper(tmp_path, monkeypatch):
    import sys
    script = tmp_path / "fake_stdio_acp.py"
    script.write_text(FAKE_STDIO_ACP)
    app, core, events = make_app(tmp_path)
    m = core.modules["more_agents"]
    await core.start()
    try:
        assert any(k["kind"] == "acp_stdio" for k in m.kinds())
        agent = await m.create_agent({
            "kind": "acp_stdio", "id": "local-acp", "name": "Local ACP",
            "command": sys.executable, "args": [str(script)], "env": {"TEST_TAG": "ok"},
            "cwd": str(tmp_path), "config_defaults": {"model": "flash"},
        })
        assert agent["capabilities"] == {"images": True, "steer": False, "modes": True, "local_cwd": True, "keepalive": False}

        with pytest.raises(HTTPException): m.create_session("local-acp", cwd=str(tmp_path / "missing"))

        tested = await m.test("local-acp")
        assert tested["ok"], tested
        assert tested["info"]["name"] == "fake-stdio" and len(tested["config_options"]) == 2

        sid = m.create_session("local-acp")["id"]
        await m.prepare(sid)
        assert m.view(sid)["config_options"][0]["currentValue"] == "flash"
        await m.set_mode(sid, "auto")
        assert m.view(sid)["modes"]["currentModeId"] == "auto"

        res = await m.run_turn("local-acp", "hi", session_id=sid)
        assert res["text"] == "flash:auto:ok" and not res["is_error"]
        assert m.view(sid)["context"] == {"used": 123, "max": 1000}
        assert m.items(sid)[-1]["usage"] == {"input": 10, "cached_input": 2, "output": 5, "reasoning": 3}

        await m.sleep(sid)
        assert m.view(sid)["state"] == "offline"
        res2 = await m.run_turn("local-acp", "again", session_id=sid)
        assert res2["text"] == "flash:auto:ok"
        assert "REPLAY" not in json.dumps(m.items(sid))

        runtime = m.runtime(sid)
        runtime.last_activity = time.monotonic() - 1000
        import server.more_agents.manager as module
        original = asyncio.sleep
        async def tick(seconds): await original(.005)
        monkeypatch.setattr(module, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": tick}))
        m.config.data.server.idle_timeout_min = 1
        task = asyncio.create_task(m.reaper())
        await until(lambda: runtime.state == "offline")
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        await m.create_agent({
            "kind": "acp_stdio", "id": "broken", "name": "Broken",
            "command": sys.executable, "args": [str(script)], "env": {"FAIL_STDERR": "1"},
            "cwd": str(tmp_path),
        })
        bad = await m.test("broken")
        assert bad["ok"] is False and "fatal startup error" in bad["error"]
    finally:
        await core.stop()


async def test_acp_custom_mcp_servers_and_prompt_injection(acp):
    m = acp.manager
    acp.peer.capabilities['mcpCapabilities'] = {'http': True, 'sse': False}
    await m.patch_agent('phone', {
        'mcp_servers': {
            'fs': {'command': 'npx', 'args': ['-y', 'fs-srv'], 'env': {'TOKEN': 'abc'}},
            'docs': {'type': 'http', 'url': 'https://docs.example/mcp', 'headers': {'X-Key': '123'}},
            'legacy': {'type': 'sse', 'url': 'https://legacy.example/sse'},
        },
        'builtin_mcp': {'enabled': True, 'history': False},
    })
    assert m.agent('phone').builtin_mcp == {'enabled': True, 'history': False}
    with pytest.raises(HTTPException):
        await m.patch_agent('phone', {'mcp_servers': {'bad': {'type': 'http', 'url': 'ftp://nope'}}})

    # Add a core.prompts provider and verify it is injected once per remote session and re-injected on lost session
    prompt_text = ['Guidance v1']
    acp.core.prompts.append(lambda module, aid, session: prompt_text[0] if module == 'more_agents' and aid == 'phone' else '')
    sid = (await m.run_turn('phone', 'first', cwd='/'))['session_id']
    new_req = next(r for r in acp.peer.requests if r['method'] == 'session/new')
    assert new_req['params']['mcpServers'] == [
        {'name': 'fs', 'command': 'npx', 'args': ['-y', 'fs-srv'], 'env': [{'name': 'TOKEN', 'value': 'abc'}]},
        {'type': 'http', 'name': 'docs', 'url': 'https://docs.example/mcp', 'headers': [{'name': 'X-Key', 'value': '123'}]},
    ]
    assert any(i['kind'] == 'notice' and i['level'] == 'warn' and 'SSE' in i['text'] for i in m.items(sid))

    prompts_sent = [next(b['text'] for b in r['params']['prompt'] if b['type'] == 'text')
                    for r in acp.peer.requests if r['method'] == 'session/prompt']
    assert prompts_sent[0] == '[system]\nGuidance v1\n\nfirst'
    # Second turn with unchanged prompt must NOT repeat guidance
    await m.run_turn('phone', 'second', session_id=sid)
    prompts_sent = [next(b['text'] for b in r['params']['prompt'] if b['type'] == 'text')
                    for r in acp.peer.requests if r['method'] == 'session/prompt']
    assert prompts_sent[1] == 'second'
    # Lost remote session resets injected prompt so fresh session gets it again
    await m.sleep(sid)
    acp.peer.load_missing = True
    await m.run_turn('phone', 'third', session_id=sid)
    prompts_sent = [next(b['text'] for b in r['params']['prompt'] if b['type'] == 'text')
                    for r in acp.peer.requests if r['method'] == 'session/prompt']
    assert prompts_sent[2] == '[system]\nGuidance v1\n\nthird'


async def test_acp_options_cache_refresh_mode_default_and_stale_defaults(acp):
    c, m = acp.http, acp.manager
    # Initially no cached options and no sessions
    initial = (await c.get('/api/more-agents/agents/phone/options')).json()
    assert initial == {'config_options': [], 'modes': None, 'updated_at': None}

    # Refresh fetches options & modes from the peer and caches them on disk
    refreshed = (await c.post('/api/more-agents/agents/phone/options/refresh')).json()
    assert refreshed['ok'] is True
    assert refreshed['config_options'] == OPTIONS
    assert refreshed['modes'] == MODES
    assert refreshed['updated_at']
    assert (m.store.options_dir / 'phone.json').exists()

    # Subsequent GET reads cache without hitting the peer
    req_count = len(acp.peer.requests)
    cached = (await c.get('/api/more-agents/agents/phone/options')).json()
    assert cached['config_options'] == OPTIONS and cached['modes'] == MODES
    assert len(acp.peer.requests) == req_count

    # Peer advertises a newly added model & effort option; refresh picks them up
    updated_opts = [
        {'id': 'model', 'name': 'Model', 'category': 'model', 'type': 'select', 'currentValue': 'small',
         'options': [{'value': 'small', 'name': 'Small'}, {'value': 'large', 'name': 'Large'}, {'value': 'ultra', 'name': 'Ultra'}]},
        {'id': 'effort', 'name': 'Effort', 'category': 'thought_level', 'type': 'select', 'currentValue': 'medium',
         'options': [{'value': 'low', 'name': 'Low'}, {'value': 'medium', 'name': 'Medium'}, {'value': 'high', 'name': 'High'}]},
    ]
    acp.peer.options = updated_opts
    refreshed2 = (await c.post('/api/more-agents/agents/phone/options/refresh')).json()
    assert refreshed2['ok'] is True and refreshed2['config_options'] == updated_opts
    assert (await c.get('/api/more-agents/agents/phone/options')).json()['config_options'] == updated_opts

    # Configure default config + default mode and verify they apply on a new session
    assert (await c.patch('/api/more-agents/agents/phone', json={
        'config_defaults': {'model': 'ultra', 'effort': 'high'},
        'mode_default': 'auto',
    })).status_code == 200
    sid = m.create_session('phone')['id']
    await m.prepare(sid)
    view = m.view(sid)
    assert view['state'] == 'idle'
    assert {o['id']: o['currentValue'] for o in view['config_options']} == {'model': 'ultra', 'effort': 'high'}
    assert view['modes']['currentModeId'] == 'auto'

    # If the cache file is missing, GET /options falls back to the newest session's metadata
    (m.store.options_dir / 'phone.json').unlink()
    fallback = (await c.get('/api/more-agents/agents/phone/options')).json()
    assert len(fallback['config_options']) == 2 and fallback['modes']['currentModeId'] == 'auto'

    # Stale/rejected default values warn instead of failing connect
    acp.peer.reject_values = {'removed-model', 'removed-mode'}
    assert (await c.patch('/api/more-agents/agents/phone', json={
        'config_defaults': {'model': 'removed-model'},
        'mode_default': 'removed-mode',
    })).status_code == 200
    sid2 = m.create_session('phone')['id']
    await m.prepare(sid2)
    assert m.view(sid2)['state'] == 'idle'
    notices = [i['text'] for i in m.items(sid2) if i['kind'] == 'notice' and i['level'] == 'warn']
    assert any('removed-model' in n or 'model' in n for n in notices)
    assert any('removed-mode' in n for n in notices)

    # Deleting agent cleans up options cache file
    await c.post('/api/more-agents/agents/phone/options/refresh')
    assert (m.store.options_dir / 'phone.json').exists()
    assert (await c.delete('/api/more-agents/agents/phone')).status_code == 200
    assert not (m.store.options_dir / 'phone.json').exists()
