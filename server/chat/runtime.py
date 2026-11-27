"""Persistent chat replies and the module API."""
import asyncio
import copy
import json
import mimetypes
import re
import secrets
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
import tomlkit
from fastapi import HTTPException
from pydantic import ValidationError
from . import mcp_tools, providers
from .config import Assistant, ChatConfig, DefaultAssistant, Settings, now
from .store import page
from .resources import Resources
from .local_tools import LocalTools

CHAT_RECALL_THRESHOLD = 30


class ChatRuntime:
    def __init__(self, manager, sid):
        self.manager, self.sid = manager, sid
        self.session = manager.store.sessions[sid]
        self.items = manager.store.load_items(sid)
        self.forks = manager.store.load_forks(sid)
        self.annotate()
        self.state, self.seq = 'idle', 0
        self.ring = deque(maxlen=500)
        self.subscribers = set()
        self.viewers = 0
        self.task = self.active = self.title_task = None
        self.started = False
        self.backlog = None   # messages delivered while replying: {id, texts, attachments}
        self.recalled_ids = set()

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

    def flush(self):
        self.manager.store.save_items(self.sid, [i for i in self.items if not i.get('streaming')])
        if self.forks: self.manager.store.save_forks(self.sid, self.forks)

    def annotate(self):
        for item in self.items:
            if item['kind']!='user': continue
            item.setdefault('group', item['id'])
            for field, key in (('version', 'u:'+item['group']), ('reply_version', 'r:'+item['id'])):
                fork = self.forks.get(key)
                item[field] = [fork['active'], len(fork['versions'])] if fork else [0, 1]

    def fork(self, key, start):
        fork = self.forks.setdefault(key, {'active': 0, 'versions': [None]})
        fork['versions'][fork['active']] = copy.deepcopy(self.items[start:])
        fork['versions'].append(None)
        fork['active'] = len(fork['versions'])-1
        del self.items[start:]

    def add(self, kind, *, broadcast=True, **fields):
        item = dict(id=fields.pop('id', None) or uuid4().hex, kind=kind, ts=now(), **fields)
        if kind=='user':
            item['uuid'] = item['id']
            item.setdefault('group', item['id'])
        self.items.append(item)
        if kind=='user': self.annotate()
        if broadcast: self.emit({'type': 'item', 'item': item})
        if not item.get('streaming'): self.flush()
        return item

    def patch(self, item, **fields):
        item.update(fields)
        self.emit({'type': 'patch', 'id': item['id'], 'patch': fields})
        if not item.get('streaming'): self.flush()

    def finish_text(self):
        if self.active:
            self.patch(self.active, streaming=False)
            self.active = None

    def delta(self, kind, text):
        if not isinstance(text, str): raise providers.ProviderError('Invalid text delta')
        if not self.active or self.active['kind']!=kind:
            self.finish_text()
            self.active = self.add(kind, text='', streaming=True)
        self.active['text'] += text
        self.emit({'type': 'delta', 'id': self.active['id'], 'field': 'text', 'text': text})

    def notice(self, text, level='warn'):
        self.finish_text()
        return self.add('notice', text=text, level=level)

    def snapshot(self):
        return copy.deepcopy(dict(type='snapshot', seq=self.seq, session=self.manager.view(self.sid), state=self.state, **page(self.items)))

    def idle(self):
        if self.state=='running': raise ValueError('Still replying')

    def deliver(self, text, attachments=()):
        """Send now, or queue behind the running reply (queued messages are joined and sent when it ends).
        Returns the id the user item has or will have."""
        if not text.strip() and not attachments: raise ValueError('Message is empty')
        if self.state!='running': return self.send(text, list(attachments))['id']
        if self.backlog is None: self.backlog = {'id': uuid4().hex, 'texts': [], 'attachments': []}
        self.backlog['texts'].append(text)
        self.backlog['attachments'] += attachments
        return self.backlog['id']

    def send(self, text, attachments=None, client_id=None, uuid=None, item_id=None):
        self.idle()
        attachments = attachments or []
        if not text.strip() and not attachments: raise ValueError('Message is empty')
        group = None
        if uuid is not None:
            at = next((i for i, item in enumerate(self.items) if item['kind']=='user' and item['uuid']==uuid), None)
            if at is None: raise ValueError('User message not found')
            group = self.items[at]['group']
            self.fork('u:'+group, at)
        item = self.add('user', broadcast=uuid is None, id=item_id, text=text, attachments=attachments, client_id=client_id,
                        pending=False, **({'group': group} if group else {}))
        if uuid is not None: self.emit({'type': 'items', **page(self.items)})
        if not self.session['title']:
            sentence = re.split(r'[。！？.!?\n]', text.strip(), maxsplit=1)[0]
            fallback = ' '.join(sentence.split())[:60] if text.strip() else attachments[0]['name'][:60]
            self.manager.update_session(self.sid, title=fallback)
            if self.manager.config.data.titles.enabled:
                if self.title_task: self.title_task.cancel()
                self.title_task = asyncio.create_task(self.title(text, fallback))
        self.manager.update_session(self.sid, preview=text[:120])
        self.start()
        return item

    def regenerate(self, uuid=None):
        self.idle()
        at = next((i for i in range(len(self.items)-1, -1, -1) if self.items[i]['kind']=='user'
                   and (uuid is None or self.items[i]['uuid']==uuid)), None)
        if at is None: raise ValueError('No user message to regenerate')
        self.fork('r:'+self.items[at]['uuid'], at+1)
        self.annotate()
        self.flush()
        self.emit({'type': 'items', **page(self.items)})
        self.start()

    def edit_reply(self, id, text):
        self.idle()
        target = next((i for i, item in enumerate(self.items) if item['id']==id and item['kind']=='text'
                       and not item.get('streaming')), None)
        if target is None: raise ValueError('Reply text not found')
        at = next((i for i in range(target-1, -1, -1) if self.items[i]['kind']=='user'), None)
        if at is None: raise ValueError('Reply text not found')
        end = next((i for i in range(at+1, len(self.items)) if self.items[i]['kind']=='user'), len(self.items))
        items = copy.deepcopy(self.items[at+1:end])
        for item in items:
            if item['id']==id: item['text'] = text
            item['id'] = uuid4().hex
        items = [item for item in items if item['kind']!='result']
        items.append(dict(id=uuid4().hex, kind='result', ts=now(), duration_ms=0, usage={'input': 0, 'output': 0},
                          model='', stop_reason='edited'))
        self.fork('r:'+self.items[at]['uuid'], at+1)
        self.items.extend(items)
        self.annotate()
        self.flush()
        self.emit({'type': 'items', **page(self.items)})

    def switch(self, key, index):
        self.idle()
        if key not in self.forks: raise ValueError('Version not found')
        fork = self.forks[key]
        if not 0<=index<len(fork['versions']): raise ValueError('Version index out of range')
        if index==fork['active']: return
        kind, _, value = key.partition(':')
        at = next((i for i, item in enumerate(self.items) if item['kind']=='user'
                   and (item['group'] if kind=='u' else item['uuid'])==value), None)
        if at is None: raise ValueError('Version not visible')
        start = at if kind=='u' else at+1
        fork['versions'][fork['active']] = copy.deepcopy(self.items[start:])
        self.items[start:] = copy.deepcopy(fork['versions'][index])
        fork['versions'][index] = None
        fork['active'] = index
        self.annotate()
        self.flush()
        self.emit({'type': 'items', **page(self.items)})

    def start(self):
        self.state, self.started = 'running', False
        self.emit({'type': 'state', 'state': 'running'})
        self.manager.session_state(self.sid)
        self.task = asyncio.create_task(self.reply())

    async def stop(self):
        task = self.task
        if task and not task.done():
            if not self.started: await asyncio.sleep(0)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def close(self):
        self.backlog = None
        if self.title_task:
            self.title_task.cancel()
            await asyncio.gather(self.title_task, return_exceptions=True)
        await self.stop()

    async def title(self, text, fallback):
        settings = self.manager.config.data.titles
        try:
            model = settings.model or self.manager.resolve(self.sid)['model']
            provider, name = self.manager.provider_model(model)
            title = await providers.complete(provider, name, [{'role': 'user', 'content': text}],
                                             system=settings.prompt or 'Write only a short title for this conversation, '
                                             'at most 30 characters, in the language of the message.')
            title = ' '.join(title.split()).strip('"\'“”‘’').strip()[:30]
        except Exception: return
        if title and self.session['title']==fallback: self.manager.update_session(self.sid, title=title)

    async def reply(self):
        self.started = True
        started, begin = time.monotonic(), len(self.items)
        usage, reason, model = {'input': 0, 'output': 0}, 'error', ''
        try:
            settings = self.manager.resolve(self.sid)
            model = settings['model']
            provider, name = self.manager.provider_model(model)
            last_user = next((i for i in reversed(self.items) if i['kind']=='user'), None)
            if last_user and not last_user.get('recall'):
                recalled = await self.manager.recall_for(self.session['assistant_id'], last_user['text'], seen_ids=self.recalled_ids)
                if recalled:
                    self.patch(last_user, recall={'hits': recalled['hits'], 'ms': recalled['ms']})
            async with mcp_tools.tools_for_reply(self.manager.config.data.mcp_servers, list(self.session['mcp']), self.notice) as layer:
                local = LocalTools(self.manager, self.sid)
                tools = local.tools + await mcp_tools.list_tools(layer)
                for _ in range(20):
                    calls, round_usage = {}, {'input': 0, 'output': 0}
                    messages = providers.history(self.items, provider.format)
                    async for event in providers.stream(provider, name, messages, settings['system_prompt'], tools,
                                                        settings['effort'], settings['temperature'], settings['max_tokens']):
                        kind = event['type']
                        if kind in ('text', 'thinking'): self.delta(kind, event['text'])
                        elif kind=='block_end': self.finish_text()
                        elif kind=='tool_start':
                            self.finish_text()
                            if event['id'] in calls: raise providers.ProviderError('Duplicate tool call id')
                            calls[event['id']] = self.add('tool', tool_use_id=event['id'], name=event['name'],
                                                         input=event['input'], input_partial='', streaming=True, result=None)
                        elif kind=='tool_args':
                            item = calls[event['id']]
                            item['input_partial'] += event['text']
                            self.emit({'type': 'delta', 'id': item['id'], 'field': 'input_partial', 'text': event['text']})
                        elif kind=='tool_end':
                            item = calls[event['id']]
                            args = json.loads(item['input_partial']) if item['input_partial'] else item['input']
                            if not isinstance(args, dict): raise providers.ProviderError('Tool arguments must be an object')
                            self.patch(item, input=args, streaming=False)
                        elif kind=='usage':
                            for key in usage:
                                if key in event:
                                    count = event[key]
                                    if not isinstance(count, int) or count<0: raise providers.ProviderError('Invalid usage')
                                    usage[key] += count-round_usage[key]
                                    round_usage[key] = count
                        elif kind=='stop': reason = event['reason']
                    self.finish_text()
                    if not calls: break
                    for item in calls.values():
                        if item['streaming']: raise providers.ProviderError('Incomplete tool call')
                        if item['name'] in local.calls: result = await local.call(item['name'], item['input'])
                        else: result = await mcp_tools.call_tool(layer, item['name'], item['input'])
                        self.patch(item, result=result)
                else:
                    reason = 'max_rounds'
                    self.notice('Tool round limit reached')
        except asyncio.CancelledError:
            reason = 'cancelled'
            self.notice('Stopped', 'info')
        except Exception as exc:
            reason = 'error'
            self.notice(str(exc) or type(exc).__name__, 'error')
        finally:
            self.finish_text()
            for item in self.items[begin:]:
                if item['kind']=='tool' and item.get('result') is None:
                    self.patch(item, streaming=False, result={'content': 'Tool call interrupted', 'is_error': True, 'images': []})
            self.add('result', duration_ms=int((time.monotonic()-started)*1000), usage=usage, model=model, stop_reason=reason)
            self.state = 'idle'
            total = {k: self.session['usage'][k]+usage[k] for k in usage}
            preview = ''.join(i['text'] for i in self.items[begin:] if i['kind']=='text')[:120] or self.session['preview']
            self.manager.update_session(self.sid, usage=total, unread=self.viewers==0, preview=preview)
            self.emit({'type': 'state', 'state': 'idle'})
            if self.backlog:
                backlog, self.backlog = self.backlog, None
                self.send('\n\n'.join(t for t in backlog['texts'] if t), backlog['attachments'], item_id=backlog['id'])


