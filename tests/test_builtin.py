import asyncio
import json
import time
from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from server.more_agents.config import AcpAgent
from server.auth import COOKIE
from server.builtin import Builtin, epoch
from server.config import Agent, Defaults, ServerConfig
from server.options import build_options, options_key


class FakeBridge:
    def __init__(self, app):
        self.index = app.state.index
        self.acp = app.state.core.modules['more_agents']
        self.calls, self.states, self.transcripts, self.results = [], {}, {}, {}
        self.auto = False

    def start_claude(self, aid, prompt, **kwargs):
        self.calls.append(('agents', aid, prompt, kwargs))
        sid = kwargs['session_id']
        if not sid:
            sid = self.index.create(aid, kwargs['title'] or prompt[:60], origin=kwargs['origin'], parent=kwargs['parent'])['id']
        self.begin(sid, prompt)
        return sid

    def begin(self, sid, prompt):
        self.states[sid] = 'running'
        self.transcripts.setdefault(sid, []).append(dict(id=uuid4().hex, kind='user', text=prompt))
        self.results[sid] = asyncio.get_running_loop().create_future()
        if self.auto: asyncio.get_running_loop().call_soon(self.finish, sid)

    def finish(self, sid, text='Done', error=None):
        self.transcripts[sid].extend([dict(id=uuid4().hex, kind='text', text=text),
            dict(id=uuid4().hex, kind='result', is_error=bool(error))])
        self.states[sid] = 'idle'
        self.results[sid].set_result(dict(session_id=sid, text=text, is_error=bool(error), error=error))

    async def wait_claude(self, sid): return await asyncio.shield(self.results[sid])

    async def wait_more(self, sid): return await self.acp.wait_turn(sid)

    def start_more(self, aid, prompt, **kwargs):
        self.calls.append(('more_agents', aid, prompt, kwargs))
        return self.acp.start_turn(aid, prompt, **kwargs)

    def view(self, module, sid):
        if module=='more_agents': return self.acp.view(sid)
        return {**self.index.sessions[sid], 'state': self.states.get(sid, 'offline')}

    def items(self, module, sid):
        return self.acp.items(sid) if module=='more_agents' else self.transcripts.get(sid, [])

    def entities(self):
        return {
            'agent': [{'id': a.id, 'name': a.name, 'description': a.description, 'avatar': a.avatar, 'avatar_url': ''} for a in self.acp.core.modules['agents'].agents()],
            'more_agent': [{'id': a['id'], 'name': a['name'], 'description': a['description'], 'avatar': a['avatar'], 'avatar_url': ''} for a in self.acp.agents()],
            'assistant': [],
        }

    async def send(self, module, sid, prompt, interrupt=False):
        self.calls.append(('send', module, sid, prompt))
        if module=='more_agents': await self.acp.send(sid, prompt, now=interrupt)
        elif self.states.get(sid)!='running': self.begin(sid, prompt)

    async def stop(self, module, sid):
        self.calls.append(('stop', module, sid))
        if module=='more_agents': await self.acp.stop(sid)
        else:
            self.states[sid] = 'interrupting'
            if not self.results[sid].done(): self.finish(sid, 'Stopped')


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate(): await asyncio.sleep(.005)


@pytest.fixture
async def builtin(app, monkeypatch):
    core = app.state.core
    events = []
    core.emit = events.append
    core.bridge = FakeBridge(app)
    config = app.state.config.config
    config.agents.extend([Agent(id='worker', name='Worker', cwd=str(app.state.paths.root), reachable=True),
                          Agent(id='private', name='Private', cwd=str(app.state.paths.root))])
    config.agents[0].reachable = True
    config.builtin_mcp['enabled'] = True
    acp = core.modules['more_agents']
    acp.config.data.agents.append(AcpAgent(id='phone', name='Phone', host='127.0.0.1', port=1, reachable=True))
    monkeypatch.setattr('server.builtin.create_sdk_mcp_server',
                        lambda name, tools: dict(type='sdk', name=name, instance=object(), tools={t.name: t for t in tools}))
    session = app.state.index.create('claude', 'Caller')
    module = core.modules['builtin']
    context = SimpleNamespace(app=app, core=core, module=module,
        config=config, agent=config.agents[0], session=session, events=events, bridge=core.bridge,
        caller=dict(module='agents', agent_id='claude', session_id=session['id']))
    yield context
    await module.close()
    await acp.close()
    await app.state.manager.shutdown()


