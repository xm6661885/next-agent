"""ACP TCP/stdio lifecycle and protocol mapping."""
import asyncio
from pathlib import Path
from fastapi import HTTPException
from .client import AcpConnection, AcpError
from .encode import prompt
from .items import AcpItems
from ..adapter_kind import AdapterKindBase
from ..base import TurnError


def acp_usage(tokens):
    return dict(
        input=tokens.get('inputTokens', 0),
        cached_input=tokens.get('cachedReadTokens', 0),
        output=tokens.get('outputTokens', 0),
        reasoning=tokens.get('thoughtTokens', 0),
    )


def _flatten_option_values(opt):
    """Extract valid option values from either flat options or grouped select options."""
    vals = []
    for entry in (opt.get('options') or []):
        if isinstance(entry, dict) and 'options' in entry and isinstance(entry['options'], list):
            for sub in entry['options']:
                if isinstance(sub, dict) and 'value' in sub: vals.append(sub['value'])
        elif isinstance(entry, dict) and 'value' in entry:
            vals.append(entry['value'])
    return vals


def _normalize_config_options(raw_list):
    """Flatten grouped select options while preserving group name on each option for UI display."""
    out = []
    for opt in (raw_list or []):
        if not isinstance(opt, dict): continue
        if opt.get('type') == 'boolean':
            out.append(dict(opt))
            continue
        flat = []
        for entry in (opt.get('options') or []):
            if isinstance(entry, dict) and isinstance(entry.get('options'), list):
                group_name = entry.get('name') or entry.get('group') or ''
                for sub in entry['options']:
                    if isinstance(sub, dict):
                        flat.append({**sub, **({'group': group_name} if group_name else {})})
            elif isinstance(entry, dict):
                flat.append(entry)
        out.append({**opt, 'options': flat})
    return out


