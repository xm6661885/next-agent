"""One Room per group: FIFO user messages, member turns in the group's mode, live patches, stop and IM bots."""
import asyncio
import html
import logging
import re
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from ..messaging import render
from ..messaging.kinds import KINDS
from .config import now, room_host

log = logging.getLogger(__name__)
MODULES = {'agent': 'agents', 'more_agent': 'more_agents', 'assistant': 'chat'}
SILENT = 'NO_REPLY'
SILENT_REPLIES = {SILENT, '[PASS]'}   # exact replies that keep the member silent


def silent(text): return text.strip().strip('`').strip() in SILENT_REPLIES
PATCH_INTERVAL = 0.5
TYPING_INTERVAL = 4.5
MAX_MESSAGES, MAX_CHARS = 50, 20000
MAP_LIMIT = 500
HELP = ('Messages go to the group. @mention a member (or its bot, or reply to its message) to address it.\n'
        '/stop - stop every member\n/stop <name> - stop one member\n/help - this help')


class BotPort:
    """The `service` a member's bot reports to (see server/messaging/base.py)."""
    def __init__(self, room, mid): self.room, self.mid = room, mid

    @property
    def tmp(self): return self.room.service.tmp

    def changed(self): self.room.service.changed()
    def allowed(self, kind, user_id): return self.room.allows(user_id)
    async def on_message(self, kind, incoming): await self.room.im_message(kind, incoming)
    async def on_command(self, kind, incoming, name, arg): await self.room.im_command(kind, incoming, name, arg)
    async def on_callback(self, kind, chat_id, user_id, data, callback=None): await kind.answer_callback(callback, '')