def tools_for(b, session=None, agent=None):
    return b.module.servers_for(agent or b.agent, session or b.session)['next']['tools']


async def call(tools, name, args=None, error=False):
    result = await tools[name].handler(args or {})
    assert result.get('is_error', False)==error, result
    return json.loads(result['content'][0]['text'])


@pytest.mark.parametrize('global_values,override,origin,expected', [
    ({'enabled': False}, {}, 'ui', ()),
    ({'enabled': False}, {'enabled': True, 'history': False}, 'ui', ('collab', 'wake')),
    ({}, {'enabled': False}, 'ui', ()),
    ({}, {'history': False, 'collab': False, 'wake': False}, 'ui', ()),
    ({}, {}, 'agent', ('history', 'collab', 'wake')),
    ({}, {}, 'ui', ('history', 'collab', 'wake')),
])
async def test_effective_categories(builtin, global_values, override, origin, expected):
    b = builtin
    b.config.builtin_mcp.update(global_values)
    b.agent.builtin_mcp = override
    b.session['origin'] = origin
    assert b.module.categories_for(b.agent, b.session)==expected
    servers = b.module.servers_for(b.agent, b.session)
    assert bool(servers)==bool(expected)
    if expected:
        assert set('mcp__next__'+n for n in servers['next']['tools'])==set(b.module.allowed_tools(expected))


async def test_options_injection_and_stable_fingerprint(builtin):
    b = builtin
    b.agent.mcp_servers = {'external': {'command': 'tool'}}
    b.agent.allowed_tools = ['Read']
    b.session['extra'] = {'allowed_tools': ['Write']}
    def options(module=b.module, session=b.session):
        return build_options(b.agent, session, Defaults(), ServerConfig(password_hash='***'), None, builtin=module)
    first, second = options(), options()
    assert first.mcp_servers['next']['instance'] is not second.mcp_servers['next']['instance']
    assert options_key(first)==options_key(second)
    assert first.allowed_tools==['Write', *b.module.allowed_tools(('history', 'collab', 'wake'))]
    assert 'brand-new session' in b.module.prompt_for('agents', 'claude', b.session)
    assert b.module.prompt_for in b.core.prompts and b.module.prompt_for('chat', 'claude', b.session)==''
    assert b.agent.allowed_tools==['Read'] and set(b.agent.mcp_servers)=={'external'}
    assert options_key(first)==options_key(options(session={**b.session, 'id': 'different'}))
    b.agent.builtin_mcp['collab'] = False
    assert options_key(first)!=options_key(options())
    assert options(None).mcp_servers==b.agent.mcp_servers
    runtime = b.app.state.manager.get_or_create(b.session['id'])
    assert 'next' in runtime._build_options_for_key().mcp_servers


async def test_idle_runtime_restarts_only_for_effective_changes(builtin):
    from conftest import FakeClaudeSDKClient
    b = builtin
    manager = b.app.state.manager
    runtime = manager.get_or_create(b.session['id'])
    runtime.submit(('warm',))
    await until(lambda: runtime.state=='idle')
    assert 'next' in runtime.client.options.mcp_servers
    b.agent.builtin_mcp['history'] = False
    manager.reconfigure('claude')
    await until(lambda: len(FakeClaudeSDKClient.instances)==2 and runtime.state=='idle')
    assert 'mcp__next__history_read' not in runtime.client.options.allowed_tools
    manager.reconfigure('claude')
    await runtime.commands.join()
    assert len(FakeClaudeSDKClient.instances)==2