class AcpAdapter:
    def __init__(self, runtime):
        self.runtime = runtime
        self.client = None
        self.closed = None
        self.replaying = False
        self.mapper = AcpItems(runtime.items)

    @property
    def connected(self):
        return bool(self.client and not self.client.closed.done())

    @property
    def local_cwd(self):
        return bool(self.runtime.kind_obj.capabilities.get('local_cwd'))

    def _session_caps(self):
        caps = self.client.capabilities if self.client else {}
        return caps.get('sessionCapabilities') or caps.get('session_capabilities') or {}

    def _can_resume(self):
        return 'resume' in self._session_caps()

    def _can_load(self):
        caps = self.client.capabilities if self.client else {}
        return bool(caps.get('loadSession') or caps.get('load_session') or 'load' in self._session_caps())

    def _can_close(self):
        return 'close' in self._session_caps()

    def _sync_mode(self, mode_id):
        r = self.runtime
        values = {'modes': {**(r.session.get('modes') or {'availableModes': []}), 'currentModeId': mode_id}}
        opts = r.session.get('config_options') or []
        if any(o.get('category') == 'mode' and o.get('currentValue') != mode_id for o in opts):
            values['config_options'] = [{**o, 'currentValue': mode_id} if o.get('category') == 'mode' else o for o in opts]
        r.session_changed(**values)

    def options(self, result):
        values = {}
        if 'modes' in result:
            values['modes'] = result['modes']
        if 'configOptions' in result:
            values['config_options'] = _normalize_config_options(result['configOptions'])
        if 'config_options' in values:
            mode_opt = next((o for o in values['config_options'] if o.get('category') == 'mode'), None)
            modes = values.get('modes') or self.runtime.session.get('modes')
            if mode_opt and modes and mode_opt.get('currentValue') and modes.get('currentModeId') != mode_opt['currentValue']:
                values['modes'] = {**modes, 'currentModeId': mode_opt['currentValue']}
        if values:
            self.runtime.session_changed(**values)
            cache = {}
            if 'configOptions' in result: cache['config_options'] = values['config_options']
            if 'modes' in result: cache['modes'] = values['modes']
            if cache: self.runtime.manager.store.save_options(self.runtime.session['agent_id'], **cache)

    async def _open_transport(self, agent, cwd):
        if agent.kind == 'acp':
            await self.client.open(agent.host, agent.port, agent.token)
        else:
            cmd, args = self.runtime.kind_obj.launch_spec(agent)
            await self.client.open_stdio(cmd, args, agent.env, cwd=cwd)

    def _session_extra_params(self, agent):
        params = {}
        scaps = self._session_caps()
        add_dirs = [str(Path(d).expanduser()) for d in (getattr(agent, 'add_dirs', None) or []) if d]
        if add_dirs and 'additionalDirectories' in scaps:
            params['additionalDirectories'] = add_dirs
        return params

    async def connect(self):
        r = self.runtime
        agent = r.manager.agent(r.session['agent_id'])
        prev_options = {o['id']: o['currentValue'] for o in (r.session.get('config_options') or []) if o.get('id') and o.get('currentValue') is not None}
        prev_mode = (r.session.get('modes') or {}).get('currentModeId')
        self.client = AcpConnection(self.permission, self.notification)
        self.closed = self.client.closed
        await self._open_transport(agent, r.session['cwd'])
        await self.client.initialize(r.manager.core.version)
        r.kind_obj.info[agent.id] = self.client.info
        r.manager.changed_event()
        loaded = False
        servers = self.mcp_servers()
        extra = self._session_extra_params(agent)
        if r.session.get('remote_id'):
            if self._can_resume():
                try:
                    result = await self.client.request('session/resume', {
                        'sessionId': r.session['remote_id'], 'cwd': r.session['cwd'], 'mcpServers': servers, **extra,
                    })
                    loaded = True
                except AcpError:
                    loaded = False
            if not loaded and self._can_load():
                self.replaying = True
                try:
                    result = await self.client.request('session/load', {
                        'sessionId': r.session['remote_id'], 'cwd': r.session['cwd'], 'mcpServers': servers, **extra,
                    })
                    loaded = True
                except AcpError:
                    r.items.notice('warn', 'Remote session was gone; started a new one (earlier context is not available to the agent)')
                finally:
                    self.replaying = False
            elif not loaded and self._can_resume():
                r.items.notice('warn', 'Remote session was gone; started a new one (earlier context is not available to the agent)')
        if not loaded:
            result = await self.client.request('session/new', {'cwd': r.session['cwd'], 'mcpServers': servers, **extra})
            if not isinstance(result.get('sessionId'), str): raise ValueError('Invalid remote session id')
            r.injected_prompt = ''
            r.session_changed(remote_id=result['sessionId'], modes=None, config_options=[], commands=[])
        elif r.session.get('turns', 0) > 0 and not r.injected_prompt:
            r.injected_prompt = r.system_prompt()
        self.options(result)
        if not loaded:
            for key, value in agent.config_defaults.items():
                try: await self.set_option(key, value)
                except AcpError as exc: r.items.notice('warn', f'Default setting "{key}" failed: {exc}')
            if agent.mode_default:
                modes = r.session.get('modes') or {}
                if modes.get('currentModeId') != agent.mode_default:
                    try: await self.set_mode(agent.mode_default)
                    except AcpError as exc: r.items.notice('warn', f'Default mode "{agent.mode_default}" failed: {exc}')
        else:
            current_opts = {o['id']: o for o in (r.session.get('config_options') or [])}
            for key, value in prev_options.items():
                opt = current_opts.get(key)
                if not opt or opt.get('currentValue') == value: continue
                if opt.get('type') == 'boolean' or value in _flatten_option_values(opt):
                    try: await self.set_option(key, value)
                    except AcpError: pass
            modes = r.session.get('modes')
            if prev_mode and modes and modes.get('currentModeId') != prev_mode and any(m.get('id') == prev_mode for m in (modes.get('availableModes') or [])):
                try: await self.set_mode(prev_mode)
                except AcpError: pass

    @staticmethod
    def _kv_list(value):
        if isinstance(value, dict): return [{'name': str(k), 'value': str(v)} for k, v in value.items()]
        if isinstance(value, list):
            return [{'name': str(item['name']), 'value': str(item['value'])} for item in value
                    if isinstance(item, dict) and 'name' in item and 'value' in item]
        return []

    def mcp_servers(self):
        """Custom agent MCP servers plus the built-in HTTP MCP server, encoded for ACP session/new and session/load."""
        r = self.runtime
        agent = r.manager.agent(r.session['agent_id'])
        mcp_caps = self.client.capabilities.get('mcpCapabilities') or self.client.capabilities.get('mcp_capabilities') or {}
        servers = []
        for name, spec in (getattr(agent, 'mcp_servers', None) or {}).items():
            transport = spec.get('type') or ('http' if spec.get('url') and not spec.get('command') else 'stdio')
            if transport == 'http':
                if not mcp_caps.get('http'):
                    r.items.notice('warn', f'This agent does not support HTTP MCP servers; skipping "{name}"')
                    continue
                servers.append({'type': 'http', 'name': name, 'url': spec['url'], 'headers': self._kv_list(spec.get('headers'))})
            elif transport == 'sse':
                if not mcp_caps.get('sse'):
                    r.items.notice('warn', f'This agent does not support SSE MCP servers; skipping "{name}"')
                    continue
                servers.append({'type': 'sse', 'name': name, 'url': spec['url'], 'headers': self._kv_list(spec.get('headers'))})
            else:
                servers.append({'name': name, 'command': spec['command'],
                                'args': [str(a) for a in (spec.get('args') or [])], 'env': self._kv_list(spec.get('env'))})
        builtin = r.manager.core.modules.get('builtin') if r.manager.core else None
        config = builtin.http.config_for(r.session) if builtin else None
        if config:
            if not mcp_caps.get('http'):
                r.items.notice('warn', 'This agent does not support HTTP MCP servers; built-in tools are unavailable')
            else:
                servers = [s for s in servers if s['name'] != config['name']]
                servers.append({'type': 'http', 'name': config['name'], 'url': config['url'],
                                'headers': [{'name': 'Authorization', 'value': 'Bearer ' + config['token']}]})
        return servers

    async def run_turn(self, text, attachments):
        r = self.runtime
        blocks = prompt(text, attachments, self.client.capabilities.get('promptCapabilities') or {}, local_cwd=self.local_cwd)
        native = await self.client.begin_request('session/prompt', {'sessionId': r.session['remote_id'], 'prompt': blocks})

        async def result():
            try: response = await native
            except AcpError as exc: raise TurnError(str(exc)) from exc
            reason = response['stopReason']
            if reason not in ('end_turn', 'max_tokens', 'max_turn_requests', 'refusal', 'cancelled'):
                raise ValueError('Invalid prompt stop reason')
            out = {'reason': reason}
            if isinstance(response.get('usage'), dict): out['usage'] = acp_usage(response['usage'])
            return out

        return asyncio.create_task(result())

    async def interrupt(self):
        await self.client.notify('session/cancel', {'sessionId': self.runtime.session['remote_id']})

    async def set_option(self, id, value):
        params = {'sessionId': self.runtime.session['remote_id'], 'configId': id, 'value': value}
        if isinstance(value, bool):
            params['type'] = 'boolean'
        self.options(await self.client.request('session/set_config_option', params))

    async def set_mode(self, id):
        await self.client.request('session/set_mode', {'sessionId': self.runtime.session['remote_id'], 'modeId': id})
        self._sync_mode(id)

    async def permission(self, method, params):
        r = self.runtime
        if method != 'session/request_permission': raise AcpError(-32601, 'Method not found')
        if params.get('sessionId') != r.session['remote_id']: raise AcpError(-32602, 'Unknown session')
        if self.replaying or r.state == 'interrupting': return {'outcome': {'outcome': 'cancelled'}}
        if not isinstance(params.get('toolCall'), dict) or not isinstance(params.get('options'), list):
            raise AcpError(-32602, 'Invalid permission request')
        tool = dict(params['toolCall'])
        tool['tool_kind'] = tool.pop('kind', 'other')
        if tool['tool_kind'] not in {'read', 'edit', 'delete', 'move', 'search', 'execute', 'think', 'fetch', 'mcp', 'other'}:
            tool['tool_kind'] = 'other'
        tool.setdefault('title', '')
        options = [dict(option_id=o['optionId'], name=o['name'], kind=o['kind']) for o in params['options']]
        if any(not all(isinstance(v, str) for v in o.values()) for o in options):
            raise AcpError(-32602, 'Invalid permission options')
        option = await r.ask_permission(tool, options)
        return {'outcome': {'outcome': 'selected', 'optionId': option} if option is not None else {'outcome': 'cancelled'}}

    def notification(self, method, params):
        r = self.runtime
        if method != 'session/update' or self.replaying or params.get('sessionId') != r.session['remote_id']: return
        update = params['update']
        self.mapper.consume(update)
        kind = update.get('sessionUpdate')
        if kind == 'available_commands_update': r.session_changed(commands=update['availableCommands'])
        elif kind == 'current_mode_update': self._sync_mode(update['currentModeId'])
        elif kind == 'config_option_update': self.options({'configOptions': update['configOptions']})
        elif kind == 'session_info_update' and 'title' in update: r.session_changed(title=update['title'])
        elif kind == 'usage_update' and isinstance(update.get('used'), int) and isinstance(update.get('size'), int):
            ctx = {'used': update['used'], 'max': update['size']}
            if isinstance(update.get('cost'), dict):
                ctx['cost'] = update['cost']
            r.session_changed(context=ctx)

    async def disconnect(self):
        client = self.client
        self.client = None
        self.closed = None
        if client:
            if not client.closed.done() and self._can_close_client(client) and self.runtime.session.get('remote_id'):
                try:
                    await asyncio.wait_for(client.request('session/close', {'sessionId': self.runtime.session['remote_id']}), 2)
                except Exception:
                    pass
            await client.close()

    @staticmethod
    def _can_close_client(client):
        scaps = client.capabilities.get('sessionCapabilities') or client.capabilities.get('session_capabilities') or {}
        return 'close' in scaps


