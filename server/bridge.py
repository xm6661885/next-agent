"""The unified session bridge used by Workflow, Channels, GroupChat, Automations and Built-in MCP tools."""
import asyncio
from .agents.config import TEMP_AGENT


class AgentBridge:
    def __init__(self, core, agents):
        self.core, self.agents = core, agents
        self.tasks = set()
        core.on_shutdown(self.close)

    # ---------- Unified Agents (Claude, Antigravity, Codex, ACP, ACP stdio) ----------
    async def run_agent(self, agent_id, prompt, *, session_id=None, title='', origin='workflow', parent=None,
                        cwd=None, overrides=None, extra=None, model='', effort='', uploads=(), on_session=None):
        return await self.agents.run_turn(
            agent_id, prompt, session_id=session_id, title=title, origin=origin, parent=parent,
            cwd=cwd, overrides=overrides, extra=extra, model=model, effort=effort, uploads=uploads, on_session=on_session)

    def start_agent(self, agent_id, prompt, *, session_id=None, title='', origin='workflow', parent=None,
                    cwd=None, overrides=None, extra=None, model='', effort='', uploads=(), on_session=None):
        return self.agents.start_turn(
            agent_id, prompt, session_id=session_id, title=title, origin=origin, parent=parent,
            cwd=cwd, overrides=overrides, extra=extra, model=model, effort=effort, uploads=uploads, on_session=on_session)

    async def wait_agent(self, session_id):
        return await self.agents.wait_turn(session_id)

    def create_agent(self, agent_id, title='', origin='channel', cwd=None):
        return self.agents.create_session(agent_id, title, origin=origin, cwd=cwd)['id']

    async def upload(self, session_id, name, path):
        return await self.agents.upload_file(session_id, name, path)

    def deliver(self, session_id, text, uploads=(), prefix=''):
        return self.agents.deliver(session_id, text, uploads=uploads, prefix=prefix)

    async def control(self, session_id, command, value=None):
        await self.agents.control(session_id, command, value)

    async def set_option(self, session_id, config_id, value):
        await self.agents.control(session_id, 'set_config', (config_id, value))

    async def connect(self, session_id):
        await self.agents.connect(session_id)

    def permission_reply(self, session_id, pid, decision=None, message='', answers=None, mode=None, option_id=None):
        return self.agents.permission_reply(session_id, pid, decision=decision, message=message,
                                            answers=answers, mode=mode, option_id=option_id)

    def question_reply(self, session_id, pid, answers):
        return self.agents.question_reply(session_id, pid, answers)

    def entities(self):
        """Named agents and chat assistants: {agent: [...], assistant: [...]}.
        Excludes the temporary Claude agent and the default Chat assistant."""
        def row(value, url):
            get = value.get if isinstance(value, dict) else lambda k: getattr(value, k)
            out = {'id': get('id'), 'name': get('name'), 'description': get('description') or '',
                   'avatar': get('avatar'), 'avatar_url': url.format(get('id')) if get('avatar') == 'file' else ''}
            kind = get('kind') if isinstance(value, dict) else getattr(value, 'kind', None)
            if kind: out['kind'] = kind
            return out

        agent_rows = [row(a, '/api/agents/{}/avatar') for a in self.agents.all_agents() if a.id != TEMP_AGENT]
        chat_rows = [row(a, '/api/chat/assistants/{}/avatar') for a in self.chat().assistants()] if 'chat' in self.core.modules else []
        return {'agent': agent_rows, 'assistant': chat_rows}

    async def send(self, module, session_id, prompt, interrupt=False):
        if module == 'chat': return self.chat().runtime(session_id).deliver(prompt)
        if module != 'agents': raise ValueError('Unknown module')
        return await self.agents.send(session_id, prompt, interrupt=interrupt)

    async def stop(self, module, session_id):
        if module == 'chat': return await self.chat().interrupt(session_id)
        if module != 'agents': raise ValueError('Unknown module')
        return await self.agents.stop(session_id)

    def view(self, module, session_id):
        if module == 'chat': return self.chat().view(session_id)
        if module != 'agents': raise ValueError('Unknown module')
        return self.agents.view(session_id)

    def items(self, module, session_id):
        if module == 'chat': return self.chat().items(session_id)
        if module != 'agents': raise ValueError('Unknown module')
        return self.agents.items(session_id)

    def live(self, module, session_id):
        if module == 'chat': return self.chat().runtime(session_id)
        if module != 'agents': raise ValueError('Unknown module')
        return self.agents.runtime(session_id)

    def live_items(self, module, session_id):
        if module == 'chat': return self.chat().runtime(session_id).items
        if module != 'agents': raise ValueError('Unknown module')
        return self.agents.live_items(session_id)

    def waiting(self, module, session_id):
        if module == 'chat': return False
        if module != 'agents': raise ValueError('Unknown module')
        return self.agents.waiting(session_id)

    # ---------- Chat assistants ----------
    def chat(self):
        module = self.core.modules.get('chat')
        if module is None: raise RuntimeError('Chat module unavailable')
        return module

    def create_chat(self, assistant_id, title='', origin='channel'):
        if assistant_id == '_default': raise ValueError('The default assistant cannot be bound')
        return self.chat().create_session(assistant_id, title, origin)['id']

    def chat_runtime(self, session_id):
        return self.chat().runtime(session_id)

    async def upload_chat(self, session_id, name, path):
        return await self.chat().upload_file(session_id, name, path)

    def deliver_chat(self, session_id, text, uploads=(), prefix=''):
        return self.chat().runtime(session_id).deliver(prefix + text if text else prefix.strip(), list(uploads))

    async def control_chat(self, session_id, command, value=None):
        if command == 'interrupt': return await self.chat().interrupt(session_id)
        if command not in ('set_model', 'set_effort'): raise ValueError('Unknown command')
        self.chat().set_override(session_id, command[4:], value)

    def chat_options(self, name):
        return self.chat().models() if name == 'model' else list(self.chat().efforts)

    async def run_chat(self, assistant_id, prompt, *, session_id=None, title='', origin='group', uploads=(), on_session=None):
        sid = session_id or self.create_chat(assistant_id, title, origin)
        if on_session: on_session(sid)
        return await self.chat().run_turn(sid, prompt, list(uploads))

    async def close(self):
        tasks = list(self.tasks)
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
