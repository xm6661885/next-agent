"""Shared session coordinator & WebSocket handler for adapter-based kinds (Antigravity, ACP, ACP stdio, Codex)."""
import asyncio
import copy
import logging
import time
from collections import deque
from contextlib import suppress
from typing import Literal
from uuid import uuid4
from fastapi import HTTPException, WebSocketDisconnect
from pydantic import BaseModel, Field, ValidationError
from ..config import now, stamp
from ..store import page_items
from .adapter_items import Items
from .base import TurnEnded, TurnError
from .claude import titles

log = logging.getLogger(__name__)
RETRY_MAX = 30  # seconds; cap for keepalive reconnect backoff


class AdapterSessionRuntime:
    def __init__(self, manager, kind_obj, sid):
        self.manager, self.kind_obj, self.sid = manager, kind_obj, sid
        self.session = manager.store.sessions[sid]
        self.state = 'offline'
        self.seq = 0
        self.ring = deque(maxlen=500)
        self.subscribers = set()
        self.viewers = 0
        self.commands = asyncio.Queue()
        self.queued = deque()
        self.worker = self.turn = self.active = None
        self.permissions, self.questions = {}, {}
        self.running_since = None
        self.last_activity = time.monotonic()
        self.flush_handle = self.warm_future = self.last_future = None
        self.title_tasks = set()
        self.steered = []
        self.retry_at, self.retry_delay = None, 1
        self.injected_prompt = ''
        self.recalled_ids = set()
        self.items = Items(manager.store.load_items(sid), self.item_event)
        recovered = False
        for item in self.items.items:
            if item.get('streaming'): item['streaming'] = False; recovered = True
            if item.get('pending'): item.update(pending=False, queued=False, cancelled=True); recovered = True
        if recovered: manager.store.save_items(sid, self.items.items)
        self.adapter = kind_obj.adapter(self)

    @property
    def keepalive(self):
        return bool(self.kind_obj.capabilities.get('keepalive', False))

    def emit(self, event):
        self.seq += 1
        event = copy.deepcopy({'seq': self.seq, **event})
        self.ring.append(event)
        for queue in list(self.subscribers):
            try: queue.put_nowait(event)
            except asyncio.QueueFull:
                self.subscribers.discard(queue)
                queue.get_nowait()
                queue.put_nowait({'type': '__overflow__'})
        return event

    def item_event(self, event):
        self.emit(event)
        if not self.flush_handle:
            self.flush_handle = asyncio.get_running_loop().call_later(1, self.flush)

    def flush(self):
        if self.flush_handle: self.flush_handle.cancel()
        self.flush_handle = None
        self.manager.store.save_items(self.sid, self.items.items)

    def elapsed_ms(self):
        return int((time.monotonic() - self.running_since) * 1000) if self.running_since is not None else None

    def state_change(self, state):
        self.state = state
        if state == 'running': self.running_since = time.monotonic()
        elif state != 'interrupting': self.running_since = None
        self.last_activity = time.monotonic()
        self.emit({'type': 'state', 'state': state, 'elapsed_ms': self.elapsed_ms()})
        self.manager.session_state(self.sid)

    def session_changed(self, **values):
        self.manager.store.update(self.sid, **values)
        self.emit({'type': 'session', 'session': self.manager.view(self.sid)})
        self.manager.session_state(self.sid)

    def snapshot(self):
        return dict(
            type='snapshot', seq=self.seq, session=self.manager.view(self.sid), state=self.state,
            **page_items(self.items.items),
            permissions=[r for r, _ in self.permissions.values()],
            questions=[r for r, _ in self.questions.values()],
            elapsed_ms=self.elapsed_ms(),
        )

    def submit(self, typ, payload=None):
        future = asyncio.get_running_loop().create_future()
        self.commands.put_nowait((typ, payload, future))
        if not self.worker or self.worker.done():
            self.worker = asyncio.create_task(self._worker())
        return future

    def enqueue(self, text, attachments=None, client_id=None, *, steer=True, model='', effort='', now=False):
        """now: jump the queue and interrupt the running turn so this message goes next (when steering is unavailable)."""
        attachments = attachments or []
        if not isinstance(text, str) or not text and not attachments:
            raise ValueError('Message is empty')
        queued = self.active is not None or bool(self.queued) or any(i.get('pending') for i in self.items.items)
        item = self.items.add('user', text=text, attachments=attachments, pending=True, queued=queued, client_id=client_id)
        if not self.session['title'] and (text or attachments):
            self.session_changed(title=(text or attachments[0]['name'])[:60])
            self.auto_title(text)
        payload = dict(item=item, text=text, attachments=attachments, steer=steer, model=model, effort=effort, now=now)
        future = self.submit('send', payload)
        future.item_id = item['id']
        self.last_future = future
        return future

    def auto_title(self, text):
        """Replace the first-message title with a generated one when [titles] is on; a rename in between wins."""
        settings = self.manager.config.config.titles
        if not settings.enabled or not text.strip(): return
        fallback = self.session['title']
        async def run():
            try: title = await titles.generate(settings, text)
            except Exception as exc:
                log.warning('Title generation failed: %s', exc)
                return
            if title and self.session.get('title') == fallback and self.sid in self.manager.store.sessions:
                self.session_changed(title=title)
        task = asyncio.create_task(run())
        self.title_tasks.add(task)
        task.add_done_callback(self.title_tasks.discard)

    async def ask_permission(self, tool, options, native_id=None):
        return await self.ask('permission', dict(tool_call=tool, options=options), native_id)

    async def ask_question(self, questions, native_id=None):
        return await self.ask('question', dict(questions=questions), native_id)

    async def ask(self, typ, fields, native_id):
        if self.state == 'interrupting': return None
        pid = uuid4().hex
        request = dict(id=pid, session_id=self.sid, **fields, created_at=now())
        future = asyncio.get_running_loop().create_future()
        future.native_id = native_id
        pending = self.permissions if typ == 'permission' else self.questions
        pending[pid] = (request, future)
        self.emit({'type': typ, 'request': request})
        self.manager.session_state(self.sid)
        try: return await future
        finally:
            if pid in pending: self.resolve(typ, pid, None)

    def resolve(self, typ, pid, value):
        pending = self.permissions if typ == 'permission' else self.questions
        if pid not in pending: raise ValueError('Request is not pending')
        request, future = pending[pid]
        if typ == 'permission' and value is not None and value not in [o['option_id'] for o in request['options']]:
            raise ValueError('Unknown permission option')
        if typ == 'question' and value is not None and set(value) - {q['id'] for q in request['questions']}:
            raise ValueError('Unknown question')
        del pending[pid]
        if not future.done(): future.set_result(value)
        self.emit({'type': typ + '_resolved', 'id': pid, **({'option_id': value} if typ == 'permission' else {})})
        self.manager.session_state(self.sid)

    def reply_permission(self, pid, value): self.resolve('permission', pid, value)
    def reply_question(self, pid, value): self.resolve('question', pid, value)

    def cancel_prompts(self, native_id=None):
        for typ, pending in (('permission', self.permissions), ('question', self.questions)):
            for pid, (_, future) in list(pending.items()):
                if native_id is None or future.native_id == native_id:
                    self.resolve(typ, pid, None)

    async def connect(self):
        if self.adapter.connected: return
        await self.adapter.disconnect()
        self.state_change('connecting')
        await self.adapter.connect()
        self.state_change('idle')

    async def disconnect(self):
        self.cancel_prompts()
        await self.adapter.disconnect()
        self.state_change('offline')
        self.flush()

    async def apply_choices(self, model, effort):
        for category, value in (('model', model), ('thought_level', effort)):
            if not value: continue
            option = next((o for o in self.session.get('config_options') or [] if o.get('category') == category), None)
            if option: await self.adapter.set_option(option['id'], value)

    def system_prompt(self):
        """Extra system guidance from agent.system_prompt + core.prompts providers (wake guide, channel, groupchat)."""
        parts = []
        agent = self.manager.agent(self.session['agent_id'])
        if getattr(agent, 'system_prompt', ''):
            parts.append(agent.system_prompt)
        for provider in getattr(self.manager.core, 'prompts', ()):
            text = provider('agents', self.session['agent_id'], self.session)
            if text: parts.append(text)
        return '\n\n'.join(parts)

    async def _start(self):
        payload, future = self.queued.popleft()
        self.active = (payload, future)
        self.items.begin()
        try:
            await self.connect()
            await self.apply_choices(payload['model'], payload['effort'])
            self.state_change('running')
            self.items.patch(payload['item'], pending=False, queued=False)
            text = payload['text']
            is_cmd = text.lstrip().startswith('/')
            agent = self.manager.agent(self.session['agent_id'])
            if not is_cmd:
                recalled = await self.manager.recall_for(agent, self.session, payload['text'], seen_ids=self.recalled_ids)
                if recalled:
                    self.items.patch(payload['item'], recall={'hits': recalled['hits'], 'ms': recalled['ms']})
                    text = f"{recalled['block']}\n\n{text}" if text else recalled['block']
            if agent.timestamp and not is_cmd:
                text = stamp() + text
            if not is_cmd:
                extra = self.system_prompt()
                if extra and extra != self.injected_prompt:
                    text = f'[system]\n{extra}\n\n{text}' if text else f'[system]\n{extra}'
                    self.injected_prompt = extra
            self.turn = await self.adapter.run_turn(text, payload['attachments'])
        except TurnError as exc:
            self.finish('error', str(exc))
        except Exception as exc:
            self.finish('disconnected', str(exc))
            await self.disconnect()

    def finish(self, reason, error=None, usage=None, duration_ms=None):
        if not self.active: return
        payload, future = self.active
        self.cancel_prompts()
        self.items.finish()
        if payload['item'].get('pending'):
            self.items.patch(payload['item'], pending=False, queued=False)
        if error: self.items.notice('error', error)
        self.items.add('result', stop_reason=reason,
                       duration_ms=duration_ms if duration_ms is not None else self.elapsed_ms() or 0,
                       **({'usage': usage} if usage is not None else {}))
        result = dict(session_id=self.sid, text=''.join(self.items.turn_text), stop_reason=reason,
                      is_error=bool(error) or reason in ('error', 'disconnected'), error=error)
        self.session_changed(turns=self.session['turns'] + 1, preview=self.items.last_text[:140], unread=not bool(self.viewers))
        self.flush()
        if self.session.get('origin') == 'wake':
            try:
                self.manager.schedule_recall_sync(self.manager.agent(self.session['agent_id']), self.session)
            except Exception:
                pass
        self.turn = self.active = None
        self.state_change('idle' if self.adapter.connected else 'offline')
        for waiting in [future, *self.steered]:
            if not waiting.done(): waiting.set_result(result)
        self.steered.clear()

    async def _command(self, command):
        typ, payload, future = command
        try:
            if typ == 'send':
                if (payload['steer'] and self.active and self.turn and not self.turn.done()
                        and self.state == 'running' and self.kind_obj.capabilities.get('steer')):
                    steer_text = payload['text']
                    recalled = None
                    if not steer_text.lstrip().startswith('/'):
                        agent = self.manager.agent(self.session['agent_id'])
                        recalled = await self.manager.recall_for(agent, self.session, steer_text, seen_ids=self.recalled_ids)
                        if recalled:
                            steer_text = f"{recalled['block']}\n\n{steer_text}" if steer_text else recalled['block']
                    try: await self.adapter.steer(steer_text, payload['attachments'])
                    except TurnEnded: pass
                    else:
                        patch_fields = dict(pending=False, queued=False, steered=True)
                        if recalled:
                            patch_fields['recall'] = {'hits': recalled['hits'], 'ms': recalled['ms']}
                        self.items.patch(payload['item'], **patch_fields)
                        self.steered.append(future)
                        return
                if payload.get('now'):
                    self.queued.appendleft((payload, future))
                    await self.interrupt_turn()
                else:
                    self.queued.append((payload, future))
                return
            if typ == 'send_now':
                found = next((entry for entry in self.queued if entry[0]['item']['id'] == payload), None)
                if not found: raise ValueError('Message was already delivered')
                self.queued.remove(found)
                self.queued.appendleft(found)
                await self.interrupt_turn()
            elif typ == 'interrupt':
                self.cancel_prompts()
                if self.turn:
                    self.state_change('interrupting')
                    await self.adapter.interrupt()
            elif typ == 'cancel_queued':
                found = next((entry for entry in self.queued if entry[0]['item']['id'] == payload), None)
                if not found: raise ValueError('Message was already delivered')
                self.queued.remove(found)
                self.items.patch(found[0]['item'], pending=False, queued=False, cancelled=True)
                if not found[1].done():
                    found[1].set_result(dict(session_id=self.sid, text='', stop_reason='cancelled', is_error=False, error=None))
            elif typ == 'sleep':
                if self.active or self.queued: raise HTTPException(409, 'Session is running')
                self.retry_at = None
                await self.disconnect()
            elif typ in ('prepare', 'connect', 'reconnect'):
                if typ == 'reconnect':
                    if self.active or self.queued: raise HTTPException(409, 'Session is running')
                    await self.disconnect()
                await self.connect()
            elif typ in ('set_config', 'set_mode'):
                await self.connect()
                if typ == 'set_config': await self.adapter.set_option(payload['config_id'], payload['value'])
                else: await self.adapter.set_mode(payload['mode_id'])
                self.last_activity = time.monotonic()
            else:
                raise ValueError('Unknown command')
            if not future.done(): future.set_result(None)
        except asyncio.CancelledError:
            if not future.done(): future.cancel()
            raise
        except Exception as exc:
            if self.state == 'connecting': await self.disconnect()
            if typ == 'send':
                self.items.patch(payload['item'], pending=False, queued=False, cancelled=True)
                self.items.notice('error', str(exc))
                if not future.done():
                    future.set_result(dict(session_id=self.sid, text='', stop_reason='error', is_error=True, error=str(exc)))
            elif typ == 'prepare':
                self.items.notice('error', str(exc)); self.flush()
                if not future.done(): future.set_result(None)
            elif not future.done():
                future.set_exception(exc)

    async def interrupt_turn(self):
        if self.turn and not self.turn.done() and self.state == 'running':
            self.cancel_prompts()
            self.state_change('interrupting')
            await self.adapter.interrupt()

    async def _worker(self):
        incoming = None
        try:
            while True:
                if self.turn and self.turn.done():
                    try: result = self.turn.result()
                    except TurnError as exc: self.finish('error', str(exc))
                    except Exception as exc:
                        self.finish('disconnected', str(exc))
                        await self.disconnect()
                    else: self.finish(**result)
                if self.adapter.closed and self.adapter.closed.done():
                    if self.active: self.finish('disconnected', str(self.adapter.closed.result()))
                    else: self.items.notice('warn', str(self.adapter.closed.result()))
                    await self.disconnect()
                    if self.keepalive: self.retry_at, self.retry_delay = time.monotonic() + 1, 1
                if self.retry_at is not None and (self.adapter.connected or self.active or self.queued):
                    self.retry_at = None
                if self.retry_at is not None and time.monotonic() >= self.retry_at and not (incoming and incoming.done()):
                    try: await self.connect()
                    except Exception:
                        if self.state == 'connecting': await self.disconnect()
                        self.retry_delay = min(self.retry_delay * 2, RETRY_MAX)
                        self.retry_at = time.monotonic() + self.retry_delay
                    else:
                        self.retry_at = None
                        self.items.notice('info', 'Reconnected')
                    continue
                if not self.active and self.queued and self.commands.empty() and not (incoming and incoming.done()):
                    await self._start()
                    continue
                if incoming is None: incoming = asyncio.create_task(self.commands.get())
                waiting = {incoming}
                if self.turn: waiting.add(self.turn)
                if self.adapter.closed: waiting.add(self.adapter.closed)
                timeout = max(0, self.retry_at - time.monotonic()) if self.retry_at is not None else None
                done, _ = await asyncio.wait(waiting, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if incoming in done:
                    command = incoming.result()
                    incoming = None
                    try: await self._command(command)
                    finally: self.commands.task_done()
        finally:
            if incoming:
                if incoming.done() and not incoming.cancelled():
                    self.commands.put_nowait(incoming.result()); self.commands.task_done()
                else:
                    incoming.cancel(); await asyncio.gather(incoming, return_exceptions=True)
            turn = self.turn
            self.finish('disconnected', 'Agent disconnected')
            await self.disconnect()
            if turn:
                if not turn.done(): turn.cancel()
                await asyncio.gather(turn, return_exceptions=True)
            while not self.commands.empty():
                typ, payload, future = self.commands.get_nowait(); self.commands.task_done()
                if typ == 'send': self.queued.append((payload, future))
                elif not future.done(): future.cancel()
            for payload, future in self.queued:
                self.items.patch(payload['item'], pending=False, queued=False, cancelled=True)
                if not future.done():
                    future.set_result(dict(session_id=self.sid, text='', stop_reason='disconnected', is_error=True, error='Agent disconnected'))
            self.queued.clear()
            self.flush()

    async def close(self):
        if self.worker and not self.worker.done():
            self.worker.cancel(); await asyncio.gather(self.worker, return_exceptions=True)
        elif self.flush_handle:
            self.flush()


class AdapterCommand(BaseModel):
    type: Literal['resume', 'ping', 'send', 'cancel_queued', 'send_now', 'interrupt',
                  'permission_reply', 'question_reply', 'connect', 'set_config', 'set_mode']
    seq: int | None = Field(default=None, ge=0)
    req_id: str | int | None = None
    client_id: str | None = None
    text: str = ''
    attachments: list[str] = Field(default_factory=list)
    id: str | None = None
    option_id: str | None = None
    config_id: str | None = None
    value: str | bool | None = None
    mode_id: str | None = None
    answers: dict[str, list[str]] | None = None


async def adapter_session_socket(ws, sid, manager):
    runtime = manager.runtime(sid)
    manager.prepare(sid)
    queue = asyncio.Queue(maxsize=1000)
    runtime.subscribers.add(queue)
    runtime.viewers += 1
    manager.mark_read(sid)
    sender = None
    controls = set()

    async def resume(seq):
        ring = list(runtime.ring)
        baseline = runtime.seq
        if seq and ring and ring[0]['seq'] - 1 <= seq <= baseline:
            for event in ring:
                if event['seq'] > seq: await ws.send_json(event)
        else:
            await ws.send_json(runtime.snapshot())
        await ws.send_json({'type': 'resumed', 'seq': baseline})
        return baseline

    async def send_events(baseline):
        while True:
            event = await queue.get()
            if event.get('type') == '__overflow__':
                await ws.close(code=1013)
                return
            if event['seq'] > baseline: await ws.send_json(event)

    async def control(typ, payload, req_id):
        try: await asyncio.shield(runtime.submit(typ, payload))
        except Exception as exc:
            with suppress(WebSocketDisconnect, RuntimeError):
                await ws.send_json({'type': 'error', 'seq': runtime.seq, 'req_id': req_id, 'message': str(exc)})

    try:
        first = AdapterCommand.model_validate(await ws.receive_json())
        if first.type != 'resume':
            await ws.send_json({'type': 'error', 'seq': runtime.seq, 'message': 'First message must be resume'})
            return
        baseline = await resume(first.seq)
        sender = asyncio.create_task(send_events(baseline))
        while True:
            req_id = None
            try:
                raw = await ws.receive_json()
                if isinstance(raw, dict): req_id = raw.get('req_id')
                message = AdapterCommand.model_validate(raw)
                typ = message.type
                if typ == 'resume':
                    sender.cancel()
                    await asyncio.gather(sender, return_exceptions=True)
                    baseline = await resume(message.seq)
                    sender = asyncio.create_task(send_events(baseline))
                elif typ == 'ping':
                    await ws.send_json({'type': 'pong', 'seq': runtime.seq})
                elif typ == 'send':
                    attachments = [manager.store.get_upload(sid, fid) for fid in message.attachments]
                    runtime.enqueue(message.text, attachments, message.client_id)
                elif typ == 'permission_reply':
                    if not message.id: raise ValueError('id is required')
                    runtime.reply_permission(message.id, message.option_id)
                elif typ == 'question_reply':
                    if not message.id: raise ValueError('id is required')
                    runtime.reply_question(message.id, message.answers)
                else:
                    payload = None
                    if typ in ('cancel_queued', 'send_now'):
                        if not message.id: raise ValueError('id is required')
                        payload = message.id
                    elif typ == 'set_config':
                        if message.config_id is None or message.value is None:
                            raise ValueError('config_id and value are required')
                        payload = {'config_id': message.config_id, 'value': message.value}
                    elif typ == 'set_mode':
                        if message.mode_id is None: raise ValueError('mode_id is required')
                        payload = {'mode_id': message.mode_id}
                    task = asyncio.create_task(control(typ, payload, message.req_id))
                    controls.add(task)
                    task.add_done_callback(controls.discard)
            except (ValueError, HTTPException) as exc:
                await ws.send_json({'type': 'error', 'seq': runtime.seq, 'req_id': req_id,
                                    'message': exc.detail if isinstance(exc, HTTPException) else str(exc)})
    except (WebSocketDisconnect, RuntimeError):
        pass
    except (ValueError, ValidationError):
        await ws.close(code=1008)
    finally:
        runtime.viewers -= 1
        runtime.subscribers.discard(queue)
        if sender:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
