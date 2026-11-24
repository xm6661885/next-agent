import asyncio
from claude_agent_sdk import AssistantMessage, TextBlock
from claude_agent_sdk.types import ToolPermissionContext, PermissionResultAllow
from conftest import FakeClaudeSDKClient
from test_runtime import until, result
from server.messaging import render
from server.messaging.base import ChannelKind, Incoming
from server.channels.config import ChannelConfig, migrate, write


class FakeKind(ChannelKind):
    type = 'telegram'
    label = 'Telegram'
    max_text = 200

    def __init__(self, config, service):
        super().__init__(config, service)
        self.sent, self.files, self.edits, self.toasts, self.n = [], [], [], [], 0
        self.status = 'running'

    async def send_text(self, chat_id, html, plain, buttons=None, reply_to=None, live=False):
        self.n += 1
        self.sent.append(dict(chat=chat_id, html=html, plain=plain, buttons=buttons, id=str(self.n)))
        return str(self.n)

    async def edit_text(self, chat_id, message_id, html, plain, buttons=None):
        self.edits.append(dict(id=message_id, html=html, buttons=buttons))

    async def delete(self, chat_id, message_id): pass

    async def send_file(self, chat_id, path, caption=''):
        self.n += 1
        self.files.append(str(path))
        return str(self.n)

    async def answer_callback(self, callback, text=''): self.toasts.append(text)


def setup(app, **values):
    service = app.state.core.modules['channels']
    defaults = dict(id='bot', name='Bot', target_kind='agent', target_id='claude', allow_from=['42'], settings={'token': 't'})
    channel = ChannelConfig(**{**defaults, **values})
    write(service.config, channels=[channel])
    kind = FakeKind(service.find(channel.id), service)
    service.live[channel.id] = (kind, asyncio.create_task(asyncio.sleep(3600)))
    return service, kind


def test_render_markdown_split_and_files():
    assert render.markdown('# Hi\n**b** `x<y` [l](https://a.b)\n- item') == \
        '<b>Hi</b>\n<b>b</b> <code>x&lt;y</code> <a href="https://a.b">l</a>\n• item'
    assert render.markdown('```py\na<b\n```') == '<pre><code class="language-py">a&lt;b</code></pre>'
    chunks = render.split('```\n' + '\n'.join(['line'] * 30) + '\n```', 120)
    assert all(c.count('```') == 2 for c in chunks) and len(chunks) == 2
    assert render.extract_files('Here\n<send-file path="/tmp/a.png"/>\nDone') == ('Here\n\nDone', ['/tmp/a.png'])


async def test_message_creates_bound_session_and_relays_reply(app, tmp_path):
    service, kind = setup(app)
    try:
        photo = tmp_path / 'in.jpg'; photo.write_bytes(b'img')
        out = tmp_path / 'out.txt'; out.write_text('result')
        await service.on_message(kind, Incoming(chat_id='42', user_id='42', text='Hello', files=[('in.jpg', str(photo))]))
        sid = service.find('bot').session_id
        assert sid and app.state.index.sessions[sid]['origin'] == 'channel' and not photo.exists()
        runtime = app.state.manager.get_or_create(sid)
        await until(lambda: FakeClaudeSDKClient.instances and FakeClaudeSDKClient.instances[-1].queries)
        client = FakeClaudeSDKClient.instances[-1]
        content = client.queries[-1]['message']['content']
        assert content[0]['text'] == '[system] Via Telegram:\nHello' and 'The user sent a file' in content[-1]['text']
        assert 'through a chat app (Telegram)' in client.options.system_prompt['append']
        await until(lambda: any(x['kind'] == 'user' and not x['pending'] for x in runtime.items.items))
        client.push(AssistantMessage(content=[TextBlock(f'**Done**\n<send-file path="{out}"/>')], model='opus'))
        client.push(result(sid, .01))
        await until(lambda: kind.files)
        assert kind.sent[-1]['html'] == '<b>Done</b>' and kind.files == [str(out)]
        await until(lambda: sid not in service.relays)
    finally:
        await app.state.manager.shutdown()