async def test_history_is_scoped_paged_and_flattened(builtin, monkeypatch, tmp_path):
    b = builtin
    index = b.app.state.index
    own = index.create('claude', 'Old', sdk_session_id='old')
    own['updated_at'] = '2026-01-01T00:00:00+00:00'
    newer = index.create('claude', 'Needle title')
    newer['updated_at'] = '2026-02-01T00:00:00+00:00'
    foreign = index.create('worker', 'Needle private')
    transcript = tmp_path/'transcript.jsonl'
    transcript.write_text(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'A needle in history'}]}})+'\n')
    monkeypatch.setattr('server.history.transcript_path', lambda sid, cwd: transcript)
    b.bridge.transcripts[own['id']] = [dict(kind='user', text='U'*4100), dict(kind='thinking', text='Hidden'),
        dict(kind='text', text='A'*4100), dict(kind='tool', name='Read', input={'path': 'a\nb'},
             result={'content': 'line1\nline2'*3000, 'is_error': False, 'images': []}), dict(kind='result')]
    tools = tools_for(b)
    assert [s['session_id'] for s in await call(tools, 'history_list', {'limit': 1})]==[newer['id']]
    assert [s['session_id'] for s in await call(tools, 'history_list', {'before': epoch(newer['updated_at'])})]==[own['id']]
    hits = await call(tools, 'history_search', {'query': 'NEEDLE'})
    assert [h['session_id'] for h in hits]==[newer['id'], own['id']]
    assert hits[1]['snippet']=='A needle in history'
    result = await call(tools, 'history_read', {'session_id': own['id'], 'offset': 1, 'limit': 2})
    assert result['title']=='Old' and result['total']==3
    assert result['items'][0]['role']=='assistant' and result['items'][0]['text']=='A'*4100
    assert result['items'][1]['role']=='tool' and '\n' not in result['items'][1]['text'] and '-> line1' in result['items'][1]['text']
    brief = await call(tools, 'history_read', {'session_id': own['id'], 'detail': 'brief', 'max_chars': 10})
    assert [i['role'] for i in brief['items']]==['user', 'assistant'] and brief['items'][0]['text'].startswith('U'*10+'... [truncated')
    full = await call(tools, 'history_read', {'session_id': own['id'], 'detail': 'full', 'max_chars': 0})
    assert [i['role'] for i in full['items']]==['user', 'thinking', 'assistant', 'tool']
    assert full['items'][3]['input']=={'path': 'a\nb'} and full['items'][3]['output']=='line1\nline2'*3000
    await call(tools, 'history_read', {'session_id': own['id'], 'detail': 'everything'}, error=True)
    assert [s['session_id'] for s in await call(tools, 'history_list', {'after': epoch(own['updated_at'])})]==[newer['id']]
    await call(tools, 'history_read', {'session_id': foreign['id']}, error=True)
    await call(tools, 'history_list', {'limit': -1}, error=True)
    temp1 = index.create('_temp', 'Temp 1', cwd=str(tmp_path))
    temp2 = index.create('_temp', 'Temp 2', cwd='/')
    temp_tools = tools_for(b, temp1, b.app.state.manager.agent('_temp'))
    assert [s['session_id'] for s in await call(temp_tools, 'history_list')]==[temp2['id']]
    assert (await call(temp_tools, 'history_read', {'session_id': temp2['id']}))['total']==0


