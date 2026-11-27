import asyncio
from types import SimpleNamespace
import pytest
from server.groupchat.config import Group, Member, write
from server.groupchat.service import GroupService
from server.messaging.base import ChannelKind, Incoming
from test_runtime import until


class FakeBridge:
    def __init__(self):
        self.titles, self.origins, self.calls, self.stopped = {}, {}, [], []
        self.replies = {}      # member display name -> fn(text) -> reply (str or awaitable)
        self.runtimes = {}

    def entities(self):
        row = lambda i, n, k='claude': {'id': i, 'name': n, 'kind': k, 'description': '', 'avatar': 'crab:pink', 'avatar_url': ''}
        return {'agent': [row('claude', 'Claude', 'claude'), row('codex', 'Codex', 'codex')], 'assistant': [row('writer', 'Writer', 'assistant')]}

    def view(self, module, sid):
        if sid not in self.titles: raise KeyError(sid)
        return {'id': sid, 'kind': 'claude'}

    def create(self, title, origin):
        sid = f's{len(self.titles) + 1}'
        self.titles[sid], self.origins[sid] = title, origin
        return sid

    def create_agent(self, ref, title='', origin='', cwd=None): return self.create(title, origin)
    def create_chat(self, ref, title='', origin=''): return self.create(title, origin)
    async def upload(self, sid, name, path): return {'name': name, 'path': path}
    async def upload_chat(self, sid, name, path): return {'name': name, 'path': path}

    async def turn(self, sid, text, uploads=()):
        name = self.titles[sid].split(' · ')[1]
        self.calls.append((name, text, list(uploads)))
        reply = self.replies.get(name, lambda t: '[PASS]')(text)
        if asyncio.iscoroutine(reply): reply = await reply
        return {'session_id': sid, 'text': reply, 'is_error': False, 'error': ''}

    async def run_agent(self, ref, text, session_id=None, uploads=(), **kw): return await self.turn(session_id, text, uploads)
    async def run_chat(self, ref, text, session_id=None, uploads=(), **kw): return await self.turn(session_id, text, uploads)

    def live(self, module, sid): return self.runtimes.setdefault(sid, SimpleNamespace(subscribers=set(), items=[]))
    def live_items(self, module, sid): return self.live(module, sid).items
    def waiting(self, module, sid): return False

    async def stop(self, module, sid):
        self.stopped.append(sid)


@pytest.fixture
def gc(tmp_path):
    events = []
    core = SimpleNamespace(paths=SimpleNamespace(config_dir=tmp_path, root=tmp_path), prompts=[], emit=events.append,
                           modules={'agents': SimpleNamespace(reconfigure=lambda: None)}, bridge=FakeBridge())
    service = GroupService(core)
    return service, core.bridge


def make(service, mode='host', names=('Alice', 'Bob'), **values):
    members = [Member(id=n.lower().replace(' ', '-'), kind='agent', ref='claude', name=n) for n in names]
    write(service.config, groups=[Group(id='g', name='Team', mode=mode, members=members, **values)])
    return service.room('g')


def texts(service):
    return [(m['role'], m['member'], m['text'], m['status']) for m in service.store.messages('g')]


async def settle(room):
    await until(lambda: room.worker and room.worker.done())


async def test_mention_mode_host_and_handoff_and_pass(gc):
    service, bridge = gc
    room = make(service, host='alice')
    bridge.replies = {'Alice': lambda t: 'Looks fine. @bob please check the docs.', 'Bob': lambda t: 'NO_REPLY'}
    room.user_message('Can we ship?')
    await settle(room)
    assert [c[0] for c in bridge.calls] == ['Alice', 'Bob']
    assert texts(service) == [('user', None, 'Can we ship?', 'done'),
                              ('member', 'alice', 'Looks fine. @bob please check the docs.', 'done')]
    bob = bridge.calls[1][1]
    assert 'User (user)' in bob and 'Alice · ' in bob and bob.endswith('or answer exactly NO_REPLY to stay silent.')
    assert set(bridge.origins.values()) == {'group'} and bridge.titles['s1'] == 'Team · Alice'
    assert service.group('g').members[0].session_id == 's1'
    # Bob passed, yet his cursor moved past Alice's reply: the next delta only has the new message.
    room.user_message('@Bob and now?')
    await settle(room)
    assert [c[0] for c in bridge.calls] == ['Alice', 'Bob', 'Bob'] and 'Alice ·' not in bridge.calls[2][1]


async def test_user_mentions_override_mode_in_order(gc):
    service, bridge = gc
    room = make(service, mode='sequential', names=('Alice', 'Bob', 'Bob Smith'))
    bridge.replies = {n: (lambda n: lambda t: f'{n} here')(n) for n in ('Alice', 'Bob', 'Bob Smith')}
    room.user_message('@bob smith first, then @Alice')
    await settle(room)
    assert [c[0] for c in bridge.calls] == ['Bob Smith', 'Alice']


