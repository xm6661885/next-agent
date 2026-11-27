"""Persistent session workers and event feeds."""
import asyncio
import os
import logging
import time
from uuid import UUID, uuid4
from collections import deque
from claude_agent_sdk import AssistantMessage, ClaudeSDKClient, ResultMessage, StreamEvent, UserMessage
from ...config import TEMP_AGENT, temp_agent, effective
from . import titles
from .history import load_items, page, transcript_parent
from .items import ItemBuilder, is_synthetic_message

TERMINAL={'completed','failed','stopped','killed'}
from .options import build_options, options_key
from .permissions import PermissionRegistry
from ...config import now, stamp
from .pricing import process_cost

log = logging.getLogger(__name__)

class ResizableSemaphore:
    """A FIFO concurrency gate whose capacity can change while clients are live."""
    def __init__(self, capacity):
        self.capacity = capacity
        self.active = 0
        self.waiters = deque()

    async def acquire(self):
        if self.active < self.capacity and not self.waiters:
            self.active += 1
            return True
        future = asyncio.get_running_loop().create_future()
        self.waiters.append(future)
        try:
            await future
            return True
        except asyncio.CancelledError:
            if future.done():
                self.active -= 1
                self._wake()
            else:
                self.waiters.remove(future)
            raise

    def release(self):
        self.active -= 1
        self._wake()

    def resize(self, capacity):
        self.capacity = capacity
        self._wake()

    def _wake(self):
        while self.active < self.capacity and self.waiters:
            future = self.waiters.popleft()
            if not future.done():
                self.active += 1
                future.set_result(True)

def kill_cli(client):
    """Last resort so a cancelled worker never leaves an orphaned CLI process behind."""
    process=getattr(getattr(client,'_transport',None),'_process',None)
    if process and process.returncode is None:
        try:
            process.kill()
            asyncio.get_running_loop().create_task(process.wait())  # reap it, no zombie
        except Exception: log.exception('Failed to kill CLI')

