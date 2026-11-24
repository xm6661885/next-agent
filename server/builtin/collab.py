"""Agent-to-agent messaging: any session with the collab tools can message reachable agents."""
import asyncio
import json
from typing import Literal
from pydantic import Field, field_validator
from ..paths import atomic_write
from . import Input, epoch, mcp_tool

Module = Literal['agents', 'more_agents']
LINK_LIMIT = 200   # remembered reply partners per session


class Message(Input):
    module: Module
    agent_id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    session_id: str = Field(default='', description='Existing session to message; empty starts a new session')
    title: str = ''
    wait: bool = False
    model: str = ''
    effort: str = ''
    cwd: str = ''

    @field_validator('text')
    @classmethod
    def nonempty(cls, value):
        if not value.strip(): raise ValueError('text is required')
        return value


class SessionRef(Input):
    module: Module
    session_id: str = Field(min_length=1)


class Empty(Input):
    pass


def last_text(items):
    return next((i['text'][:4000] for i in reversed(items) if i['kind']=='text' and not i.get('parent_tool_use_id')), '')


def outcome(result):
    return dict(text=result.get('text', ''), stop_reason=result.get('stop_reason', 'completed'),
                is_error=bool(result.get('is_error')), error=result.get('error'))


class Collab:
    def __init__(self, builtin):
        self.builtin = builtin
        self.waits = {}       # caller session id -> session it is waiting on
        self.path = builtin.core.paths.root / 'builtin' / 'links.json'
        try: self.links = json.loads(self.path.read_text())   # session id -> sessions allowed to message it
        except (OSError, ValueError): self.links = {}

    @property
    def bridge(self): return self.builtin.core.bridge

    def link(self, sid, other):
        """Let `other` message `sid` later (a reply path)."""
        row = self.links.setdefault(sid, [])
        if other in row: return
        row.append(other)
        del row[:-LINK_LIMIT]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, json.dumps(self.links))

    def agents_list(self, caller):
        more_agents = self.builtin.core.modules.get('more_agents')
        own = (caller['module'], caller['agent_id'])
        rows = [dict(module='agents', agent_id=a.id, name=a.name, description=a.description, kind='claude', needs_cwd=False)
                for a in self.builtin.agents.agents() if a.reachable and ('agents', a.id)!=own]
        for a in more_agents.agents() if more_agents else []:
            if not a['reachable'] or ('more_agents', a['id'])==own: continue
            row = dict(module='more_agents', agent_id=a['id'], name=a['name'], description=a['description'], kind=a['kind'], needs_cwd=True)
            models = more_agents.cached_models(a['id'])
            if a['kind']=='codex' and models:
                row['models'] = [dict(id=m['model'], name=m['displayName'], efforts=[e['reasoningEffort'] for e in m['supportedReasoningEfforts']], default_effort=m['defaultReasoningEffort']) for m in models]
            rows.append(row)
        return rows

    def name_of(self, module, aid):
        try: agent = self.builtin.agent(module, aid)
        except Exception: return aid
        return agent.name if hasattr(agent, 'name') else agent.get('name', aid)

    def allowed(self, caller, module, sid):
        """The session view if the caller started it or it messaged the caller before, else an error."""
        try: session = self.bridge.view(module, sid)
        except Exception: raise ValueError('Session not found')
        parent = session.get('parent') or {}
        if parent.get('session_id')==caller['session_id'] or caller['session_id'] in self.links.get(sid, []): return session
        raise ValueError('You can only message sessions you started or that messaged you')

    def view(self, module, session):
        return dict(module=module, agent_id=session['agent_id'], session_id=session['id'], title=session['title'],
                    state=session['state'], created_at=epoch(session['created_at']))

    def header(self, caller, interrupting):
        session = self.bridge.view(caller['module'], caller['session_id'])
        name = self.name_of(caller['module'], caller['agent_id'])
        head = (f"[system] Message from agent {name} (module {caller['module']}, agent_id {caller['agent_id']}), "
                f"session \"{session.get('title') or 'New conversation'}\" (session_id {caller['session_id']}). "
                f"To reply, call agent_message with module={caller['module']}, agent_id={caller['agent_id']}, "
                f"session_id={caller['session_id']}.\n")
        if interrupting: head += '[system] Your previous turn was interrupted to deliver this message; continue from where you stopped if it still matters.\n'
        return head

    async def message(self, caller, a):
        if a.session_id==caller['session_id']: raise ValueError('Cannot message your own session')
        if not any((r['module'], r['agent_id'])==(a.module, a.agent_id) for r in self.agents_list(caller)):
            raise ValueError('Agent is not reachable')
        if a.module=='agents' and a.cwd: raise ValueError('cwd is only valid for More Agents')
        if a.session_id:
            session = self.allowed(caller, a.module, a.session_id)
            if session['agent_id']!=a.agent_id: raise ValueError('Session belongs to another agent')
        elif a.module=='more_agents' and not a.cwd: raise ValueError('cwd is required for a new More Agents session')
        if a.wait and a.session_id and self.cycle(caller['session_id'], a.session_id):
            raise ValueError('That session is (indirectly) waiting on you; send with wait=false and let it reply')
        running = bool(a.session_id) and self.bridge.view(a.module, a.session_id)['state'] in ('running', 'interrupting')
        steer = a.module=='agents' or self.builtin.core.modules['more_agents'].can_steer(a.agent_id)
        text = self.header(caller, running and not steer)+a.text
        if a.session_id:
            sid = a.session_id
            future = await self.builtin.send(a.module, sid, text, interrupt=running and not steer)
            delivered = ('steered' if steer else 'interrupted') if running else 'started'
        else:
            parent = dict(module=caller['module'], session_id=caller['session_id'])
            sid, future = await self.builtin.start(a.module, a.agent_id, text, title=a.title or a.text[:60], origin='agent',
                                                   parent=parent, model=a.model, effort=a.effort, cwd=a.cwd or None)
            delivered = 'started'
        self.link(caller['session_id'], sid)
        self.link(sid, caller['session_id'])
        row = dict(self.view(a.module, self.bridge.view(a.module, sid)), delivered=delivered)
        if not a.wait: return row
        self.waits[caller['session_id']] = sid
        try: result = await asyncio.shield(future)
        except Exception as exc: result = dict(text='', is_error=True, error=str(exc))
        finally: self.waits.pop(caller['session_id'], None)
        return dict(self.view(a.module, self.bridge.view(a.module, sid)), delivered=delivered, result=outcome(result))

    def cycle(self, caller_sid, target):
        seen = set()
        while target in self.waits and target not in seen:
            seen.add(target)
            target = self.waits[target]
            if target==caller_sid: return True
        return False

    def status(self, caller, a):
        session = self.allowed(caller, a.module, a.session_id)
        return dict(self.view(a.module, session), last_text=last_text(self.bridge.items(a.module, a.session_id)))

    async def stop(self, caller, a):
        session = self.bridge.view(a.module, a.session_id)
        if (session.get('parent') or {}).get('session_id')!=caller['session_id']: raise ValueError('You can only stop sessions you started')
        await self.bridge.stop(a.module, a.session_id)
        return self.view(a.module, self.bridge.view(a.module, a.session_id))

    def sessions(self, caller):
        rows = []
        for module in ('agents', 'more_agents'):
            for session in self.builtin.sessions(module):
                parent = session.get('parent') or {}
                if parent.get('session_id')==caller['session_id'] or caller['session_id'] in self.links.get(session['id'], []):
                    rows.append(self.view(module, self.bridge.view(module, session['id'])))
        return sorted(rows, key=lambda r: r['created_at'])

    def tools(self, caller):
        async def agents(args): return self.agents_list(caller)
        async def message(args): return await self.message(caller, args)
        async def status(args): return self.status(caller, args)
        async def stop(args): return await self.stop(caller, args)
        async def sessions(args): return self.sessions(caller)
        return [mcp_tool('agents_list', 'List every agent configured in next-agent that you can message (module, agent_id, description), '
                         'including agents with no session or not running now; start one with agent_message without session_id. '
                         'Use this and agent_message, not ListAgents/SendMessage (those only see other live CLI processes).', Empty, agents),
                mcp_tool('agent_message', 'Send a message to another agent. With session_id it goes to that existing session '
                         '(one you started or that messaged you); without it a new session is started on the agent. '
                         'If the target is busy, Claude agents get it mid-turn and others are interrupted and get it next. '
                         'wait=true returns the reply of that turn; otherwise check later with agent_status. '
                         'More Agents need cwd for a new session; Claude agents reject cwd. Pick model and effort from agents_list.',
                         Message, message),
                mcp_tool('agent_status', 'State and last assistant text of a session you started or that messaged you.', SessionRef, status),
                mcp_tool('agent_stop', 'Interrupt the current turn of a session you started.', SessionRef, stop),
                mcp_tool('agent_sessions', 'Sessions you started or that messaged you.', Empty, sessions)]