async def test_sequential_sees_previous_replies(gc):
    service, bridge = gc
    room = make(service, mode='sequential')
    bridge.replies = {'Alice': lambda t: 'A says hi', 'Bob': lambda t: 'B agrees'}
    room.user_message('Hello')
    await settle(room)
    assert [c[0] for c in bridge.calls] == ['Alice', 'Bob'] and 'A says hi' in bridge.calls[1][1]


async def test_parallel_same_delta_finish_order(gc):
    service, bridge = gc
    room = make(service, mode='parallel')
    gate = asyncio.Event()
    async def slow(t):
        await gate.wait()
        return 'slow answer'
    bridge.replies = {'Alice': slow, 'Bob': lambda t: 'fast answer'}
    room.user_message('Go')
    await until(lambda: len(bridge.calls) == 2)
    assert 'fast answer' not in bridge.calls[0][1] and 'slow' not in bridge.calls[1][1]
    await until(lambda: any(m['text'] == 'fast answer' for m in service.store.messages('g')))
    gate.set()
    await settle(room)
    assert [m[2] for m in texts(service)] == ['Go', 'fast answer', 'slow answer']


async def test_free_mode_rounds_until_everyone_passes(gc):
    service, bridge = gc
    room = make(service, mode='free', max_rounds=5)
    said = []
    def once(name):
        def reply(t):
            if name in said: return '[PASS]'
            said.append(name)
            return f'{name} idea'
        return reply
    bridge.replies = {'Alice': once('Alice'), 'Bob': once('Bob')}
    room.user_message('Brainstorm')
    await settle(room)
    assert [c[0] for c in bridge.calls] == ['Alice', 'Bob', 'Alice']   # Bob has nothing new after Alice passed: skipped


async def test_hop_limit(gc):
    service, bridge = gc
    room = make(service, max_hops=3)
    bridge.replies = {'Alice': lambda t: '@Bob your turn', 'Bob': lambda t: '@Alice back to you'}
    room.user_message('Ping pong')
    await settle(room)
    assert len(bridge.calls) == 3 and texts(service)[-1] == ('system', None, 'Hop limit reached', 'done')


async def test_stop_all_keeps_partial_text_and_clears_queue(gc):
    service, bridge = gc
    room = make(service, mode='sequential')
    release = asyncio.Event()
    async def blocked(t):
        await release.wait()
        return ''
    bridge.replies = {'Alice': blocked, 'Bob': lambda t: 'never'}
    room.user_message('Long task')
    await until(lambda: 'alice' in room.running)
    bridge.live('agents', 's1').items.append({'id': 'x', 'kind': 'text', 'text': 'partial'})
    await until(lambda: service.store.messages('g')[-1]['text'] == 'partial')
    await room.command('/stop')
    assert bridge.stopped == ['s1'] and room.queue == []
    release.set()
    await settle(room)
    assert texts(service)[-1] == ('member', 'alice', 'partial', 'stopped') and [c[0] for c in bridge.calls] == ['Alice']
    with pytest.raises(ValueError): await room.command('/stop nobody')


def test_delta_format_limits_and_files(gc):
    service, bridge = gc
    room = make(service, names=('Alice', 'Bob'))
    member = service.group('g').members[1]
    for i in range(55): room.store.add('g', 'user', f'm{i}', user_name='Alex')
    room.store.add('g', 'member', 'note', 'alice', attachments=[{'path': '/x/a.txt', 'is_image': False}])
    messages, cursor = room.delta('bob')
    text = room.format(messages, member, 'chat', True)
    assert '(6 earlier messages omitted)' in text and 'Alex (user)' in text and '[files: /x/a.txt]' in text
    assert '[files:' not in room.format(messages, member, 'agents', False) and cursor == messages[-1]['id']


def test_prompt_provider(gc):
    service, bridge = gc
    make(service)
    members = [m.model_copy(update={'session_id': 'sx'}) if m.id == 'bob' else m for m in service.group('g').members]
    write(service.config, groups=[service.group('g').model_copy(update={'members': members})])
    prompt = service.prompt_for('agents', 'claude', {'id': 'sx'})
    assert 'You are Bob' in prompt and 'Members speak when @mentioned' in prompt and 'on web' in prompt
    assert service.prompt_for('agents', 'claude', {'id': 'other'}) == ''


class FakeBot(ChannelKind):
    type = 'telegram'
    label = 'Telegram'

    def __init__(self, mention):
        super().__init__(SimpleNamespace(id='b', type='telegram', settings={}), None)
        self.status, self.mention_id, self.sent = 'running', mention, []

    async def send_text(self, chat_id, html, plain, buttons=None, reply_to=None, live=False):
        self.sent.append((chat_id, plain))
        return f'{self.mention_id}-{len(self.sent)}'

    async def send_file(self, chat_id, path, caption=''): return 'f'
    async def typing(self, chat_id): pass


