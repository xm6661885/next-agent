"""Session-scoped, in-process MCP tools."""
import asyncio
import json
from datetime import datetime

from claude_agent_sdk import create_sdk_mcp_server, tool
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from ..config import DEFAULT_WAKE_GUIDE


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Prompt(Input):
    prompt: str = Field(min_length=1)

    @field_validator('prompt')
    @classmethod
    def nonempty(cls, value):
        if not value.strip(): raise ValueError('prompt is required')
        return value


def epoch(value):
    return datetime.fromisoformat(value).timestamp()


def mcp_tool(name, description, schema, handler):
    async def call(arguments):
        try:
            result = await handler(schema.model_validate(arguments))
            return {'content': [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False)}]}
        except Exception as exc:
            message = exc.detail if isinstance(exc, HTTPException) else str(exc)
            return {'content': [{'type': 'text', 'text': json.dumps({'error': message})}], 'is_error': True}
    return tool(name, description, schema.model_json_schema())(call)


class Builtin:
    def __init__(self, core):
        from .collab import Collab
        self.core = core
        self.pending = set()
        self.collab = Collab(self)
        from .http import HttpMcp
        self.http = HttpMcp(self)
        core.prompts.append(self.prompt_for)

    @property
    def agents(self):
        return self.core.modules['agents']

    def categories_for(self, agent, session):
        switches = {**self.agents.settings(), **agent.builtin_mcp}
        if not switches.get('enabled', False): return ()
        channels = self.core.modules.get('channels')
        return tuple(name for name in ('history', 'collab', 'channels', 'wake') if switches.get(name, True)
                     and (name!='channels' or channels is not None and bool(channels.tool_channels(agent.id, session['id'])))
                     and (name!='wake' or 'automations' in self.core.modules))

    def categories_for_more(self, agent, session):
        """Effective built-in tool categories for a More Agents session.
        ACP (TCP/stdio) has the same four categories and global+per-agent overrides as Claude agents;
        Codex keeps the collaboration-only builtin_tools switch."""
        global_switches = self.agents.settings()
        if agent.kind not in ('acp', 'acp_stdio'):
            return ('collab',) if (global_switches.get('enabled') and global_switches.get('collab', True) and agent.builtin_tools) else ()
        switches = {**global_switches, **agent.builtin_mcp}
        if not switches.get('enabled', False): return ()
        channels = self.core.modules.get('channels')
        return tuple(name for name in ('history', 'collab', 'channels', 'wake') if switches.get(name, True)
                     and (name!='channels' or channels is not None and bool(channels.tool_channels(agent.id, session['id'], target_kind='more_agent')))
                     and (name!='wake' or 'automations' in self.core.modules))

    def prompt_for(self, module, aid, session):
        """core.prompts provider: the wake-up guidance for sessions that have the wake tools."""
        if module == 'agents':
            agent = next((a for a in self.agents.agents() if a.id==aid), None)
            if agent is None or 'wake' not in self.categories_for(agent, session): return ''
        elif module == 'more_agents':
            more = self.core.modules.get('more_agents')
            if more is None: return ''
            try: agent = more.agent(aid)
            except Exception: return ''
            if 'wake' not in self.categories_for_more(agent, session): return ''
        else:
            return ''
        return self.agents.settings().get('wake_guide') or DEFAULT_WAKE_GUIDE

    @staticmethod
    def allowed_tools(categories):
        names = {'history': ('history_list', 'history_search', 'history_read'),
                 'collab': ('agents_list', 'agent_message', 'agent_status', 'agent_stop', 'agent_sessions'),
                 'channels': ('channels_list', 'channel_send'),
                 'wake': ('wake_create', 'wake_edit', 'wake_list', 'wake_cancel')}
        return ['mcp__next__'+name for category in categories for name in names[category]]

    def _tools_for_categories(self, categories, caller):
        from .history_tools import history_tools
        from .channel_tools import channel_tools
        from .wake_tools import wake_tools
        factories = {'history': lambda c: history_tools(self, c),
                     'collab': self.collab.tools,
                     'channels': lambda c: channel_tools(self, c),
                     'wake': lambda c: wake_tools(self, c)}
        return [tool for category in categories for tool in factories[category](caller)]

    def servers_for(self, agent, session):
        categories = self.categories_for(agent, session)
        if not categories: return {}
        caller = dict(module='agents', agent_id=agent.id, session_id=session['id'])
        return {'next': create_sdk_mcp_server('next', tools=self._tools_for_categories(categories, caller))}

    def more_tools(self, caller, session):
        """Tools a More Agents session gets over HTTP."""
        more = self.core.modules.get('more_agents')
        if more is None: return []
        try: agent = more.agent(session['agent_id'])
        except Exception: return []
        categories = self.categories_for_more(agent, session)
        return self._tools_for_categories(categories, caller) if categories else []

    def public_url(self):
        """Base URL More Agents use to reach this server; [builtin_mcp] mcp_url, else loopback on the listen port
        (IPv6 loopback when the server listens on an IPv6 address, which may not accept IPv4)."""
        url = (self.agents.settings().get('mcp_url') or '').rstrip('/')
        server = self.core.claude()
        return url or (f'http://[::1]:{server.port}' if ':' in server.host else f'http://127.0.0.1:{server.port}')

    def agent(self, module, aid):
        if module == 'more_agents': return self.core.modules['more_agents'].agent(aid)
        agents = self.agents.agents()
        agent = next((a for a in agents if a.id==aid), None)
        if agent is None: raise ValueError('Target agent not found')
        return agent

    def sessions(self, module):
        if module=='agents': return self.agents.sessions()
        more_agents = self.core.modules.get('more_agents')
        return more_agents.sessions() if more_agents else []

    def target(self, module, aid, sid=None):
        self.agent(module, aid)
        if sid and sid!='new':
            session = self.core.bridge.view(module, sid)
            if session['agent_id']!=aid: raise ValueError('Session belongs to another agent')

    def background(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)
        return task

    async def start(self, module, aid, prompt, *, session_id=None, title='', origin, parent=None, model='', effort='', cwd=None):
        self.target(module, aid, session_id)
        if module == 'agents':
            if cwd is not None: raise ValueError('cwd is only valid for More Agents')
            sid = self.core.bridge.start_claude(aid, prompt, overrides={'model': model, 'effort': effort},
                                                session_id=session_id, title=title, origin=origin, parent=parent)
            return sid, self.background(self.core.bridge.wait_claude(sid))
        if session_id is None and not cwd: raise ValueError('cwd is required for a new More Agents session')
        sid = self.core.bridge.start_more(aid, prompt, cwd=cwd, session_id=session_id, title=title, origin=origin,
                                          parent=parent, model=model, effort=effort)
        return sid, self.background(self.core.bridge.wait_more(sid))

    async def send(self, module, sid, prompt, interrupt=False):
        if module == 'agents':
            await self.core.bridge.send(module, sid, prompt)
            return self.background(self.core.bridge.wait_claude(sid))
        await self.core.bridge.send('more_agents', sid, prompt, interrupt=interrupt)
        return self.background(self.core.bridge.wait_more(sid))

    async def close(self):
        tasks = list(self.pending)
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def mount(app, core):
    from .routes import router
    module = Builtin(core)
    core.modules['builtin'] = module
    app.include_router(router(core, module))
    from .http import PATH
    from starlette.routing import Route
    app.router.routes.append(Route(PATH, endpoint=module.http, methods=['GET', 'POST', 'DELETE']))
    core.on_startup(module.http.start)
    core.on_shutdown(module.http.stop)
    core.on_shutdown(module.close)
