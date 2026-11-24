"""The session bridge used by Workflow and collaboration tools."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from .config import TEMP_AGENT

class AgentBridge:
    def __init__(self, core, manager):
        self.core, self.manager = core, manager
        self.tasks = set()
        self.uploads = None  # UploadService, set by the app
        core.on_shutdown(self.close)

    def _session(self, agent_id, session_id, title, origin, parent, cwd, overrides, extra):
        aid=agent_id or TEMP_AGENT
        self.manager.agent(aid)
        index=self.manager.index
        if session_id:
            session=index.sessions[session_id]
            if session['agent_id']!=aid: raise ValueError('Session belongs to another agent')
            values={}
            if overrides is not None: values['overrides']={**session['overrides'],**overrides}
            if extra is not None: values['extra']=extra
            if values: index.update(session_id,**values)
        else:
            values={}
            if aid==TEMP_AGENT:
                path=Path(cwd or '~').expanduser().resolve()
                if not path.is_dir(): raise ValueError('cwd must be an existing directory')
                values['cwd']=str(path)
            if overrides is not None:
                values['overrides']={'model':None,'effort':None,'permission_mode':None,**overrides}
            session=index.create(aid,title,origin=origin,parent=parent,extra=extra,**values)
        runtime=self.manager.get_or_create(session['id'])
        self.manager.session_state(runtime)
        return session['id']

    async def run_claude(self, agent_id, prompt, *, session_id=None, title='', origin='workflow', parent=None,
                         cwd=None, overrides=None, extra=None, on_session=None, uploads=()):
        """`uploads`: session upload records (see `upload`) sent with the prompt, images as image blocks."""
        sid=self._session(agent_id,session_id,title,origin,parent,cwd,overrides,extra)
        if on_session: on_session(sid)
        content=self.uploads.build_content(prompt,list(uploads)) if uploads else None
        keys=('id','name','mime','size','path','url','is_image')
        return await self.manager.run_turn(sid,prompt,content,[{k:a[k] for k in keys} for a in uploads])

    def start_claude(self, agent_id, prompt, *, session_id=None, title='', origin='workflow', parent=None,
                     cwd=None, overrides=None, extra=None):
        sid=self._session(agent_id,session_id,title,origin,parent,cwd,overrides,extra)
        task=asyncio.create_task(self.manager.run_turn(sid,prompt))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return sid

    async def wait_claude(self, session_id):
        return await self.manager.wait_turn(session_id)

    def more(self):
        module=self.core.modules.get('more_agents')
        if module is None: raise RuntimeError('More Agents module unavailable')
        return module

    async def run_more(self, agent_id, prompt, *, cwd=None, session_id=None, title='', origin='workflow', parent=None,
                       model='', effort='', on_session=None):
        return await self.more().run_turn(agent_id, prompt, cwd=cwd, session_id=session_id, title=title, origin=origin,
                                          parent=parent, model=model, effort=effort, on_session=on_session)

    def start_more(self, agent_id, prompt, *, cwd=None, session_id=None, title='', origin='workflow', parent=None,
                   model='', effort='', on_session=None):
        return self.more().start_turn(agent_id, prompt, cwd=cwd, session_id=session_id, title=title, origin=origin,
                                      parent=parent, model=model, effort=effort, on_session=on_session)

    async def wait_more(self, session_id): return await self.more().wait_turn(session_id)

    def create_more(self, agent_id, title='', origin='group', cwd=None):
        """Create a More Agents session (cwd None = the agent's cwd); returns its id."""
        return self.more().create_session(agent_id,title,origin,cwd=cwd)['id']

    async def upload_more(self, session_id, name, path):
        return await self.more().upload_file(session_id,name,path)

    def deliver_more(self, session_id, text, uploads=(), prefix=''):
        return self.more().deliver(session_id,text,uploads,prefix)

    def more_permission_reply(self, session_id, pid, option_id):
        return self.more().permission_reply(session_id,pid,option_id)

    async def more_option(self, session_id, config_id, value):
        await self.more().set_option(session_id,config_id,value)

    async def more_connect(self, session_id):
        await self.more().connect(session_id)

    def entities(self):
        """Named agents of every module: {agent, more_agent, assistant: [{id, name, description, avatar, avatar_url}]}.
        Excludes the temporary Claude agent and the default Chat assistant."""
        def row(value, url):
            get=value.get if isinstance(value,dict) else lambda k: getattr(value,k)
            return {'id':get('id'),'name':get('name'),'description':get('description') or '','avatar':get('avatar'),
                    'avatar_url':url.format(get('id')) if get('avatar')=='file' else ''}
        agents=[row(a,'/api/agents/{}/avatar') for a in self.core.modules['agents'].agents() if a.id!=TEMP_AGENT]
        more=[row(a,'/api/more-agents/agents/{}/avatar') for a in self.more().agents()] if 'more_agents' in self.core.modules else []
        chat=[row(a,'/api/chat/assistants/{}/avatar') for a in self.chat().assistants()] if 'chat' in self.core.modules else []
        return {'agent':agents,'more_agent':more,'assistant':chat}

    async def send(self, module, session_id, prompt, interrupt=False):
        """Claude sessions take it as steering when running. More Agents queue it; `interrupt` makes it go next."""
        if module=='more_agents': return await self.more().send(session_id,prompt,now=interrupt)
        if module=='chat': return self.chat().runtime(session_id).deliver(prompt)
        if module!='agents': raise ValueError('Unknown module')
        self.manager.send(session_id,prompt)

    async def stop(self, module, session_id):
        if module=='more_agents': return await self.more().stop(session_id)
        if module=='chat': return await self.chat().interrupt(session_id)
        if module!='agents': raise ValueError('Unknown module')
        runtime=self.manager.get_or_create(session_id)
        if runtime.state in ('running','interrupting'): runtime.submit(('interrupt',))
        elif runtime.state in ('queued','starting'): await self.manager.stop(session_id)

    def view(self, module, session_id):
        if module=='more_agents': return self.more().view(session_id)
        if module=='chat': return self.chat().view(session_id)
        if module!='agents': raise ValueError('Unknown module')
        return self.manager.view(session_id)

    def items(self, module, session_id):
        if module=='more_agents': return self.more().items(session_id)
        if module=='chat': return self.chat().items(session_id)
        if module!='agents': raise ValueError('Unknown module')
        runtime=self.manager.get_or_create(session_id)
        return runtime.history_items()+list(runtime.items.items)

    # Live session access for GroupChat: event subscription and in-memory items of a running turn.
    def live(self, module, session_id):
        """The runtime; it has `subscribers` (add an asyncio.Queue to get item/delta/patch/state events)."""
        if module=='more_agents': return self.more().runtime(session_id)
        if module=='chat': return self.chat().runtime(session_id)
        if module!='agents': raise ValueError('Unknown module')
        return self.manager.get_or_create(session_id)

    def live_items(self, module, session_id):
        """Items of the current runtime (the running turn is at the end); the list may be replaced between calls."""
        runtime=self.live(module,session_id)
        return runtime.items if module=='chat' else runtime.items.items

    def waiting(self, module, session_id):
        """True while the session waits for a permission / question / plan answer."""
        if module=='chat': return False
        runtime=self.live(module,session_id)
        if module=='more_agents': return bool(runtime.permissions or runtime.questions)
        return bool(runtime.permissions.pending)

    # Live Claude session access for message channels (server/channels). Same paths as the chat WebSocket.
    def create_claude(self, agent_id, title='', origin='channel'):
        """Create an idle session on a named agent; returns its id."""
        return self._session(agent_id,None,title,origin,None,None,None,None)

    def runtime(self, session_id):
        return self.manager.get_or_create(session_id)

    async def upload(self, session_id, name, path):
        """Move a local file into the session's uploads; returns the upload record."""
        with open(path,'rb') as source:
            return await self.uploads.save(session_id,SimpleNamespace(filename=name,file=source))

    def deliver(self, session_id, text, uploads=(), prefix=''):
        """Like typing in the chat: a running turn gets it as steering, otherwise it starts a turn.
        `prefix` is prepended to what the model sees only. Returns the pending user item id."""
        runtime=self.manager.get_or_create(session_id)
        content=self.uploads.build_content(prefix+text if text else prefix.strip(),list(uploads))
        if not runtime.session['title']:
            self.manager.index.update(session_id,title=(text or (uploads[0]['name'] if uploads else ''))[:60])
            self.manager.session_state(runtime)
            self.manager.auto_title(runtime,text)
        keys=('id','name','mime','size','path','url','is_image')
        pending=runtime.emit(runtime.items.pending_user(prefix+text if text else prefix.strip(),[{k:a[k] for k in keys} for a in uploads],None,
                                                        queued=runtime.state in ('running','interrupting')))
        iid=pending['item']['id']
        runtime.submit(('send',{'content':content,'item':iid},None,None))
        return iid

    def control(self, session_id, command, value=None):
        """command: set_model | set_effort | compact | interrupt."""
        runtime=self.manager.get_or_create(session_id)
        if command=='compact':
            if not runtime.session.get('sdk_session_id'): raise ValueError('Nothing to compact yet')
            runtime.submit(('send',{'content':'/compact','compact':True},None,None))
        elif command=='interrupt':
            if runtime.state in ('running','interrupting'): runtime.submit(('interrupt',None,None,None))
        elif command in ('set_model','set_effort'): runtime.submit((command,value,None,None))
        else: raise ValueError('Unknown command')

    def permission_reply(self, session_id, pid, decision, message='', answers=None, mode=None):
        return self.manager.get_or_create(session_id).permissions.reply(pid,decision,message,answers,mode)

    # Chat assistant sessions (server/chat public manager), for message channels and group chats.
    def chat(self):
        module=self.core.modules.get('chat')
        if module is None: raise RuntimeError('Chat module unavailable')
        return module

    def create_chat(self, assistant_id, title='', origin='channel'):
        """Create an idle session on a named assistant (not `_default`); returns its id."""
        if assistant_id=='_default': raise ValueError('The default assistant cannot be bound')
        return self.chat().create_session(assistant_id,title,origin)['id']

    def chat_runtime(self, session_id):
        """Runtime with `subscribers`, `items` (list), `state` (idle | running)."""
        return self.chat().runtime(session_id)

    async def upload_chat(self, session_id, name, path):
        return await self.chat().upload_file(session_id,name,path)

    def deliver_chat(self, session_id, text, uploads=(), prefix=''):
        """Send, or queue until the running reply ends (Chat cannot steer). `prefix` is part of the stored text.
        Returns the id of the user item (the same id for messages joined in one queued batch)."""
        return self.chat().runtime(session_id).deliver(prefix+text if text else prefix.strip(),list(uploads))

    async def control_chat(self, session_id, command, value=None):
        """command: set_model | set_effort | interrupt."""
        if command=='interrupt': return await self.chat().interrupt(session_id)
        if command not in ('set_model','set_effort'): raise ValueError('Unknown command')
        self.chat().set_override(session_id,command[4:],value)

    def chat_options(self, name):
        """Choices for /model (provider/model ids) and /effort."""
        return self.chat().models() if name=='model' else list(self.chat().efforts)

    async def run_chat(self, assistant_id, prompt, *, session_id=None, title='', origin='group', uploads=(), on_session=None):
        """Run one reply on a Chat session (created when session_id is empty). -> {session_id, text, is_error, error}"""
        sid=session_id or self.create_chat(assistant_id,title,origin)
        if on_session: on_session(sid)
        return await self.chat().run_turn(sid,prompt,list(uploads))

    async def close(self):
        tasks=list(self.tasks)
        for task in tasks: task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
