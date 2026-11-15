"""Channel lifecycle, message routing to Claude sessions, commands and the tool send entry point."""
import asyncio
import html
import json
import logging
import secrets
from datetime import datetime
from pathlib import Path
from ..paths import atomic_write
from . import render
from .config import DEFAULT_PROMPT, open_config, write
from .kinds import KINDS
from .prompts import Prompts
from .relay import Relay

log = logging.getLogger(__name__)
HELP = ('Messages go to the bound agent session. Commands:\n/model [name] - show or switch the model\n'
        '/effort [level] - show or switch the reasoning effort\n/compact - compact the conversation\n'
        '/stop - stop the current turn\nReply to a message sent by another session to talk to that session.')
MAP_LIMIT = 500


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
        try: await kind.run()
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
        session = self.session(channel.session_id) if channel.session_id else None
        return {**channel.model_dump(), 'status': kind.status if kind else ('stopped' if channel.enabled else 'disabled'),
                'error': kind.error if kind else ('' if channel.type in KINDS else f'Unknown type {channel.type}'),
                'identity': kind.identity if kind else '',
                'session_title': (session['title'] or 'New conversation') if session else '',
                'session_missing': bool(channel.session_id and not session)}

    def session(self, sid):
        try: return self.bridge.view('agents', sid)
        except KeyError: return None

    def prompt(self, aid):
        return self.config.data.prompts.get(aid, '')

    def prompt_for(self, agent, session):
        """Injected into the system prompt of a session bound to a channel."""
        bound = [c for c in self.channels() if c.enabled and c.agent_id == agent.id and c.session_id == session['id']]
        if not bound: return ''
        label = KINDS[bound[0].type].label if bound[0].type in KINDS else bound[0].type
        return (self.prompt(agent.id) or DEFAULT_PROMPT).replace('{channel}', label)

    def tool_channels(self, aid, sid):
        """Channels a session may message with the built-in tool: bound to its agent, not to itself."""
        return [c for c in self.channels() if c.enabled and c.agent_id == aid and c.session_id != sid]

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

    def last_chat(self, channel):
        return self.state.get(channel.id, {}).get('last_chat') or (channel.allow_from[0] if channel.allow_from else '')

    # Callback tokens: button data is a short random token
    def token(self, handler, *args):
        key = secrets.token_hex(6)
        self.tokens[key] = (handler, args)
        while len(self.tokens) > 2000: self.tokens.pop(next(iter(self.tokens)))
        return key

    def allowed(self, kind, user_id):
        return str(user_id) in kind.config.allow_from

    async def deny(self, kind, incoming):
        key = (kind.id, incoming.user_id)
        if key in self.warned: return
        self.warned.add(key)
        text = f'You are not on this bot\'s allow list. Your user id is {incoming.user_id}.'
        await kind.send_text(incoming.chat_id, html.escape(text), text)

    async def notice(self, kind, chat_id, text):
        await kind.send_text(chat_id, html.escape(text), text)

    # Inbound
    def bound_session(self, kind):
        """The session this channel talks to; creates and binds one when missing."""
        channel = kind.config
        if not channel.agent_id: raise ValueError('This channel is not bound to an agent yet.')
        session = self.session(channel.session_id) if channel.session_id else None
        if session and session['agent_id'] == channel.agent_id: return session['id']
        sid = self.bridge.create_claude(channel.agent_id, '', origin='channel')
        self.update(channel.id, session_id=sid)
        return sid

    def target(self, kind, incoming):
        if incoming.reply_to:
            sid = self.state.get(kind.id, {}).get('threads', {}).get(incoming.reply_to)
            session = self.session(sid) if sid else None
            if session and session['agent_id'] == kind.config.agent_id: return sid, True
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
            for error in incoming.errors: await self.notice(kind, incoming.chat_id, error)
            waiting = self.prompts.awaiting_text(sid)
            if waiting and incoming.text and not incoming.files:
                toast = await self.prompts.text(waiting, incoming.text)
                if toast: await self.notice(kind, incoming.chat_id, toast)
                return
            uploads = []
            for name, path in incoming.files:
                try: uploads.append(await self.bridge.upload(sid, name, path))
                finally: Path(path).unlink(missing_ok=True)
            if not incoming.text and not uploads: return
            label = KINDS[kind.config.type].label
            prefix = f'[via {label}] '
            if kind.config.timestamp: prefix = datetime.now().astimezone().strftime('[system] %Y-%m-%d %H:%M:%S %a %Z ') + prefix
            iid = self.bridge.deliver(sid, incoming.text, uploads, prefix=prefix)
            relay = self.relays.get(sid)
            if relay is None or relay.done or relay.kind is not kind:
                if relay and not relay.done: relay.task.cancel()
                relay = self.relays[sid] = Relay(self, kind, incoming.chat_id, sid, thread=thread)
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
            if name in ('start', 'help'):
                agent = self.agent_name(kind.config.agent_id)
                return await self.notice(kind, chat, f'Agent: {agent or "(none)"}\n\n{HELP}')
            if name not in ('model', 'effort', 'compact', 'stop'):
                # Anything else (skills, custom slash commands) goes to Claude as typed.
                incoming.text = '/' + name + (' ' + arg if arg else '')
                return await self.on_message(kind, incoming)
            sid, _ = self.target(kind, incoming)
            if name == 'compact':
                self.bridge.control(sid, 'compact')
                return await self.notice(kind, chat, 'Compacting the conversation...')
            if name == 'stop':
                self.bridge.control(sid, 'interrupt')
                return await self.notice(kind, chat, 'Stopping.')
            values = self.agents.models() if name == 'model' else list(self.agents.efforts)
            if arg: return await self.notice(kind, chat, await self.set_option(sid, name, arg, values))
            current = (self.session(sid)['overrides'].get(name) or 'default')
            rows = [[(('[x] ' if v == current else '') + v, self.token(self.set_option, sid, name, v, values))] for v in values]
            rows.append([('Default', self.token(self.set_option, sid, name, '', values))])
            text = f'Current {name}: {current}. Pick one:'
            await kind.send_text(chat, html.escape(text), text, rows)
        except Exception as exc:
            await self.notice(kind, chat, str(exc))

    async def set_option(self, sid, name, value, values):
        if value and name == 'effort' and value not in values:
            raise ValueError(f'Unknown effort. Use one of: {", ".join(values)}')
        self.bridge.control(sid, 'set_' + name, value or None)
        return f'{name.capitalize()} set to {value or "default"}.'

    def agent_name(self, aid):
        agent = next((a for a in self.agents.agents() if a.id == aid), None)
        return agent.name if agent else ''

    # Outbound from the built-in tool
    async def tool_send(self, caller, channel_id, text='', files=(), chat_id=''):
        channel = next((c for c in self.tool_channels(caller['agent_id'], caller['session_id']) if c.id == channel_id), None)
        if channel is None: raise ValueError('Unknown channel, or not available to this session')
        kind = self.live.get(channel.id, (None,))[0]
        if kind is None or kind.status != 'running': raise ValueError(f'Channel {channel.id} is not running')
        chat = str(chat_id or self.last_chat(channel))
        if not chat: raise ValueError('No chat to send to: nobody has messaged this channel and allow_from is empty')
        if chat not in channel.allow_from and chat != self.state.get(channel.id, {}).get('last_chat'):
            raise ValueError('chat_id must be a known chat of this channel')
        missing = [p for p in files if not Path(p).is_file()]
        if missing: raise ValueError(f'File not found: {missing[0]}')
        session = self.session(caller['session_id']) or {}
        header = f"[{self.agent_name(caller['agent_id'])} · {session.get('title') or 'New conversation'}]"
        sent = []
        chunks = render.split(text, kind.max_text - 100) if text.strip() else ['']
        for i, chunk in enumerate(chunks):
            head = header + '\n' if i == 0 else ''
            sent.append(await kind.send_text(chat, f'<b>{html.escape(head.strip())}</b>\n{render.markdown(chunk)}' if head
                                             else render.markdown(chunk), head + chunk))
        for path in files: sent.append(await kind.send_file(chat, path))
        self.remember(kind, sent, caller['session_id'])
        return {'channel_id': channel.id, 'chat_id': chat, 'messages': len(sent)}

    # Config edits
    def update(self, cid, **values):
        channels = [c.model_copy(update=values) if c.id == cid else c for c in self.channels()]
        write(self.config, channels=channels)
        asyncio.get_running_loop().create_task(self.config_changed())