async def test_agent_message_lifecycle_and_permissions(builtin):
    b = builtin
    tools = tools_for(b)
    listed = await call(tools, 'agents_list')
    assert {(a['module'], a['agent_id']) for a in listed}=={('agents', 'worker'), ('more_agents', 'phone')}
    for aid in ('claude', 'private', 'missing'):
        await call(tools, 'agent_message', dict(module='agents', agent_id=aid, text='Help'), error=True)
    row = await call(tools, 'agent_message', dict(module='agents', agent_id='worker', text='Work', title='Delegate', model='haiku'))
    sid = row['session_id']
    assert row['state']=='running' and row['delivered']=='started'
    session = b.bridge.view('agents', sid)
    assert session['origin']=='agent' and session['parent']==dict(module='agents', session_id=b.session['id'])
    prompt = b.bridge.calls[-1][2]
    assert prompt.startswith('[system] Message from agent ') and f"session_id={b.session['id']}" in prompt and prompt.endswith('Work')
    assert b.bridge.calls[-1][3]['overrides']==dict(model='haiku', effort='')
    stranger = b.app.state.index.create('claude', 'Stranger')
    await call(tools_for(b, stranger), 'agent_status', {'module': 'agents', 'session_id': sid}, error=True)
    await call(tools_for(b, stranger), 'agent_message', dict(module='agents', agent_id='worker', session_id=sid, text='x'), error=True)
    b.bridge.finish(sid, 'A'*4100)
    status = await call(tools, 'agent_status', {'module': 'agents', 'session_id': sid})
    assert status['last_text']=='A'*4000 and status['state']=='idle'
    sent = await call(tools, 'agent_message', dict(module='agents', agent_id='worker', session_id=sid, text='Again'))
    assert sent['delivered']=='started' and b.bridge.calls[-1][:3]==('send', 'agents', sid)
    steered = await call(tools, 'agent_message', dict(module='agents', agent_id='worker', session_id=sid, text='More'))
    assert steered['delivered']=='steered'
    await call(tools, 'agent_stop', {'module': 'agents', 'session_id': sid})
    assert b.bridge.calls[-1]==('stop', 'agents', sid)
    assert [r['session_id'] for r in await call(tools, 'agent_sessions')]==[sid]
    # The target may reply to the caller (a link), even though it did not start it.
    worker = b.config.agents[1]
    caller_back = await call(tools_for(b, b.bridge.view('agents', sid), worker), 'agent_sessions')
    assert [r['session_id'] for r in caller_back]==[b.session['id']]
    b.bridge.auto = True
    done = await call(tools, 'agent_message', dict(module='agents', agent_id='worker', text='Wait', wait=True))
    assert done['state']=='idle' and done['result']['text']=='Done'


async def test_agent_message_wait_cycle_is_refused(builtin):
    b = builtin
    row = await call(tools_for(b), 'agent_message', dict(module='agents', agent_id='worker', text='Work'))
    b.module.collab.waits[row['session_id']] = b.session['id']
    error = await call(tools_for(b), 'agent_message', dict(module='agents', agent_id='worker', session_id=row['session_id'], text='x', wait=True), error=True)
    assert 'waiting on you' in error['error']
    await call(tools_for(b), 'agent_message', dict(module='agents', agent_id='worker', session_id=row['session_id'], text='x'))


async def test_acp_message_interrupts_running_turn(builtin):
    from test_more_agents_acp import Peer
    b = builtin
    peer = Peer()
    await peer.start()
    b.core.modules['more_agents'].agent('phone').port = peer.port
    try:
        tools = tools_for(b)
        row = await call(tools, 'agent_message', dict(module='more_agents', agent_id='phone', text='Hi', wait=True, cwd=str(b.app.state.paths.root)))
        assert row['result']['text'].endswith('HiDone') and not row['result']['is_error']
        sid = row['session_id']
        ref = dict(module='more_agents', agent_id='phone', session_id=sid)
        await call(tools, 'agent_message', dict(ref, text='hold'))
        await until(lambda: b.bridge.view('more_agents', sid)['state']=='running')
        sent = await call(tools, 'agent_message', dict(ref, text='Followup'))
        assert sent['delivered']=='interrupted'
        await until(lambda: any(i['kind']=='user' and 'Followup' in i['text'] and not i.get('pending') for i in b.bridge.items('more_agents', sid)))
        assert 'interrupted to deliver' in next(i['text'] for i in b.bridge.items('more_agents', sid) if 'Followup' in i.get('text', ''))
        assert not peer.errors
    finally:
        await b.core.modules['more_agents'].close()
        await peer.close()


async def test_rest_auth_and_session_list(builtin):
    b = builtin
    b.bridge.auto = True
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=b.app), base_url='http://testserver') as c:
        assert (await c.get('/api/builtin/sessions', params={'session_id': b.session['id']})).status_code==401
        c.cookies.set(COOKIE, b.core.auth.token())
        row = await call(tools_for(b), 'agent_message', dict(module='agents', agent_id='worker', text='Task', wait=True))
        assert [r['session_id'] for r in (await c.get('/api/builtin/sessions', params={'session_id': b.session['id']})).json()]==[row['session_id']]