async def test_whitelist_permission_buttons_and_commands(app):
    service, kind = setup(app)
    try:
        await service.on_message(kind, Incoming(chat_id='7', user_id='7', text='hi'))
        await service.on_message(kind, Incoming(chat_id='7', user_id='7', text='again'))
        assert len(kind.sent) == 1 and 'Your user id is 7' in kind.sent[0]['plain'] and not service.find('bot').session_id
        await service.on_message(kind, Incoming(chat_id='42', user_id='42', text='Run it'))
        sid = service.find('bot').session_id
        runtime = app.state.manager.get_or_create(sid)
        await until(lambda: runtime.client is not None)
        ask = asyncio.create_task(runtime.permissions.make_can_use_tool()('Bash', {'command': 'ls'}, ToolPermissionContext(tool_use_id='t1')))
        await until(lambda: any(m['buttons'] for m in kind.sent))
        prompt = next(m for m in kind.sent if m['buttons'])
        assert 'Permission' in prompt['plain'] and 'ls' in prompt['plain']
        await service.on_callback(kind, '42', '42', prompt['buttons'][0][0][1], 'cb')
        assert isinstance(await asyncio.wait_for(ask, 2), PermissionResultAllow)
        await until(lambda: any('Allowed' in e['html'] for e in kind.edits))
        await service.on_command(kind, Incoming(chat_id='42', user_id='42'), 'effort', 'high')
        await until(lambda: runtime.session['overrides']['effort'] == 'high')
        await service.on_command(kind, Incoming(chat_id='42', user_id='42'), 'model', '')
        assert kind.sent[-1]['buttons'][-1][0][0] == 'Default'
    finally:
        await app.state.manager.shutdown()


async def test_tool_send_and_reply_routes_to_origin_session(app, tmp_path):
    service, kind = setup(app)
    try:
        bound = app.state.index.create('claude', 'Bound')['id']
        service.update('bot', session_id=bound)
        await asyncio.sleep(0)
        other = app.state.index.create('claude', 'Research')['id']
        assert service.tool_channels('claude', bound) == [] and [c.id for c in service.tool_channels('claude', other)] == ['bot']
        caller = dict(module='agents', agent_id='claude', session_id=other)
        sent = await service.tool_send(caller, 'bot', 'Report ready')
        assert sent == {'channel_id': 'bot', 'chat_id': '42', 'messages': 1}
        assert kind.sent[-1]['plain'] == '[Claude · Research]\nReport ready'
        await service.on_message(kind, Incoming(chat_id='42', user_id='42', text='Thanks', reply_to=kind.sent[-1]['id']))
        assert service.relays[other].thread and app.state.index.sessions[other]['title'] == 'Research'
        assert any(x['kind'] == 'user' and x['text'].endswith('Thanks') for x in app.state.manager.get_or_create(other).items.items)
        # A reply thread does not consume the outbox; the next message to the bound session carries it once.
        await service.tool_send(caller, 'bot', 'B' * 3000)
        await service.on_message(kind, Incoming(chat_id='42', user_id='42', text='Next'))
        bound_text = next(x['text'] for x in app.state.manager.get_or_create(bound).items.items if x['kind'] == 'user')
        assert bound_text.startswith('[system] Since your last reply, other sessions sent')
        assert f'session_id {other}' in bound_text and 'Report ready' in bound_text and '[truncated 1000 chars]' in bound_text
        assert bound_text.endswith('[system] Via Telegram:\nNext')
        assert service.take_outbox('bot', bound) == ''
    finally:
        await app.state.manager.shutdown()


async def test_outbox_keeps_recent_and_counts_omitted(app):
    service, kind = setup(app)
    bound = app.state.index.create('claude', 'Bound')['id']
    service.update('bot', session_id=bound)
    await asyncio.sleep(0)
    other = app.state.index.create('claude', 'Other')['id']
    caller = dict(module='agents', agent_id='claude', session_id=other)
    for i in range(25): await service.tool_send(caller, 'bot', f'm{i}')
    block = service.take_outbox('bot', bound)
    assert '5 earlier message(s) were omitted' in block and 'm24' in block and 'm4\n' not in block
    assert service.take_outbox('bot', bound) == ''
    await app.state.manager.shutdown()


