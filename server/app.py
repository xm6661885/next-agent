"""FastAPI application factory."""
import base64
import asyncio
import os
import json
import mimetypes
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
import hmac
import re
import tomlkit
from datetime import datetime, timezone
from fastapi import FastAPI, Request, HTTPException, Depends, UploadFile, File, WebSocket
from fastapi.responses import Response, FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from claude_agent_sdk import list_sessions
from .paths import DataDir, atomic_write
from .config import GENUI_WIDGETS, ConfigStore, RawConfig, TEMP_AGENT
from .store import SessionIndex
from .auth import Auth, COOKIE, AGE
from .agents import AgentService
from .uploads import UploadService
from .extensions import ExtensionBus
from .runtime import RuntimeManager
from .history import page, transcript_path, search_sessions, agent_id, subagent_items
from .ws import session_socket, events_socket
from . import memory
from . import artifacts
from . import btw
from .core import Core
from .bridge import AgentBridge
from . import more_agents, chat, workflow, builtin, asr, imagegen, automations, channels, groupchat

VERSION='0.2.0'

MODELS=['opus','sonnet','haiku','opus[1m]','claude-opus-5-5','claude-sonnet-5-5','claude-fable-5-1']
EFFORTS=['low','medium','high','xhigh','max']
MODES=['default','acceptEdits','plan','bypassPermissions','dontAsk','auto']