def test_builtin_config_and_agent_fields(logged, app):
    defaults = dict(enabled=False, history=True, collab=True, channels=True, wake=True, wake_guide='', wake_header='', mcp_url='')
    assert logged.get('/api/config').json()['builtin_mcp']==defaults
    assert logged.patch('/api/config', json={'builtin_mcp': {'enabled': True, 'history': False}}).status_code==200
    assert logged.get('/api/config').json()['builtin_mcp']=={**defaults, 'enabled': True, 'history': False}
    assert logged.patch('/api/config', json={'builtin_mcp': {'collab': 'yes'}}).status_code==422
    for aid in ('claude', '_temp'):
        response = logged.patch('/api/agents/'+aid, json={'builtin_mcp': {'history': True}, 'reachable': True})
        assert response.status_code==200 and response.json()['builtin_mcp']=={'history': True}
        assert response.json()['reachable'] is True
        assert logged.patch('/api/agents/'+aid, json={'builtin_mcp': {'history': 'yes'}}).status_code==422
    app.state.config.load()
    assert app.state.config.config.temp_agent.reachable


async def test_more_agents_cwd_rules_and_discovery(builtin,monkeypatch):
    from server.more_agents.config import CodexAgent
    b=builtin
    more=b.core.modules['more_agents']
    more.config.data.agents.append(CodexAgent(id='native',name='Native',reachable=True))
    monkeypatch.setattr(more,'cached_models',lambda aid: [dict(model='fake',displayName='Fake',supportedReasoningEfforts=[dict(reasoningEffort='low',description='Low')],defaultReasoningEffort='low')] if aid=='native' else [])
    tools=tools_for(b)
    rows=await call(tools,'agents_list')
    assert next(r for r in rows if r['agent_id']=='worker')['needs_cwd'] is False
    assert next(r for r in rows if r['agent_id']=='phone')['kind']=='acp'
    native=next(r for r in rows if r['agent_id']=='native')
    assert native['kind']=='codex' and native['needs_cwd']
    assert native['models']==[dict(id='fake',name='Fake',efforts=['low'],default_effort='low')]
    error=await call(tools,'agent_message',dict(module='more_agents',agent_id='phone',text='x'),error=True)
    assert 'cwd is required' in error['error']
    error=await call(tools,'agent_message',dict(module='agents',agent_id='worker',text='x',cwd='/'),error=True)
    assert 'only valid for More Agents' in error['error']


def test_removed_schedules_switch_is_ignored(logged, app):
    from server.config import Agent
    assert Agent(id='x', name='X', cwd='/', builtin_mcp={'schedules': True, 'history': False}).builtin_mcp=={'history': False}
    assert 'schedules' not in logged.get('/api/config').json()['builtin_mcp']