def test_channel_routes(logged):
    created = logged.post('/api/channels', json={'name': 'My Bot', 'target_id': 'claude', 'allow_from': [42],
                                                 'settings': {'token': 'abc'}, 'enabled': False}).json()
    assert created['id'] == 'my-bot' and created['allow_from'] == ['42'] and created['settings']['token'] == 'abc'
    assert created['target_kind'] == 'agent'
    assert logged.post('/api/channels', json={'target_id': 'nobody'}).status_code == 422
    assert logged.post('/api/channels', json={'target_kind': 'assistant', 'target_id': '_default'}).status_code == 422
    listing = logged.get('/api/channels').json()
    assert 'claude' in [t['id'] for t in listing['targets']['agents']] and {t['type'] for t in listing['types']} == {'telegram'}
    sid = logged.post('/api/agents/claude/sessions', json={}).json()['id']
    patched = logged.patch('/api/channels/my-bot', json={'session_id': sid, 'settings': {'proxy': 'http://p'}}).json()
    assert patched['session_id'] == sid and patched['settings'] == {'token': 'abc', 'proxy': 'http://p'}
    assert logged.get('/api/channels/target/agent/claude').json()['channels'][0]['id'] == 'my-bot'
    assert logged.put('/api/channels/target/agent/claude/prompt', json={'prompt': 'Custom'}).json() == {'prompt': 'Custom'}
    assert logged.get('/api/channels/target/agent/claude').json()['prompt'] == 'Custom'
    assert len(logged.get('/api/agents/claude/sessions', params={'offset': 0, 'limit': 1}).json()) == 1
    assert logged.delete('/api/channels/my-bot').json() == {'ok': True}
    assert logged.get('/api/channels').json()['channels'] == []


def test_old_config_is_migrated(tmp_path):
    path = tmp_path / 'channels.toml'
    path.write_text('# header\n[[channels]]\nid = "bot"\nagent_id = "claude"\n[channels.settings]\ntoken = "t"\n\n'
                    '[prompts]\nclaude = "Hi"\n')
    migrate(path)
    text = path.read_text()
    assert '# header' in text and 'agent_id' not in text and 'target_id = "claude"' in text and '"agent:claude" = "Hi"' in text


async def test_assistant_target_queues_while_replying(app):
    service, kind = setup(app)
    chat = app.state.core.modules['chat']
    chat.create_assistant({'name': 'Writer'})
    service.update('bot', target_kind='assistant', target_id='writer')
    await asyncio.sleep(0)
    sent = []
    async def fake_reply(self):
        sent.append(self.items[-1]['text'])
        self.add('text', text='ok')
        self.add('result', duration_ms=0, usage={'input': 0, 'output': 0}, model='', stop_reason='end')
        self.state = 'idle'
    from server.chat import runtime as chat_runtime
    original = chat_runtime.ChatRuntime.reply
    chat_runtime.ChatRuntime.reply = fake_reply
    try:
        await service.on_message(kind, Incoming(chat_id='42', user_id='42', text='Hello'))
        sid = service.find('bot').session_id
        assert chat.view(sid)['origin'] == 'channel' and chat.view(sid)['assistant_id'] == 'writer'
        await until(lambda: kind.sent and kind.sent[-1]['plain'] == 'ok')
        assert sent == ['[system] Via Telegram:\nHello']
        await service.on_command(kind, Incoming(chat_id='42', user_id='42'), 'compact', '')
        assert kind.sent[-1]['plain'] == 'Not supported'
    finally:
        chat_runtime.ChatRuntime.reply = original


async def test_text_between_tools_is_sent_mid_turn(app):
    from claude_agent_sdk import ToolUseBlock
    service, kind = setup(app)
    try:
        await service.on_message(kind, Incoming(chat_id='42', user_id='42', text='Go'))
        sid = service.find('bot').session_id
        runtime = app.state.manager.get_or_create(sid)
        await until(lambda: FakeClaudeSDKClient.instances and FakeClaudeSDKClient.instances[-1].queries)
        client = FakeClaudeSDKClient.instances[-1]
        await until(lambda: any(x['kind'] == 'user' and not x['pending'] for x in runtime.items.items))
        client.push(AssistantMessage(content=[TextBlock('Looking now')], model='opus'))
        client.push(AssistantMessage(content=[ToolUseBlock(id='t1', name='Bash', input={'command': 'ls'})], model='opus'))
        await until(lambda: any(m['plain'] == 'Looking now' for m in kind.sent))
        client.push(AssistantMessage(content=[TextBlock('All done')], model='opus'))
        client.push(result(sid, .01))
        await until(lambda: sid not in service.relays)
        assert [m['plain'] for m in kind.sent] == ['Looking now', 'All done']
    finally:
        await app.state.manager.shutdown()


