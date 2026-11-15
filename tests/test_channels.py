import asyncio
from claude_agent_sdk import AssistantMessage, TextBlock
from claude_agent_sdk.types import ToolPermissionContext, PermissionResultAllow
from conftest import FakeClaudeSDKClient
from test_runtime import until, result
from server.channels import render
from server.channels.base import ChannelKind, Incoming
from server.channels.config import ChannelConfig, write


class FakeKind(ChannelKind):
    type = 'telegram'
    label = 'Telegram'
    max_text = 200

    def __init__(self, config, service):
        super().__init__(config, service)
        self.sent, self.files, self.edits, self.toasts, self.n = [], [], [], [], 0
        self.status = 'running'

    async def send_text(self, chat_id, html, plain, buttons=None, reply_to=None):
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
    channel = ChannelConfig(id='bot', name='Bot', agent_id='claude', allow_from=['42'], settings={'token': 't'}, **values)
    write(service.config, channels=[channel])
    kind = FakeKind(service.find('bot'), service)
    service.live['bot'] = (kind, asyncio.create_task(asyncio.sleep(3600)))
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
        assert content[0]['text'] == '[via Telegram] Hello' and 'The user sent a file' in content[-1]['text']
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
        assert any(x['kind'] == 'user' and x['text'] == 'Thanks' for x in app.state.manager.get_or_create(other).items.items)
    finally:
        await app.state.manager.shutdown()


def test_channel_routes(logged):
    created = logged.post('/api/channels', json={'name': 'My Bot', 'agent_id': 'claude', 'allow_from': [42],
                                                 'settings': {'token': 'abc'}, 'enabled': False}).json()
    assert created['id'] == 'my-bot' and created['allow_from'] == ['42'] and created['settings']['token'] == 'abc'
    assert logged.post('/api/channels', json={'agent_id': 'nobody'}).status_code == 422
    sid = logged.post('/api/agents/claude/sessions', json={}).json()['id']
    patched = logged.patch('/api/channels/my-bot', json={'session_id': sid, 'settings': {'proxy': 'http://p'}}).json()
    assert patched['session_id'] == sid and patched['settings'] == {'token': 'abc', 'proxy': 'http://p'}
    assert logged.get('/api/channels/agent/claude').json()['channels'][0]['id'] == 'my-bot'
    assert logged.put('/api/channels/agent/claude/prompt', json={'prompt': 'Custom'}).json() == {'prompt': 'Custom'}
    assert len(logged.get('/api/agents/claude/sessions', params={'offset': 0, 'limit': 1}).json()) == 1
    assert logged.delete('/api/channels/my-bot').json() == {'ok': True}
    assert logged.get('/api/channels').json()['channels'] == []