class AcpKindBase(AdapterKindBase):
    def adapter(self, runtime):
        return AcpAdapter(runtime)

    def options(self, agent):
        return self.manager.store.load_options(agent.id)

    def launch_spec(self, agent):
        return agent.command, list(agent.args)

    async def _probe_connection(self, agent):
        raise NotImplementedError

    async def test(self, agent):
        connection = AcpConnection()
        try:
            cwd, timeout = await self._probe_connection(connection, agent)
            async with asyncio.timeout(timeout):
                await connection.initialize(self.manager.core.version if self.manager.core else '')
                self.info[agent.id] = connection.info
                self.manager.changed_event()
                result = await connection.request('session/new', {'cwd': cwd, 'mcpServers': []})
                config_opts = _normalize_config_options(result.get('configOptions', []))
                saved = self.manager.store.save_options(agent.id, config_options=config_opts, modes=result.get('modes'))
                scaps = connection.capabilities.get('sessionCapabilities') or connection.capabilities.get('session_capabilities') or {}
                if 'close' in scaps and isinstance(result.get('sessionId'), str):
                    try: await asyncio.wait_for(connection.request('session/close', {'sessionId': result['sessionId']}), 2)
                    except Exception: pass
                return dict(ok=True, info=connection.info, config_options=saved['config_options'],
                            modes=saved['modes'], updated_at=saved['updated_at'],
                            auth_methods=connection.auth_methods)
        except Exception as exc:
            return dict(ok=False, info=connection.info, config_options=[], modes=None,
                        error=str(exc) or 'Connection test timed out')
        finally:
            await connection.close()

    async def importable(self, agent):
        connection = AcpConnection()
        try:
            cwd, timeout = await self._probe_connection(connection, agent)
            async with asyncio.timeout(timeout):
                await connection.initialize(self.manager.core.version if self.manager.core else '')
                scaps = connection.capabilities.get('sessionCapabilities') or connection.capabilities.get('session_capabilities') or {}
                if 'list' not in scaps:
                    raise HTTPException(400, 'This agent does not support listing sessions')
                existing = {s.get('remote_id') for s in self.manager.store.sessions.values()
                            if s.get('agent_id') == agent.id and s.get('remote_id')}
                rows, cursor = [], None
                while True:
                    params = {'cwd': cwd, **({'cursor': cursor} if cursor else {})}
                    res = await connection.request('session/list', params)
                    for s in res.get('sessions') or []:
                        sid = s.get('sessionId')
                        if not sid or sid in existing: continue
                        rows.append({
                            'id': sid,
                            'sdk_session_id': sid,
                            'summary': s.get('title') or '',
                            'first_prompt': s.get('cwd') or '',
                            'last_modified': s.get('updatedAt') or '',
                            'cwd': s.get('cwd') or cwd,
                        })
                    cursor = res.get('nextCursor')
                    if not cursor or len(rows) >= 200: break
                return rows
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(502, str(exc) or 'Failed to list remote sessions') from exc
        finally:
            await connection.close()

    async def import_sessions(self, agent, ids):
        available = {s['id']: s for s in await self.importable(agent)}
        output = []
        for remote_id in ids:
            if remote_id not in available: raise HTTPException(404, f'Session {remote_id} not found')
            source = available[remote_id]
            title = (source.get('summary') or '')[:60]
            cwd = source.get('cwd') or (str(Path(agent.cwd).expanduser().resolve()) if self.capabilities.get('local_cwd') else agent.cwd)
            session = self.manager.store.create_session(agent.id, self.kind, title, cwd=cwd, remote_id=remote_id, imported=True)
            self.manager.session_state(session['id'])
            output.append(self.session_view(session['id']))
        return output