async def test_new_command_binds_a_new_session(app):
    service, kind = setup(app)
    try:
        await service.on_message(kind, Incoming(chat_id='42', user_id='42', text='hi'))
        first = service.find('bot').session_id
        await service.on_command(kind, Incoming(chat_id='42', user_id='42'), 'new', '')
        second = service.find('bot').session_id
        assert second and second != first and app.state.index.sessions[second]['origin'] == 'channel'
        assert kind.config.session_id == second and 'new session' in kind.sent[-1]['plain']
    finally:
        await app.state.manager.shutdown()


async def test_more_agent_channel_binding_permissions_commands_and_tool_send(app, tmp_path):
    from test_more_agents_acp import Peer
    peer = Peer()
    await peer.start()
    more = app.state.core.modules['more_agents']
    await more.create_agent({'kind': 'acp', 'id': 'phone', 'name': 'Phone', 'host': '127.0.0.1', 'port': peer.port, 'cwd': '/'})
    service, kind = setup(app, target_kind='more_agent', target_id='phone')
    try:
        assert 'phone' in [t['id'] for t in service.targets()['more_agents']]
        # Inbound message creates and binds a More Agents session, injects channel prompt, relays reply
        await service.on_message(kind, Incoming(chat_id='42', user_id='42', text='Hello ACP'))
        sid = service.find('bot').session_id
        assert sid and more.view(sid)['origin'] == 'channel' and more.view(sid)['agent_id'] == 'phone'
        await until(lambda: sid not in service.relays)
        assert any('Hello ACP' in m['plain'] for m in kind.sent) and kind.sent[-1]['plain'] == 'Done'
        first_prompt = next(b['text'] for r in peer.requests if r['method'] == 'session/prompt' for b in r['params']['prompt'] if b['type'] == 'text')
        assert 'through a chat app (Telegram)' in first_prompt and '[system] Via Telegram:\nHello ACP' in first_prompt

        # ACP permission request becomes inline buttons and resolves on callback
        await service.on_message(kind, Incoming(chat_id='42', user_id='42', text='permission'))
        await until(lambda: any(m['buttons'] for m in kind.sent))
        prompt_msg = next(m for m in kind.sent if m['buttons'])
        assert 'Permission' in prompt_msg['plain'] and prompt_msg['buttons'][0][0][0] == 'Allow'
        await service.on_callback(kind, '42', '42', prompt_msg['buttons'][0][0][1], 'cb')
        await until(lambda: any('Allow' in e['html'] for e in kind.edits))
        await until(lambda: sid not in service.relays)

        # /model lists ACP config options and switches them
        await service.on_command(kind, Incoming(chat_id='42', user_id='42'), 'model', 'large')
        assert 'Large' in kind.sent[-1]['plain']
        assert more.view(sid)['config_options'][0]['currentValue'] == 'large'

        # /new creates a fresh More Agents session and binds it
        await service.on_command(kind, Incoming(chat_id='42', user_id='42'), 'new', '')
        sid2 = service.find('bot').session_id
        assert sid2 and sid2 != sid and more.view(sid2)['origin'] == 'channel'

        # tool_send from another ACP session + reply routes back to that session
        other = more.create_session('phone', 'Worker ACP')['id']
        caller = dict(module='more_agents', agent_id='phone', session_id=other)
        assert [c.id for c in service.tool_channels('phone', other, target_kind='more_agent')] == ['bot']
        sent = await service.tool_send(caller, 'bot', 'ACP update')
        assert sent == {'channel_id': 'bot', 'chat_id': '42', 'messages': 1}
        assert kind.sent[-1]['plain'] == '[Phone · Worker ACP]\nACP update'
        await service.on_message(kind, Incoming(chat_id='42', user_id='42', text='Got it', reply_to=kind.sent[-1]['id']))
        await until(lambda: any(x['kind'] == 'user' and 'Got it' in x['text'] for x in more.items(other)))
        await until(lambda: other not in service.relays)
    finally:
        service.live.pop('bot', None)[1].cancel()
        await more.close()
        await peer.close()
        await app.state.manager.shutdown()