async def test_wake_tools_validation_and_lifecycle(builtin):
    b = builtin
    tools = tools_for(b)
    prompt = 'Goal: check CI of PR 12 in /repo. State: pushed. Steps: run gh pr checks 12; if green tell the user, else notify.'
    error = lambda **a: call(tools, 'wake_create', dict(title='CI', prompt=prompt, **a), error=True)
    assert 'too short' in (await call(tools, 'wake_create', dict(title='CI', prompt='continue', in_minutes=5), error=True))['error']
    assert 'exactly one' in (await error(in_minutes=5, every_minutes=10))['error']
    assert 'exactly one' in (await error())['error']
    assert 'minimum interval' in (await error(every_minutes=2))['error']
    assert 'minimum interval' in (await error(cron='* * * * *'))['error']
    once = await call(tools, 'wake_create', dict(title='CI', prompt=prompt, in_minutes=30))
    assert once['kind']=='one_off' and once['next_run_at']
    for _ in range(5): await call(tools, 'wake_create', dict(title='Poll', prompt=prompt, every_minutes=60, max_runs=3))
    assert 'at most 5' in (await error(cron='0 9 * * *'))['error']
    rows = await call(tools, 'wake_list')
    assert len(rows)==6 and rows[0]['source_session_id']==b.session['id'] and rows[0]['runs']==0
    task = b.core.modules['automations'].db.get_task(once['id'])
    assert json.loads(task['wake'])['agent_id']=='claude' and task['description']=='CI'
    edited = await call(tools, 'wake_edit', dict(id=once['id'], title='CI 2', in_minutes=60))
    assert edited['title']=='CI 2' and edited['kind']=='one_off'
    assert 'at most 5' in (await call(tools, 'wake_edit', dict(id=once['id'], every_minutes=30), error=True))['error']
    assert 'only apply' in (await call(tools, 'wake_edit', dict(id=once['id'], max_runs=2), error=True))['error']
    assert 'too short' in (await call(tools, 'wake_edit', dict(id=once['id'], prompt='x'), error=True))['error']
    rec = rows[1]['id']
    edited = await call(tools, 'wake_edit', dict(id=rec, cron='0 9 * * *', max_runs=None, prompt=prompt + ' v2'))
    assert edited['schedule']=='cron 0 9 * * *' and edited['max_runs'] is None
    assert json.loads(b.core.modules['automations'].db.get_task(rec)['wake'])['prompt'].endswith('v2')
    assert 'not found' in (await call(tools, 'wake_edit', dict(id=999, title='x'), error=True))['error']
    await call(tools, 'wake_cancel', dict(id=once['id']))
    assert len(await call(tools, 'wake_list'))==5
    assert 'not found' in (await call(tools, 'wake_cancel', dict(id=999), error=True))['error']