async def test_im_dedupe_allow_list_chat_binding_and_bot_mentions(gc):
    service, bridge = gc
    room = make(service, platform='telegram', allow_from=['7'])
    alice, bob = FakeBot('@alice_bot'), FakeBot('@bob_bot')
    room.bots = {'alice': (alice, None), 'bob': (bob, None)}
    bridge.replies = {'Bob': lambda t: 'Bob replies', 'Alice': lambda t: '[PASS]'}
    stranger = Incoming(chat_id='-1', user_id='9', text='hi', message_id='-1:1')
    await room.im_message(alice, stranger)
    await room.im_message(bob, Incoming(chat_id='-1', user_id='9', text='hi', message_id='-1:2'))
    assert len(alice.sent) == 1 and 'Your user id is 9' in alice.sent[0][1] and not bob.sent
    incoming = dict(chat_id='-1', user_id='7', user_name='alex', text='hello team', message_id='-1:3', mentions=['@bob_bot'])
    await room.im_message(alice, Incoming(**incoming))
    await room.im_message(bob, Incoming(**incoming))
    await settle(room)
    assert service.group('g').chat_id == '-1'
    users = [m for m in service.store.messages('g') if m['role'] == 'user']
    assert len(users) == 1 and users[0]['source'] == 'telegram' and users[0]['user_name'] == 'alex'
    assert [c[0] for c in bridge.calls] == ['Bob'] and bob.sent[-1] == ('-1', 'Bob replies')
    # Replying to Bob's bot message addresses Bob; another chat is refused.
    await room.im_message(alice, Incoming(chat_id='-1', user_id='7', text='more?', message_id='-1:4', reply_to='@bob_bot-1'))
    await settle(room)
    assert [c[0] for c in bridge.calls] == ['Bob', 'Bob']
    await room.im_message(alice, Incoming(chat_id='-2', user_id='7', text='x', message_id='-2:1'))
    assert 'belongs to the group Team' in alice.sent[-1][1]


async def test_member_with_nothing_new_is_skipped(gc):
    service, bridge = gc
    room = make(service, host='alice')
    bridge.replies = {'Alice': lambda t: 'Hi'}
    room.user_message('hi')
    await settle(room)
    room.pending.append((service.store.messages('g')[0]['id'], []))   # a duplicate trigger of an answered message
    room.worker = asyncio.create_task(room.work())
    await settle(room)
    assert [c[0] for c in bridge.calls] == ['Alice'] and len(service.store.messages('g')) == 2


def test_telegram_ignores_bots_and_dedupes_across_bots():
    from server.messaging.kinds.telegram import Telegram
    a = {'chat': {'id': -5}, 'from': {'id': 7}, 'date': 100, 'message_id': 3, 'text': 'hi'}
    b = {**a, 'message_id': 9}   # basic groups: every bot numbers messages itself
    assert Telegram.dedupe_id(a) == Telegram.dedupe_id(b) != Telegram.dedupe_id({**a, 'text': 'yo'})
    seen = []
    bot = Telegram.__new__(Telegram)
    bot.service = SimpleNamespace(allowed=lambda *_: True, on_message=lambda k, i: seen.append(i))
    asyncio.run(bot.update({'message': {**a, 'from': {'id': 8, 'is_bot': True, 'username': 'other_bot'}}}))
    assert seen == []


async def test_mention_mode_ignores_plain_and_replies_to_mention(gc):
    service, bridge = gc
    room = make(service, mode='mention')
    bridge.replies = {'Alice': lambda t: 'Alice here', 'Bob': lambda t: 'Bob here @Alice'}
    room.user_message('Just a note without mentions')
    await settle(room)
    assert bridge.calls == []
    room.user_message('Hey @Bob check this')
    await settle(room)
    assert [c[0] for c in bridge.calls] == ['Bob', 'Alice']


async def test_unlimited_hops_and_rounds_when_zero(gc):
    service, bridge = gc
    room = make(service, mode='free', max_hops=0, max_rounds=0)
    count = {'Alice': 0, 'Bob': 0}
    def reply(name):
        def fn(t):
            count[name] += 1
            return f'{name} {count[name]}' if count[name] <= 4 else 'NO_REPLY'
        return fn
    bridge.replies = {'Alice': reply('Alice'), 'Bob': reply('Bob')}
    room.user_message('Keep going')
    await settle(room)
    assert count == {'Alice': 5, 'Bob': 4}
    assert all(m[2] != 'Hop limit reached' for m in texts(service))


async def test_archive_moves_transcript_to_history(gc):
    service, bridge = gc
    room = make(service, host='alice')
    bridge.replies = {'Alice': lambda t: 'Hi'}
    room.user_message('old topic')
    await settle(room)
    archived = service.store.archive('g')
    assert archived and archived['title'] == 'old topic' and archived['count'] == 2
    assert service.store.messages('g') == []
    hist = service.store.history_list('g')
    assert len(hist) == 1 and hist[0]['id'] == archived['id']
    rec = service.store.history_get('g', archived['id'])
    assert rec and len(rec['messages']) == 2
    assert service.store.history_delete('g', archived['id']) is True
    assert service.store.history_list('g') == []
    room.user_message('new topic')
    await settle(room)
    assert 'new topic' in bridge.calls[-1][1] and 'old topic' not in bridge.calls[-1][1]
