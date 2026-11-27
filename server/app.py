"""FastAPI application factory."""
import asyncio
import base64
import binascii
import hmac
import json
import os
import re
import shutil
import tempfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
import tomlkit
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from .paths import DataDir
from .config import ConfigStore, GENUI_WIDGETS, RawConfig
from .auth import AGE, Auth, COOKIE
from .extensions import ExtensionBus
from .agents import AgentManager, AgentStore, EFFORTS, MODELS, MODES, router as agents_router
from .agents.migration import migrate_data
from . import memory
from .core import Core
from .bridge import AgentBridge
from . import asr, automations, builtin, channels, chat, groupchat, imagegen, recall, workflow

VERSION = '0.2.0'


class CachedAssets(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
        return response


def create_app(data_dir=None):
    paths = DataDir(data_dir)
    paths.prepare()
    config = ConfigStore(paths)
    if migrate_data(paths):
        config.load()
    store = AgentStore(paths)
    auth = Auth(paths, config)
    extensions = ExtensionBus(config)
    agents = AgentManager(paths, config, store, extensions)

    async def config_changed():
        agents.on_config_reload()

    core = Core(paths=paths, auth=auth, require=auth.require_auth, emit=agents.global_emit,
                claude=lambda: config.config.server, version=VERSION)
    raw_configs = {name: RawConfig(config, name, config_changed) for name in ('core', 'agents')}
    core.modules['raw_configs'] = raw_configs
    core.modules['agents'] = agents
    agents.set_core(core)
    core.prompts.append(lambda module, aid, session: memory.prompt_for(agents, config, module, aid, session))
    core.bridge = AgentBridge(core, agents)

    @asynccontextmanager
    async def lifespan(app):
        watcher = asyncio.create_task(config.watch(config_changed))
        await agents.startup()
        await core.start()
        yield
        await core.stop()
        watcher.cancel()
        await agents.shutdown()

    app = FastAPI(lifespan=lifespan)
    app.state.paths = paths
    app.state.config = config
    app.state.store = store
    app.state.index = store
    app.state.agents = agents
    app.state.manager = agents
    app.state.auth = auth
    app.state.core = core
    app.state.raw_configs = raw_configs
    require = auth.require_auth

    @app.post('/api/login')
    async def login(request: Request):
        body = await request.json()
        auth.check_login(request, body.get('password', ''))
        response = JSONResponse({'ok': True})
        response.set_cookie(COOKIE, auth.token(), max_age=AGE, httponly=True, samesite='lax',
                            secure=request.headers.get('x-forwarded-proto') == 'https')
        return response

    @app.post('/api/logout')
    async def logout(_: None = Depends(require)):
        response = JSONResponse({'ok': True})
        response.delete_cookie(COOKIE)
        return response

    MAX_EXTERNAL_ASR = 50 * 1024 * 1024

    def require_external_key(key: str):
        expected = config.config.server.api_key
        if not expected: raise HTTPException(403, 'External API is disabled')
        if not hmac.compare_digest(key.encode(), expected.encode()): raise HTTPException(401, 'Invalid key')

    def decode_base64_audio(raw: str, limit: int) -> bytes:
        cleaned = re.sub(r'^data:[^;,\s]*;base64,', '', raw.strip(), flags=re.IGNORECASE)
        cleaned = re.sub(r'[\r\n\t]+', '', cleaned).replace(' ', '+').replace('-', '+').replace('_', '/')
        if not cleaned:
            raise HTTPException(400, 'audio file or base64 is required')
        if len(cleaned) > (limit * 4 // 3) + 8:
            raise HTTPException(413, 'Audio too large')
        cleaned += '=' * (-len(cleaned) % 4)
        try:
            data = base64.b64decode(cleaned, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise HTTPException(400, 'Invalid base64 audio') from exc
        if not data:
            raise HTTPException(400, 'Empty audio')
        if len(data) > limit:
            raise HTTPException(413, 'Audio too large')
        return data

    @app.api_route('/api/external/send', methods=['GET', 'POST'])
    async def external_send(request: Request):
        params = dict(request.query_params)
        if request.method == 'POST':
            if 'json' in request.headers.get('content-type', ''):
                body = await request.json()
                if isinstance(body, dict): params.update({k: str(v) for k, v in body.items() if v is not None})
            else:
                params.update({k: v for k, v in (await request.form()).items() if isinstance(v, str)})
        require_external_key(params.get('key') or request.headers.get('x-api-key', ''))
        prompt = params.get('prompt', '').strip()
        if not prompt: raise HTTPException(400, 'prompt is required')
        sid = params.get('session_id', '').strip() or None
        if sid and not re.fullmatch(r'[A-Za-z0-9_.@-]{1,128}', sid):
            raise HTTPException(400, 'session_id must be 1-128 characters of A-Z, a-z, 0-9, _ . @ -')
        try: sid = agents.external_send(params.get('agent_id', ''), prompt, sid)
        except (KeyError, StopIteration): raise HTTPException(404, 'Unknown agent or session')
        return PlainTextResponse('Message Sent', headers={'X-Session-Id': sid})

    @app.api_route('/api/external/asr', methods=['GET', 'POST'])
    async def external_asr(request: Request):
        params = dict(request.query_params)
        ct = (request.headers.get('content-type') or '').lower()
        upload_file = None
        raw_body_mode = False
        if request.method == 'POST':
            if 'json' in ct:
                try:
                    body = await request.json()
                except ValueError as exc:
                    raise HTTPException(400, 'Invalid JSON body') from exc
                if isinstance(body, dict):
                    params.update({k: str(v) for k, v in body.items() if v is not None})
            elif 'multipart/form-data' in ct or 'application/x-www-form-urlencoded' in ct:
                form = await request.form()
                for k, v in form.multi_items():
                    if isinstance(v, str):
                        params[k] = v
                    elif hasattr(v, 'read'):
                        if upload_file is None or k in ('file', 'audio'):
                            upload_file = v
            else:
                raw_body_mode = True
        require_external_key(params.get('key') or request.headers.get('x-api-key', ''))
        asr_jobs = core.modules.get('asr')
        if not asr_jobs:
            raise HTTPException(503, 'Speech to text module is unavailable')
        tmp_root = paths.root / 'asr' / 'tmp'
        tmp_root.mkdir(parents=True, exist_ok=True)
        work_dir = Path(tempfile.mkdtemp(prefix='ext-', dir=tmp_root))
        try:
            fname = params.get('filename') or getattr(upload_file, 'filename', None) or ''
            ext = re.sub(r'[^a-z0-9]', '', Path(fname).suffix.lower())[:8] or 'bin'
            src = work_dir / f'input.{ext}'
            if upload_file is not None:
                total = 0
                with src.open('wb') as f:
                    while chunk := await upload_file.read(65536):
                        total += len(chunk)
                        if total > MAX_EXTERNAL_ASR:
                            raise HTTPException(413, 'Audio too large')
                        f.write(chunk)
                if not total:
                    raise HTTPException(400, 'Empty audio')
            elif params.get('base64', '').strip():
                src.write_bytes(decode_base64_audio(params['base64'], MAX_EXTERNAL_ASR))
            elif raw_body_mode:
                if ct.startswith('text/plain'):
                    buf = bytearray()
                    max_b64 = (MAX_EXTERNAL_ASR * 4 // 3) + 1024
                    async for chunk in request.stream():
                        buf.extend(chunk)
                        if len(buf) > max_b64:
                            raise HTTPException(413, 'Audio too large')
                    if not buf:
                        raise HTTPException(400, 'audio file or base64 is required')
                    try:
                        raw_text = buf.decode('utf-8', errors='strict')
                    except UnicodeDecodeError as exc:
                        raise HTTPException(400, 'Invalid base64 audio') from exc
                    src.write_bytes(decode_base64_audio(raw_text, MAX_EXTERNAL_ASR))
                else:
                    total = 0
                    with src.open('wb') as f:
                        async for chunk in request.stream():
                            total += len(chunk)
                            if total > MAX_EXTERNAL_ASR:
                                raise HTTPException(413, 'Audio too large')
                            f.write(chunk)
                    if not total:
                        raise HTTPException(400, 'audio file or base64 is required')
            else:
                raise HTTPException(400, 'audio file or base64 is required')
            try:
                text = await asr_jobs.transcribe_file(
                    src,
                    language=params.get('language') if 'language' in params else None,
                    prompt=params.get('prompt') if 'prompt' in params else None,
                )
            except Exception as exc:
                code = getattr(exc, 'code', None)
                if code == 'invalid_audio':
                    raise HTTPException(400, str(exc)) from exc
                if code == 'not_configured':
                    raise HTTPException(503, str(exc)) from exc
                raise HTTPException(502, str(exc)) from exc
            return PlainTextResponse(text)
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    @app.get('/api/me')
    async def me(_: None = Depends(require)):
        return {'authenticated': True}

    @app.get('/api/running')
    async def running(_: None = Depends(require)):
        rows = []
        for module in core.modules.values():
            provider = getattr(module, 'running', None)
            if callable(provider): rows.extend(provider())
        return sorted(rows, key=lambda row: row['updated_at'], reverse=True)

    @app.get('/api/mcp/global')
    async def global_mcp(_: None = Depends(require)):
        path = Path.home() / '.claude.json'
        try: data = json.loads(path.read_text())
        except (FileNotFoundError, json.JSONDecodeError): data = {}
        if not isinstance(data, dict): data = {}
        return {'path': str(path), 'servers': data.get('mcpServers') or {}}

    @app.get('/api/fs/dirs')
    async def fs_dirs(path: str = '', hidden: int = 0, _: None = Depends(require)):
        target = os.path.realpath(os.path.expanduser(path or '~'))
        if not os.path.isdir(target): raise HTTPException(404, 'Directory not found')

        def scan():
            out = []
            try:
                with os.scandir(target) as entries:
                    for e in entries:
                        if not hidden and e.name.startswith('.'): continue
                        try:
                            if not e.is_dir(): continue
                            git = os.path.exists(os.path.join(e.path, '.git'))
                        except OSError:
                            continue
                        out.append({'name': e.name, 'path': e.path, 'git': git})
            except PermissionError:
                raise HTTPException(403, 'Permission denied')
            return sorted(out, key=lambda d: d['name'].lower())

        recent = list(dict.fromkeys(
            s['cwd'] for s in sorted(store.sessions.values(), key=lambda x: x['updated_at'], reverse=True)
            if s.get('cwd') and os.path.isdir(s['cwd'])))[:8]
        return {'path': target, 'parent': os.path.dirname(target) if target != '/' else None,
                'home': os.path.expanduser('~'), 'dirs': await asyncio.to_thread(scan), 'recent': recent}

    @app.get('/api/status')
    async def status(_: None = Depends(require)):
        return agents.status_summary()

    @app.get('/api/meta')
    async def meta(_: None = Depends(require)):
        return {'models': agents.models_list(), 'efforts': EFFORTS, 'permission_modes': MODES, 'version': VERSION,
                'defaults': config.config.defaults.model_dump(), 'default_genui_widgets': GENUI_WIDGETS}

    @app.put('/api/models')
    async def models_put(request: Request, _: None = Depends(require)):
        body = await request.json()
        if not isinstance(body.get('custom_models'), list) or not all(isinstance(m, str) for m in body['custom_models']):
            raise HTTPException(422, 'custom_models must be a list of strings')
        try: config.update_form({'defaults': {'custom_models': body['custom_models']}})
        except ValueError as exc: raise HTTPException(422, str(exc)) from exc
        agents.changed_event()
        return {'custom_models': config.config.defaults.custom_models, 'models': agents.models_list()}

    @app.get('/api/config')
    async def form_get(_: None = Depends(require)):
        return config.form()

    @app.patch('/api/config')
    async def form_patch(request: Request, _: None = Depends(require)):
        try: config.update_form(await request.json())
        except ValueError as exc: raise HTTPException(422, str(exc)) from exc
        await config_changed()
        return config.form()

    def raw_config(file):
        if file not in raw_configs: raise HTTPException(400, 'Unknown config file')
        return raw_configs[file]

    def raw_view(file):
        obj = raw_config(file)
        return {'content': config.masked() if file == 'core' else obj.text if hasattr(obj, 'text') else tomlkit.dumps(obj.doc),
                'file': file, 'path': str(obj.path)}

    @app.get('/api/config/raw')
    async def raw_get(file: str = 'agents', _: None = Depends(require)):
        return raw_view(file)

    @app.put('/api/config/raw')
    async def raw_put(request: Request, file: str = 'agents', _: None = Depends(require)):
        obj = raw_config(file)
        try:
            body = await request.json()
            if not isinstance(body, dict) or not isinstance(body.get('content'), str):
                raise ValueError('content must be a string')
            obj.replace_raw(body['content'])
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc
        await obj.changed()
        return raw_view(file)

    @app.get('/api/settings/overview')
    async def settings_overview(_: None = Depends(require)):
        def counts(name):
            fn = core.modules.get('overview_' + name)
            return fn() if fn else {}

        return {
            'version': VERSION,
            'files': [{'file': name, 'path': str(obj.path),
                       'mtime': datetime.fromtimestamp(obj.path.stat().st_mtime, timezone.utc).isoformat()}
                      for name, obj in raw_configs.items()],
            'modules': {
                'agents': {'agents': len(config.config.agents), 'sessions': len(store.sessions)},
                'chat': counts('chat'),
                'workflow': counts('workflow'),
            },
        }

    @app.get('/api/memory')
    async def memory_list(_: None = Depends(require)):
        return await asyncio.to_thread(memory.listing_with_agents, agents, config, core.modules.get('automations'))

    @app.get('/api/memory/file')
    async def memory_get(path: str, _: None = Depends(require)):
        return memory.read(path)

    @app.put('/api/memory/file')
    async def memory_put(request: Request, _: None = Depends(require)):
        body = await request.json()
        return memory.write(body.get('path', ''), body.get('content', ''), bool(body.get('create')))

    @app.delete('/api/memory/file')
    async def memory_delete(path: str, _: None = Depends(require)):
        memory.delete(path)
        return {'ok': True}

    app.include_router(agents_router(core, agents))
    for module in (recall, builtin, channels, chat, groupchat, workflow, automations, asr, imagegen):
        module.mount(app, core)

    dist = Path(__file__).resolve().parents[1] / 'web' / 'dist'
    if dist.exists():
        assets = dist / 'assets'
        if assets.exists(): app.mount('/assets', CachedAssets(directory=assets), name='assets')

        @app.get('/{path:path}')
        async def spa(path: str):
            if path.startswith(('api/', 'ws/')): raise HTTPException(404)
            file = dist / path
            if not file.is_file(): file = dist / 'index.html'
            response = FileResponse(file)
            if path == 'sw.js': response.headers['Cache-Control'] = 'no-cache'
            elif path.startswith('assets/'): response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
            return response

    return app