class AcpKind(AcpKindBase):
    kind = 'acp'
    name = 'ACP (TCP)'
    description = 'Remote ACP endpoint over TCP'
    capabilities = dict(
        images=True, steer=False, modes=True, local_cwd=False, keepalive=True,
        edit=False, rewind=False, fork=False, btw=False, compact=False,
        importable=False, claude_md=False, agents_md=False, test=True, options=True, models_api=False,
        artifacts=False, genui=False,
    )

    async def _probe_connection(self, connection, agent):
        await connection.open(agent.host, agent.port, agent.token)
        return agent.cwd, 10


class AcpStdioKind(AcpKindBase):
    kind = 'acp_stdio'
    name = 'ACP (stdio)'
    description = 'Local ACP agent over stdio subprocess'
    capabilities = dict(
        images=True, steer=False, modes=True, local_cwd=True, keepalive=False,
        edit=False, rewind=False, fork=False, btw=False, compact=False,
        importable=True, claude_md=False, agents_md=False, test=True, options=True, models_api=False,
        artifacts=False, genui=False,
    )

    async def _probe_connection(self, connection, agent):
        cwd = str(Path(agent.cwd).expanduser().resolve())
        if not Path(cwd).is_dir(): raise ValueError('cwd must be an existing directory')
        cmd, args = self.launch_spec(agent)
        await connection.open_stdio(cmd, args, agent.env, cwd=cwd)
        return cwd, 30
