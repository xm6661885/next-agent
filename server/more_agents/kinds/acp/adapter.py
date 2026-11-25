"""ACP TCP/stdio lifecycle and protocol mapping, independent of the session queue."""
import asyncio
from pathlib import Path
from .client import AcpConnection, AcpError
from .encode import prompt
from .items import AcpItems
from ..base import TurnError


def acp_usage(tokens):
    return dict(input=tokens.get('inputTokens', 0), cached_input=tokens.get('cachedReadTokens', 0),
                output=tokens.get('outputTokens', 0), reasoning=tokens.get('thoughtTokens', 0))


class AcpAdapter:
    def __init__(self, runtime):
        self.runtime = runtime
        self.client = None
        self.closed = None
        self.replaying = False
        self.mapper = AcpItems(runtime.items)

    @property
    def connected(self): return bool(self.client and not self.client.closed.done())

    def _sync_mode(self, mode_id):
        r = self.runtime
        values = {'modes': {**(r.session['modes'] or {'availableModes': []}), 'currentModeId': mode_id}}
        opts = r.session.get('config_options') or []
        if any(o.get('category') == 'mode' and o.get('currentValue') != mode_id for o in opts):
            values['config_options'] = [{**o, 'currentValue': mode_id} if o.get('category') == 'mode' else o for o in opts]
        r.session_changed(**values)

    def options(self, result):
        values = {target: result[source] for source, target in (('modes', 'modes'), ('configOptions', 'config_options')) if source in result}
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

    async def connect(self):
        r = self.runtime
        agent = r.manager.agent(r.session['agent_id'])
        prev_options = {o['id']: o['currentValue'] for o in (r.session.get('config_options') or []) if o.get('id') and o.get('currentValue')}
        prev_mode = (r.session.get('modes') or {}).get('currentModeId')
        self.client = AcpConnection(self.permission, self.notification)
        self.closed = self.client.closed
        if agent.kind == 'acp':
            await self.client.open(agent.host, agent.port, agent.token)
        else:
            await self.client.open_stdio(agent.command, agent.args, agent.env, cwd=r.session['cwd'])
        await self.client.initialize(r.manager.core.version)
        r.manager.info[agent.id] = self.client.info
        r.manager.changed_event()
        loaded = False
        servers = self.mcp_servers()
        if r.session['remote_id'] and self.client.capabilities.get('loadSession'):
            self.replaying = True
            try:
                result = await self.client.request('session/load', {'sessionId': r.session['remote_id'], 'cwd': r.session['cwd'], 'mcpServers': servers})
                loaded = True
            except AcpError:
                r.items.notice('warn', 'Remote session was gone; started a new one (earlier context is not available to the agent)')
            finally: self.replaying = False
        if not loaded:
            result = await self.client.request('session/new', {'cwd': r.session['cwd'], 'mcpServers': servers})
            if not isinstance(result['sessionId'], str): raise ValueError('Invalid remote session id')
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
                if opt and opt.get('currentValue') != value and any(v.get('value') == value for v in (opt.get('options') or [])):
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
        mcp_caps = self.client.capabilities.get('mcpCapabilities') or {}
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
        builtin = r.manager.core.modules.get('builtin')
        config = builtin.http.config_for(r.session) if builtin else None
        if config:
            if not mcp_caps.get('http'):
                r.items.notice('warn', 'This agent does not support HTTP MCP servers; built-in tools are unavailable')
            else:
                servers = [s for s in servers if s['name'] != config['name']]
                servers.append({'type': 'http', 'name': config['name'], 'url': config['url'],
                                'headers': [{'name': 'Authorization', 'value': 'Bearer '+config['token']}]})
        return servers

    async def run_turn(self, text, attachments):
        r = self.runtime
        native = await self.client.begin_request('session/prompt', {'sessionId': r.session['remote_id'],
            'prompt': prompt(text, attachments, self.client.capabilities.get('promptCapabilities', {}))})
        async def result():
            try: response = await native
            except AcpError as exc: raise TurnError(str(exc)) from exc
            reason = response['stopReason']
            if reason not in ('end_turn', 'max_tokens', 'max_turn_requests', 'refusal', 'cancelled'): raise ValueError('Invalid prompt stop reason')
            out = {'reason': reason}
            if isinstance(response.get('usage'), dict): out['usage'] = acp_usage(response['usage'])
            return out
        return asyncio.create_task(result())

    async def interrupt(self):
        await self.client.notify('session/cancel', {'sessionId': self.runtime.session['remote_id']})

    async def set_option(self, id, value):
        self.options(await self.client.request('session/set_config_option', {'sessionId': self.runtime.session['remote_id'], 'configId': id, 'value': value}))

    async def set_mode(self, id):
        await self.client.request('session/set_mode', {'sessionId': self.runtime.session['remote_id'], 'modeId': id})
        self._sync_mode(id)

    async def permission(self, method, params):
        r = self.runtime
        if method != 'session/request_permission': raise AcpError(-32601, 'Method not found')
        if params.get('sessionId') != r.session['remote_id']: raise AcpError(-32602, 'Unknown session')
        if self.replaying or r.state == 'interrupting': return {'outcome': {'outcome': 'cancelled'}}
        if not isinstance(params.get('toolCall'), dict) or not isinstance(params.get('options'), list): raise AcpError(-32602, 'Invalid permission request')
        tool = dict(params['toolCall'])
        tool['tool_kind'] = tool.pop('kind', 'other')
        if tool['tool_kind'] not in {'read','edit','delete','move','search','execute','think','fetch','mcp','other'}: tool['tool_kind'] = 'other'
        tool.setdefault('title', '')
        options = [dict(option_id=o['optionId'], name=o['name'], kind=o['kind']) for o in params['options']]
        if any(not all(isinstance(v, str) for v in o.values()) for o in options): raise AcpError(-32602, 'Invalid permission options')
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
            r.session_changed(context={'used': update['used'], 'max': update['size']})

    async def disconnect(self):
        if self.client: await self.client.close()
        self.client = None
        self.closed = None


