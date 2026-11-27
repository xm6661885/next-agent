"""Unified AgentManager: single registry, config CRUD, sessions, events and dispatch for all agent kinds."""
import asyncio
import logging
import os
import re
import secrets
from pathlib import Path
import tomlkit
from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError
from .. import memory as mem
from .config import Agent, GROUPS, TEMP_AGENT, TempAgent, temp_agent
from .kinds.claude.kind import ClaudeKind
from .kinds.antigravity.kind import AntigravityKind
from .kinds.codex.adapter import CodexKind
from .kinds.acp.adapter import AcpKind, AcpStdioKind

log = logging.getLogger(__name__)
MODELS = ['opus', 'sonnet', 'haiku', 'opus[1m]', 'claude-opus-5-5', 'claude-sonnet-5-5', 'claude-fable-5-1']
EFFORTS = ['low', 'medium', 'high', 'xhigh', 'max']
MODES = ['default', 'acceptEdits', 'plan', 'bypassPermissions', 'dontAsk', 'auto']


class AgentManager:
    def __init__(self, paths, config, store, extensions):
        self.paths = paths
        self.config = config
        self.store = store
        self.extensions = extensions
        self.core = None
        self.global_subscribers = set()
        self.tasks = set()
        self.external_queues = {}
        self.external_workers = {}
        self.reaper_task = None
        self.registry = {
            'claude': ClaudeKind(self),
            'antigravity': AntigravityKind(self),
            'codex': CodexKind(self),
            'acp': AcpKind(self),
            'acp_stdio': AcpStdioKind(self),
        }

    def set_core(self, core):
        self.core = core
        self.claude_kind.set_core(core)

    @property
    def claude_kind(self):
        return self.registry['claude']

    def kind(self, name):
        if name not in self.registry:
            raise HTTPException(400, f'Unknown agent kind: {name}')
        return self.registry[name]

    def kinds(self):
        return [
            dict(kind=k.kind, name=k.name, description=k.description, capabilities=k.capabilities)
            for k in self.registry.values()
        ]

    def _track_task(self, task):
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    # ---------- Global feed ----------
    def global_emit(self, event):
        for queue in list(self.global_subscribers):
            try: queue.put_nowait(event)
            except asyncio.QueueFull:
                self.global_subscribers.discard(queue)
                queue.get_nowait()
                queue.put_nowait({'type': '__overflow__'})

    def changed_event(self):
        self.global_emit({'type': 'agents_changed'})

    def session_state(self, sid):
        session = self.view(sid)
        self.global_emit({
            'type': 'session_state', 'module': 'agents', 'kind': session['kind'],
            'session_id': sid,
            **{k: session[k] for k in ('agent_id', 'state', 'pending', 'unread', 'title', 'updated_at', 'preview')},
        })
        if self.extensions:
            try:
                asyncio.get_running_loop().create_task(
                    self.extensions.emit('session_state', session_id=sid, agent_id=session['agent_id'], state=session['state']))
            except RuntimeError:
                pass

    # ---------- Agent lookup & views ----------
    def agent(self, aid):
        if aid == TEMP_AGENT:
            return temp_agent(self.config.config)
        agent = next((a for a in self.config.config.agents if a.id == aid), None)
        if not agent:
            raise HTTPException(404, 'Agent not found')
        return agent

    def all_agents(self):
        return [*self.config.config.agents, temp_agent(self.config.config)]

    def agent_view(self, agent):
        sessions = sorted((s for s in self.store.sessions.values() if s['agent_id'] == agent.id),
                          key=lambda s: s['updated_at'], reverse=True)
        k = self.kind(agent.kind)
        return {
            **agent.model_dump(),
            'capabilities': k.capabilities,
            'status': k.agent_status(agent.id, sessions),
            **k.agent_extra(agent),
        }

    def list_agents(self):
        return [self.agent_view(a) for a in sorted(self.config.config.agents, key=lambda a: (a.order, a.created_at))]

    def settings(self):
        return self.config.config.builtin_mcp

    def models_list(self):
        return list(dict.fromkeys(MODELS + self.config.config.defaults.custom_models))

    def can_steer(self, aid):
        return bool(self.kind(self.agent(aid).kind).capabilities.get('steer'))

    # ---------- Semantic recall ----------
    def recall_effective(self, agent) -> bool:
        if not agent or agent.id == TEMP_AGENT:
            return False
        if not self.kind(agent.kind).capabilities.get('local_cwd'):
            return False
        if not self.config.config.recall.enabled:
            return False
        return getattr(agent, 'memory_mode', 'off') == 'workspace' and bool(getattr(agent, 'recall', False))

    def recall_db_and_dir(self, agent, session=None) -> tuple[Path, Path] | None:
        cwd = (session or {}).get('cwd') or getattr(agent, 'cwd', '')
        if not cwd:
            return None
        mem_dir = mem.workspace_root(cwd)
        return mem.recall_db_path(mem_dir), mem_dir

    async def recall_for(self, agent, session, text, *, seen_ids=None) -> dict | None:
        svc = getattr(self.core, 'recall', None) if self.core else None
        if not svc or not self.recall_effective(agent):
            return None
        if not isinstance(text, str) or not text.strip() or text.lstrip().startswith('/'):
            return None
        loc = self.recall_db_and_dir(agent, session)
        if not loc:
            return None
        db_path, mem_dir = loc
        return await svc.recall_dir(
            db_path, mem_dir, text, overrides=self.config.config.recall, seen_ids=seen_ids,
        )

    def schedule_recall_sync(self, agent, session=None):
        svc = getattr(self.core, 'recall', None) if self.core else None
        if not svc or not self.recall_effective(agent):
            return
        loc = self.recall_db_and_dir(agent, session)
        if not loc:
            return
        db_path, mem_dir = loc
        try:
            task = asyncio.create_task(svc.sync_dir(db_path, mem_dir, force=False, strict=False))
            self._track_task(task)
        except RuntimeError:
            pass

    # ---------- Agent CRUD & groups ----------
    async def _agent_changed(self, aid):
        self.changed_event()
        self.reconfigure(aid or None)
        if self.extensions:
            await self.extensions.emit('agent_changed', agent_id=aid)

    def check_group(self, data):
        if data.get('group') and data['group'] not in self.config.config.groups:
            raise HTTPException(422, 'Unknown group')

    def groups(self):
        return self.config.config.groups

    async def set_groups(self, groups, renames=None):
        if not isinstance(groups, list) or not all(isinstance(g, str) for g in groups):
            raise HTTPException(422, 'groups must be a list of strings')
        groups = [g.strip() for g in groups]
        if any(not g or len(g) > 40 for g in groups) or len(groups) != len(set(groups)):
            raise HTTPException(422, 'group names must be unique, non-empty and at most 40 characters')
        renames = renames or {}
        if not isinstance(renames, dict): raise HTTPException(422, 'renames must be an object')
        for entry in self.config.doc.get('agents', []):
            group = entry.get('group', '')
            if not group: continue
            group = renames.get(group, group)
            entry['group'] = group if group in groups else ''
        self.config.doc['groups'] = tomlkit.array(groups) if groups else tomlkit.array()
        self.config.save()
        await self._agent_changed('')
        return self.groups()

    async def create_agent(self, data):
        data = dict(data)
        for computed in ('status', 'effective', 'info', 'capabilities', 'recent'):
            data.pop(computed, None)
        data.setdefault('kind', 'claude')
        if data['kind'] not in self.registry:
            raise HTTPException(422, f'Unknown agent kind: {data["kind"]}')
        if not isinstance(data.get('name'), str) or not data['name'].strip():
            raise HTTPException(422, 'name is required')
        if data['kind'] == 'claude' and not data.get('cwd'):
            raise HTTPException(422, 'name and cwd are required')
        if not data.get('id'):
            data['id'] = re.sub(r'[^a-z0-9]+', '-', data['name'].lower()).strip('-')[:40] or 'agent-' + secrets.token_hex(3)
        elif not re.fullmatch(r'[a-z0-9-]{1,40}', data['id']):
            raise HTTPException(422, 'id must be 1-40 characters of a-z, 0-9 and -')
        if any(a.id == data['id'] for a in self.config.config.agents):
            raise HTTPException(409, 'Agent id already exists')
        self.check_group(data)
        try:
            agent = TypeAdapter(Agent).validate_python(data)
        except ValidationError as exc:
            raise HTTPException(422, str(exc)) from exc
        if 'agents' not in self.config.doc:
            self.config.doc['agents'] = tomlkit.aot()
        self.config.doc['agents'].append(tomlkit.item(agent.model_dump(mode='json')))
        self.config.save()
        await self._agent_changed(agent.id)
        return self.agent_view(self.agent(agent.id))

    async def patch_agent(self, aid, data):
        agent = self.agent(aid)
        data = dict(data)
        for computed in ('status', 'effective', 'info', 'capabilities', 'recent'):
            data.pop(computed, None)
        if aid == TEMP_AGENT:
            for key in ('id', 'kind', 'cwd', 'order', 'created_at'): data.pop(key, None)
            try:
                current = self.config.config.temp_agent or TempAgent()
                updated = TempAgent.model_validate({**current.model_dump(), **data})
            except ValidationError as exc:
                raise HTTPException(422, str(exc)) from exc
            if 'temp_agent' not in self.config.doc: self.config.doc['temp_agent'] = tomlkit.table()
            dumped = updated.model_dump(mode='json')
            for key in data:
                if key in TempAgent.model_fields: self.config.doc['temp_agent'][key] = dumped[key]
            for group in set(current.override_groups) - set(updated.override_groups):
                for key in GROUPS.get(group, ()): self.config.doc['temp_agent'].pop(key, None)
            self.config.save()
            await self._agent_changed(aid)
            return self.agent_view(self.agent(aid))
        if 'id' in data and data['id'] != aid:
            raise HTTPException(400, 'Agent id is immutable')
        if 'kind' in data and data['kind'] != agent.kind:
            raise HTTPException(400, 'Agent kind is immutable')
        data.pop('id', None)
        data.pop('kind', None)
        data.pop('created_at', None)
        if agent.kind == 'acp' and data.get('token') is None:
            data.pop('token', None)
        data = {k: v for k, v in data.items() if k in type(agent).model_fields}
        self.check_group(data)
        try:
            updated = TypeAdapter(Agent).validate_python({**agent.model_dump(), **data})
        except ValidationError as exc:
            raise HTTPException(422, str(exc)) from exc
        entry = next(e for e in self.config.doc['agents'] if e['id'] == aid)
        dumped = updated.model_dump(mode='json')
        for key in data:
            entry[key] = dumped[key]
        if agent.kind == 'claude':
            for group in set(agent.override_groups) - set(updated.override_groups):
                for key in GROUPS.get(group, ()):
                    if key in entry: del entry[key]
        self.config.save()
        if getattr(agent, 'memory_mode', 'off') == 'workspace' and getattr(updated, 'memory_mode', 'off') != 'workspace':
            auto = self.core.modules.get('automations') if self.core else None
            if auto:
                try: auto.disable_dream(aid)
                except ValueError: pass
        await self._agent_changed(aid)
        return self.agent_view(self.agent(aid))

    async def delete_agent(self, aid):
        if aid == TEMP_AGENT:
            raise HTTPException(400, 'Temporary agent cannot be deleted')
        agent = self.agent(aid)
        auto = self.core.modules.get('automations') if self.core else None
        if auto:
            try: auto.disable_dream(aid)
            except ValueError: pass
        for sid, session in list(self.store.sessions.items()):
            if session['agent_id'] == aid:
                await self.delete_session(sid)
        arr = self.config.doc['agents']
        for i, entry in enumerate(arr):
            if entry['id'] == aid:
                del arr[i]
                break
        self.config.save()
        self.store.delete_profile(aid)
        k = self.kind(agent.kind)
        if hasattr(k, 'info'): k.info.pop(aid, None)
        await self._agent_changed(aid)

    async def reorder(self, ids=None, orders=None):
        actual = {a.id for a in self.config.config.agents}
        if orders is not None:
            if not isinstance(orders, dict) or set(orders) != actual or not all(isinstance(v, int) and not isinstance(v, bool) for v in orders.values()):
                raise HTTPException(400, 'orders must map every agent id to an integer')
            for entry in self.config.doc.get('agents', []):
                entry['order'] = orders[entry['id']]
        else:
            if not isinstance(ids, list) or len(ids) != len(actual) or set(ids) != actual:
                raise HTTPException(400, 'ids must contain every agent exactly once')
            for entry in self.config.doc.get('agents', []):
                entry['order'] = ids.index(entry['id'])
        self.config.save()
        await self._agent_changed('')

    # ---------- Sessions ----------
    def session(self, sid):
        if sid not in self.store.sessions:
            raise HTTPException(404, 'Session not found')
        return self.store.sessions[sid]

    def session_kind(self, sid):
        return self.kind(self.session(sid)['kind'])

    def runtime(self, sid):
        return self.session_kind(sid).runtime(sid)

    def prepare(self, sid):
        k = self.session_kind(sid)
        if hasattr(k, 'prepare'):
            return k.prepare(sid)
        return None

    def view(self, sid):
        return self.session_kind(sid).session_view(sid)

    def all_sessions(self):
        return [self.view(sid) for sid in self.store.sessions]

    def agent_sessions(self, aid, offset=0, limit=0):
        self.agent(aid)
        rows = [self.view(s['id']) for s in sorted(self.store.sessions.values(), key=lambda x: x['updated_at'], reverse=True)
                if s['agent_id'] == aid]
        return rows[max(0, offset):max(0, offset) + limit] if limit > 0 else rows[max(0, offset):]

    def create_session(self, aid, title='', origin='ui', parent=None, *, cwd=None, overrides=None, extra=None, sid=None):
        agent = self.agent(aid)
        k = self.kind(agent.kind)
        extras = {}
        if agent.kind == 'claude':
            if aid == TEMP_AGENT:
                if cwd is not None:
                    resolved = os.path.realpath(os.path.expanduser(str(cwd or '')))
                    if not cwd or not os.path.isdir(resolved):
                        raise HTTPException(422, 'cwd must be an existing directory')
                    extras['cwd'] = resolved
            elif cwd is not None and cwd.strip():
                resolved = os.path.realpath(os.path.expanduser(str(cwd)))
                if not os.path.isdir(resolved):
                    raise HTTPException(400, 'cwd must be an existing directory')
                extras['cwd'] = resolved
            if overrides is not None:
                extras['overrides'] = {'model': None, 'effort': None, 'permission_mode': None, **overrides}
            session = self.store.create_session(aid, 'claude', title, origin=origin, parent=parent, extra=extra, sid=sid, **extras)
        else:
            effective_cwd = agent.cwd if cwd is None else cwd
            if not isinstance(effective_cwd, str) or not effective_cwd.strip():
                raise HTTPException(400, 'cwd must be a non-empty path')
            if k.capabilities.get('local_cwd'):
                try: path = Path(effective_cwd).expanduser().resolve()
                except (OSError, RuntimeError, ValueError) as exc:
                    raise HTTPException(400, 'cwd must be an existing directory') from exc
                if not path.is_dir():
                    raise HTTPException(400, 'cwd must be an existing directory')
                effective_cwd = str(path)
            session = self.store.create_session(aid, agent.kind, title, cwd=effective_cwd, origin=origin, parent=parent, sid=sid)
        k.on_session_created(session)
        return self.view(session['id'])

    def mark_read(self, sid):
        return self.session_kind(sid).mark_read(sid)

    def mark_agent_read(self, aid):
        self.agent(aid)
        ids = [s['id'] for s in self.store.sessions.values() if s['agent_id'] == aid and s.get('unread')]
        for sid in ids: self.mark_read(sid)
        return ids

    async def delete_session(self, sid, purge=False):
        k = self.session_kind(sid)
        await k.delete_session(sid, purge=purge)
        self.store.delete_session(sid)
        self.changed_event()

    async def sleep(self, sid):
        return await self.session_kind(sid).sleep(sid)

    async def connect(self, sid, fresh=False):
        return await self.session_kind(sid).connect(sid, fresh=fresh)

    def items(self, sid):
        return self.session_kind(sid).items(sid)

    def live_items(self, sid):
        return self.session_kind(sid).live_items(sid)

    def waiting(self, sid):
        return self.session_kind(sid).waiting(sid)

    async def upload_file(self, sid, name, path):
        session = self.session(sid)
        agent = self.agent(session['agent_id'])
        return await self.store.save_upload_path(sid, name, path, agent=agent)

    # ---------- Turns, delivery & controls ----------
    def _ensure_turn_session(self, aid, *, session_id=None, title='', origin='workflow', parent=None, cwd=None, overrides=None, extra=None):
        aid = aid or TEMP_AGENT
        agent = self.agent(aid)
        if session_id:
            session = self.session(session_id)
            if session['agent_id'] != aid:
                raise ValueError('Session belongs to another agent')
            if agent.kind == 'claude':
                values = {}
                if overrides is not None: values['overrides'] = {**session['overrides'], **overrides}
                if extra is not None: values['extra'] = extra
                if values: self.store.update(session_id, **values)
            return session_id
        if agent.kind == 'claude' and aid == TEMP_AGENT and cwd is None:
            cwd = str(Path('~').expanduser().resolve())
        elif agent.kind != 'claude' and not cwd:
            cwd = agent.cwd
        return self.create_session(aid, title, origin, parent, cwd=cwd, overrides=overrides, extra=extra)['id']

    async def run_turn(self, agent_id, prompt, *, session_id=None, title='', origin='workflow', parent=None,
                       cwd=None, overrides=None, extra=None, model='', effort='', uploads=(), on_session=None):
        aid = agent_id or TEMP_AGENT
        agent = self.agent(aid)
        if agent.kind == 'claude' and (model or effort):
            overrides = {**(overrides or {}), **({'model': model} if model else {}), **({'effort': effort} if effort else {})}
        sid = self._ensure_turn_session(aid, session_id=session_id, title=title, origin=origin, parent=parent,
                                        cwd=cwd, overrides=overrides, extra=extra)
        if on_session: on_session(sid)
        return await self.kind(agent.kind).run_turn(sid, prompt, uploads=uploads, model=model, effort=effort)

    def start_turn(self, agent_id, prompt, *, session_id=None, title='', origin='workflow', parent=None,
                   cwd=None, overrides=None, extra=None, model='', effort='', uploads=(), on_session=None):
        aid = agent_id or TEMP_AGENT
        agent = self.agent(aid)
        if agent.kind == 'claude' and (model or effort):
            overrides = {**(overrides or {}), **({'model': model} if model else {}), **({'effort': effort} if effort else {})}
        sid = self._ensure_turn_session(aid, session_id=session_id, title=title, origin=origin, parent=parent,
                                        cwd=cwd, overrides=overrides, extra=extra)
        if on_session: on_session(sid)
        return self.kind(agent.kind).start_turn(sid, prompt, uploads=uploads, model=model, effort=effort)

    async def wait_turn(self, sid):
        return await self.session_kind(sid).wait_turn(sid)

    async def send(self, sid, prompt, interrupt=False):
        return await self.session_kind(sid).send(sid, prompt, interrupt=interrupt)

    def deliver(self, sid, text, uploads=(), prefix=''):
        return self.session_kind(sid).deliver(sid, text, uploads=uploads, prefix=prefix)

    async def stop(self, sid):
        await self.session_kind(sid).stop(sid)

    async def control(self, sid, command, value=None):
        await self.session_kind(sid).control(sid, command, value)

    def permission_reply(self, sid, pid, decision=None, message='', answers=None, mode=None, option_id=None):
        return self.session_kind(sid).permission_reply(sid, pid, decision=decision, message=message,
                                                       answers=answers, mode=mode, option_id=option_id)

    def question_reply(self, sid, pid, answers):
        return self.session_kind(sid).question_reply(sid, pid, answers)

    # ---------- External API send (works for any agent kind!) ----------
    def external_send(self, aid, prompt, sid=None):
        try:
            agent = self.agent(aid)
        except HTTPException as exc:
            raise KeyError(aid) from exc
        if aid == TEMP_AGENT and not sid: raise KeyError(aid)
        if sid and sid in self.store.sessions and self.store.sessions[sid]['agent_id'] != aid: raise KeyError(sid)
        if not sid or sid not in self.store.sessions:
            sid = self.create_session(aid, prompt[:60], origin='external', sid=sid)['id']
        queue = self.external_queues.setdefault(aid, asyncio.Queue())
        queue.put_nowait((sid, prompt))
        worker = self.external_workers.get(aid)
        if not worker or worker.done():
            self.external_workers[aid] = asyncio.create_task(self._external_worker(aid, queue))
        return sid

    async def _external_worker(self, aid, queue):
        while not queue.empty():
            sid, prompt = queue.get_nowait()
            try:
                if sid in self.store.sessions:
                    await self.session_kind(sid).run_turn(sid, prompt)
            except Exception:
                log.exception('External send failed')

    # ---------- Kind-specific operations ----------
    async def search(self, aid, query, limit=50):
        agent = self.agent(aid)
        return await self.kind(agent.kind).search(agent, query, limit=limit)

    async def test(self, aid):
        agent = self.agent(aid)
        return await self.kind(agent.kind).test(agent)

    def options(self, aid):
        agent = self.agent(aid)
        return self.kind(agent.kind).options(agent)

    async def refresh_options(self, aid):
        agent = self.agent(aid)
        return await self.kind(agent.kind).refresh_options(agent)

    async def models(self, aid):
        agent = self.agent(aid)
        return await self.kind(agent.kind).models(agent)

    def cached_models(self, aid):
        agent = self.agent(aid)
        return self.kind(agent.kind).cached_models(agent.id)

    async def importable(self, aid):
        agent = self.agent(aid)
        return await self.kind(agent.kind).importable(agent)

    async def import_sessions(self, aid, ids):
        agent = self.agent(aid)
        return await self.kind(agent.kind).import_sessions(agent, ids)

    def running(self):
        rows = []
        for k in self.registry.values():
            rows.extend(k.running_rows())
        return rows

    def reconfigure(self, aid=None):
        for k in self.registry.values():
            k.reconfigure(aid)

    def on_config_reload(self):
        self.claude_kind.resize_concurrency(self.config.config.server.max_concurrent)
        self.changed_event()
        self.reconfigure()

    def status_summary(self):
        rm = self.claude_kind.rm
        return {
            'live': sum(r.state in ('starting', 'idle', 'running', 'interrupting') for r in rm.runtimes.values())
                    + sum(r.adapter.connected for k in self.registry.values() if hasattr(k, 'runtimes') for r in k.runtimes.values()),
            'max_concurrent': self.config.config.server.max_concurrent,
            'queued': sum(r.state == 'queued' for r in rm.runtimes.values()),
            'sessions': [{'id': s['id'], 'agent_id': s['agent_id'], 'kind': s['kind'],
                          'state': self.view(s['id'])['state'], 'pending': self.view(s['id'])['pending']}
                         for s in self.store.sessions.values()],
            'memory_mb': rm.memory_mb(),
        }

    def hello_payload(self):
        return {
            'agents': [{'id': a['id'], 'kind': a['kind'], 'status': a['status']} for a in self.list_agents()],
            'sessions': [{
                'id': s['id'], 'agent_id': s['agent_id'], 'kind': s['kind'],
                'state': self.view(s['id'])['state'], 'pending': self.view(s['id'])['pending'],
                'unread': bool(s.get('unread')),
            } for s in self.store.sessions.values()],
        }

    # ---------- Lifecycle ----------
    async def startup(self):
        self.claude_kind.start_reaper()
        self.reaper_task = asyncio.create_task(self._adapter_reaper())
        for sid, session in self.store.sessions.items():
            if session.get('kind') != 'claude':
                self.session_state(sid)

    async def _adapter_reaper(self):
        while True:
            await asyncio.sleep(30)
            timeout = self.config.config.defaults.idle_timeout_min * 60
            for k in self.registry.values():
                if hasattr(k, 'reap'):
                    await k.reap(timeout)

    async def shutdown(self):
        if self.reaper_task:
            self.reaper_task.cancel()
        for task in list(self.tasks): task.cancel()
        await asyncio.gather(*list(self.tasks), return_exceptions=True)
        await asyncio.gather(*(k.shutdown() for k in self.registry.values()), return_exceptions=True)