class SessionRuntime:
    def __init__(self, manager, sid):
        self.manager, self.sid = manager, sid
        # The CLI only accepts UUID session ids; external callers may pick any id (e.g. a WeChat chat id).
        try: self.cli_sid = str(UUID(sid))
        except ValueError: self.cli_sid = str(uuid4())
        self.session = manager.index.sessions[sid]
        self.state = 'offline'
        self.seq = 0
        self.ring = deque(maxlen=500)
        self.subscribers = set()
        self.commands = asyncio.Queue()
        self.items = ItemBuilder(manager.index.uploads)
        self.permissions = PermissionRegistry(self)
        self.worker = None
        self.client = None
        self.history_base = None
        self.last_activity = time.monotonic()
        self.written = 0
        self.last_process_cost = 0.0
        self.stderr_tail = deque(maxlen=50)
        self.restart_needed = False
        self.options_key = None
        self.queue_position = 0
        self.running_since = None  # time.monotonic() when the current turn started
        self.resume_at = None
        self.truncate_uuid = None
        self.fresh_session_id = None
        self.file_refs_cache = None
        self.viewers = 0
        self.holds_slot = False
        self.pending_content = {}  # queued item id -> SDK content, so send_now can re-enqueue it
        self.recalled_ids = set()
        self.turn_lock = asyncio.Lock()

    def release_slot(self):
        if self.holds_slot:
            self.holds_slot=False
            self.manager.semaphore.release()

    def emit(self, event):
        self.seq += 1
        event = {'seq':self.seq,**event}
        self.ring.append(event)
        for queue in list(self.subscribers):
            try: queue.put_nowait(event)
            except asyncio.QueueFull:
                self.subscribers.discard(queue)
                queue.get_nowait()
                queue.put_nowait({'type':'__overflow__'})
        return event

    def state_change(self,state):
        if state=='running' and self.running_since is None: self.running_since = time.monotonic()
        elif state not in ('running','interrupting'): self.running_since = None
        self.state = state
        self.last_activity = time.monotonic()
        self.emit({'type':'state','state':state,'queue_position':self.queue_position,'elapsed_ms':self.elapsed_ms()})
        self.manager.session_state(self)

    def persist_override(self,key,value):
        self.session['overrides'][key]=value or None
        self.manager.index.update(self.sid,overrides=self.session['overrides'])
        self.emit({'type':'session','session':self.manager.view(self.sid)})

    def submit(self,command):
        self.commands.put_nowait(command)
        if not self.worker or self.worker.done():
            self.worker=asyncio.create_task(self._worker())

    def _reply_error(self, command, message):
        req_id = command[2] if len(command)>2 else None
        queue = command[3] if len(command)>3 else None
        event = {'type':'error','req_id':req_id,'message':message,'seq':self.seq}
        if queue:
            try: queue.put_nowait(event)
            except asyncio.QueueFull: self.subscribers.discard(queue)
        else:
            self.emit(event)

    def history_items(self):
        if self.history_base is None:
            source = self.session
            if not source.get('sdk_session_id') and source.get('fork_of'):
                source = self.manager.index.sessions.get(source['fork_of']['session_id'], source)
            agent = self.manager.session_agent(source)
            history = load_items(source,agent,self.manager.index.uploads)
            if source is not self.session and self.session['fork_of'].get('at_uuid'):
                at = self.session['fork_of']['at_uuid']
                end = next((i for i,x in enumerate(history) if x.get('uuid')==at),len(history)-1)
                history=history[:end+1]
        else: history = self.history_base
        if self.truncate_uuid:
            end=next((i for i,x in enumerate(history) if x['kind']=='user' and
                      not x.get('parent_tool_use_id') and x.get('uuid')==self.truncate_uuid),None)
            if end is not None: history=history[:end]
        return history

    async def all_items(self):
        return await asyncio.to_thread(self.history_items) + list(self.items.items)

    def elapsed_ms(self):
        """How long the current turn has run; relative so client clock skew does not matter."""
        return int((time.monotonic()-self.running_since)*1000) if self.running_since is not None else None

    async def snapshot(self):
        data = page(await self.all_items(),sid=self.sid)
        return {'type':'snapshot','seq':self.seq,'session':self.manager.view(self.sid),'state':self.state,
                **data,'permissions':[p.request for p in self.permissions.pending.values()],
                'init':self.items.init,'tasks':list(self.items.tasks.values()),'queue_position':self.queue_position,
                'activity':self.items.activity,'elapsed_ms':self.elapsed_ms()}

    def _build_options_for_key(self):
        agent = self.manager.session_agent(self.session)
        return build_options(agent,self.session,self.manager.config.config.defaults,self.manager.config.config.server,
                             None,custom_md_path=self.manager.paths.agents/agent.id/'CLAUDE.md',
                             builtin=self.manager.core.modules.get('builtin') if self.manager.core else None,
                             prompts=self.manager.core.prompts if self.manager.core else ())

    async def _connect(self):
        self.queue_position = self.manager.queue_position()
        self.state_change('queued')
        await self.manager.semaphore.acquire()
        self.holds_slot = True
        self.queue_position = 0
        self.state_change('starting')
        try:
            agent = self.manager.session_agent(self.session)
            fork = self.session.get('fork_of') if not self.session.get('sdk_session_id') else None
            source = self.manager.index.sessions.get(fork['session_id']) if fork else None
            history_source = source or self.session
            history_agent = self.manager.session_agent(history_source)
            self.history_base = await asyncio.to_thread(load_items,history_source,history_agent,self.manager.index.uploads)
            if self.fresh_session_id:
                self.history_base = []
            elif self.truncate_uuid:
                end=next((i for i,x in enumerate(self.history_base) if x['kind']=='user' and
                          not x.get('parent_tool_use_id') and x.get('uuid')==self.truncate_uuid),None)
                if end is not None: self.history_base=self.history_base[:end]
            if fork and fork.get('at_uuid'):
                at = fork['at_uuid']
                end = next((i for i,x in enumerate(self.history_base) if x.get('uuid')==at),len(self.history_base)-1)
                self.history_base = self.history_base[:end+1]
            pending = [dict(x) for x in self.items.items if x['kind']=='user' and x.get('pending')]
            self.items = ItemBuilder(self.manager.index.uploads)
            for value in pending:
                self.items.add(value)
                self.items.pending.append(value['id'])
            resume = source.get('sdk_session_id') if source else self.session.get('sdk_session_id')
            opts = build_options(agent,self.session,self.manager.config.config.defaults,self.manager.config.config.server,
                                 self.permissions.make_can_use_tool(),resume=resume,fork=bool(fork),
                                 resume_at=fork.get('at_uuid') if fork else None,
                                 resume_session_at=self.resume_at,
                                 new_session_id=self.fresh_session_id or self.cli_sid if not resume else None,
                                 stderr=self.stderr_tail.append,
                                 custom_md_path=self.manager.paths.agents/agent.id/'CLAUDE.md',
                                 builtin=self.manager.core.modules.get('builtin') if self.manager.core else None,
                             prompts=self.manager.core.prompts if self.manager.core else ())
            self.options_key = options_key(opts)
            self.client = ClaudeSDKClient(opts)
            await self.client.connect()
            self.resume_at=None
            self.last_process_cost=0
            self.state_change('idle')
            return True
        except Exception as exc:
            self.connect_error=str(exc)
            log.exception('CLI connection failed')
            self.emit(self.items.notice('error',f'CLI connection failed: {exc}\n'+ '\n'.join(self.stderr_tail)))
            while self.items.pending:
                self.emit(self.items.patch(self.items.pending.popleft(),{'pending':False}))
            retained=[]
            while not self.commands.empty():
                queued=self.commands.get_nowait()
                self.commands.task_done()
                if queued[0]=='send': self._reply_error(queued,f'CLI connection failed: {exc}')
                else: retained.append(queued)
            for queued in retained: self.commands.put_nowait(queued)
            if self.client:
                try: await asyncio.wait_for(self.client.disconnect(),timeout=3)
                except Exception: log.exception('Failed to close client after connection error')
            self.release_slot()
            self.client=None
            self.state_change('offline')
            return False

    async def _force_stop(self):
        # Queued messages die with the process; mark them cancelled before _disconnect resets the item builder.
        for iid in list(self.items.pending): self.emit(self.items.drop_pending(iid))
        self.written=0
        kill_cli(self.client)
        try: await asyncio.wait_for(self._disconnect(),timeout=5)
        except BaseException:
            self.client=None
            self.release_slot()
            if self.state!='offline': self.state_change('offline')

    async def _disconnect(self):
        self.permissions.cancel_all()
        if self.items.activity is not None: self.emit({'type':'activity','activity':None})
        if self.client:
            try: await asyncio.wait_for(self.client.disconnect(),timeout=3)
            except Exception: log.exception('CLI disconnect failed')
            self.client=None
        self.release_slot()
        self.state_change('offline')
        self.history_base=None
        self.items=ItemBuilder(self.manager.index.uploads)

    async def _worker(self):
        incoming = None
        commands = None
        iterator = None
        try:
            while True:
                if not self.client:
                    if incoming and not incoming.done():
                        incoming.cancel()
                        incoming = None
                    command = await self.commands.get()
                    if command[0]=='shutdown': break
                    if command[0]=='send':
                        if not await self._connect():
                            self._reply_error(command,f'CLI connection failed: {self.connect_error}')
                            self.commands.task_done()
                            continue
                        iterator = self.client.receive_messages().__aiter__()
                        incoming = asyncio.create_task(iterator.__anext__())
                    else:
                        previous_client=self.client
                        await self._offline_command(command)
                        if self.client is not previous_client and self.client:
                            iterator=self.client.receive_messages().__aiter__()
                            incoming=asyncio.create_task(iterator.__anext__())
                        self.commands.task_done()
                        continue
                else:
                    command = None
                if command is None:
                    commands = asyncio.create_task(self.commands.get())
                    done,_ = await asyncio.wait({incoming,commands},return_when=asyncio.FIRST_COMPLETED)
                    if incoming in done:
                        try: msg = incoming.result()
                        except StopAsyncIteration:
                            self.emit(self.items.notice('error','CLI stream ended unexpectedly'))
                            await self._disconnect()
                            if commands not in done: commands.cancel()
                            continue
                        except Exception as exc:
                            self.emit(self.items.notice('error',f'CLI stream failed: {exc}'))
                            await self._disconnect()
                            if commands not in done: commands.cancel()
                            continue
                        previous_client=self.client
                        await self._message(msg)
                        if self.client is not previous_client:
                            if self.client:
                                iterator=self.client.receive_messages().__aiter__()
                                incoming=asyncio.create_task(iterator.__anext__())
                            else:
                                incoming=None
                        else:
                            incoming = asyncio.create_task(iterator.__anext__())
                    if commands in done: command = commands.result()
                    else: commands.cancel()
                if command:
                    if command[0]=='shutdown':
                        self.commands.task_done()
                        break
                    previous_client=self.client
                    await self._command(command)
                    if self.client is not previous_client:
                        if incoming and not incoming.done(): incoming.cancel()
                        if self.client:
                            iterator=self.client.receive_messages().__aiter__()
                            incoming=asyncio.create_task(iterator.__anext__())
                        else: incoming=None
                    self.commands.task_done()
        except asyncio.CancelledError:
            # Cancelled (stop timed out, e.g. mid-connect): never leave the CLI running.
            kill_cli(self.client)
            raise
        except Exception as exc:
            log.exception('Session worker failed')
            self.emit(self.items.notice('error',f'Session worker failed: {exc}'))
        finally:
            for task in (incoming,commands):
                if task and not task.done(): task.cancel()
            if self.client:
                try: await self._disconnect()
                except BaseException: self.client=None
            self.release_slot()
            if self.state!='offline': self.state_change('offline')
            self.permissions.cancel_all()

    async def _offline_command(self,command):
        typ=command[0]
        if typ=='edit':
            try: await self._edit(command[1],command)
            except Exception as exc:
                self.emit(self.items.notice('error',f'edit failed: {exc}'))
                self._reply_error(command,f'edit failed: {exc}')
        elif typ=='warm':
            await self._connect()
        elif typ in ('cancel_queued','send_now'):
            self._reply_error(command,'Message was already delivered')
        elif typ in ('set_model','set_mode','set_effort'):
            self.persist_override({'set_model':'model','set_mode':'permission_mode','set_effort':'effort'}[typ],command[1])
            if typ=='set_model' and self.session.get('sdk_session_id'):
                self.emit(self.items.notice('info',f"Model switched to {command[1] or 'default'}"))

    def stamped(self, content):
        """Prefix the model-visible text with the local time when the agent has `timestamp` on (not slash commands)."""
        if not self.manager.session_agent(self.session).timestamp: return content
        if isinstance(content,str): return content if content.lstrip().startswith('/') else stamp()+content
        blocks=list(content)
        first=next((i for i,b in enumerate(blocks) if b.get('type')=='text'),None)
        if first is None: return [{'type':'text','text':stamp().strip()},*blocks]
        if blocks[first]['text'].lstrip().startswith('/'): return content
        blocks[first]={**blocks[first],'text':stamp()+blocks[first]['text']}
        return blocks

    @staticmethod
    def _extract_text(content):
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return '\n'.join(b.get('text', '') for b in content if isinstance(b, dict) and b.get('type') == 'text')
        return ''

    @staticmethod
    def _prepend_block(content, block):
        if isinstance(content, str):
            return f'{block}\n\n{content}' if content else block
        blocks = list(content)
        first = next((i for i, b in enumerate(blocks) if isinstance(b, dict) and b.get('type') == 'text'), None)
        if first is None:
            return [{'type': 'text', 'text': block}, *blocks]
        blocks[first] = {**blocks[first], 'text': f"{block}\n\n{blocks[first]['text']}"}
        return blocks

    async def _recall(self, content, found=None):
        if found and found.get('recall'):
            return None
        agents_mod = self.manager.core.modules.get('agents') if self.manager.core else None
        if not agents_mod:
            return None
        raw_text = self._extract_text(content)
        if not raw_text.strip() or raw_text.lstrip().startswith('/'):
            return None
        agent = self.manager.session_agent(self.session)
        return await agents_mod.recall_for(agent, self.session, raw_text, seen_ids=self.recalled_ids)

    async def _query(self, content, item_id=None, priority=None):
        found=self.items.find(item_id) if item_id else None
        recalled=await self._recall(content,found)
        if recalled:
            content=self._prepend_block(content,recalled['block'])
            if found:
                self.emit(self.items.patch(item_id,{'recall':{'hits':recalled['hits'],'ms':recalled['ms']}}))
        content=self.stamped(content)
        sdk_id=self.session.get('sdk_session_id') or self.fresh_session_id or self.cli_sid
        message={'type':'user','message':{'role':'user','content':content},'parent_tool_use_id':None,'session_id':sdk_id}
        # Our own uuid lets cancel_async_message withdraw the message while it waits in the CLI queue.
        if found and found.get('cli_uuid'): message['uuid']=found['cli_uuid']
        # priority "now" makes the CLI preempt the running turn and take this message next (Claude Code's send-now).
        if priority: message['priority']=priority
        async def one():
            yield message
        await self.client.query(one(),session_id=sdk_id)
        self.written += 1
        if self.state=='idle': self.state_change('running')

    async def _edit(self,payload,command):
        uuid=payload['uuid']
        if self.state not in ('offline','idle') or not self.session.get('sdk_session_id'):
            self._reply_error(command,'Edit requires an idle or offline session with history')
            return
        items=await self.all_items()
        if not any(x['kind']=='user' and not x.get('parent_tool_use_id') and x.get('uuid')==uuid for x in items):
            self._reply_error(command,'Message is not a top-level user message')
            return
        agent=self.manager.session_agent(self.session)
        if payload.get('rewind_files') and agent.enable_file_checkpointing:
            if not self.client and not await self._connect():
                self._reply_error(command,f'CLI connection failed: {self.connect_error}')
                return
            try: await self.client.rewind_files(uuid)
            except Exception as exc:
                self.emit(self.items.notice('error',f'File rewind failed: {exc}'))
                self._reply_error(command,f'File rewind failed: {exc}')
                return
        try: parent=await asyncio.to_thread(transcript_parent,self.session['sdk_session_id'],agent.cwd,uuid)
        except Exception as exc:
            self._reply_error(command,f'Cannot find edit point: {exc}')
            return
        self.emit({'type':'truncate','uuid':uuid})
        if self.client: await self._disconnect()
        self.resume_at=parent
        self.truncate_uuid=uuid
        if parent is None:
            self.session['sdk_session_id']=None
            self.session['fork_of']=None
            self.manager.index.update(self.sid,sdk_session_id=None,fork_of=None)
            self.fresh_session_id=str(uuid4())
        pending=self.items.pending_user(payload['text'],payload['attachments'],payload['client_id'])
        self.emit(pending)
        if not await self._connect():
            self._reply_error(command,f'CLI connection failed: {self.connect_error}')
            return
        await self._query(payload['content'],pending['item']['id'])

    async def _command(self,command):
        typ=command[0]
        try:
            if typ=='send':
                if self.state=='idle' and self.client and self.options_key!=options_key(self._build_options_for_key()):
                    await self._disconnect()
                    if not await self._connect():
                        self._reply_error(command,f'CLI connection failed: {self.connect_error}')
                        return
                if command[1].get('compact'): self.items.compact_requested=True
                item_id=command[1].get('item')
                if item_id and command[1].get('priority')=='now' and item_id in self.items.pending:
                    self.items.pending.remove(item_id); self.items.pending.appendleft(item_id)
                elif item_id and self.state!='idle': self.pending_content[item_id]=command[1]['content']
                await self._query(command[1]['content'],command[1].get('item'),command[1].get('priority'))
            elif typ=='cancel_queued':
                found=self.items.find(command[1])
                if not found or not found.get('pending'): raise ValueError('Message was already delivered')
                response=await self.client._query._send_control_request({'subtype':'cancel_async_message','message_uuid':found['cli_uuid']})
                if not response.get('cancelled'): raise ValueError('Message was already delivered')
                self.written=max(0,self.written-1)
                self.emit(self.items.drop_pending(command[1]))
            elif typ=='send_now':
                # Withdraw the queued message and re-enqueue it with priority "now" so the CLI takes it right away.
                found=self.items.find(command[1])
                if not found or not found.get('pending'): raise ValueError('Message was already delivered')
                response=await self.client._query._send_control_request({'subtype':'cancel_async_message','message_uuid':found['cli_uuid']})
                if not response.get('cancelled'): raise ValueError('Message was already delivered')
                found['cli_uuid']=str(uuid4())
                self.written=max(0,self.written-1)
                # The CLI takes "now" messages ahead of the rest of its queue; mirror that in the delivery order.
                self.items.pending.remove(found['id']); self.items.pending.appendleft(found['id'])
                await self._query(self.pending_content.pop(found['id']),found['id'],'now')
            elif typ=='edit': await self._edit(command[1],command)
            elif typ=='interrupt':
                self.permissions.cancel_all()
                self.state_change('interrupting')
                try: await asyncio.wait_for(self.client.interrupt(),timeout=10)
                except Exception as exc:
                    # The CLI can ignore interrupts (e.g. compaction retrying a dead API); kill it so stop always stops.
                    log.warning('Interrupt failed (%s); killing CLI',exc)
                    await self._force_stop()
                    self.emit(self.items.notice('warn','CLI did not respond to interrupt; process stopped'))
                    return
                self.emit(self.items.notice('info','Interrupted'))
                # After an API error the CLI can ack the interrupt yet never end the turn; don't stay "Stopping".
                client=self.client
                asyncio.get_running_loop().call_later(8,lambda: self.client is client and self.state=='interrupting' and self.submit(('interrupt_check',client)))
            elif typ=='interrupt_check':
                if self.client is command[1] and self.state=='interrupting':
                    log.warning('No result after interrupt; killing CLI')
                    await self._force_stop()
                    self.emit(self.items.notice('warn','CLI did not finish the turn after interrupt; process stopped'))
            elif typ=='set_mode':
                self.persist_override('permission_mode',command[1])
                await self.client.set_permission_mode(command[1])
            elif typ=='set_model':
                previous=self.session['overrides'].get('model')
                self.persist_override('model',command[1])
                try: await self.client.set_model(command[1] or None)
                except Exception:
                    # The CLI keeps its old model on any failure; restore the override so the UI flips back.
                    self.persist_override('model',previous)
                    raise
                self.emit(self.items.notice('info',f"Model switched to {command[1] or 'default'}"))
            elif typ=='set_effort':
                self.persist_override('effort',command[1])
                if self.state=='idle':
                    await self._disconnect()
                    if not await self._connect():
                        self._reply_error(command,f'CLI connection failed: {self.connect_error}')
                else: self.restart_needed=True
            elif typ=='warm': pass
            elif typ=='reconfigure':
                # Agent or global settings changed; respawn the CLI only if its launch options differ.
                if self.options_key==options_key(self._build_options_for_key()):
                    pass
                elif self.state=='idle':
                    await self._disconnect()
                    if not await self._connect():
                        self._reply_error(command,f'CLI connection failed: {self.connect_error}')
                else: self.restart_needed=True
            elif typ=='stop_task':
                if not str(command[1]).startswith('cron:'): await self.client.stop_task(command[1])
            elif typ=='rewind':
                await self.client.rewind_files(command[1])
                self.emit(self.items.notice('info','Files rewound'))
        except Exception as exc:
            self.emit(self.items.notice('error',f'{typ} failed: {exc}'))
            self._reply_error(command,f'{typ} failed: {exc}')

    async def _message(self,msg):
        # The CLI starts turns on its own (e.g. a background task or subagent finished); show them as running.
        if self.state=='idle' and isinstance(msg,(AssistantMessage,StreamEvent)): self.state_change('running')
        if isinstance(msg,UserMessage) and not is_synthetic_message(msg) and not (isinstance(msg.content,list) and any(getattr(x,'tool_use_id',None) for x in msg.content)):
            self.written=max(0,self.written-1)
        events=self.items.consume(msg)
        if self.items.delivered_commands:
            self.written=max(0,self.written-self.items.delivered_commands)
            self.items.delivered_commands=0
        if self.truncate_uuid and isinstance(msg,UserMessage) and any(e.get('type')=='patch' and e.get('patch',{}).get('uuid')==msg.uuid for e in events):
            self.truncate_uuid=None
            self.fresh_session_id=None
            self.resume_at=None
        if isinstance(msg,ResultMessage):
            cost=process_cost(msg,self.manager.config.config.pricing)
            delta=max(0,cost-self.last_process_cost)
            self.last_process_cost=cost
            self.session['total_cost_usd'] += delta
            self.session['turns'] += msg.num_turns
            self.session['sdk_session_id']=self.items.sdk_session_id or msg.session_id
            text=next((x['text'] for x in reversed(self.items.items) if x['kind']=='text'),None)
            if text: self.session['preview']=text[:140]
            if not self.viewers: self.session['unread']=True
            self.manager.index.update(self.sid,**self.session)
            result_event=next((e for e in events if e.get('item',{}).get('kind')=='result'),None)
            if result_event: result_event['item'].update(cost_usd=delta,total_cost_usd=self.session['total_cost_usd'])
            try:
                context=await asyncio.wait_for(self.client.get_context_usage(),timeout=2)
                self.session['context']={'used':context['totalTokens'],'max':context['maxTokens'],'percent':context['percentage']}
                self.manager.index.update(self.sid,context=self.session['context'])
            except Exception: pass
            self.state_change('running' if self.written else 'idle')
            if not self.written: self.pending_content.clear()
            await self.manager.extensions.emit('turn_result',session_id=self.sid,agent_id=self.session['agent_id'],
                                              result_item=next((e['item'] for e in events if e.get('item',{}).get('kind')=='result'),None))
            if self.session.get('origin')=='wake' and self.manager.core:
                agents_mod=self.manager.core.modules.get('agents')
                if agents_mod:
                    try: agents_mod.schedule_recall_sync(self.manager.session_agent(self.session),self.session)
                    except Exception: pass
            events.append({'type':'session','session':self.manager.view(self.sid)})
        elif self.items.sdk_session_id and self.session.get('sdk_session_id')!=self.items.sdk_session_id:
            self.session['sdk_session_id']=self.items.sdk_session_id
            self.manager.index.update(self.sid,sdk_session_id=self.items.sdk_session_id)
        for event in events: self.emit(event)
        if isinstance(msg,ResultMessage) and self.restart_needed and not self.written:
            self.restart_needed=False
            await self._disconnect()
            await self._connect()
        self.last_activity=time.monotonic()

