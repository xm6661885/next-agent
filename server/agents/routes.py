"""Unified HTTP & WebSocket routes for all agent kinds."""
import asyncio
import base64
import mimetypes
import os
from pathlib import Path
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response, StreamingResponse
from .. import memory as mem
from ..paths import atomic_write
from .config import TEMP_AGENT
from .store import page_items
from .kinds.claude import artifacts, btw, titles
from .kinds.claude.history import agent_id as subagent_id, page as claude_page, subagent_items


def router(core, manager):
    api = APIRouter(dependencies=[Depends(core.require)])

    # ---------- Agents ----------
    @api.get('/api/agents/kinds')
    async def agent_kinds():
        return manager.kinds()

    @api.get('/api/agents')
    async def agents_list():
        return manager.list_agents()

    @api.post('/api/agents')
    async def agents_create(request: Request):
        return await manager.create_agent(await request.json())

    @api.post('/api/agents/reorder')
    async def agents_reorder(request: Request):
        body = await request.json()
        await manager.reorder(ids=body.get('ids'), orders=body.get('orders'))
        return {'ok': True}

    @api.get('/api/groups')
    async def groups_get():
        return {'groups': manager.groups()}

    @api.put('/api/groups')
    async def groups_put(request: Request):
        body = await request.json()
        return {'groups': await manager.set_groups(body.get('groups'), body.get('renames'))}

    @api.get('/api/agents/{aid}')
    async def agent_get(aid: str):
        return manager.agent_view(manager.agent(aid))

    @api.patch('/api/agents/{aid}')
    async def agent_patch(aid: str, request: Request):
        return await manager.patch_agent(aid, await request.json())

    @api.delete('/api/agents/{aid}')
    async def agent_delete(aid: str):
        await manager.delete_agent(aid)
        return {'ok': True}

    @api.get('/api/agents/{aid}/avatar')
    async def avatar_get(aid: str):
        manager.agent(aid)
        path = manager.store.avatar_file(aid)
        if not path: raise HTTPException(404, 'Avatar not found')
        return FileResponse(path)

    @api.post('/api/agents/{aid}/avatar')
    async def avatar_post(aid: str, file: UploadFile = File(...)):
        manager.agent(aid)
        data = await file.read(2 * 1024 * 1024 + 1)
        manager.store.save_avatar(aid, file.content_type, data)
        return await manager.patch_agent(aid, {'avatar': 'file'})

    @api.get('/api/agents/{aid}/claude-md')
    async def md_get(aid: str):
        agent = manager.agent(aid)
        if agent.kind != 'claude': raise HTTPException(400, 'CLAUDE.md is only supported for Claude agents')
        path = manager.claude_kind.md_path(agent)
        return {'content': path.read_text() if path.exists() else '', 'path': str(path), 'exists': path.exists()}

    @api.put('/api/agents/{aid}/claude-md')
    async def md_put(aid: str, request: Request):
        agent = manager.agent(aid)
        if agent.kind != 'claude': raise HTTPException(400, 'CLAUDE.md is only supported for Claude agents')
        path = manager.claude_kind.md_path(agent)
        content = (await request.json()).get('content', '')
        atomic_write(path, content)
        return {'content': content, 'path': str(path), 'exists': True}

    def _agents_md_path(agent):
        if not manager.kind(agent.kind).capabilities.get('agents_md'):
            raise HTTPException(400, 'AGENTS.md is only supported for Codex and Antigravity agents')
        return Path(os.path.realpath(os.path.expanduser(agent.cwd or '~'))) / 'AGENTS.md'

    @api.get('/api/agents/{aid}/agents-md')
    async def agents_md_get(aid: str):
        path = _agents_md_path(manager.agent(aid))
        exists = path.is_file()
        return {'content': path.read_text(errors='replace') if exists else '', 'path': str(path), 'exists': exists}

    @api.put('/api/agents/{aid}/agents-md')
    async def agents_md_put(aid: str, request: Request):
        path = _agents_md_path(manager.agent(aid))
        if not path.parent.is_dir():
            raise HTTPException(400, 'Working directory does not exist')
        body = await request.json()
        content = body.get('content', '') if isinstance(body, dict) else None
        if not isinstance(content, str):
            raise HTTPException(422, 'content must be a string')
        atomic_write(path, content)
        return {'content': content, 'path': str(path), 'exists': True}

    def _agent_mem_root(aid: str, *, require_workspace: bool = False):
        if aid == TEMP_AGENT:
            raise HTTPException(400, 'Temporary agent has no managed memory')
        agent = manager.agent(aid)
        supported = bool(manager.kind(agent.kind).capabilities.get('local_cwd'))
        mode = getattr(agent, 'memory_mode', 'off') if supported else 'off'
        if require_workspace and mode != 'workspace':
            raise HTTPException(400, 'Workspace memory is not enabled for this agent')
        if mode == 'off':
            raise HTTPException(400, 'Memory is disabled for this agent')
        base = mem.agent_memory_root(agent)
        if base is None:
            raise HTTPException(400, 'Memory folder is unavailable for this agent')
        return agent, mode, base

    @api.get('/api/agents/{aid}/memory')
    async def agent_memory_list(aid: str):
        if aid == TEMP_AGENT:
            raise HTTPException(400, 'Temporary agent has no managed memory')
        agent = manager.agent(aid)
        supported = bool(manager.kind(agent.kind).capabilities.get('local_cwd'))
        mode = getattr(agent, 'memory_mode', 'off') if supported else 'off'
        mem_cfg = manager.config.config.memory
        base = mem.agent_memory_root(agent) if supported else None
        info = await asyncio.to_thread(mem.list_dir, base, mem_cfg.max_lines, mem_cfg.max_chars) if base else {
            'root': '', 'exists': False, 'index': None, 'files': [],
        }
        auto = core.modules.get('automations')
        dream = auto.get_dream(aid) if (auto and mode == 'workspace') else None
        return {
            'agent_id': aid,
            'mode': mode,
            'supported': supported,
            'limits': {'max_lines': mem_cfg.max_lines, 'max_chars': mem_cfg.max_chars},
            'dream': dream,
            'dream_defaults': {
                'cron': mem_cfg.dream_cron,
                'prompt': mem.render_dream_prompt(mem_cfg, agent, base) if (base and mode == 'workspace') else '',
            },
            **info,
        }

    @api.get('/api/agents/{aid}/memory/file')
    async def agent_memory_read(aid: str, path: str):
        _, _, base = _agent_mem_root(aid)
        return await asyncio.to_thread(mem.read_under, base, path)

    @api.put('/api/agents/{aid}/memory/file')
    async def agent_memory_write(aid: str, request: Request):
        agent, mode, base = _agent_mem_root(aid)
        body = await request.json()
        result = await asyncio.to_thread(mem.write_under, base, body.get('path', ''), body.get('content', ''), bool(body.get('create')))
        if mode == 'workspace':
            manager.reconfigure(aid)
            manager.schedule_recall_sync(agent)
        core.emit({'type': 'memory_changed', 'module': 'agents', 'agent_id': aid})
        return result

    @api.delete('/api/agents/{aid}/memory/file')
    async def agent_memory_delete(aid: str, path: str):
        agent, mode, base = _agent_mem_root(aid)
        await asyncio.to_thread(mem.delete_under, base, path)
        if mode == 'workspace':
            manager.reconfigure(aid)
            manager.schedule_recall_sync(agent)
        core.emit({'type': 'memory_changed', 'module': 'agents', 'agent_id': aid})
        return {'ok': True}

    @api.get('/api/agents/{aid}/recall')
    async def agent_recall_status(aid: str):
        if aid == TEMP_AGENT:
            raise HTTPException(400, 'Temporary agent has no managed memory')
        agent = manager.agent(aid)
        supported = bool(manager.kind(agent.kind).capabilities.get('local_cwd'))
        mode = getattr(agent, 'memory_mode', 'off') if supported else 'off'
        enabled = bool(getattr(agent, 'recall', False)) if mode == 'workspace' else False
        effective = manager.recall_effective(agent)
        loc = manager.recall_db_and_dir(agent) if mode == 'workspace' else None
        db_str = str(loc[0]) if loc else ''
        svc = getattr(core, 'recall', None)
        stats = await asyncio.to_thread(svc.stats, loc[0]) if (svc and loc) else {
            'chunks': 0, 'files': 0, 'model': '', 'dim': 0, 'updated_at': None,
        }
        return {
            'enabled': enabled,
            'global_enabled': bool(manager.config.config.recall.enabled),
            'effective': effective,
            'db': db_str,
            **stats,
        }

    @api.post('/api/agents/{aid}/recall/rebuild')
    async def agent_recall_rebuild(aid: str):
        _, _, base = _agent_mem_root(aid, require_workspace=True)
        svc = getattr(core, 'recall', None)
        if not svc:
            raise HTTPException(503, 'Recall module is unavailable')
        db = mem.recall_db_path(base)
        try:
            stats = await svc.sync_dir(db, base, force=True, strict=True)
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc
        return {'ok': True, **stats}

    @api.post('/api/agents/{aid}/recall/search')
    async def agent_recall_search(aid: str, request: Request):
        _, _, base = _agent_mem_root(aid, require_workspace=True)
        svc = getattr(core, 'recall', None)
        if not svc:
            raise HTTPException(503, 'Recall module is unavailable')
        body = await request.json()
        query = str((body or {}).get('query') or '').strip() if isinstance(body, dict) else ''
        if not query:
            raise HTTPException(422, 'query is required')
        k = body.get('k')
        if k is not None:
            if not isinstance(k, int) or isinstance(k, bool) or not 1 <= k <= 50:
                raise HTTPException(422, 'k must be an integer between 1 and 50')
        db = mem.recall_db_path(base)
        try:
            return await svc.search_dir(db, base, query, k=k, min_score=0.0, sync=True)
        except Exception as exc:
            raise HTTPException(502, str(exc)) from exc

    @api.put('/api/agents/{aid}/memory/dream')
    async def agent_memory_dream_put(aid: str, request: Request):
        agent, _, base = _agent_mem_root(aid, require_workspace=True)
        auto = core.modules.get('automations')
        if not auto: raise HTTPException(503, 'Automations module is unavailable')
        body = await request.json()
        enabled = bool(body.get('enabled'))
        if not enabled:
            try: auto.disable_dream(aid)
            except ValueError as exc: raise HTTPException(409, str(exc)) from exc
            return {'dream': None}
        mem_cfg = manager.config.config.memory
        cron = str(body.get('cron') or '').strip() or mem_cfg.dream_cron
        prompt = str(body.get('prompt') or '').strip() or mem.render_dream_prompt(mem_cfg, agent, base)
        cwd = None if agent.kind == 'claude' else agent.cwd
        try:
            dream = await auto.enable_dream(aid, f'Dream: {agent.name}', prompt, cron=cron, cwd=cwd)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {'dream': dream}

    @api.post('/api/agents/{aid}/memory/dream/run')
    async def agent_memory_dream_run(aid: str):
        agent, _, base = _agent_mem_root(aid, require_workspace=True)
        auto = core.modules.get('automations')
        if auto:
            try:
                res = await auto.run_dream_now(aid)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            if res is not None:
                return {'ok': True, **res}
        prompt = mem.render_dream_prompt(manager.config.config.memory, agent, base)
        cwd = None if agent.kind == 'claude' else agent.cwd
        sid = core.bridge.start_agent(aid, prompt, cwd=cwd, title=f'Dream: {agent.name}', origin='wake')
        return {'ok': True, 'session_id': sid}

    @api.post('/api/agents/{aid}/test')
    async def agent_test(aid: str):
        return await manager.test(aid)

    @api.get('/api/agents/{aid}/options')
    async def agent_options(aid: str):
        return manager.options(aid)

    @api.post('/api/agents/{aid}/options/refresh')
    async def agent_options_refresh(aid: str):
        return await manager.refresh_options(aid)

    @api.get('/api/agents/{aid}/models')
    async def agent_models(aid: str):
        return await manager.models(aid)

    @api.get('/api/agents/{aid}/sessions')
    async def agent_sessions(aid: str, offset: int = Query(default=0, ge=0), limit: int = Query(default=0, ge=0)):
        return manager.agent_sessions(aid, offset=offset, limit=limit)

    @api.post('/api/agents/{aid}/sessions')
    async def agent_session_create(aid: str, request: Request):
        if aid == TEMP_AGENT: raise HTTPException(400, 'Use /api/temp/sessions')
        data = await request.json()
        return manager.create_session(aid, str(data.get('title') or ''), cwd=data.get('cwd'))

    @api.get('/api/agents/{aid}/search')
    async def agent_search(aid: str, q: str = '', limit: int = 50):
        return await manager.search(aid, q, limit=limit)

    @api.post('/api/agents/{aid}/read')
    async def agent_read(aid: str):
        return {'ok': True, 'read': manager.mark_agent_read(aid)}

    @api.get('/api/agents/{aid}/importable')
    async def agent_importable(aid: str):
        return await manager.importable(aid)

    @api.post('/api/agents/{aid}/import')
    async def agent_import(aid: str, request: Request):
        body = await request.json()
        ids = body.get('ids') if 'ids' in body else body.get('sdk_session_ids', [])
        return await manager.import_sessions(aid, ids)

    # ---------- Temporary Claude sessions ----------
    @api.get('/api/temp/sessions')
    async def temp_sessions():
        return manager.agent_sessions(TEMP_AGENT)

    @api.post('/api/temp/sessions')
    async def temp_session_create(request: Request):
        data = await request.json()
        return manager.create_session(TEMP_AGENT, str(data.get('title') or ''), cwd=data.get('cwd') or '')

    # ---------- Sessions ----------
    @api.get('/api/sessions/{sid}')
    async def session_get(sid: str):
        return manager.view(sid)

    @api.patch('/api/sessions/{sid}')
    async def session_patch(sid: str, request: Request):
        original = manager.session(sid)
        data = await request.json()
        values = {}
        if 'title' in data: values['title'] = str(data['title'])
        if 'overrides' in data and original['kind'] == 'claude':
            values['overrides'] = {**original['overrides'], **{k: v for k, v in data['overrides'].items() if k in original['overrides']}}
        if values:
            manager.store.update(sid, **values)
            rt = manager.session_kind(sid).get_runtime(sid)
            if rt:
                rt.emit({'type': 'session', 'session': manager.view(sid)})
            manager.session_state(sid)
        return manager.view(sid)

    @api.post('/api/sessions/{sid}/retitle')
    async def session_retitle(sid: str):
        s = manager.session(sid)
        settings = manager.config.config.titles
        if not (settings.enabled and settings.base_url and settings.model):
            raise HTTPException(400, 'Auto titles are not enabled or configured')
        items = await manager.claude_kind.runtime(sid).all_items() if s['kind'] == 'claude' else manager.items(sid)
        text = next((str(i.get('text') or '').strip() for i in items if i.get('kind') == 'user' and str(i.get('text') or '').strip()), '')
        if not text:
            text = (s.get('preview') or s.get('title') or '').strip()
        if not text:
            raise HTTPException(400, 'No message text to generate a title from')
        try:
            title = await titles.generate(settings, text)
        except Exception as exc:
            raise HTTPException(502, f'Title generation failed: {exc}')
        if not title:
            raise HTTPException(502, 'Title generation returned an empty title')
        manager.store.update(sid, title=title)
        rt = manager.session_kind(sid).get_runtime(sid)
        if rt:
            rt.emit({'type': 'session', 'session': manager.view(sid)})
        manager.session_state(sid)
        return manager.view(sid)

    @api.delete('/api/sessions/{sid}')
    async def session_delete(sid: str, purge: int = 0):
        await manager.delete_session(sid, purge=bool(purge))
        return {'ok': True}

    @api.post('/api/sessions/delete')
    async def sessions_delete(request: Request):
        body = await request.json()
        ids = [sid for sid in dict.fromkeys(body.get('ids', [])) if sid in manager.store.sessions]
        for sid in ids:
            await manager.delete_session(sid, purge=bool(body.get('purge')))
        return {'ok': True, 'deleted': ids}

    @api.post('/api/sessions/{sid}/sleep')
    async def session_sleep(sid: str):
        return await manager.sleep(sid)

    @api.post('/api/sessions/{sid}/connect')
    async def session_connect(sid: str, fresh: bool = False):
        return await manager.connect(sid, fresh=fresh)

    @api.post('/api/sessions/{sid}/warm')
    async def session_warm(sid: str):
        return await manager.connect(sid, fresh=False)

    @api.post('/api/sessions/{sid}/read')
    async def session_read(sid: str):
        return manager.mark_read(sid)

    @api.post('/api/sessions/{sid}/fork')
    async def session_fork(sid: str, request: Request):
        source = manager.session(sid)
        if source['kind'] != 'claude':
            raise HTTPException(400, 'Fork is only supported for Claude sessions')
        body = await request.json()
        fork = manager.store.create_session(
            source['agent_id'], 'claude', source['title'] + ' (fork)',
            fork_of={'session_id': sid, 'at_uuid': body.get('at_uuid')},
            **({'cwd': source['cwd']} if source.get('cwd') else {}),
        )
        return manager.view(fork['id'])

    @api.post('/api/sessions/{sid}/btw')
    async def session_btw(sid: str, request: Request):
        s = manager.session(sid)
        if s['kind'] != 'claude': raise HTTPException(400, 'Side questions are only supported for Claude sessions')
        req = await request.json()
        question = str(req.get('question') or '').strip()
        model = str(req.get('model') or '').strip() or None
        history = [{'q': str(h.get('q') or ''), 'a': str(h.get('a') or '')} for h in (req.get('history') or [])[-20:] if isinstance(h, dict)]
        if not question: raise HTTPException(422, 'Empty question')
        fork = s.get('fork_of')
        resume = s.get('sdk_session_id') or (manager.store.sessions.get(fork['session_id'], {}).get('sdk_session_id') if fork else None)
        if not resume: raise HTTPException(409, 'Nothing to ask about yet')
        opts = btw.btw_options(manager.claude_kind.rm.session_agent(s), s, resume,
                               manager.config.config.defaults, manager.config.config.server,
                               custom_md_path=manager.paths.agents / s['agent_id'] / 'CLAUDE.md', model=model)

        async def body():
            try:
                async for chunk in btw.ask(opts, question, history): yield chunk
            except Exception as exc:
                yield f'\n\n[error] {exc}'

        return StreamingResponse(body(), media_type='text/plain; charset=utf-8',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @api.get('/api/sessions/{sid}/items')
    async def session_items(sid: str, before: str | None = None, limit: int = Query(default=200, ge=1, le=200)):
        s = manager.session(sid)
        if s['kind'] == 'claude':
            runtime = manager.claude_kind.runtime(sid)
            snap = await runtime.snapshot()
            if before or limit != 200:
                return claude_page(await runtime.all_items(), before, limit, sid)
            return {'items': snap['items'], 'has_more': snap['has_more']}
        return page_items(manager.items(sid), before, limit)

    @api.get('/api/sessions/{sid}/images/{item_id}/{n}')
    async def tool_image(sid: str, item_id: str, n: int):
        s = manager.session(sid)
        items = await manager.claude_kind.runtime(sid).all_items() if s['kind'] == 'claude' else manager.items(sid)
        tool = next((x for x in reversed(items) if x['kind'] == 'tool' and x['id'] == item_id), None)
        images = ((tool or {}).get('result') or {}).get('images') or []
        if not 0 <= n < len(images) or not images[n].startswith('data:'): raise HTTPException(404, 'Image not found')
        head, _, data = images[n].partition(',')
        mime = head[5:].split(';')[0]
        if not mime.startswith('image/') or mime == 'image/svg+xml': mime = 'application/octet-stream'
        try: raw = base64.b64decode(data)
        except ValueError: raise HTTPException(404, 'Image not found')
        return Response(raw, media_type=mime, headers={'Cache-Control': 'private, max-age=86400'})

    @api.get('/api/sessions/{sid}/subagents/{tool_use_id}')
    async def subagent_get(sid: str, tool_use_id: str):
        original = manager.session(sid)
        if original['kind'] != 'claude': raise HTTPException(400, 'Subagents are only supported for Claude sessions')
        items = await manager.claude_kind.runtime(sid).all_items()
        tool = next((x for x in items if x['kind'] == 'tool' and x['id'] == tool_use_id), None)
        if not tool: raise HTTPException(404, 'Agent call not found')
        aid = subagent_id((tool.get('result') or {}).get('content', ''))
        live = [x for x in items if x.get('parent_tool_use_id') == tool_use_id]
        if not aid or not original.get('sdk_session_id'): return {'agent_id': aid, 'items': live}
        try: saved = await asyncio.to_thread(subagent_items, original['sdk_session_id'], manager.claude_kind.rm.session_agent(original).cwd, aid, manager.store.uploads)
        except Exception: saved = []
        return {'agent_id': aid, 'items': saved if len(saved) >= len(live) else live}

    @api.get('/api/sessions/{sid}/artifacts')
    async def session_artifacts(sid: str):
        s = manager.session(sid)
        items = await manager.claude_kind.runtime(sid).all_items() if s['kind'] == 'claude' else manager.items(sid)
        return artifacts.listing(items, sid)

    async def shared_file(sid, path):
        s = manager.session(sid)
        normalized = os.path.normpath(path)
        if not os.path.isabs(normalized): raise HTTPException(404, 'File not found')
        if s['kind'] == 'claude':
            runtime = manager.claude_kind.runtime(sid)
            items = await runtime.all_items()
            key = (len(items), items[-1]['id'] if items else None, runtime.seq)
            if not runtime.file_refs_cache or runtime.file_refs_cache[0] != key:
                runtime.file_refs_cache = (key, artifacts.shared_refs(items))
            refs = runtime.file_refs_cache[1]
        else:
            refs = artifacts.shared_refs(manager.items(sid))
        if normalized not in refs or not os.path.isfile(normalized):
            raise HTTPException(404, 'File not found')
        mime = mimetypes.guess_type(normalized)[0] or 'application/octet-stream'
        return normalized, mime

    @api.get('/api/sessions/{sid}/files/stat')
    async def file_stat(sid: str, path: str):
        file, mime = await shared_file(sid, path)
        return {'name': os.path.basename(file), 'size': os.path.getsize(file), 'mime': mime,
                'is_image': mime.startswith('image/') and mime != 'image/svg+xml'}

    @api.get('/api/sessions/{sid}/files')
    async def file_get(sid: str, path: str, download: int = 0):
        file, mime = await shared_file(sid, path)
        unsafe = mime in ('text/html', 'image/svg+xml', 'application/xhtml+xml') and not download
        response = FileResponse(file, media_type='text/plain' if unsafe else mime, filename=os.path.basename(file),
                                content_disposition_type='attachment' if download else 'inline')
        if unsafe: response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    @api.post('/api/sessions/{sid}/uploads')
    async def upload_files(sid: str, files: list[UploadFile] = File(...)):
        session = manager.session(sid)
        agent = manager.agent(session['agent_id'])
        return [await manager.store.save_upload(sid, file, agent=agent) for file in files]

    @api.get('/api/uploads/{sid}/{fid}')
    async def upload_get(sid: str, fid: str):
        record = manager.store.get_upload(sid, fid)
        return FileResponse(record['path'], media_type=record['mime'], filename=record['name'], content_disposition_type='inline')

    # ---------- WebSockets ----------
    sockets = APIRouter()

    @sockets.websocket('/ws/sessions/{sid}')
    async def ws_session(ws: WebSocket, sid: str):
        if not await core.auth.require_ws(ws): return
        if sid not in manager.store.sessions:
            await ws.accept()
            await ws.close(code=4404)
            return
        await ws.accept()
        await manager.session_kind(sid).ws_session(ws, sid)

    @sockets.websocket('/ws/events')
    async def ws_events(ws: WebSocket):
        if not await core.auth.require_ws(ws): return
        await ws.accept()
        queue = asyncio.Queue(maxsize=1000)
        manager.global_subscribers.add(queue)
        try:
            hello = {'type': 'hello', **manager.hello_payload(),
                     **{k: v for extra in core.hello for k, v in extra().items()}}
            await ws.send_json(hello)
            while True:
                event_task = asyncio.create_task(queue.get())
                close_task = asyncio.create_task(ws.receive())
                done, pending = await asyncio.wait({event_task, close_task}, return_when=asyncio.FIRST_COMPLETED)
                for task in pending: task.cancel()
                if close_task in done:
                    message = close_task.result()
                    if message['type'] == 'websocket.disconnect': break
                if event_task in done:
                    event = event_task.result()
                    if event.get('type') == '__overflow__':
                        await ws.close(code=1013)
                        break
                    await ws.send_json(event)
        except WebSocketDisconnect:
            pass
        finally:
            manager.global_subscribers.discard(queue)

    sockets.include_router(api)
    return sockets
