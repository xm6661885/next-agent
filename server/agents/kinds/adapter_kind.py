"""Shared AgentKind base for adapter-based kinds (Antigravity, ACP, ACP stdio, Codex)."""
import asyncio
import time
from fastapi import HTTPException
from .adapter_runtime import AdapterSessionRuntime, adapter_session_socket


class AdapterKindBase:
    kind = ''
    name = ''
    description = ''
    capabilities = {}

    def __init__(self, manager):
        self.manager = manager
        self.runtimes = {}
        self.info = {}

    def adapter(self, runtime):
        raise NotImplementedError

    def runtime(self, sid):
        if sid not in self.runtimes:
            self.runtimes[sid] = AdapterSessionRuntime(self.manager, self, sid)
        return self.runtimes[sid]

    def get_runtime(self, sid):
        return self.runtimes.get(sid)

    def agent_extra(self, agent):
        sessions = sorted((s for s in self.manager.store.sessions.values() if s['agent_id'] == agent.id),
                          key=lambda s: s['updated_at'], reverse=True)
        return {'info': self.info.get(agent.id), 'recent': [self.session_view(s['id']) for s in sessions[:5]]}

    def session_view(self, sid):
        session = self.manager.store.sessions[sid]
        runtime = self.runtimes.get(sid)
        return {
            **session,
            'state': runtime.state if runtime else 'offline',
            'pending': len(runtime.permissions) + len(runtime.questions) if runtime else 0,
        }

    def agent_status(self, aid, sessions):
        runtimes = [self.runtimes[s['id']] for s in sessions if s['id'] in self.runtimes]
        return dict(
            running=sum(r.state in ('running', 'interrupting') for r in runtimes),
            live=sum(r.adapter.connected for r in runtimes),
            pending=sum(len(r.permissions) + len(r.questions) for r in runtimes),
            last_session={k: sessions[0][k] for k in ('id', 'title', 'updated_at', 'preview')} if sessions else None,
        )

    def running_rows(self):
        rows = []
        for sid, runtime in list(self.runtimes.items()):
            session = self.session_view(sid)
            if session['state'] not in ('running', 'interrupting') and not session['pending']:
                continue
            agent = self.manager.agent(session['agent_id'])
            rows.append(dict(
                module='agents', kind=self.kind, session_id=sid, agent_name=agent.name, avatar=agent.avatar,
                **{k: session[k] for k in ('agent_id', 'title', 'state', 'pending', 'unread', 'updated_at', 'preview', 'cwd')},
            ))
        return rows

    def prepare(self, sid):
        runtime = self.runtime(sid)
        if runtime.warm_future is None or runtime.warm_future.done():
            runtime.warm_future = runtime.submit('prepare')
        return runtime.warm_future

    def on_session_created(self, session):
        self.manager.session_state(session['id'])
        self.prepare(session['id'])

    def mark_read(self, sid):
        if self.manager.store.sessions[sid].get('unread'):
            self.manager.store.update(sid, unread=False)
            if sid in self.runtimes:
                self.runtimes[sid].emit({'type': 'session', 'session': self.session_view(sid)})
            self.manager.session_state(sid)
        return self.session_view(sid)

    def items(self, sid):
        return self.runtime(sid).items.items

    def live_items(self, sid):
        return self.runtime(sid).items.items

    def waiting(self, sid):
        rt = self.runtime(sid)
        return bool(rt.permissions or rt.questions)

    async def ws_session(self, ws, sid):
        await adapter_session_socket(ws, sid, self.manager)

    async def run_turn(self, sid, prompt, *, uploads=(), model='', effort=''):
        future = self.runtime(sid).enqueue(prompt, attachments=list(uploads), steer=False, model=model, effort=effort)
        return await asyncio.shield(future)

    def start_turn(self, sid, prompt, *, uploads=(), model='', effort=''):
        self.runtime(sid).enqueue(prompt, attachments=list(uploads), steer=False, model=model, effort=effort)
        return sid

    async def wait_turn(self, sid):
        future = self.runtime(sid).last_future
        if future is None: raise ValueError('No turn has been submitted')
        return await asyncio.shield(future)

    async def send(self, sid, prompt, interrupt=False):
        return self.runtime(sid).enqueue(prompt, now=interrupt)

    def deliver(self, sid, text, uploads=(), prefix=''):
        full = prefix + text if text else prefix.strip()
        future = self.runtime(sid).enqueue(full, attachments=list(uploads))
        return future.item_id

    async def stop(self, sid):
        await self.runtime(sid).submit('interrupt')

    async def sleep(self, sid):
        runtime = self.runtime(sid)
        if runtime.active or runtime.queued or runtime.state not in ('offline', 'idle'):
            raise HTTPException(409, 'Session is running')
        await runtime.submit('sleep')
        return self.session_view(sid)

    async def connect(self, sid, fresh=False):
        runtime = self.runtime(sid)
        if fresh and (runtime.active or runtime.queued or runtime.state not in ('offline', 'idle')):
            raise HTTPException(409, 'Session is running')
        await runtime.submit('reconnect' if fresh else 'connect')
        return self.session_view(sid)

    async def set_option(self, sid, config_id, value):
        await self.runtime(sid).submit('set_config', dict(config_id=config_id, value=value))

    async def set_mode(self, sid, mode_id):
        await self.runtime(sid).submit('set_mode', dict(mode_id=mode_id))

    async def control(self, sid, command, value=None):
        if command == 'interrupt':
            return await self.stop(sid)
        if command == 'set_mode':
            return await self.set_mode(sid, value)
        if command == 'set_config':
            cid, val = value
            return await self.set_option(sid, cid, val)
        if command in ('set_model', 'set_effort'):
            session = self.session_view(sid)
            if not session.get('config_options'):
                await self.connect(sid)
                session = self.session_view(sid)
            category = 'model' if command == 'set_model' else 'thought_level'
            opt = next((o for o in (session.get('config_options') or []) if o.get('category') == category), None)
            if not opt: raise ValueError(f'{command} is not supported by this agent')
            return await self.set_option(sid, opt['id'], value)
        if command == 'compact':
            session = self.session_view(sid)
            if any(c.get('name') == 'compact' for c in (session.get('commands') or [])):
                await self.send(sid, '/compact')
                return
            raise ValueError('Compact is not supported by this agent')
        raise ValueError('Unknown command')

    def permission_reply(self, sid, pid, decision=None, message='', answers=None, mode=None, option_id=None):
        runtime = self.runtimes.get(sid)
        if runtime is None or pid not in runtime.permissions: return False
        if option_id is None and decision is not None:
            req, _ = runtime.permissions[pid]
            opts = req.get('options') or []
            if decision == 'allow':
                pick = next((o['option_id'] for o in opts if o.get('kind') in ('allow_once', 'allow_always')), None)
                option_id = pick
            else:
                pick = next((o['option_id'] for o in opts if o.get('kind') in ('reject_once', 'reject_always')), None)
                option_id = pick
        runtime.reply_permission(pid, option_id)
        return True

    def question_reply(self, sid, pid, answers):
        runtime = self.runtimes.get(sid)
        if runtime is None or pid not in runtime.questions: return False
        runtime.reply_question(pid, answers)
        return True

    async def search(self, agent, query, limit=50):
        needle = query.strip().lower()
        if not needle: return []
        results = []
        for session in sorted(self.manager.store.sessions.values(), key=lambda s: s['updated_at'], reverse=True):
            if session['agent_id'] != agent.id: continue
            title = session.get('title') or ''
            if needle in title.lower():
                results.append({'session': self.session_view(session['id']), 'snippet': title})
            else:
                for item in self.manager.store.load_items(session['id']):
                    text = item.get('text', '') or (item.get('result') or {}).get('content', '')
                    at = text.lower().find(needle)
                    if at >= 0:
                        results.append({'session': self.session_view(session['id']), 'snippet': text[max(0, at - 60):at + 140]})
                        break
            if limit and len(results) >= limit: break
        return results

    async def delete_session(self, sid, purge=False):
        if sid in self.runtimes:
            await self.runtimes[sid].close()
        self.runtimes.pop(sid, None)

    async def importable(self, agent):
        raise HTTPException(400, f'Agent kind "{self.kind}" does not support importing sessions')

    async def import_sessions(self, agent, ids):
        raise HTTPException(400, f'Agent kind "{self.kind}" does not support importing sessions')

    async def models(self, agent): return []
    def cached_models(self, aid): return []
    def options(self, agent): return dict(config_options=[], modes=None, updated_at=None)
    async def refresh_options(self, agent): return await self.test(agent)
    def reconfigure(self, aid=None): pass

    async def reap(self, timeout_sec):
        if timeout_sec <= 0: return
        for runtime in list(self.runtimes.values()):
            if runtime.state == 'idle' and not runtime.keepalive and not runtime.queued and time.monotonic() - runtime.last_activity > timeout_sec:
                try: await runtime.submit('sleep')
                except Exception: pass

    async def shutdown(self):
        await asyncio.gather(*(runtime.close() for runtime in list(self.runtimes.values())), return_exceptions=True)
        self.runtimes.clear()