async def test_http_mcp_serves_full_builtin_to_acp_and_collab_to_codex(builtin):
    from server.more_agents.config import CodexAgent
    from server.channels.config import ChannelConfig, write as write_channels
    from test_channels import FakeKind
    b = builtin
    more = b.core.modules['more_agents']
    phone = more.agent('phone')
    # Add a second session on phone so history tools have something to list/search/read
    past = more.create_session('phone', 'Past ACP work')
    more.runtime(past['id']).items.add('user', text='Find the secret alpha token')
    more.runtime(past['id']).items.add('text', text='Found alpha in logs')
    more.runtime(past['id']).flush()
    session = more.create_session('phone', 'Phone session')
    # Bind a Telegram channel to phone (not bound to `session`) so channels tools appear too
    ch_svc = b.core.modules['channels']
    write_channels(ch_svc.config, channels=[ChannelConfig(id='phone-bot', name='Phone Bot', target_kind='more_agent', target_id='phone', allow_from=['99'], settings={'token': 't'})])
    fake_ch = FakeKind(ch_svc.find('phone-bot'), ch_svc)
    ch_svc.live['phone-bot'] = (fake_ch, asyncio.create_task(asyncio.sleep(3600)))
    # Codex keeps builtin_tools collab-only behavior
    more.config.data.agents.append(CodexAgent(id='codex1', name='Codex 1'))
    csess = more.create_session('codex1', 'Codex session', cwd=str(b.app.state.paths.root))
    http = b.module.http
    assert http.config_for(more.view(csess['id'])) is None
    more.agent('codex1').builtin_tools = True
    assert {t.name for t in http.tools_for(dict(module='more_agents', agent_id='codex1', session_id=csess['id']))} == {
        'agents_list', 'agent_message', 'agent_status', 'agent_stop', 'agent_sessions'}
    # ACP follows global + per-agent builtin_mcp overrides (same as Claude)
    phone.builtin_mcp = {'enabled': False}
    assert http.config_for(more.view(session['id'])) is None
    assert b.module.prompt_for('more_agents', 'phone', more.view(session['id'])) == ''
    phone.builtin_mcp = {}
    config = http.config_for(more.view(session['id']))
    assert config['url']=='http://[::1]:18793/mcp/next'
    assert 'brand-new session' in b.module.prompt_for('more_agents', 'phone', more.view(session['id']))
    b.config.builtin_mcp['mcp_url'] = 'https://agent.example.com/'
    assert http.config_for(more.view(session['id']))['url']=='https://agent.example.com/mcp/next'
    await http.start()
    try:
        headers = {'Authorization': 'Bearer '+config['token'], 'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json'}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=b.app), base_url='http://127.0.0.1') as c:
            assert (await c.post('/mcp/next', json={}, headers={**headers, 'Authorization': 'Bearer bad'})).status_code==401
            init = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 't', 'version': '1'}}}
            assert (await c.post('/mcp/next', json=init, headers=headers)).status_code==200
            listed = (await c.post('/mcp/next', json={'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}, headers=headers)).json()
            names = {t['name'] for t in listed['result']['tools']}
            assert names == {
                'history_list', 'history_search', 'history_read',
                'agents_list', 'agent_message', 'agent_status', 'agent_stop', 'agent_sessions',
                'channels_list', 'channel_send',
                'wake_create', 'wake_edit', 'wake_list', 'wake_cancel',
            }
            async def mcp_call(rid, name, arguments=None):
                res = (await c.post('/mcp/next', json={'jsonrpc': '2.0', 'id': rid, 'method': 'tools/call', 'params': {'name': name, 'arguments': arguments or {}}}, headers=headers)).json()
                assert not res['result'].get('isError'), res
                return json.loads(res['result']['content'][0]['text'])
            # collab
            rows = await mcp_call(3, 'agents_list')
            assert ('more_agents', 'phone') not in {(r['module'], r['agent_id']) for r in rows} and ('agents', 'worker') in {(r['module'], r['agent_id']) for r in rows}
            # history
            hlist = await mcp_call(4, 'history_list')
            assert [h['session_id'] for h in hlist] == [past['id']]
            hsearch = await mcp_call(5, 'history_search', {'query': 'alpha'})
            assert [h['session_id'] for h in hsearch] == [past['id']]
            hread = await mcp_call(6, 'history_read', {'session_id': past['id']})
            assert hread['title'] == 'Past ACP work' and len(hread['items']) == 2
            # channels
            chlist = await mcp_call(7, 'channels_list')
            assert [x['channel_id'] for x in chlist] == ['phone-bot']
            chsent = await mcp_call(8, 'channel_send', {'channel_id': 'phone-bot', 'text': 'Hello from ACP'})
            assert chsent == {'channel_id': 'phone-bot', 'chat_id': '99', 'messages': 1}
            assert fake_ch.sent[-1]['plain'] == '[Phone · Phone session]\nHello from ACP'
            # wake
            prompt = 'Goal: check remote ACP job status on /srv. State: running. Steps: verify logs and notify user via phone-bot.'
            w = await mcp_call(9, 'wake_create', {'title': 'ACP Check', 'prompt': prompt, 'in_minutes': 15})
            assert w['kind'] == 'one_off'
            task = b.core.modules['automations'].db.get_task(w['id'])
            wake_data = json.loads(task['wake'])
            assert wake_data['module'] == 'more_agents' and wake_data['agent_id'] == 'phone' and wake_data['cwd'] == '/'
            assert len(await mcp_call(10, 'wake_list')) == 1
            # Claude wake_list must NOT see phone's wake
            assert await call(tools_for(b), 'wake_list') == []
            edited = await mcp_call(11, 'wake_edit', {'id': w['id'], 'title': 'ACP Check 2'})
            assert edited['title'] == 'ACP Check 2'
            # Fire the More Agents wake and verify bridge.start_more is called
            auto = b.core.modules['automations']
            auto.loop = asyncio.get_running_loop()
            b.bridge.calls.clear()
            await auto.fire(auto.db.get_task(w['id']), 'manual')
            assert any(c[0] == 'more_agents' and c[1] == 'phone' and c[3]['origin'] == 'wake' for c in b.bridge.calls)
            await mcp_call(12, 'wake_cancel', {'id': w['id']})
    finally:
        ch_svc.live.pop('phone-bot', None)[1].cancel()
        await http.stop()