class Room:
    def __init__(self, service, gid):
        self.service, self.gid, self.store = service, gid, service.store
        self.pending = deque()   # (user message id, [member ids addressed through IM])
        self.queue = []          # member ids due to speak for the current user message
        self.running = {}        # member id -> activity
        self.stopped = set()
        self.halted = False
        self.hops = self.limit = 0
        self.worker = None
        self.subscribers = set()
        self.viewers = 0
        self.bots = {}           # member id -> (kind, task)
        self.bot_errors = {}     # member id -> error when the bot could not be created
        self.bot_key = None
        self.warned = set()
        self.tasks = set()

    @property
    def group(self): return self.service.group(self.gid)

    @property
    def bridge(self): return self.service.core.bridge

    def member(self, mid): return next((m for m in self.group.members if m.id == mid), None)

    def display(self, mid):
        member = self.member(mid)
        return self.service.display_name(member) if member else mid

    # Events
    def emit(self, event):
        for queue in list(self.subscribers):
            try: queue.put_nowait(event)
            except asyncio.QueueFull:
                self.subscribers.discard(queue)
                queue.get_nowait()
                queue.put_nowait({'type': '__overflow__'})

    def status(self, feed=True):
        self.emit({'type': 'status', 'running': dict(self.running), 'queue': list(self.queue)})
        if feed: self.service.changed()

    def snapshot(self):
        messages = self.store.messages(self.gid)
        return {'type': 'snapshot', 'messages': messages[-100:], 'has_more': len(messages) > 100,
                'running': dict(self.running), 'queue': list(self.queue)}

    def mark_read(self):
        state = self.store.state(self.gid)
        if state['unread']:
            state['unread'] = False
            self.store.save_state(self.gid)
            self.service.changed()

    def post(self, role, text='', member=None, **fields):
        message = self.store.add(self.gid, role, text, member, **fields)
        self.emit({'type': 'message', 'message': message})
        if role == 'system': self.spawn(self.im_send(self.host(), text))
        self.touched(role == 'system')
        return message

    def patch(self, message, persist=False, **fields):
        message.update(fields)
        self.emit({'type': 'patch', 'id': message['id'], 'patch': fields})
        if persist: self.store.save(self.gid)

    def remove(self, message):
        self.store.remove(self.gid, message['id'])
        self.emit({'type': 'remove', 'id': message['id']})

    def touched(self, unread=False):
        if unread and not self.viewers:
            self.store.state(self.gid)['unread'] = True
            self.store.save_state(self.gid)
        self.service.changed()

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    # Mentions
    def mentions(self, text, exclude=None):
        """Member ids @mentioned by display name (case-insensitive, longest name first), in text order."""
        names = [(self.service.display_name(m).lower(), m.id) for m in self.group.members]
        names += [(self.bot_status(m.id)['identity'].lstrip('@').lower(), m.id) for m in self.group.members]   # @their_bot
        names = sorted(names, key=lambda x: -len(x[0]))
        low, found = text.lower(), []
        for match in re.finditer('@', low):
            hit = next((mid for name, mid in names if name and low.startswith(name, match.end())), None)
            if hit and hit != exclude and hit not in found: found.append(hit)
        return found

    # User input
    def user_message(self, text, attachments=(), source='web', user_name='', addressed=()):
        message = self.post('user', text, attachments=list(attachments), source=source, user_name=user_name)
        if source == 'web' and self.group.platform:
            self.spawn(self.im_send(self.host(), f'[web] {text}' if text else '[web]', [a['path'] for a in attachments]))
        self.pending.append((message['id'], list(addressed)))
        if not self.worker or self.worker.done(): self.worker = asyncio.create_task(self.work())
        return message

    async def command(self, text):
        """`/stop [name]`; returns False when the text is not a command."""
        name, _, arg = text.strip()[1:].partition(' ')
        if name.lower() != 'stop': return False
        arg = arg.strip().lstrip('@').lower()
        if not arg:
            await self.stop()
            return True
        member = next((m for m in self.group.members if arg in (m.id, self.service.display_name(m).lower())), None)
        if member is None: raise ValueError(f'Unknown member: {arg}')
        await self.stop(member.id)
        return True

    async def stop(self, mid=None):
        if mid is None:
            self.halted = True
            self.queue.clear()
            self.pending.clear()
            targets = list(self.running)
        else:
            if mid in self.queue: self.queue.remove(mid)
            targets = [mid] if mid in self.running else []
        for target in targets:
            self.stopped.add(target)
            member = self.member(target)
            if member and member.session_id:
                try: await self.bridge.stop(MODULES[member.kind], member.session_id)
                except Exception as exc: log.warning('Group stop failed: %s', exc)
        self.status()

    # Scheduling
    async def work(self):
        while self.pending:
            mid, addressed = self.pending.popleft()
            message = self.store.find(self.gid, mid)
            try:
                if message: await self.process(message, addressed)
            except Exception:
                log.exception('Group %s turn failed', self.gid)
            self.queue.clear()
            self.status()

    async def process(self, message, addressed):
        group, defaults = self.group, self.service.config.data.defaults
        members = [m.id for m in group.members]
        if not members: return
        self.halted, self.hops, self.limit = False, 0, group.max_hops or defaults.max_hops
        named = list(dict.fromkeys(self.mentions(message['text']) + [m for m in addressed if m in members]))
        if named: return await self.chain(named, True)
        if group.mode == 'mention': return await self.chain([group.host if group.host in members else members[0]], True)
        if group.mode == 'sequential': return await self.chain(members, False)
        if group.mode == 'parallel':
            batch = members[:self.limit]
            self.hops = len(batch)
            await asyncio.gather(*(self.turn(m, parallel=True) for m in batch))
            if len(members) > len(batch) and not self.halted: self.post('system', 'Hop limit reached')
            return
        for _ in range(group.max_rounds or defaults.max_rounds):
            self.queue, spoke = list(members), False
            self.status()
            while self.queue:
                if not self.hop(): return
                spoke = bool(await self.turn(self.queue.pop(0))) or spoke
            if not spoke or self.halted: return

    def hop(self):
        if self.hops >= self.limit:
            self.queue.clear()
            self.post('system', 'Hop limit reached')
            return False
        self.hops += 1
        return True

    async def chain(self, queue, handoff):
        self.queue = list(queue)
        self.status()
        while self.queue:
            if not self.hop(): return
            mid = self.queue.pop(0)
            reply = await self.turn(mid)
            if handoff and reply and not self.halted:
                for other in self.mentions(reply, exclude=mid):
                    if other not in self.queue: self.queue.append(other)
                self.status()

    def delta(self, mid):
        """Messages since the member's cursor, excluding its own, stopping at another member's unfinished reply.
        -> (messages, new cursor)"""
        messages = self.store.messages(self.gid)
        cursor = self.store.state(self.gid)['cursors'].get(mid)
        start = next((i + 1 for i, m in enumerate(messages) if m['id'] == cursor), 0)
        start = max([start] + [i + 1 for i, m in enumerate(messages) if m.get('divider')])   # nothing before a reset
        out, last = [], cursor
        for message in messages[start:]:
            if message['role'] == 'member' and message['status'] == 'streaming': break
            last = message['id']
            if message['role'] == 'member' and (message['member'] == mid or not message['text'].strip()): continue
            out.append(message)
        return out, last

    def format(self, messages, member, module, first):
        group, lines = self.group, []
        for message in messages:
            when = datetime.fromisoformat(message['ts']).astimezone().strftime('%H:%M')
            if message['role'] == 'user': who = f"{message['user_name'] or 'User'} (user)"
            elif message['role'] == 'system': who = 'System'
            else: who = self.display(message['member'])
            line = f"{who} · {when}: {message['text']}"
            listed = [a['path'] for a in message['attachments']
                      if module == 'more_agents' or module == 'chat' and not a['is_image']]
            if listed: line += '\n[files: ' + ', '.join(listed) + ']'
            lines.append(line)
        omitted = max(0, len(lines) - MAX_MESSAGES)
        lines = lines[omitted:]
        while len(lines) > 1 and sum(len(line) + 1 for line in lines) > MAX_CHARS:
            lines.pop(0)
            omitted += 1
        head = f'[Group "{group.name or group.id}" · new messages]'
        if omitted: head += f'\n({omitted} earlier messages omitted)'
        body = '\n'.join([head, *lines]) if lines else head + '\n(no new messages)'
        text = f'{body}\n---\nYour turn, {self.service.display_name(member)}. Reply to the group, or answer exactly {SILENT} to stay silent.'
        if first and module == 'more_agents': text = self.service.render_prompt(group, member) + '\n\n' + text
        return text

    async def turn(self, mid, parallel=False):
        """Run one member turn; returns the posted text, or None (pass, stopped, error)."""
        member = self.member(mid)
        if member is None or self.halted: return None
        if not self.delta(mid)[0]: return None   # nothing new for this member: don't make it answer an empty batch
        module = MODULES[member.kind]
        self.stopped.discard(mid)
        self.running[mid] = 'thinking'
        self.status()
        message = self.post('member', '', mid, status='streaming', activity='thinking')
        try:
            sid, first = self.service.ensure_session(self.gid, member)
            member = self.member(mid)
            self.patch(message, session_id=sid)
            messages, cursor = self.delta(mid)
            state = self.store.state(self.gid)
            if cursor: state['cursors'][mid] = cursor
            self.store.save_state(self.gid)
            text = self.format(messages, member, module, first)
            uploads = [a for m in messages for a in m['attachments']]
            watcher = asyncio.create_task(self.watch(member, module, sid, message))
            try: result = await self.service.run(member, module, sid, text, uploads)
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
        except Exception as exc:
            log.warning('Group member turn failed: %s', exc)
            result = {'text': '', 'is_error': True, 'error': str(exc) or type(exc).__name__}
        finally:
            self.running.pop(mid, None)
            self.status()
        return await self.finish(member, message, result, parallel)

    async def finish(self, member, message, result, parallel):
        text = (result.get('text') or '').strip()
        if member.id in self.stopped:
            text = text or message['text'].strip()
            if not text: self.remove(message)
            else: self.patch(message, persist=True, text=text, status='stopped', activity='')
            self.touched()
            return None
        if result.get('is_error'):
            error = result.get('error') or 'Turn failed'
            self.patch(message, persist=True, text=text or message['text'], status='error', activity='', error=error)
            self.touched(True)
            await self.im_send(member.id, f'Error: {error}')
            return None
        if not text or silent(text):
            self.remove(message)
            self.touched()
            return None
        self.patch(message, persist=True, text=text, status='done', activity='')
        messages = self.store.messages(self.gid)
        if parallel and messages[-1] is not message:   # parallel replies are posted in finish order
            messages.remove(message)
            messages.append(message)
            message['ts'] = now()
            self.store.save(self.gid)
            self.emit({'type': 'remove', 'id': message['id']})
            self.emit({'type': 'message', 'message': message})
        self.touched(True)
        await self.im_send(member.id, text)
        return text

    async def watch(self, member, module, sid, message):
        """Patch the member message with the backing session's live text and activity; typing in IM."""
        runtime = self.bridge.live(module, sid)
        queue = asyncio.Queue(maxsize=10000)
        runtime.subscribers.add(queue)
        baseline = {i['id'] for i in self.bridge.live_items(module, sid)}
        last_typing, waited = 0.0, False
        try:
            while True:
                try: event = await asyncio.wait_for(queue.get(), PATCH_INTERVAL)
                except asyncio.TimeoutError: event = None
                if event and event.get('type') == '__overflow__':
                    runtime.subscribers.discard(queue)
                    queue = asyncio.Queue(maxsize=10000)
                    runtime.subscribers.add(queue)
                items = [i for i in self.bridge.live_items(module, sid) if i['id'] not in baseline
                         and i['kind'] not in ('user', 'result') and not i.get('parent_tool_use_id')]
                text = '\n\n'.join(i['text'] for i in items if i['kind'] == 'text' and i.get('text', '').strip())
                if silent(text) or SILENT.startswith(text.strip()): text = ''   # don't flash NO_REPLY while it streams
                waiting = self.bridge.waiting(module, sid)
                last = items[-1] if items else None
                activity = ('waiting' if waiting else f"tool:{last.get('name', '')}" if last and last['kind'] == 'tool'
                            else '' if last and last['kind'] == 'text' else 'thinking')
                changes = {k: v for k, v in (('text', text), ('activity', activity)) if message[k] != v}
                if changes: self.patch(message, **changes)
                if self.running.get(member.id) != activity and member.id in self.running:
                    self.running[member.id] = activity
                    self.status(feed=False)
                kind = self.bot(member.id)
                if kind and waiting and not waited:
                    waited = True
                    await self.im_send(member.id, 'Waiting for approval in the web console.')
                if kind and time.monotonic() - last_typing > TYPING_INTERVAL:
                    last_typing = time.monotonic()
                    await kind.typing(self.group.chat_id)
        finally:
            runtime.subscribers.discard(queue)

    # IM bots
    def host(self): return room_host(self.group)

    def bot(self, mid):
        kind = self.bots.get(mid, (None,))[0]
        return kind if kind and kind.status == 'running' and self.group.chat_id else None

    def bot_status(self, mid):
        kind = self.bots.get(mid, (None,))[0]
        if mid in self.bot_errors: return {'status': 'error', 'error': self.bot_errors[mid], 'identity': ''}
        if kind is None: return {'status': 'stopped', 'error': '', 'identity': ''}
        return {'status': kind.status, 'error': kind.error, 'identity': kind.identity}

    @staticmethod
    def im_key(group):
        if not group.enabled or not group.platform: return None
        return group.platform, tuple((m.id, sorted(m.bot.items())) for m in group.members)

    async def sync_bots(self):
        group = self.group
        key = self.im_key(group)
        if key == self.bot_key: return
        await self.stop_bots()
        self.bot_key = key
        if key is None or group.platform not in KINDS: return
        for member in group.members:
            config = SimpleNamespace(id=f'{self.gid}.{member.id}', type=group.platform, settings=member.bot)
            try: kind = KINDS[group.platform](config, BotPort(self, member.id), all_messages=True)
            except Exception as exc:   # bad settings: show it on the member, keep the server and other bots up
                log.warning('Group bot %s not started: %s', config.id, exc)
                self.bot_errors[member.id] = str(exc)
                continue
            self.bots[member.id] = (kind, asyncio.create_task(self.supervise(kind)))
        self.service.changed()

    async def supervise(self, kind):
        try: await kind.serve(f'group {self.group.name or self.gid}')
        except asyncio.CancelledError: raise
        except Exception as exc:
            if kind.status != 'error' or not kind.error: kind.status, kind.error = 'error', str(exc)
            log.warning('Group bot %s stopped: %s', kind.id, exc)
            self.service.changed()

    async def stop_bots(self):
        bots, self.bots, self.bot_key, self.bot_errors = self.bots, {}, None, {}
        for kind, task in bots.values():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await kind.close()

    async def close(self):
        await self.stop()
        if self.worker: self.worker.cancel()
        for task in list(self.tasks): task.cancel()
        await self.stop_bots()

    async def notice(self, kind, chat_id, text):
        try: await kind.send_text(chat_id, html.escape(text), text)
        except Exception as exc: log.warning('Group bot notice failed: %s', exc)

    async def im_send(self, mid, text, files=()):
        """Send as the member's bot (Markdown converted, split, <send-file> tags honoured); map the IM ids back."""
        kind = self.bot(mid) if mid else None
        if kind is None: return
        chat = self.group.chat_id
        body, tagged = render.extract_files(text)
        sent = []
        try:
            for chunk in render.split(body, kind.max_text) if body.strip() else []:
                sent.append(await kind.send_text(chat, render.markdown(chunk), chunk))
            for path in [*tagged, *files]:
                if Path(path).is_file(): sent.append(await kind.send_file(chat, path))
        except Exception as exc:
            log.warning('Group bot send failed: %s', exc)
        if sent:
            mapping = self.store.state(self.gid)['im_map']
            for message_id in sent: mapping[str(message_id)] = mid
            while len(mapping) > MAP_LIMIT: mapping.pop(next(iter(mapping)))
            self.store.save_state(self.gid)

    def seen(self, incoming):
        """Every member bot may receive the same message: handle it once."""
        if not incoming.message_id: return False
        state = self.store.state(self.gid)
        if incoming.message_id in state['im_seen']: return True
        state['im_seen'] = (state['im_seen'] + [incoming.message_id])[-MAP_LIMIT:]
        self.store.save_state(self.gid)
        return False

    def allows(self, user_id):
        allow = self.group.allow_from
        return '*' in allow or str(user_id) in allow

    async def gate(self, kind, incoming):
        """Dedupe, allow list and chat binding; True when the message should be handled."""
        drop = lambda: [Path(path).unlink(missing_ok=True) for _, path in incoming.files]
        if self.seen(incoming):
            drop()
            return False
        group = self.group
        if not self.allows(incoming.user_id):
            drop()
            if incoming.user_id not in self.warned:
                self.warned.add(incoming.user_id)
                await self.notice(kind, incoming.chat_id, f"You are not on this group's allow list. Your user id is {incoming.user_id}.")
            return False
        if not group.chat_id: self.service.update_group(self.gid, chat_id=incoming.chat_id)
        elif incoming.chat_id != group.chat_id:
            drop()
            if ('chat', incoming.chat_id) not in self.warned:   # once per chat, not on every message
                self.warned.add(('chat', incoming.chat_id))
                await self.notice(kind, incoming.chat_id, f'This bot belongs to the group {group.name or group.id}.')
            return False
        return True

    async def im_message(self, kind, incoming):
        if await self.gate(kind, incoming): await self.im_deliver(kind, incoming)

    async def im_deliver(self, kind, incoming):
        attachments = [self.store.upload(self.gid, name, source=path) for name, path in incoming.files]
        for error in incoming.errors: await self.notice(kind, incoming.chat_id, error)
        if not incoming.text and not attachments: return
        addressed = [mid for mid, (bot, _) in self.bots.items() if bot.mention_id and bot.mention_id in incoming.mentions]
        mapped = self.store.state(self.gid)['im_map'].get(incoming.reply_to or '')
        if mapped: addressed.append(mapped)
        self.user_message(incoming.text, attachments, self.group.platform, incoming.user_name, addressed)

    async def im_command(self, kind, incoming, name, arg):
        if not await self.gate(kind, incoming): return
        if name in ('help', 'start'):
            names = ', '.join(self.service.display_name(m) for m in self.group.members)
            return await self.notice(kind, incoming.chat_id, f'Group: {self.group.name}\nMembers: {names}\n\n{HELP}')
        if name == 'stop':
            try: await self.command('/stop ' + arg)
            except ValueError as exc: return await self.notice(kind, incoming.chat_id, str(exc))
            return await self.notice(kind, incoming.chat_id, 'Stopping.')
        incoming.text = '/' + name + (' ' + arg if arg else '')
        await self.im_deliver(kind, incoming)
