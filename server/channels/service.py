"""Channel lifecycle, message routing to Claude / Chat sessions, commands and the tool send entry point."""
import asyncio
import html
import json
import logging
import secrets
from datetime import datetime
from pathlib import Path
from ..paths import atomic_write
from ..messaging import render
from .config import DEFAULT_PROMPT, open_config, write
from ..messaging.kinds import KINDS
from .prompts import Prompts
from .relay import Relay

log = logging.getLogger(__name__)
HELP = ('Messages go to the bound session. Commands:\n/new - start a new session and bind it\n/model [name] - show or switch the model\n'
        '/effort [level] - show or switch the reasoning effort\n/compact - compact the conversation\n'
        '/stop - stop the current turn\nReply to a message sent by another session to talk to that session.')
MODULES = {'agent': 'agents', 'more_agent': 'more_agents', 'assistant': 'chat'}
KIND_BY_MODULE = {v: k for k, v in MODULES.items()}
TARGET_KEY = {'agent': 'agents', 'more_agent': 'more_agents', 'assistant': 'assistants'}
KIND_LABEL = {'agent': 'Agent', 'more_agent': 'More Agent', 'assistant': 'Assistant'}
MAP_LIMIT = 500
OUTBOX_ITEM = 2000    # chars kept per message other sessions sent to a chat
OUTBOX_KEEP = 20      # messages kept per channel until the bound session sees them
OUTBOX_TOTAL = 8000   # chars injected at most; older ones are summarized as a count