class AcpKind:
    capabilities = dict(images=True, steer=False, modes=True, local_cwd=False, keepalive=True)
    def __init__(self, manager): self.manager = manager
    def adapter(self, runtime): return AcpAdapter(runtime)
    async def models(self, agent): return []
    def options(self, agent): return self.manager.store.load_options(agent.id)
    async def refresh_options(self, agent): return await self.test(agent)
    async def shutdown(self): pass
    async def test(self, agent):
        connection = AcpConnection()
        try:
            async with asyncio.timeout(10):
                await connection.open(agent.host, agent.port, agent.token)
                await connection.initialize(self.manager.core.version)
                self.manager.info[agent.id] = connection.info
                self.manager.changed_event()
                result = await connection.request('session/new', {'cwd': agent.cwd, 'mcpServers': []})
                saved = self.manager.store.save_options(agent.id, config_options=result.get('configOptions', []), modes=result.get('modes'))
                return dict(ok=True, info=connection.info, config_options=saved['config_options'], modes=saved['modes'], updated_at=saved['updated_at'])
        except Exception as exc: return dict(ok=False, info=connection.info, config_options=[], modes=None, error=str(exc) or 'Connection test timed out')
        finally: await connection.close()


class AcpStdioKind:
    capabilities = dict(images=True, steer=False, modes=True, local_cwd=True, keepalive=False)
    def __init__(self, manager): self.manager = manager
    def adapter(self, runtime): return AcpAdapter(runtime)
    async def models(self, agent): return []
    def options(self, agent): return self.manager.store.load_options(agent.id)
    async def refresh_options(self, agent): return await self.test(agent)
    async def shutdown(self): pass
    async def test(self, agent):
        connection = AcpConnection()
        try:
            cwd = str(Path(agent.cwd).expanduser().resolve())
            if not Path(cwd).is_dir(): raise ValueError('cwd must be an existing directory')
            async with asyncio.timeout(30):
                await connection.open_stdio(agent.command, agent.args, agent.env, cwd=cwd)
                await connection.initialize(self.manager.core.version)
                self.manager.info[agent.id] = connection.info
                self.manager.changed_event()
                result = await connection.request('session/new', {'cwd': cwd, 'mcpServers': []})
                saved = self.manager.store.save_options(agent.id, config_options=result.get('configOptions', []), modes=result.get('modes'))
                return dict(ok=True, info=connection.info, config_options=saved['config_options'], modes=saved['modes'], updated_at=saved['updated_at'])
        except Exception as exc: return dict(ok=False, info=connection.info, config_options=[], modes=None, error=str(exc) or 'Connection test timed out')
        finally: await connection.close()