class ChatManager:
    def __init__(self, core, config, store):
        self.core, self.config, self.store = core, config, store
        self.runtimes = {}
        self.resources = Resources(store.root)
        self.tasks = set()

    def assistant(self, aid):
        if aid=='_default': return self.config.data.default_assistant
        assistant = next((a for a in self.config.data.assistants if a.id==aid), None)
        if assistant is None: raise HTTPException(404, 'Assistant not found')
        return assistant

    def session(self, sid):
        if sid not in self.store.sessions: raise HTTPException(404, 'Session not found')
        return self.store.sessions[sid]

    def runtime(self, sid):
        self.session(sid)
        if sid not in self.runtimes: self.runtimes[sid] = ChatRuntime(self, sid)
        return self.runtimes[sid]

    def view(self, sid):
        runtime = self.runtimes.get(sid)
        return {'origin': '', **self.session(sid), 'state': runtime.state if runtime else 'idle'}

    def items(self, sid):
        return self.runtime(sid).items

    def sessions(self, aid):
        self.assistant(aid)
        return sorted((self.view(s['id']) for s in self.store.sessions.values() if s['assistant_id']==aid),
                      key=lambda s: s['updated_at'], reverse=True)

    def assistant_view(self, aid):
        sessions = self.sessions(aid)
        return {**self.assistant(aid).model_dump(), 'id': aid, 'recent': sessions[:5],
                'status': {'running': sum(s['state']=='running' for s in sessions),
                           'last_session': {k: sessions[0][k] for k in ('id', 'title', 'updated_at', 'preview')} if sessions else None}}

    def assistants(self):
        return [self.assistant_view(a.id) for a in sorted(self.config.data.assistants, key=lambda a: (a.order, a.created_at))]

    def changed_event(self):
        self.core.emit({'type': 'chat_changed'})

    async def changed(self):
        ids = {'_default', *(a.id for a in self.config.data.assistants)}
        for sid, session in list(self.store.sessions.items()):
            if session['assistant_id'] not in ids: await self.delete_session(sid)
        self.changed_event()

    def session_state(self, sid):
        session = self.view(sid)
        self.core.emit({'type': 'session_state', 'module': 'chat', 'session_id': sid,
                        **{k: session[k] for k in ('assistant_id', 'state', 'unread', 'title', 'updated_at', 'preview')}})

    def update_session(self, sid, **values):
        self.store.update(sid, **values)
        if sid in self.runtimes: self.runtimes[sid].emit({'type': 'session', 'session': self.view(sid)})
        self.session_state(sid)
        return self.view(sid)

    def create_session(self, aid, title='', origin=''):
        assistant = self.assistant(aid)
        mcp = list(dict.fromkeys(self.config.data.defaults.mcp+assistant.mcp))
        session = self.store.create(aid, title, mcp, origin)
        self.session_state(session['id'])
        return self.view(session['id'])

    def mark_read(self, sid):
        if self.session(sid)['unread']: return self.update_session(sid, unread=False)
        return self.view(sid)

    async def delete_session(self, sid):
        self.session(sid)
        if sid in self.runtimes: await self.runtimes[sid].close()
        self.runtimes.pop(sid, None)
        self.store.delete(sid)
        self.changed_event()

    async def close(self):
        for task in list(self.tasks): task.cancel()
        if self.tasks: await asyncio.gather(*list(self.tasks), return_exceptions=True)
        await asyncio.gather(*(r.close() for r in self.runtimes.values()))

    def resolve(self, sid):
        session = self.session(sid)
        assistant = self.assistant(session['assistant_id']).model_dump()
        defaults = self.config.data.defaults.model_dump()
        values = {}
        for key in Settings.model_fields:
            sentinel = -1 if key=='temperature' else 0 if key=='max_tokens' else ''
            values[key] = next((v for v in (session['overrides'].get(key), assistant[key], defaults[key])
                                if v is not None and v!=sentinel), defaults[key])
        if not values['model']:
            entries = self.config.data.providers
            if entries and entries[0].models: values['model'] = entries[0].id+'/'+entries[0].models[0]
        parts = [values['system_prompt']]
        aid = session['assistant_id']
        if self.enabled(aid, 'files'):
            files = self.resources.files(aid)
            if files:
                listing = '\n'.join(f"- {r['name']} ({r['size']} bytes, {r['lines']} lines)" for r in files)
                parts.append('Files\n'+listing+'\nRead these files with file_read or search them with file_search.')
        if self.enabled(aid, 'memory'):
            mems = self.resources.memories(aid)
            if self.recall_effective(aid) and len(mems) > CHAT_RECALL_THRESHOLD:
                parts.append('Memory\nRelevant saved memories are retrieved automatically on each turn. '
                             'Save durable facts about the user and preferences with memory_add, '
                             'memory_update and memory_delete. Do not save secrets.')
            else:
                entries = '\n'.join(f"[{r['id']}] {r['text']}" for r in mems)
                parts.append('Memory\n'+entries+'\nSave durable facts about the user and preferences with memory_add, '
                             'memory_update and memory_delete. Do not save secrets.')
        parts += [provider('chat', aid, session) for provider in self.core.prompts]
        values['system_prompt'] = '\n\n'.join(part for part in parts if part)
        return values

    # Entry points for other modules (through core.bridge): channels and group chats.
    def models(self):
        return [p.id+'/'+m for p in self.config.data.providers for m in p.models]

    efforts = ['off', 'low', 'medium', 'high', 'max']

    def set_override(self, sid, field, value):
        return self.update_session(sid, overrides={**self.session(sid)['overrides'], field: value or None})

    async def upload_file(self, sid, name, path):
        """A local file as a session upload (images, or UTF-8 text when files are enabled)."""
        data = Path(path).read_bytes()
        file = SimpleNamespace(filename=name, content_type=mimetypes.guess_type(name)[0] or 'application/octet-stream',
                               read=lambda n: asyncio.sleep(0, data[:n]))
        return await self.store.upload(sid, file, self.enabled(self.session(sid)['assistant_id'], 'files'))

    async def interrupt(self, sid):
        runtime = self.runtime(sid)
        runtime.backlog = None
        await runtime.stop()

    async def run_turn(self, sid, text, attachments=()):
        """Wait for any running reply, send `text`, wait for the reply. -> {session_id, text, is_error, error}"""
        runtime = self.runtime(sid)
        while runtime.state=='running': await asyncio.wait({runtime.task})
        iid = runtime.deliver(text, list(attachments))
        await asyncio.wait({runtime.task})
        at = next(i for i, item in enumerate(runtime.items) if item['id']==iid)
        turn = []
        for item in runtime.items[at+1:]:
            if item['kind']=='result': break
            turn.append(item)
        texts = [i['text'] for i in turn if i['kind']=='text' and i['text'].strip()]
        errors = [i['text'] for i in turn if i['kind']=='notice' and i.get('level')=='error']
        return {'session_id': sid, 'text': '\n\n'.join(texts), 'is_error': bool(errors), 'error': errors[-1] if errors else ''}

    def enabled(self, aid, feature):
        return getattr(self.config.data, feature).enabled and getattr(self.assistant(aid), feature)

    def recall_effective(self, aid):
        return bool(self.config.data.recall.enabled) and self.enabled(aid, 'memory') and bool(self.assistant(aid).recall)

    async def recall_for(self, aid, text, *, seen_ids=None):
        svc = getattr(self.core, 'recall', None)
        if not svc or not self.recall_effective(aid):
            return None
        mems = self.resources.memories(aid)
        if len(mems) <= CHAT_RECALL_THRESHOLD:
            return None
        return await svc.recall_entries(
            self.resources.recall_db_path(aid), mems, text,
            overrides=self.config.data.recall, seen_ids=seen_ids,
        )

    def schedule_recall_sync(self, aid):
        svc = getattr(self.core, 'recall', None)
        if not svc or not self.recall_effective(aid):
            return
        try:
            mems = self.resources.memories(aid)
            db = self.resources.recall_db_path(aid)
            task = asyncio.create_task(svc.sync_entries(db, mems, force=False, strict=False))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        except RuntimeError:
            pass

    def memory_changed(self, aid):
        self.core.emit({'type': 'chat_changed', 'scope': 'memory', 'assistant_id': aid})
        self.schedule_recall_sync(aid)

    def provider_model(self, model):
        pid, _, name = model.partition('/')
        provider = next((p for p in self.config.data.providers if p.id==pid), None)
        if provider is None: raise ValueError('Unknown provider: '+(pid or '(none configured)'))
        if not name: raise ValueError('Model is required')
        return provider, name

    def config_view(self):
        data = self.config.data
        return dict(defaults=data.defaults.model_dump(), mcp_servers={k: v.model_dump(exclude_unset=True) for k, v in data.mcp_servers.items()},
                    providers=[p.model_dump() for p in data.providers], profile=data.profile.model_dump(),
                    titles=data.titles.model_dump(), files=data.files.model_dump(), memory=data.memory.model_dump(),
                    recall=data.recall.model_dump())

    def save_config(self, changes):
        try: validated = ChatConfig.model_validate({**self.config.data.model_dump(), **changes})
        except ValidationError as exc: raise HTTPException(422, str(exc)) from exc
        for key, value in changes.items():
            if isinstance(value, dict) and key in ('defaults', 'default_assistant', 'profile', 'titles', 'files', 'memory', 'recall'):
                if key not in self.config.doc: self.config.doc[key] = tomlkit.table()
                dumped = getattr(validated, key).model_dump(mode='json')
                for k, v in dumped.items():
                    if v is None:
                        if k in self.config.doc[key]: del self.config.doc[key][k]
                    else:
                        self.config.doc[key][k] = v
            else: self.config.doc[key] = tomlkit.item(value)
        self.config.save()
        self.changed_event()

    def patch_config(self, body):
        changes = body.model_dump(exclude_unset=True)
        for key in ('defaults', 'profile', 'titles', 'files', 'memory', 'recall'):
            if key in changes: changes[key] = {**getattr(self.config.data, key).model_dump(), **changes[key]}
        if 'providers' in changes:
            keys = {p.id: p.api_key for p in self.config.data.providers}
            for provider in changes['providers']:
                if 'api_key' not in provider: provider['api_key'] = keys.get(provider['id'], '')
        self.save_config(changes)
        return self.config_view()

    def create_assistant(self, body):
        data = dict(body)
        if not data.get('id'):
            if not isinstance(data.get('name'), str): raise HTTPException(422, 'name is required')
            data['id'] = re.sub(r'[^a-z0-9]+', '-', data['name'].lower()).strip('-')[:40] or 'assistant-'+secrets.token_hex(3)
        try: assistant = Assistant.model_validate(data)
        except ValidationError as exc: raise HTTPException(422, str(exc)) from exc
        if any(a.id==assistant.id for a in self.config.data.assistants): raise HTTPException(409, 'Assistant id already exists')
        self.save_config({'assistants': [a.model_dump() for a in self.config.data.assistants]+[assistant.model_dump()]})
        return self.assistant_view(assistant.id)

    def patch_assistant(self, aid, body):
        current = self.assistant(aid)
        if body.get('id', aid)!=aid: raise HTTPException(400, 'Assistant id is immutable')
        model = DefaultAssistant if aid=='_default' else Assistant
        values = {k: v for k, v in body.items() if k in model.model_fields and k not in ('id', 'created_at')}
        try: updated = model.model_validate({**current.model_dump(), **values})
        except ValidationError as exc: raise HTTPException(422, str(exc)) from exc
        if aid=='_default': self.save_config({'default_assistant': updated.model_dump()})
        else: self.save_config({'assistants': [updated.model_dump() if a.id==aid else a.model_dump() for a in self.config.data.assistants]})
        return self.assistant_view(aid)

    async def delete_assistant(self, aid):
        self.assistant(aid)
        if aid=='_default': raise HTTPException(400, 'Cannot delete the default assistant')
        for session in self.sessions(aid): await self.delete_session(session['id'])
        self.save_config({'assistants': [a.model_dump() for a in self.config.data.assistants if a.id!=aid]})
        self.resources.delete_assistant(aid)
        (self.store.avatars / aid).unlink(missing_ok=True)
        (self.store.avatars / (aid+'.mime')).unlink(missing_ok=True)

    def reorder(self, ids):
        actual = {a.id for a in self.config.data.assistants}
        if len(ids)!=len(actual) or set(ids)!=actual: raise HTTPException(400, 'ids must contain every assistant exactly once')
        self.save_config({'assistants': [{**a.model_dump(), 'order': ids.index(a.id)} for a in self.config.data.assistants]})

    def search(self, aid, q):
        sessions = self.sessions(aid)
        if not q.strip(): return []
        results = []
        for session in sessions:
            for item in self.items(session['id']):
                if item['kind'] not in ('user', 'text'): continue
                text = item['text']
                at = text.lower().find(q.lower())
                if at>=0:
                    start = max(0, at-40)
                    results.append({'session': session, 'snippet': text[start:start+120]})
                    break
        return results