class RuntimeManager:
    def __init__(self,paths,config,index,extensions):
        self.paths,self.config,self.index,self.extensions=paths,config,index,extensions
        self.title_tasks=set()
        self.core=None
        self.runtimes={}
        self.semaphore=ResizableSemaphore(config.config.server.max_concurrent)
        self.global_subscribers=set()
        self.reaper_task=None
        self.external_queues={}
        self.external_workers={}

    def agent(self,aid):
        if aid==TEMP_AGENT: return temp_agent(self.config.config)
        return next(a for a in self.config.config.agents if a.id==aid)

    def reconfigure(self,agent_id=None):
        """Ask live CLIs to pick up changed settings; agent_id None means every agent (global defaults)."""
        for runtime in list(self.runtimes.values()):
            if runtime.client and (agent_id is None or runtime.session['agent_id']==agent_id):
                runtime.submit(('reconfigure',))

    def session_agent(self,session):
        """The agent a session runs as; temporary sessions carry their own cwd."""
        agent=self.agent(session['agent_id'])
        return agent.model_copy(update={'cwd':session['cwd']}) if session.get('cwd') else agent

    def get_or_create(self,sid):
        if sid not in self.index.sessions: raise KeyError(sid)
        return self.runtimes.setdefault(sid,SessionRuntime(self,sid))

    def view(self,sid):
        runtime=self.runtimes.get(sid)
        return {'unread':False,'origin':'ui','parent':None,'extra':None,**self.index.sessions[sid],'state':runtime.state if runtime else 'offline',
                'pending':len(runtime.permissions.pending) if runtime else 0}

    def running(self):
        rows=[]
        for sid,runtime in self.runtimes.items():
            pending=len(runtime.permissions.pending)
            if runtime.state not in ('running','interrupting') and not pending: continue
            s=self.index.sessions[sid]
            agent=self.agent(s['agent_id'])
            rows.append({'module':'agents','session_id':sid,'agent_id':agent.id,'agent_name':agent.name,
                         'avatar':agent.avatar,'title':s['title'],'state':runtime.state,'pending':pending,
                         'unread':bool(s.get('unread')),'updated_at':s['updated_at'],'preview':s['preview'],
                         'cwd':s.get('cwd') or ('' if agent.id==TEMP_AGENT else agent.cwd)})
        return rows

    def external_send(self,aid,prompt,sid=None):
        """Queue an external message. Messages for one agent run strictly one after another."""
        self.agent(aid)
        if aid==TEMP_AGENT and not sid: raise KeyError(aid)
        if sid and sid in self.index.sessions and self.index.sessions[sid]['agent_id']!=aid: raise KeyError(sid)
        if not sid or sid not in self.index.sessions:
            sid=self.index.create(aid,prompt[:60],origin='external',sid=sid)['id']
            self.session_state(self.get_or_create(sid))
        queue=self.external_queues.setdefault(aid,asyncio.Queue())
        queue.put_nowait((sid,prompt))
        worker=self.external_workers.get(aid)
        if not worker or worker.done():
            self.external_workers[aid]=asyncio.create_task(self._external_worker(aid,queue))
        return sid

    async def _external_worker(self,aid,queue):
        while not queue.empty():
            sid,prompt=queue.get_nowait()
            try: await self._external_turn(sid,prompt)
            except Exception: log.exception('External send failed')

    async def _external_turn(self,sid,prompt):
        if sid not in self.index.sessions: return
        return await self.run_turn(sid,prompt)

    def send(self,sid,prompt,req_id=None,events=None,content=None,attachments=()):
        """`content` (model content blocks) and `attachments` (pending item records) default to the plain prompt."""
        runtime=self.get_or_create(sid)
        if not runtime.session['title']:
            self.index.update(sid,title=prompt[:60])
            self.session_state(runtime)
            self.auto_title(runtime,prompt)
        pending=runtime.emit(runtime.items.pending_user(prompt,list(attachments),None,queued=runtime.state in ('running','interrupting')))
        iid=pending['item']['id']
        runtime.submit(('send',{'content':content or prompt,'item':iid},req_id,events))
        return iid

    async def run_turn(self,sid,prompt,content=None,attachments=()):
        runtime=self.get_or_create(sid)
        async with runtime.turn_lock:
            events=asyncio.Queue(maxsize=10000)
            runtime.subscribers.add(events)
            try:
                self.warm(runtime)
                while runtime.state not in ('idle','offline'): await self._next_state(runtime,events)
                if runtime.client and runtime.options_key!=options_key(runtime._build_options_for_key()):
                    runtime.submit(('reconfigure',))
                    await runtime.commands.join()
                    while runtime.state not in ('idle','offline'): await self._next_state(runtime,events)
                baseline=runtime.seq
                req_id='turn-'+uuid4().hex
                iid=self.send(sid,prompt,req_id,events,content,attachments)
                return await self._turn_result(runtime,events,iid=iid,req_id=req_id,baseline=baseline)
            finally: runtime.subscribers.discard(events)

    async def wait_turn(self,sid):
        runtime=self.get_or_create(sid)
        events=asyncio.Queue(maxsize=10000)
        runtime.subscribers.add(events)
        try:
            current=[]
            if runtime.state in ('running','interrupting'):
                for value in runtime.items.items:
                    if value['kind']=='result': current=[]
                    else: current.append(value)
            return await self._turn_result(runtime,events,current=current)
        finally: runtime.subscribers.discard(events)

    async def _turn_result(self,runtime,events,*,iid=None,req_id=None,baseline=0,current=()):
        texts={x['id']:x for x in current if x['kind']=='text' and not x.get('parent_tool_use_id')}
        delivered=iid is None
        error=None
        while True:
            event=await events.get()
            if event.get('seq',baseline+1)<=baseline: continue
            typ=event['type']
            if typ=='patch' and (iid is None or event['id']==iid) and event['patch'].get('pending') is False:
                delivered=True
            if typ=='item':
                value=event['item']
                if value.get('parent_tool_use_id'): continue
                if value['kind']=='user' and not value.get('pending') and iid is None: delivered=True
                if value['kind']=='text' and delivered: texts[value['id']]=value
                if value['kind']=='notice' and value['level']=='error': error=value['text']
                if value['kind']=='result' and (delivered or iid is None):
                    return {'session_id':runtime.sid,'text':value.get('text') or '\n\n'.join(x['text'] for x in texts.values()),
                            'structured':value.get('structured'),'cost_usd':value['cost_usd'],'is_error':value['is_error'],
                            'error':(value.get('error') or error or value.get('text') or value['subtype']) if value['is_error'] else None}
            if typ=='error' and req_id is not None and event.get('req_id')==req_id: error=event['message']
            elif typ=='__overflow__': error='Turn event buffer overflow'
            elif typ!='state' or event['state']!='offline': continue
            return {'session_id':runtime.sid,'text':'\n\n'.join(x['text'] for x in texts.values()),
                    'structured':None,'cost_usd':0,'is_error':True,'error':error or 'CLI disconnected'}

    async def _next_state(self,runtime,events):
        while True:
            event=await events.get()
            if event.get('type') in ('state','__overflow__'): return

    def queue_position(self):
        return sum(r.state=='queued' for r in self.runtimes.values())

    def global_emit(self,event):
        for queue in list(self.global_subscribers):
            try: queue.put_nowait(event)
            except asyncio.QueueFull:
                self.global_subscribers.discard(queue)
                queue.get_nowait()
                queue.put_nowait({'type':'__overflow__'})

    def auto_title(self,runtime,text):
        """Replace the first-message title with a generated one when [titles] is on; a rename in between wins."""
        if not self.config.config.titles.enabled or not text.strip(): return
        fallback=runtime.session['title']
        async def run():
            try: title=await titles.generate(self.config.config.titles,text)
            except Exception as exc:
                log.warning('Title generation failed: %s',exc)
                return
            if title and runtime.session.get('title')==fallback and runtime.sid in self.index.sessions:
                self.index.update(runtime.sid,title=title)
                self.session_state(runtime)
        task=asyncio.create_task(run())
        self.title_tasks.add(task)
        task.add_done_callback(self.title_tasks.discard)

    def session_state(self,runtime):
        s=runtime.session
        self.global_emit({'type':'session_state','module':'agents','kind':'claude','session_id':runtime.sid,'agent_id':s['agent_id'],
                          'state':runtime.state,'pending':len(runtime.permissions.pending),'unread':bool(s.get('unread')),
                          'title':s['title'],'updated_at':s['updated_at'],'preview':s['preview']})
        if self.extensions:
            try: loop=asyncio.get_running_loop()
            except RuntimeError: loop=None
            if loop:
                loop.create_task(self.extensions.emit('session_state',session_id=runtime.sid,agent_id=s['agent_id'],state=runtime.state))

    def mark_read(self,runtime):
        if runtime.session.get('unread'):
            runtime.session['unread']=False
            self.index.sessions[runtime.sid]['unread']=False
            self.index.save()
            self.session_state(runtime)

    @staticmethod
    def sleepable(runtime):
        # Sleeping the CLI would kill its background shells, subagents and in-process cron jobs.
        busy=any(t.get('kind')=='cron' or t.get('status') not in TERMINAL for t in runtime.items.tasks.values())
        return runtime.state=='idle' and not busy and not runtime.permissions.pending

    def warm(self,runtime):
        """Adaptive mode: start this session's CLI ahead of the first message and sleep the agent's
        least recently used idle CLIs beyond `adaptive_keep`."""
        idle=effective(self.session_agent(runtime.session),self.config.config.defaults)
        if idle['idle_mode']!='adaptive': return
        aid=runtime.session['agent_id']
        others=[r for r in self.runtimes.values() if r is not runtime and r.session.get('agent_id')==aid
                and r.state!='offline' and r.worker and not r.worker.done()]
        others.sort(key=lambda r:r.last_activity,reverse=True)
        for extra in others[max(0,idle['adaptive_keep']-1):]:
            if self.sleepable(extra): extra.submit(('shutdown',))
        if runtime.state=='offline': runtime.submit(('warm',))

    async def reaper(self,interval=30):
        while True:
            await asyncio.sleep(interval)
            for runtime in list(self.runtimes.values()):
                idle=effective(self.session_agent(runtime.session),self.config.config.defaults)
                if idle['idle_mode']!='timer': continue
                timeout=idle['idle_timeout_min']*60
                if timeout<=0: continue  # 0 disables idle sleep
                if self.sleepable(runtime) and time.monotonic()-runtime.last_activity>timeout:
                    runtime.submit(('shutdown',))

    async def stop(self,sid):
        runtime=self.runtimes.get(sid)
        if runtime and runtime.worker and not runtime.worker.done():
            runtime.submit(('shutdown',))
            try: await asyncio.wait_for(asyncio.shield(runtime.worker),timeout=8)
            except asyncio.TimeoutError:
                runtime.worker.cancel()
                kill_cli(runtime.client)

    async def shutdown(self):
        if self.reaper_task: self.reaper_task.cancel()
        await asyncio.wait_for(asyncio.gather(*(self.stop(sid) for sid in list(self.runtimes)),return_exceptions=True),timeout=15)

    def memory_mb(self):
        def rss(pid):
            try:
                for line in open(f'/proc/{pid}/status'):
                    if line.startswith('VmRSS:'): return int(line.split()[1])/1024
            except OSError: pass
            return 0
        total=rss(os.getpid())
        for entry in os.scandir('/proc'):
            if entry.name.isdigit():
                try:
                    status=open(f'/proc/{entry.name}/status').read()
                    if f'PPid:\t{os.getpid()}\n' in status: total+=rss(entry.name)
                except OSError: pass
        return round(total,1)