class CachedAssets(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
        return response

def create_app(data_dir=None):
    paths=DataDir(data_dir)
    config=ConfigStore(paths)
    index=SessionIndex(paths)
    auth=Auth(paths,config)
    extensions=ExtensionBus(config)
    manager=RuntimeManager(paths,config,index,extensions)
    agents=AgentService(config,index,manager,paths)
    uploads=UploadService(paths,index,manager)
    async def config_changed():
        if hasattr(manager.semaphore,'resize'):
            manager.semaphore.resize(config.config.server.max_concurrent)
        else:
            manager.semaphore=asyncio.Semaphore(config.config.server.max_concurrent)
        manager.global_emit({'type':'agents_changed'})
        manager.reconfigure()
    core=Core(paths=paths,auth=auth,require=auth.require_auth,emit=manager.global_emit,
              claude=lambda: config.config.server,version=VERSION)
    raw_configs={name:RawConfig(config,name,config_changed) for name in ('core','agents')}
    core.modules['raw_configs']=raw_configs
    core.bridge=AgentBridge(core,manager)
    core.bridge.uploads=uploads
    manager.core=core
    agents.core=core
    @asynccontextmanager
    async def lifespan(app):
        manager.reaper_task=asyncio.create_task(manager.reaper())
        watcher=asyncio.create_task(config.watch(config_changed))
        await core.start()
        yield
        await core.stop()
        watcher.cancel()
        await manager.shutdown()
    app=FastAPI(lifespan=lifespan)
    app.state.paths=paths
    app.state.config=config
    app.state.index=index
    app.state.manager=manager
    app.state.auth=auth
    app.state.agents=agents
    app.state.uploads=uploads
    app.state.core=core
    app.state.raw_configs=raw_configs
    require=auth.require_auth

    @app.post('/api/login')
    async def login(request:Request):
        body=await request.json()
        auth.check_login(request,body.get('password',''))
        response=JSONResponse({'ok':True})
        response.set_cookie(COOKIE,auth.token(),max_age=AGE,httponly=True,samesite='lax',
                            secure=request.headers.get('x-forwarded-proto')=='https')
        return response
    @app.post('/api/logout')
    async def logout(_:None=Depends(require)):
        response=JSONResponse({'ok':True})
        response.delete_cookie(COOKIE)
        return response
    @app.api_route('/api/external/send',methods=['GET','POST'])
    async def external_send(request:Request):
        params=dict(request.query_params)
        if request.method=='POST':
            if 'json' in request.headers.get('content-type',''):
                body=await request.json()
                if isinstance(body,dict): params.update({k:str(v) for k,v in body.items() if v is not None})
            else: params.update({k:v for k,v in (await request.form()).items() if isinstance(v,str)})
        expected=config.config.server.api_key
        key=params.get('key') or request.headers.get('x-api-key','')
        if not expected: raise HTTPException(403,'External API is disabled')
        if not hmac.compare_digest(key.encode(),expected.encode()): raise HTTPException(401,'Invalid key')
        prompt=params.get('prompt','').strip()
        if not prompt: raise HTTPException(400,'prompt is required')
        sid=params.get('session_id','').strip() or None
        if sid and not re.fullmatch(r'[A-Za-z0-9_.@-]{1,128}',sid): raise HTTPException(400,'session_id must be 1-128 characters of A-Z, a-z, 0-9, _ . @ -')
        try: sid=manager.external_send(params.get('agent_id',''),prompt,sid)
        except (KeyError,StopIteration): raise HTTPException(404,'Unknown agent or session')
        return PlainTextResponse('Message Sent',headers={'X-Session-Id':sid})
    @app.get('/api/me')
    async def me(_:None=Depends(require)): return {'authenticated':True}
    @app.get('/api/running')
    async def running(_:None=Depends(require)):
        rows=[]
        for module in core.modules.values():
            provider=getattr(module,'running',None)
            if callable(provider): rows.extend(provider())
        return sorted(rows,key=lambda row:row['updated_at'],reverse=True)
    @app.get('/api/mcp/global')
    async def global_mcp(_:None=Depends(require)):
        path=Path.home()/'.claude.json'
        try: data=json.loads(path.read_text())
        except (FileNotFoundError,json.JSONDecodeError): data={}
        if not isinstance(data, dict): data={}
        return {'path':str(path),'servers':data.get('mcpServers') or {}}
    @app.get('/api/agents')
    async def agents_list(_:None=Depends(require)): return agents.list()
    @app.post('/api/agents')
    async def agents_create(request:Request,_:None=Depends(require)):
        return await agents.create(await request.json())
    @app.post('/api/agents/reorder')
    async def agents_reorder(request:Request,_:None=Depends(require)):
        body=await request.json()
        await agents.reorder(ids=body.get('ids'),orders=body.get('orders'))
        return {'ok':True}
    @app.get('/api/groups')
    async def groups_get(_:None=Depends(require)): return {'groups':agents.groups()}
    @app.put('/api/groups')
    async def groups_put(request:Request,_:None=Depends(require)):
        body=await request.json()
        return {'groups':await agents.set_groups(body.get('groups'),body.get('renames'))}
    @app.get('/api/agents/{aid}')
    async def agent_get(aid:str,_:None=Depends(require)):
        return agents.view(agents.get(aid))
    @app.patch('/api/agents/{aid}')
    async def agent_patch(aid:str,request:Request,_:None=Depends(require)):
        return await agents.patch(aid,await request.json())
    @app.delete('/api/agents/{aid}')
    async def agent_delete(aid:str,_:None=Depends(require)):
        await agents.delete(aid)
        return {'ok':True}
    @app.get('/api/agents/{aid}/claude-md')
    async def md_get(aid:str,_:None=Depends(require)):
        path=agents.md_path(agents.get(aid))
        return {'content':path.read_text() if path.exists() else '', 'path':str(path),'exists':path.exists()}
    @app.put('/api/agents/{aid}/claude-md')
    async def md_put(aid:str,request:Request,_:None=Depends(require)):
        path=agents.md_path(agents.get(aid))
        content=(await request.json()).get('content','')
        atomic_write(path,content)
        return {'content':content,'path':str(path),'exists':True}
    @app.get('/api/agents/{aid}/avatar')
    async def avatar_get(aid:str,_:None=Depends(require)):
        agents.get(aid)
        files=list((paths.agents/aid).glob('avatar.*'))
        if not files: raise HTTPException(404,'Avatar not found')
        return FileResponse(files[0])
    @app.post('/api/agents/{aid}/avatar')
    async def avatar_post(aid:str,file:UploadFile=File(...),_:None=Depends(require)):
        agents.get(aid)
        ext={'image/png':'.png','image/jpeg':'.jpg','image/webp':'.webp','image/gif':'.gif'}.get(file.content_type)
        if not ext: raise HTTPException(415,'Unsupported avatar type')
        data=await file.read(2*1024*1024+1)
        if len(data)>2*1024*1024: raise HTTPException(413,'Avatar is too large')
        directory=paths.agents/aid
        directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        for old in directory.glob('avatar.*'): old.unlink()
        atomic_write(directory/('avatar'+ext),data)
        return await agents.patch(aid,{'avatar':'file'})
    @app.get('/api/agents/{aid}/sessions')
    async def agent_sessions(aid:str,offset:int=0,limit:int=0,_:None=Depends(require)):
        agents.get(aid)
        rows=sorted_sessions(aid)
        return rows[max(0,offset):max(0,offset)+limit] if limit>0 else rows
    @app.get('/api/agents/{aid}/search')
    async def agent_search(aid:str,q:str='',limit:int=50,_:None=Depends(require)):
        agent=agents.get(aid)
        q=q.strip()
        if not q: return []
        own=sorted((s for s in index.sessions.values() if s['agent_id']==aid),key=lambda x:x['updated_at'],reverse=True)
        cwd=(lambda s:s['cwd']) if aid==TEMP_AGENT else agent.cwd
        hits=await asyncio.to_thread(search_sessions,own,cwd,q,max(1,min(limit,200)))
        return [{'session':manager.view(sid),'snippet':snippet} for sid,snippet in hits]
    @app.post('/api/agents/{aid}/sessions')
    async def session_create(aid:str,request:Request,_:None=Depends(require)):
        if aid==TEMP_AGENT: raise HTTPException(400,'Use /api/temp/sessions')
        agents.get(aid)
        data=await request.json()
        created=index.create(aid,data.get('title',''))
        runtime=manager.get_or_create(created['id'])
        manager.session_state(runtime)
        manager.warm(runtime)
        return manager.view(created['id'])
    @app.get('/api/agents/{aid}/importable')
    async def importable(aid:str,_:None=Depends(require)):
        if aid==TEMP_AGENT: raise HTTPException(400,'Temporary agent cannot import sessions')
        agent=agents.get(aid)
        existing={s['sdk_session_id'] for s in index.sessions.values()}
        return [{'sdk_session_id':s.session_id,'summary':s.summary,'first_prompt':s.first_prompt,
                 'last_modified':s.last_modified,'git_branch':s.git_branch} for s in await asyncio.to_thread(list_sessions,directory=agent.cwd)
                 if s.session_id not in existing]
    @app.post('/api/agents/{aid}/import')
    async def import_sessions(aid:str,request:Request,_:None=Depends(require)):
        if aid==TEMP_AGENT: raise HTTPException(400,'Temporary agent cannot import sessions')
        agent=agents.get(aid)
        ids=(await request.json()).get('sdk_session_ids',[])
        available={s.session_id:s for s in await asyncio.to_thread(list_sessions,directory=agent.cwd)}
        output=[]
        for sdk_id in ids:
            if sdk_id not in available: raise HTTPException(404,f'Session {sdk_id} not found')
            if sdk_id in index.sessions: continue
            source=available[sdk_id]
            title=(source.custom_title or source.summary or source.first_prompt or '')[:60]
            session=index.create(aid,title,sdk_session_id=sdk_id,imported=True)
            index.sessions.pop(session['id'])
            session['id']=sdk_id
            index.sessions[sdk_id]=session
            index.save()
            output.append(manager.view(sdk_id))
        return output
    def sorted_sessions(aid):
        return [manager.view(s['id']) for s in sorted(index.sessions.values(),key=lambda x:x['updated_at'],reverse=True) if s['agent_id']==aid]
    @app.get('/api/temp/sessions')
    async def temp_sessions(_:None=Depends(require)): return sorted_sessions(TEMP_AGENT)
    @app.post('/api/temp/sessions')
    async def temp_session_create(request:Request,_:None=Depends(require)):
        data=await request.json()
        cwd=os.path.realpath(os.path.expanduser(str(data.get('cwd') or '')))
        if not data.get('cwd') or not os.path.isdir(cwd): raise HTTPException(422,'cwd must be an existing directory')
        created=index.create(TEMP_AGENT,data.get('title',''),cwd=cwd)
        runtime=manager.get_or_create(created['id'])
        manager.session_state(runtime)
        manager.warm(runtime)
        return manager.view(created['id'])
    @app.get('/api/fs/dirs')
    async def fs_dirs(path:str='',hidden:int=0,_:None=Depends(require)):
        target=os.path.realpath(os.path.expanduser(path or '~'))
        if not os.path.isdir(target): raise HTTPException(404,'Directory not found')
        def scan():
            out=[]
            try:
                with os.scandir(target) as entries:
                    for e in entries:
                        if not hidden and e.name.startswith('.'): continue
                        try:
                            if not e.is_dir(): continue
                            git=os.path.exists(os.path.join(e.path,'.git'))
                        except OSError: continue
                        out.append({'name':e.name,'path':e.path,'git':git})
            except PermissionError: raise HTTPException(403,'Permission denied')
            return sorted(out,key=lambda d:d['name'].lower())
        recent=list(dict.fromkeys(s['cwd'] for s in sorted(index.sessions.values(),key=lambda x:x['updated_at'],reverse=True)
                                   if s.get('cwd')))[:8]
        return {'path':target,'parent':os.path.dirname(target) if target!='/' else None,'home':os.path.expanduser('~'),
                'dirs':await asyncio.to_thread(scan),'recent':recent}
    def session(sid):
        if sid not in index.sessions: raise HTTPException(404,'Session not found')
        return index.sessions[sid]
    @app.get('/api/sessions/{sid}')
    async def session_get(sid:str,_:None=Depends(require)):
        session(sid)
        return manager.view(sid)
    @app.patch('/api/sessions/{sid}')
    async def session_patch(sid:str,request:Request,_:None=Depends(require)):
        original=session(sid)
        data=await request.json()
        values={}
        if 'title' in data: values['title']=str(data['title'])
        if 'overrides' in data:
            values['overrides']={**original['overrides'],**{k:v for k,v in data['overrides'].items() if k in original['overrides']}}
        index.update(sid,**values)
        runtime=manager.runtimes.get(sid)
        if runtime:
            runtime.emit({'type':'session','session':manager.view(sid)})
            manager.session_state(runtime)
        else:
            manager.session_state(manager.get_or_create(sid))
        return manager.view(sid)
    async def delete_session(sid,purge):
        original=session(sid)
        await manager.stop(sid)
        if purge and original.get('sdk_session_id'):
            path=transcript_path(original['sdk_session_id'],manager.session_agent(original).cwd)
            if path: path.unlink(missing_ok=True)
        uploads.remove_session(sid)
        del index.sessions[sid]
        manager.runtimes.pop(sid,None)
    @app.delete('/api/sessions/{sid}')
    async def session_delete(sid:str,purge:int=0,_:None=Depends(require)):
        await delete_session(sid,purge)
        index.save()
        return {'ok':True}
    @app.post('/api/sessions/delete')
    async def sessions_delete(request:Request,_:None=Depends(require)):
        body=await request.json()
        ids=[sid for sid in dict.fromkeys(body.get('ids',[])) if sid in index.sessions]
        for sid in ids: await delete_session(sid,bool(body.get('purge')))
        index.save()
        return {'ok':True,'deleted':ids}
    @app.post('/api/sessions/{sid}/sleep')
    async def session_sleep(sid:str,_:None=Depends(require)):
        session(sid)
        await manager.stop(sid)
        return manager.view(sid)
    @app.post('/api/sessions/{sid}/read')
    async def session_read(sid:str,_:None=Depends(require)):
        session(sid)
        manager.mark_read(manager.get_or_create(sid))
        return manager.view(sid)
    @app.post('/api/agents/{aid}/read')
    async def agent_read(aid:str,_:None=Depends(require)):
        agents.get(aid)
        ids=[s['id'] for s in index.sessions.values() if s['agent_id']==aid and s.get('unread')]
        for sid in ids: manager.mark_read(manager.get_or_create(sid))
        return {'ok':True,'read':ids}
    @app.post('/api/sessions/{sid}/warm')
    async def session_warm(sid:str,_:None=Depends(require)):
        session(sid)
        manager.warm(manager.get_or_create(sid))
        return manager.view(sid)
    @app.post('/api/sessions/{sid}/fork')
    async def session_fork(sid:str,request:Request,_:None=Depends(require)):
        source=session(sid)
        body=await request.json()
        fork=index.create(source['agent_id'],source['title']+' (fork)',fork_of={'session_id':sid,'at_uuid':body.get('at_uuid')},
                         **({'cwd':source['cwd']} if source.get('cwd') else {}))
        return manager.view(fork['id'])
    @app.post('/api/sessions/{sid}/btw')
    async def session_btw(sid:str,request:Request,_:None=Depends(require)):
        s=session(sid)
        req=await request.json()
        question=str(req.get('question') or '').strip()
        model=str(req.get('model') or '').strip() or None
        history=[{'q':str(h.get('q') or ''),'a':str(h.get('a') or '')} for h in (req.get('history') or [])[-20:] if isinstance(h,dict)]
        if not question: raise HTTPException(422,'Empty question')
        fork=s.get('fork_of')
        resume=s.get('sdk_session_id') or (index.sessions.get(fork['session_id'],{}).get('sdk_session_id') if fork else None)
        if not resume: raise HTTPException(409,'Nothing to ask about yet')
        opts=btw.btw_options(manager.session_agent(s),s,resume,config.config.defaults,config.config.server,
                             custom_md_path=paths.agents/s['agent_id']/'CLAUDE.md',model=model)
        async def body():
            try:
                async for chunk in btw.ask(opts,question,history): yield chunk
            except Exception as exc:
                yield f'\n\n[error] {exc}'
        return StreamingResponse(body(),media_type='text/plain; charset=utf-8',headers={'Cache-Control':'no-store','X-Accel-Buffering':'no'})
    @app.get('/api/sessions/{sid}/items')
    async def session_items(sid:str,before:str|None=None,limit:int=200,_:None=Depends(require)):
        session(sid)
        runtime=manager.get_or_create(sid)
        snap=await runtime.snapshot()
        if before or limit!=200:
            return page(await runtime.all_items(),before,limit,sid)
        return {'items':snap['items'],'has_more':snap['has_more']}
    @app.get('/api/sessions/{sid}/images/{item_id}/{n}')
    async def tool_image(sid:str,item_id:str,n:int,_:None=Depends(require)):
        """One inline image from a tool result; pages carry these URLs instead of base64."""
        session(sid)
        items=await manager.get_or_create(sid).all_items()
        tool=next((x for x in reversed(items) if x['kind']=='tool' and x['id']==item_id),None)
        images=((tool or {}).get('result') or {}).get('images') or []
        if not 0<=n<len(images) or not images[n].startswith('data:'): raise HTTPException(404,'Image not found')
        head,_,data=images[n].partition(',')
        mime=head[5:].split(';')[0]
        if not mime.startswith('image/') or mime=='image/svg+xml': mime='application/octet-stream'
        try: raw=base64.b64decode(data)
        except ValueError: raise HTTPException(404,'Image not found')
        return Response(raw,media_type=mime,headers={'Cache-Control':'private, max-age=86400'})
    @app.get('/api/sessions/{sid}/subagents/{tool_use_id}')
    async def subagent_get(sid:str,tool_use_id:str,_:None=Depends(require)):
        """A subagent's transcript, read from its own JSONL file (history only has the main thread)."""
        original=session(sid)
        items=await manager.get_or_create(sid).all_items()
        tool=next((x for x in items if x['kind']=='tool' and x['id']==tool_use_id),None)
        if not tool: raise HTTPException(404,'Agent call not found')
        aid=agent_id((tool.get('result') or {}).get('content',''))
        live=[x for x in items if x.get('parent_tool_use_id')==tool_use_id]
        if not aid or not original.get('sdk_session_id'): return {'agent_id':aid,'items':live}
        try: saved=await asyncio.to_thread(subagent_items,original['sdk_session_id'],manager.session_agent(original).cwd,aid,index.uploads)
        except Exception: saved=[]
        return {'agent_id':aid,'items':saved if len(saved)>=len(live) else live}
    @app.get('/api/sessions/{sid}/artifacts')
    async def session_artifacts(sid:str,_:None=Depends(require)):
        session(sid)
        return artifacts.listing(await manager.get_or_create(sid).all_items(),sid)
    async def shared_file(sid,path):
        session(sid)
        normalized=os.path.normpath(path)
        if not os.path.isabs(normalized): raise HTTPException(404,'File not found')
        runtime=manager.get_or_create(sid)
        items=await runtime.all_items()
        key=(len(items),items[-1]['id'] if items else None,runtime.seq)
        if not runtime.file_refs_cache or runtime.file_refs_cache[0]!=key:
            runtime.file_refs_cache=(key,artifacts.shared_refs(items))
        if normalized not in runtime.file_refs_cache[1] or not os.path.isfile(normalized):
            raise HTTPException(404,'File not found')
        mime=mimetypes.guess_type(normalized)[0] or 'application/octet-stream'
        return normalized,mime
    @app.get('/api/sessions/{sid}/files/stat')
    async def file_stat(sid:str,path:str,_:None=Depends(require)):
        file,mime=await shared_file(sid,path)
        return {'name':os.path.basename(file),'size':os.path.getsize(file),'mime':mime,
                'is_image':mime.startswith('image/') and mime!='image/svg+xml'}
    @app.get('/api/sessions/{sid}/files')
    async def file_get(sid:str,path:str,download:int=0,_:None=Depends(require)):
        file,mime=await shared_file(sid,path)
        unsafe=mime in ('text/html','image/svg+xml','application/xhtml+xml') and not download
        response=FileResponse(file,media_type='text/plain' if unsafe else mime,filename=os.path.basename(file),
                              content_disposition_type='attachment' if download else 'inline')
        if unsafe: response.headers['X-Content-Type-Options']='nosniff'
        return response
    @app.post('/api/sessions/{sid}/uploads')
    async def upload_files(sid:str,files:list[UploadFile]=File(...),_:None=Depends(require)):
        session(sid)
        return [await uploads.save(sid,file) for file in files]
    @app.get('/api/uploads/{sid}/{fid}')
    async def upload_get(sid:str,fid:str,_:None=Depends(require)):
        record=uploads.get(sid,fid)
        return FileResponse(record['path'],media_type=record['mime'],filename=record['name'],content_disposition_type='inline')
    @app.get('/api/status')
    async def status(_:None=Depends(require)):
        return {'live':sum(r.state in ('starting','idle','running','interrupting') for r in manager.runtimes.values()),
                'max_concurrent':config.config.server.max_concurrent,
                'queued':sum(r.state=='queued' for r in manager.runtimes.values()),
                'sessions':[{'id':s['id'],'agent_id':s['agent_id'],'state':manager.view(s['id'])['state'],
                             'pending':manager.view(s['id'])['pending']} for s in index.sessions.values()],
                'memory_mb':manager.memory_mb()}
    @app.get('/api/meta')
    async def meta(_:None=Depends(require)):
        return {'models':list(dict.fromkeys(MODELS+config.config.defaults.custom_models)),
                'efforts':EFFORTS,'permission_modes':MODES,'version':VERSION,
                'defaults':config.config.defaults.model_dump(),'default_genui_widgets':GENUI_WIDGETS}
    @app.put('/api/models')
    async def models_put(request:Request,_:None=Depends(require)):
        """Replace the shared custom model list (used by every model picker)."""
        body=await request.json()
        if not isinstance(body.get('custom_models'),list) or not all(isinstance(m,str) for m in body['custom_models']):
            raise HTTPException(422,'custom_models must be a list of strings')
        try: config.update_form({'defaults':{'custom_models':body['custom_models']}})
        except ValueError as exc: raise HTTPException(422,str(exc)) from exc
        manager.global_emit({'type':'agents_changed'})
        return {'custom_models':config.config.defaults.custom_models,
                'models':list(dict.fromkeys(MODELS+config.config.defaults.custom_models))}
    @app.get('/api/config')
    async def form_get(_:None=Depends(require)): return config.form()
    @app.patch('/api/config')
    async def form_patch(request:Request,_:None=Depends(require)):
        try: config.update_form(await request.json())
        except ValueError as exc: raise HTTPException(422,str(exc)) from exc
        await config_changed()
        return config.form()
    @app.get('/api/config/raw')
    async def raw_get(file:str='agents',_:None=Depends(require)): return raw_view(file)
    def raw_config(file):
        if file not in raw_configs: raise HTTPException(400,'Unknown config file')
        return raw_configs[file]
    def raw_view(file):
        obj=raw_config(file)
        return {'content':config.masked() if file=='core' else obj.text if hasattr(obj,'text') else tomlkit.dumps(obj.doc),
                'file':file,'path':str(obj.path)}
    @app.put('/api/config/raw')
    async def raw_put(request:Request,file:str='agents',_:None=Depends(require)):
        obj=raw_config(file)
        try:
            body=await request.json()
            if not isinstance(body,dict) or not isinstance(body.get('content'),str):
                raise ValueError('content must be a string')
            obj.replace_raw(body['content'])
        except Exception as exc: raise HTTPException(400,str(exc)) from exc
        await obj.changed()
        return raw_view(file)
    @app.get('/api/settings/overview')
    async def settings_overview(_:None=Depends(require)):
        def counts(name):
            fn=core.modules.get('overview_'+name)
            return fn() if fn else {}
        more_counts=counts('more_agents')
        return {'version':VERSION,
                'files':[{'file':name,'path':str(obj.path),
                          'mtime':datetime.fromtimestamp(obj.path.stat().st_mtime,timezone.utc).isoformat()}
                         for name,obj in raw_configs.items()],
                'modules':{'agents':{'agents':len(config.config.agents),'more_agents_agents':more_counts.get('more_agents_agents',0),
                                     'sessions':len(index.sessions)+more_counts.get('sessions',0)},
                           'chat':counts('chat'),'workflow':counts('workflow')}}
    @app.get('/api/memory')
    async def memory_list(_:None=Depends(require)): return await asyncio.to_thread(memory.listing)
    @app.get('/api/memory/file')
    async def memory_get(path:str,_:None=Depends(require)): return memory.read(path)
    @app.put('/api/memory/file')
    async def memory_put(request:Request,_:None=Depends(require)):
        body=await request.json()
        return memory.write(body.get('path',''),body.get('content',''),bool(body.get('create')))
    @app.delete('/api/memory/file')
    async def memory_delete(path:str,_:None=Depends(require)):
        memory.delete(path); return {'ok':True}
    @app.websocket('/ws/sessions/{sid}')
    async def ws_session(ws:WebSocket,sid:str): await session_socket(ws,sid,auth,manager,index,uploads)
    @app.websocket('/ws/events')
    async def ws_events(ws:WebSocket): await events_socket(ws,auth,manager,agents,core)
    # Modules register their own routes; order matters only for the SPA catch-all below, which must stay last.
    core.modules['agents']=SimpleNamespace(settings=lambda:config.config.builtin_mcp,
        agents=lambda:[*config.config.agents,manager.agent(TEMP_AGENT)],
        groups=agents.groups,add_groups=agents.add_groups,
        sessions=lambda:list(index.sessions.values()),search=agent_search,running=manager.running,
        models=lambda:list(dict.fromkeys(MODELS+config.config.defaults.custom_models)),efforts=EFFORTS,
        reconfigure=manager.reconfigure)
    for module in (more_agents, builtin, channels, chat, groupchat, workflow, automations, asr, imagegen): module.mount(app,core)
    dist=Path(__file__).resolve().parents[1]/'web'/'dist'
    if dist.exists():
        assets=dist/'assets'
        if assets.exists(): app.mount('/assets',CachedAssets(directory=assets),name='assets')
        @app.get('/{path:path}')
        async def spa(path:str):
            if path.startswith(('api/','ws/')): raise HTTPException(404)
            file=dist/path
            if not file.is_file(): file=dist/'index.html'
            response=FileResponse(file)
            if path=='sw.js': response.headers['Cache-Control']='no-cache'
            elif path.startswith('assets/'): response.headers['Cache-Control']='public, max-age=31536000, immutable'
            return response
    return app