class ChannelService:
    def __init__(self, core):
        self.core = core
        self.config = open_config(core.paths)
        core.modules.setdefault('raw_configs', {})['channels'] = self.config
        self.root = core.paths.root / 'channels'
        self.tmp = self.root / 'tmp'
        self.tmp.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state_path = self.root / 'state.json'
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        self.live = {}      # channel id -> (kind instance, task)
        self.relays = {}    # session id -> Relay
        self.tokens = {}    # callback token -> (handler, args)
        self.warned = set()
        self.prompts = Prompts(self)
        core.prompts.append(self.prompt_for)

    @property
    def bridge(self): return self.core.bridge

    @property
    def agents(self): return self.core.modules['agents']

    def channels(self): return self.config.data.channels

    def find(self, cid):
        channel = next((c for c in self.channels() if c.id == cid), None)
        if channel is None: raise KeyError(cid)
        return channel

    # Lifecycle
    async def startup(self):
        for path in self.tmp.iterdir(): path.unlink(missing_ok=True)
        await self.sync()

    async def sync(self):
        """Start, restart or stop channel workers to match the config."""
        wanted = {c.id: c for c in self.channels() if c.enabled}
        for cid, (kind, task) in list(self.live.items()):
            if cid not in wanted or kind.config.model_dump() != wanted[cid].model_dump():
                if cid in wanted and self.same_connection(kind.config, wanted[cid]):
                    kind.config = wanted[cid]   # only routing or display options changed
                    continue
                await self.stop(cid)
        for cid, channel in wanted.items():
            if cid not in self.live and channel.type in KINDS:
                kind = KINDS[channel.type](channel, self)
                self.live[cid] = (kind, asyncio.create_task(self.supervise(kind)))
        self.changed()

    @staticmethod
    def same_connection(a, b):
        return (a.type, a.settings) == (b.type, b.settings)

    async def supervise(self, kind):
        try: await kind.serve(f'channel {kind.config.name or kind.id}')
        except asyncio.CancelledError: raise
        except Exception as exc:
            if kind.status != 'error' or not kind.error: kind.status, kind.error = 'error', str(exc)
            log.warning('Channel %s stopped: %s', kind.id, exc)
            self.changed()

    async def stop(self, cid):
        kind, task = self.live.pop(cid)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await kind.close()

    async def shutdown(self):
        for cid in list(self.live): await self.stop(cid)
        for relay in list(self.relays.values()): relay.task.cancel()

    def changed(self):
        self.core.emit({'type': 'channels_changed', 'module': 'channels'})

    async def config_changed(self):
        await self.sync()
        self.agents.reconfigure()

    # Views
    def view(self, channel):
        kind = self.live.get(channel.id, (None,))[0]
        session = self.session(channel, channel.session_id) if channel.session_id else None
        return {**channel.model_dump(), 'status': kind.status if kind else ('stopped' if channel.enabled else 'disabled'),
                'error': kind.error if kind else ('' if channel.type in KINDS else f'Unknown type {channel.type}'),
                'identity': kind.identity if kind else '',
                'session_title': (session['title'] or 'New conversation') if session else '',
                'session_missing': bool(channel.session_id and not session)}

    def session(self, channel, sid):
        """The session view if `sid` exists and belongs to the channel's target, else None."""
        try: session = self.bridge.view(MODULES[channel.target_kind], sid)
        except Exception: return None
        owner = session.get('assistant_id') if channel.target_kind == 'assistant' else session.get('agent_id')
        return session if owner == channel.target_id else None

    def prompt(self, kind, tid):
        return self.config.data.prompts.get(f'{kind}:{tid}', '')

    def prompt_for(self, module, tid, session):
        """core.prompts provider: injected into the system prompt of a session bound to a channel."""
        kind = KIND_BY_MODULE.get(module)
        if not kind: return ''
        bound = [c for c in self.channels() if c.enabled and c.target_kind == kind and c.target_id == tid and c.session_id == session['id']]
        if not bound: return ''
        label = KINDS[bound[0].type].label if bound[0].type in KINDS else bound[0].type
        return (self.prompt(kind, tid) or DEFAULT_PROMPT).replace('{channel}', label)

    def tool_channels(self, aid, sid, target_kind='agent'):
        """Channels an agent session may message with the built-in tool: bound to its agent, not to itself."""
        return [c for c in self.channels() if c.enabled and c.target_kind == target_kind and c.target_id == aid and c.session_id != sid]

    # Persistence of chat state: last chat per channel and message -> session map for reply routing
    def save_state(self):
        atomic_write(self.state_path, json.dumps(self.state))

    def remember(self, kind, message_ids, sid):
        if not message_ids: return
        entry = self.state.setdefault(kind.id, {})
        mapping = entry.setdefault('threads', {})
        for mid in message_ids: mapping[str(mid)] = sid
        while len(mapping) > MAP_LIMIT: mapping.pop(next(iter(mapping)))
        self.save_state()

    def note_outbox(self, channel, caller, title, chat, text, files):
        """Remember a message another session sent, so the bound session sees it with the next incoming message."""
        if caller['session_id'] == channel.session_id: return
        box = self.state.setdefault(channel.id, {}).setdefault('outbox', [])
        body = text if len(text) <= OUTBOX_ITEM else text[:OUTBOX_ITEM] + f'... [truncated {len(text) - OUTBOX_ITEM} chars]'
        caller_kind = KIND_BY_MODULE.get(caller.get('module', 'agents'), 'agent')
        box.append(dict(ts=datetime.now().astimezone().strftime('%Y-%m-%d %H:%M'), agent=self.entity_name(caller_kind, caller['agent_id']),
                        title=title, session_id=caller['session_id'], chat=chat, text=body, files=[Path(f).name for f in files]))
        dropped = max(0, len(box) - OUTBOX_KEEP)
        if dropped:
            del box[:dropped]
            self.state[channel.id]['outbox_dropped'] = self.state[channel.id].get('outbox_dropped', 0) + dropped
        self.save_state()

    def take_outbox(self, cid, sid):
        """The [system] block for the bound session `sid` about messages others sent meanwhile; clears them."""
        entry = self.state.get(cid, {})
        channel = next((c for c in self.channels() if c.id == cid), None)
        box = entry.get('outbox') or []
        if not box or channel is None or channel.session_id != sid: return ''
        dropped = entry.pop('outbox_dropped', 0)
        blocks, used = [], 0
        for m in reversed(box):
            files = f"\n(files: {', '.join(m['files'])})" if m['files'] else ''
            block = (f"[system] {m['ts']} from agent {m['agent']}, session \"{m['title']}\" (session_id {m['session_id']}):\n"
                     f"{m['text']}{files}")
            if blocks and used + len(block) > OUTBOX_TOTAL: break
            blocks.insert(0, block); used += len(block)
        dropped += len(box) - len(blocks)
        entry['outbox'] = []
        self.save_state()
        head = ('[system] Since your last reply, other sessions sent these messages to this chat with the channel_send tool. '
                'The user saw them; their reply below may refer to them.\n')
        if dropped: head += f'[system] {dropped} earlier message(s) were omitted.\n'
        return head + '\n\n'.join(blocks) + '\n\n'

    def last_chat(self, channel):
        return self.state.get(channel.id, {}).get('last_chat') or next((u for u in channel.allow_from if u != '*'), '')

    # Callback tokens: button data is a short random token
    def token(self, handler, *args):
        key = secrets.token_hex(6)
        self.tokens[key] = (handler, args)
        while len(self.tokens) > 2000: self.tokens.pop(next(iter(self.tokens)))
        return key

    def allowed(self, kind, user_id):
        return '*' in kind.config.allow_from or str(user_id) in kind.config.allow_from

    async def deny(self, kind, incoming):
        key = (kind.id, incoming.user_id)
        if key in self.warned: return
        self.warned.add(key)
        text = f'You are not on this bot\'s allow list. Your user id is {incoming.user_id}.'
        await kind.send_text(incoming.chat_id, html.escape(text), text)

    async def notice(self, kind, chat_id, text):
        await kind.send_text(chat_id, html.escape(text), text)

    # Inbound
    def _create_session(self, channel):
        if channel.target_kind == 'agent': return self.bridge.create_claude(channel.target_id, '', origin='channel')
        if channel.target_kind == 'more_agent': return self.bridge.create_more(channel.target_id, '', origin='channel')
        return self.bridge.create_chat(channel.target_id, '', origin='channel')

    def bound_session(self, kind):
        """The session this channel talks to; creates and binds one when missing."""
        channel = kind.config
        if not channel.target_id: raise ValueError('This channel is not bound to an agent or assistant yet.')
        session = self.session(channel, channel.session_id) if channel.session_id else None
        if session: return session['id']
        sid = self._create_session(channel)
        self.update(channel.id, session_id=sid)
        return sid

    def target(self, kind, incoming):
        if incoming.reply_to:
            sid = self.state.get(kind.id, {}).get('threads', {}).get(incoming.reply_to)
            if sid and self.session(kind.config, sid): return sid, True
        return self.bound_session(kind), False

    def note_chat(self, kind, chat_id):
        entry = self.state.setdefault(kind.id, {})
        if entry.get('last_chat') != chat_id:
            entry['last_chat'] = chat_id
            self.save_state()

    async def on_message(self, kind, incoming):
        if not self.allowed(kind, incoming.user_id):
            for _, path in incoming.files: Path(path).unlink(missing_ok=True)
            return await self.deny(kind, incoming)
        self.note_chat(kind, incoming.chat_id)
        try:
            sid, thread = self.target(kind, incoming)
            tkind = kind.config.target_kind
            for error in incoming.errors: await self.notice(kind, incoming.chat_id, error)
            waiting = self.prompts.awaiting_text(sid)
            if waiting and incoming.text and not incoming.files:
                toast = await self.prompts.text(waiting, incoming.text)
                if toast: await self.notice(kind, incoming.chat_id, toast)
                return
            uploads = []
            for name, path in incoming.files:
                try:
                    if tkind == 'agent': uploads.append(await self.bridge.upload(sid, name, path))
                    elif tkind == 'more_agent': uploads.append(await self.bridge.upload_more(sid, name, path))
                    else: uploads.append(await self.bridge.upload_chat(sid, name, path))
                except Exception as exc:
                    await self.notice(kind, incoming.chat_id, f'{name}: {getattr(exc, "detail", None) or exc}')
                finally: Path(path).unlink(missing_ok=True)
            if not incoming.text and not uploads: return
            label = KINDS[kind.config.type].label
            prefix = ('' if thread else self.take_outbox(kind.id, sid)) + f'[system] Via {label}:\n'
            if tkind == 'agent': iid = self.bridge.deliver(sid, incoming.text, uploads, prefix=prefix)
            elif tkind == 'more_agent': iid = self.bridge.deliver_more(sid, incoming.text, uploads, prefix=prefix)
            else: iid = self.bridge.deliver_chat(sid, incoming.text, uploads, prefix=prefix)
            relay = self.relays.get(sid)
            if relay is None or relay.done or relay.kind is not kind:
                if relay and not relay.done: relay.task.cancel()
                relay = self.relays[sid] = Relay(self, kind, incoming.chat_id, sid, MODULES[tkind], thread=thread)
            relay.track(iid, incoming.chat_id)
        except Exception as exc:
            for _, path in incoming.files: Path(path).unlink(missing_ok=True)
            log.warning('Channel message failed: %s', exc)
            await self.notice(kind, incoming.chat_id, str(exc))

    def relay_done(self, relay):
        if self.relays.get(relay.sid) is relay: self.relays.pop(relay.sid)

    async def on_callback(self, kind, chat_id, user_id, data, callback=None):
        if not self.allowed(kind, user_id):
            return await kind.answer_callback(callback, 'Not allowed')
        handler, args = self.tokens.get(data, (None, ()))
        toast = 'This button has expired'
        if handler:
            try: toast = await handler(*args) or ''
            except Exception as exc: toast = str(exc)
        await kind.answer_callback(callback, toast)

    async def on_command(self, kind, incoming, name, arg):
        if not self.allowed(kind, incoming.user_id): return await self.deny(kind, incoming)
        self.note_chat(kind, incoming.chat_id)
        chat = incoming.chat_id
        try:
            tkind = kind.config.target_kind
            claude = tkind == 'agent'
            if name in ('start', 'help'):
                label = KIND_LABEL.get(tkind, 'Agent')
                return await self.notice(kind, chat, f'{label}: {self.target_name(kind.config) or "(none)"}\n\n{HELP}')
            if name == 'new':
                channel = kind.config
                if not channel.target_id: return await self.notice(kind, chat, 'This channel is not bound to an agent or assistant yet.')
                sid = self._create_session(channel)
                kind.config = channel.model_copy(update={'session_id': sid})   # route at once; the write below syncs too
                self.update(channel.id, session_id=sid)
                return await self.notice(kind, chat, 'Started a new session. New messages go there.')
            if name not in ('model', 'effort', 'compact', 'stop'):
                # Anything else (skills, custom slash commands) goes to the agent as typed.
                incoming.text = '/' + name + (' ' + arg if arg else '')
                return await self.on_message(kind, incoming)
            sid, _ = self.target(kind, incoming)
            if name == 'compact':
                if claude:
                    self.bridge.control(sid, 'compact')
                    return await self.notice(kind, chat, 'Compacting the conversation...')
                if tkind == 'more_agent':
                    session = self.session(kind.config, sid)
                    if any(c.get('name') == 'compact' for c in (session.get('commands') or [])):
                        incoming.text = '/compact' + (' ' + arg if arg else '')
                        return await self.on_message(kind, incoming)
                return await self.notice(kind, chat, 'Not supported')
            if name == 'stop':
                if claude: self.bridge.control(sid, 'interrupt')
                elif tkind == 'more_agent': await self.bridge.stop('more_agents', sid)
                else: await self.bridge.control_chat(sid, 'interrupt')
                return await self.notice(kind, chat, 'Stopping.')
            if tkind == 'more_agent':
                session = self.session(kind.config, sid)
                if not session.get('config_options'):
                    await self.bridge.more_connect(sid)
                    session = self.session(kind.config, sid)
                category = 'model' if name == 'model' else 'thought_level'
                opt = next((o for o in (session.get('config_options') or []) if o.get('category') == category), None)
                if not opt: return await self.notice(kind, chat, f'/{name} is not supported by this agent.')
                choices = opt.get('options') or []
                if arg:
                    match = next((o for o in choices if o['value'] == arg or o['value'].lower() == arg.lower() or o['name'].lower() == arg.lower()), None)
                    if not match:
                        valid = ', '.join(o['value'] for o in choices)
                        raise ValueError(f'Unknown {name}. Use one of: {valid}')
                    return await self.notice(kind, chat, await self.set_more_option(sid, opt['id'], match['value'], match['name']))
                current = opt.get('currentValue') or ''
                cur_label = next((o['name'] for o in choices if o['value'] == current), current or 'default')
                rows = [[(('[x] ' if o['value'] == current else '') + o['name'],
                          self.token(self.set_more_option, sid, opt['id'], o['value'], o['name']))] for o in choices]
                text = f'Current {name}: {cur_label}. Pick one:'
                return await kind.send_text(chat, html.escape(text), text, rows)
            if claude: values = self.agents.models() if name == 'model' else list(self.agents.efforts)
            else: values = self.bridge.chat_options(name)
            if arg: return await self.notice(kind, chat, await self.set_option(sid, name, arg, values, claude))
            current = (self.session(kind.config, sid)['overrides'].get(name) or 'default')
            rows = [[(('[x] ' if v == current else '') + v, self.token(self.set_option, sid, name, v, values, claude))] for v in values]
            rows.append([('Default', self.token(self.set_option, sid, name, '', values, claude))])
            text = f'Current {name}: {current}. Pick one:'
            await kind.send_text(chat, html.escape(text), text, rows)
        except Exception as exc:
            await self.notice(kind, chat, str(exc))

    async def set_more_option(self, sid, config_id, value, label):
        await self.bridge.more_option(sid, config_id, value)
        return f'Set to {label}.'

    async def set_option(self, sid, name, value, values, claude=True):
        if value and (name == 'effort' or not claude) and value not in values:
            raise ValueError(f'Unknown {name}. Use one of: {", ".join(values)}')
        if claude: self.bridge.control(sid, 'set_' + name, value or None)
        else: await self.bridge.control_chat(sid, 'set_' + name, value or None)
        return f'{name.capitalize()} set to {value or "default"}.'

    def agent_name(self, aid):
        agent = next((a for a in self.agents.agents() if a.id == aid), None)
        return agent.name if agent else ''

    def targets(self):
        """Bindable targets: named Claude agents, More Agents and Chat assistants (not the temporary / default ones)."""
        entities = self.bridge.entities()
        return {'agents': entities['agent'], 'more_agents': entities['more_agent'], 'assistants': entities['assistant']}

    def entity_name(self, kind, tid):
        group = self.targets()[TARGET_KEY[kind]]
        return next((t['name'] for t in group if t['id'] == tid), '')

    def target_name(self, channel):
        return self.entity_name(channel.target_kind, channel.target_id)

    # Outbound from the built-in tool
    async def tool_send(self, caller, channel_id, text='', files=(), chat_id=''):
        module = caller.get('module', 'agents')
        tkind = KIND_BY_MODULE.get(module, 'agent')
        channel = next((c for c in self.tool_channels(caller['agent_id'], caller['session_id'], target_kind=tkind) if c.id == channel_id), None)
        if channel is None: raise ValueError('Unknown channel, or not available to this session')
        kind = self.live.get(channel.id, (None,))[0]
        if kind is None or kind.status != 'running': raise ValueError(f'Channel {channel.id} is not running')
        chat = str(chat_id or self.last_chat(channel))
        if not chat: raise ValueError('No chat to send to: nobody has messaged this channel and allow_from is empty')
        if chat not in channel.allow_from and chat != self.state.get(channel.id, {}).get('last_chat'):
            raise ValueError('chat_id must be a known chat of this channel')
        missing = [p for p in files if not Path(p).is_file()]
        if missing: raise ValueError(f'File not found: {missing[0]}')
        session = self.bridge.view(module, caller['session_id'])
        header = f"[{self.entity_name(tkind, caller['agent_id'])} · {session.get('title') or 'New conversation'}]"
        sent = []
        chunks = render.split(text, kind.max_text - 100) if text.strip() else ['']
        for i, chunk in enumerate(chunks):
            head = header + '\n' if i == 0 else ''
            sent.append(await kind.send_text(chat, f'<b>{html.escape(head.strip())}</b>\n{render.markdown(chunk)}' if head
                                             else render.markdown(chunk), head + chunk))
        for path in files: sent.append(await kind.send_file(chat, path))
        self.remember(kind, sent, caller['session_id'])
        self.note_outbox(channel, caller, session.get('title') or 'New conversation', chat, text, files)
        return {'channel_id': channel.id, 'chat_id': chat, 'messages': len(sent)}

    # Config edits
    def update(self, cid, **values):
        channels = [c.model_copy(update=values) if c.id == cid else c for c in self.channels()]
        write(self.config, channels=channels)
        asyncio.get_running_loop().create_task(self.config_changed())
