"""Claude Code SDK agent kind."""
import asyncio
from pathlib import Path
from claude_agent_sdk import list_sessions
from fastapi import HTTPException
from ...config import TEMP_AGENT, effective
from .runtime import RuntimeManager as ClaudeRuntimeManager
from .history import search_sessions, transcript_path
from .ws import claude_session_socket


class ClaudeKind:
    kind = 'claude'
    name = 'Claude'
    description = 'Claude Code CLI with its own folder, model and memory'
    capabilities = dict(
        images=True, steer=True, modes=True, local_cwd=True, keepalive=False,
        edit=True, rewind=True, fork=True, btw=True, compact=True,
        importable=True, claude_md=True, agents_md=False, test=False, options=False, models_api=False,
        artifacts=True, genui=True,
    )

    def __init__(self, manager):
        self.manager = manager
        self.rm = ClaudeRuntimeManager(manager.paths, manager.config, manager.store, manager.extensions)
        self.rm.core = manager.core
        self.rm.global_emit = manager.global_emit

    def set_core(self, core):
        self.rm.core = core

    def runtime(self, sid):
        return self.rm.get_or_create(sid)

    def get_runtime(self, sid):
        return self.rm.runtimes.get(sid)

    def agent_extra(self, agent):
        return {'effective': effective(agent, self.manager.config.config.defaults)}

    def session_view(self, sid):
        return {'kind': 'claude', **self.rm.view(sid)}

    def agent_status(self, aid, sessions):
        runtimes = [self.rm.runtimes.get(s['id']) for s in sessions]
        return dict(
            running=sum(bool(r and r.state in ('running', 'interrupting')) for r in runtimes),
            live=sum(bool(r and r.state in ('starting', 'idle', 'running', 'interrupting')) for r in runtimes),
            pending=sum(len(r.permissions.pending) for r in runtimes if r),
            last_session=({k: sessions[0][k] for k in ('id', 'title', 'updated_at', 'preview')} if sessions else None),
        )

    def running_rows(self):
        return [{**row, 'kind': 'claude'} for row in self.rm.running()]

    def on_session_created(self, session):
        runtime = self.rm.get_or_create(session['id'])
        self.rm.session_state(runtime)
        self.rm.warm(runtime)

    def mark_read(self, sid):
        if self.manager.store.sessions[sid].get('unread'):
            self.rm.mark_read(self.rm.get_or_create(sid))
        return self.session_view(sid)

    def items(self, sid):
        runtime = self.rm.get_or_create(sid)
        return runtime.history_items() + list(runtime.items.items)

    def live_items(self, sid):
        return self.rm.get_or_create(sid).items.items

    def waiting(self, sid):
        return bool(self.rm.get_or_create(sid).permissions.pending)

    async def ws_session(self, ws, sid):
        await claude_session_socket(ws, sid, self.rm, self.manager.store)

    async def run_turn(self, sid, prompt, *, uploads=(), model='', effort=''):
        content = self.manager.store.build_claude_content(prompt, list(uploads)) if uploads else None
        keys = ('id', 'name', 'mime', 'size', 'path', 'url', 'is_image')
        return await self.rm.run_turn(sid, prompt, content, [{k: a[k] for k in keys} for a in uploads])

    def start_turn(self, sid, prompt, *, uploads=(), model='', effort=''):
        task = asyncio.create_task(self.run_turn(sid, prompt, uploads=uploads))
        self.manager._track_task(task)
        return sid

    async def wait_turn(self, sid):
        return await self.rm.wait_turn(sid)

    async def send(self, sid, prompt, interrupt=False):
        self.rm.send(sid, prompt)

    def deliver(self, sid, text, uploads=(), prefix=''):
        runtime = self.rm.get_or_create(sid)
        full = prefix + text if text else prefix.strip()
        content = self.manager.store.build_claude_content(full, list(uploads))
        if not runtime.session['title']:
            self.manager.store.update(sid, title=(text or (uploads[0]['name'] if uploads else ''))[:60])
            self.rm.session_state(runtime)
            self.rm.auto_title(runtime, text)
        keys = ('id', 'name', 'mime', 'size', 'path', 'url', 'is_image')
        pending = runtime.emit(runtime.items.pending_user(
            full, [{k: a[k] for k in keys} for a in uploads], None,
            queued=runtime.state in ('running', 'interrupting')))
        iid = pending['item']['id']
        runtime.submit(('send', {'content': content, 'item': iid}, None, None))
        return iid

    async def stop(self, sid):
        runtime = self.rm.get_or_create(sid)
        if runtime.state in ('running', 'interrupting'):
            runtime.submit(('interrupt',))
        elif runtime.state in ('queued', 'starting'):
            await self.rm.stop(sid)

    async def sleep(self, sid):
        await self.rm.stop(sid)
        return self.session_view(sid)

    async def connect(self, sid, fresh=False):
        runtime = self.rm.get_or_create(sid)
        if fresh:
            await self.rm.stop(sid)
        self.rm.warm(runtime)
        return self.session_view(sid)

    async def control(self, sid, command, value=None):
        runtime = self.rm.get_or_create(sid)
        if command == 'compact':
            if not runtime.session.get('sdk_session_id'):
                raise ValueError('Nothing to compact yet')
            runtime.submit(('send', {'content': '/compact', 'compact': True}, None, None))
        elif command == 'interrupt':
            if runtime.state in ('running', 'interrupting'):
                runtime.submit(('interrupt', None, None, None))
        elif command in ('set_model', 'set_effort', 'set_mode'):
            runtime.submit((command, value, None, None))
        else:
            raise ValueError('Unknown command')

    def permission_reply(self, sid, pid, decision='deny', message='', answers=None, mode=None, option_id=None):
        return self.rm.get_or_create(sid).permissions.reply(pid, decision, message, answers, mode)

    def question_reply(self, sid, pid, answers):
        return self.rm.get_or_create(sid).permissions.reply(pid, 'allow' if answers is not None else 'deny', answers=answers)

    async def search(self, agent, query, limit=50):
        q = query.strip()
        if not q: return []
        own = sorted((s for s in self.manager.store.sessions.values() if s['agent_id'] == agent.id),
                     key=lambda x: x['updated_at'], reverse=True)
        cwd = (lambda s: s['cwd']) if agent.id == TEMP_AGENT else agent.cwd
        hits = await asyncio.to_thread(search_sessions, own, cwd, q, max(1, min(limit or 50, 200)))
        return [{'session': self.session_view(sid), 'snippet': snippet} for sid, snippet in hits]

    async def importable(self, agent):
        if agent.id == TEMP_AGENT:
            raise HTTPException(400, 'Temporary agent cannot import sessions')
        existing = {s.get('sdk_session_id') for s in self.manager.store.sessions.values() if s.get('sdk_session_id')}
        return [{'sdk_session_id': s.session_id, 'id': s.session_id, 'summary': s.summary,
                 'first_prompt': s.first_prompt, 'last_modified': s.last_modified, 'git_branch': s.git_branch}
                for s in await asyncio.to_thread(list_sessions, directory=agent.cwd)
                if s.session_id not in existing]

    async def import_sessions(self, agent, ids):
        if agent.id == TEMP_AGENT:
            raise HTTPException(400, 'Temporary agent cannot import sessions')
        available = {s.session_id: s for s in await asyncio.to_thread(list_sessions, directory=agent.cwd)}
        output = []
        for sdk_id in ids:
            if sdk_id not in available: raise HTTPException(404, f'Session {sdk_id} not found')
            if sdk_id in self.manager.store.sessions: continue
            source = available[sdk_id]
            title = (source.custom_title or source.summary or source.first_prompt or '')[:60]
            self.manager.store.create_session(agent.id, 'claude', title, sid=sdk_id, sdk_session_id=sdk_id, imported=True)
            output.append(self.session_view(sdk_id))
        return output

    async def delete_session(self, sid, purge=False):
        original = self.manager.store.sessions[sid]
        await self.rm.stop(sid)
        if purge and original.get('sdk_session_id'):
            path = transcript_path(original['sdk_session_id'], self.rm.session_agent(original).cwd)
            if path: path.unlink(missing_ok=True)
        self.rm.runtimes.pop(sid, None)

    def reconfigure(self, aid=None):
        self.rm.reconfigure(aid)

    def resize_concurrency(self, n):
        if hasattr(self.rm.semaphore, 'resize'):
            self.rm.semaphore.resize(n)
        else:
            self.rm.semaphore = asyncio.Semaphore(n)

    def md_path(self, agent):
        if agent.id == TEMP_AGENT:
            raise HTTPException(400, 'Temporary agent has no managed CLAUDE.md')
        return (self.manager.paths.agents / agent.id / 'CLAUDE.md') if agent.claude_md == 'custom' else Path(agent.cwd) / 'CLAUDE.md'

    async def test(self, agent):
        return dict(ok=True, info=None, config_options=[], modes=None)

    async def models(self, agent):
        return []

    def cached_models(self, aid):
        return []

    def options(self, agent):
        return dict(config_options=[], modes=None, updated_at=None)

    async def refresh_options(self, agent):
        return self.options(agent)

    def start_reaper(self):
        self.rm.reaper_task = asyncio.create_task(self.rm.reaper())

    async def shutdown(self):
        await self.rm.shutdown()
