"""Service lifecycle. Script workers live in separate systemd scopes; wake tasks start Claude sessions."""
import asyncio
import json
import os
import logging
import sqlite3
import time
from datetime import datetime
from ..config import DEFAULT_WAKE_HEADER
from .config import config_file, resolved, ensure_dirs
from .db import DB
from .scheduler import Scheduler, compute_next_run
from .tasks import CreateTask, create_fields, description, view, wake_fields, wake_value

log = logging.getLogger('automations.wake')


class Keep(dict):
    def __missing__(self, key): return '{' + key + '}'


class Automations:
    def __init__(self, core, config):
        self.core, self.config = core, config
        self.cfg = resolved(config.data, core.paths.root)
        ensure_dirs(self.cfg)
        self.db = DB(self.cfg['data_dir'])
        self.scheduler = Scheduler(self.cfg, self.db)
        self.runner = self.scheduler.runner
        self.scheduler.wakes = self
        self.connection = self.loop = None
        self.wake_running, self.pending = set(), set()

    def emit(self):
        self.core.emit({'type': 'automations_changed', 'module': 'automations'})

    async def startup(self):
        self.loop = asyncio.get_running_loop()
        self.db.recover_interrupted_runs()
        self.connection = sqlite3.connect(self.db.path)
        self.version = self.connection.execute('PRAGMA data_version').fetchone()[0]
        self.scheduler.start()

    async def shutdown(self):
        await asyncio.to_thread(self.scheduler.stop)
        for task in list(self.pending): task.cancel()
        if self.connection: self.connection.close()

    async def poll(self):
        while True:
            await asyncio.sleep(1)
            version = self.connection.execute('PRAGMA data_version').fetchone()[0]
            if version != self.version:
                self.version = version
                self.emit()

    # ---- wake tasks ----
    def agent_ids(self):
        return {a.id for a in self.core.modules['agents'].all_agents()}

    def wake_targets(self):
        return self.agent_ids()

    async def create(self, body):
        """Create a task from a CreateTask body (wake or script fields); returns its id."""
        if body.action == 'wake':
            fields = wake_fields(body, self.wake_targets(), self.db.get_task_by_name)
        else:
            if self.db.get_task_by_name(body.name.strip()): raise ValueError('Task name already exists')
            fields = create_fields(self.cfg, body)
        tid = self.db.create_task(**fields)
        fresh = self.db.get_task(tid)
        self.db.update_task(tid, next_run_at=compute_next_run(fresh) if fresh['enabled'] else None)
        if fresh['task_kind'] == 'one_off' and fresh['one_off_trigger'] == 'immediate':
            await asyncio.to_thread(self.scheduler.run_one_off_now, fresh)
        self.emit()
        return tid

    def busy(self, task_id): return task_id in self.wake_running

    def fire_sync(self, task, trigger):
        """Scheduler-thread entry: fire a wake on the event loop and return its run id."""
        return asyncio.run_coroutine_threadsafe(self.fire(task, trigger), self.loop).result()

    def header(self, task, wake, run):
        template = self.core.modules['agents'].settings().get('wake_header') or DEFAULT_WAKE_HEADER
        values = dict(title=task['description'] or task['name'], task_id=task['id'], run=run,
                      max_runs=f"/{wake['max_runs']}" if wake.get('max_runs') else '',
                      source_session_id=wake.get('source_session_id') or 'none',
                      now=datetime.now().astimezone().isoformat(timespec='minutes'))
        try: return template.format_map(Keep(values))
        except (ValueError, IndexError): return DEFAULT_WAKE_HEADER.format_map(Keep(values))

    async def fire(self, task, trigger):
        tid, wake = task['id'], json.loads(task['wake'])
        if trigger in ('cron', 'interval') and wake.get('until') and time.time() >= wake['until']:
            self.db.update_task(tid, enabled=0, next_run_at=None); return None
        run_id = self.db.create_run(tid, trigger, None)
        self.wake_running.add(tid)
        try:
            prompt = self.header(task, wake, self.db.count_runs(tid)) + '\n\n' + wake['prompt']
            agent = self.core.modules['agents'].agent(wake['agent_id'])
            cwd = wake.get('cwd') or (None if agent.kind == 'claude' else agent.cwd)
            parent = dict(module='agents', session_id=wake['source_session_id']) if wake.get('source_session_id') else None
            sid = self.core.bridge.start_agent(
                wake['agent_id'], prompt, cwd=cwd, title=task['description'] or task['name'],
                origin='wake', parent=parent)
        except Exception:
            log.exception('wake task %s failed to start', tid)
            self.finished(task, run_id, -1); raise
        self.db.set_run_session(run_id, sid)
        self.db.update_task(tid, last_run_at=time.time())
        self.limit(task, wake)
        watcher = asyncio.create_task(self.watch(task, run_id, sid))
        self.pending.add(watcher); watcher.add_done_callback(self.pending.discard)
        self.emit()
        return run_id

    async def watch(self, task, run_id, sid):
        code = 1
        try: code = 1 if (await self.core.bridge.wait_agent(sid) or {}).get('is_error') else 0
        except Exception: log.exception('wake task %s run %s failed', task['id'], run_id)
        finally: self.finished(task, run_id, code)

    def finished(self, task, run_id, code):
        self.wake_running.discard(task['id'])
        self.db.finish_run(run_id, code)
        if task['task_kind'] == 'one_off': self.db.complete_one_off(task['id'], code)
        self.emit()

    def limit(self, task, wake):
        """Disable a recurring wake once it reached max_runs or its until time."""
        if task['task_kind'] == 'one_off': return
        if (wake.get('max_runs') and self.db.count_runs(task['id']) >= wake['max_runs']) or \
           (wake.get('until') and time.time() >= wake['until']):
            self.db.update_task(task['id'], enabled=0, next_run_at=None)

    async def stop_wake(self, task):
        run = self.db.get_open_run(task['id'])
        if not run or not run['session_id']: return False
        await self.core.bridge.stop('agents', run['session_id']); return True

    # Public API for the built-in MCP wake tools.
    async def create_wake(self, agent_id, title, prompt, *, cwd=None, at=None, every=None, cron=None,
                          source_session_id=None, max_runs=None, until=None):
        """at: epoch (one-off); every: seconds or cron: expression (recurring). Returns the task view."""
        wake = dict(agent_id=agent_id, prompt=prompt, source_session_id=source_session_id,
                    max_runs=max_runs, until=until, cwd=cwd)
        if at is not None: kind = dict(task_kind='one_off', one_off_trigger='scheduled', scheduled_at=at)
        else: kind = dict(schedule_type='cron', schedule_value=cron) if cron else dict(schedule_type='interval', schedule_value=str(every))
        tid = await self.create(CreateTask(action='wake', description=title, wake=wake, **kind))
        return view(self.db.get_task(tid), self.wake_running)

    def list_wakes(self, agent_id):
        rows = []
        for t in self.db.list_tasks():
            if t['action'] != 'wake': continue
            w = json.loads(t['wake'])
            if w['agent_id'] == agent_id:
                rows.append(view(t, self.wake_running))
        return rows

    def cancel_wake(self, agent_id, task_id):
        task = next((t for t in self.list_wakes(agent_id) if t['id'] == task_id), None)
        if task is None: raise ValueError('Wake not found for this agent')
        if task['task_kind'] == 'one_off':
            if not self.db.cancel_one_off(task_id): raise ValueError('Wake is not pending')
        else: self.db.update_task(task_id, enabled=0, next_run_at=None)
        self.emit()

    # ---- memory dream wake tasks ----
    @staticmethod
    def dream_name(agent_id):
        return f'dream-{agent_id}'

    def _dream_row(self, agent_id):
        task = self.db.get_task_by_name(self.dream_name(agent_id))
        if not task or task.get('action') != 'wake': return None
        try: wake = json.loads(task['wake'] or '{}')
        except ValueError: return None
        return task if wake.get('agent_id') == agent_id else None

    def get_dream(self, agent_id):
        task = self._dream_row(agent_id)
        if not task: return None
        full = next((t for t in self.db.list_tasks() if t['id'] == task['id']), task)
        row = view(full, self.wake_running)
        return {
            'enabled': bool(row['enabled']),
            'task_id': row['id'],
            'name': row['name'],
            'schedule_type': row['schedule_type'],
            'schedule_value': row['schedule_value'],
            'next_run_at': row.get('next_run_at'),
            'last_run_at': row.get('last_run_at'),
            'last_exit_code': row.get('last_exit_code'),
            'running': row['running'],
            'prompt': (row.get('wake') or {}).get('prompt', ''),
        }

    async def enable_dream(self, agent_id, title, prompt, *, cron, cwd=None):
        existing = self._dream_row(agent_id)
        wake = dict(agent_id=agent_id, prompt=prompt, cwd=cwd)
        if existing:
            self.update_wake(agent_id, existing['id'], title=title, wake=wake, timing=(None, None, cron))
        else:
            await self.create(CreateTask(
                name=self.dream_name(agent_id), action='wake', description=title,
                task_kind='recurring', schedule_type='cron', schedule_value=cron,
                enabled=True, wake=wake,
            ))
        return self.get_dream(agent_id)

    def disable_dream(self, agent_id):
        existing = self._dream_row(agent_id)
        if not existing: return False
        if existing['running_pid'] or self.busy(existing['id']):
            raise ValueError('Dream task is currently running')
        self.db.delete_task(existing['id'])
        self.emit()
        return True

    async def run_dream_now(self, agent_id):
        existing = self._dream_row(agent_id)
        if not existing: return None
        if existing['running_pid'] or self.busy(existing['id']):
            raise ValueError('Dream task is already running')
        run_id = await self.fire(existing, 'manual')
        run = self.db.get_run(run_id) if run_id is not None else None
        return {'task_id': existing['id'], 'run_id': run_id, 'session_id': run['session_id'] if run else None}

    def update_wake(self, agent_id, task_id, *, title=None, wake=None, timing=None):
        """Edit a pending/enabled wake. timing: (at, every, cron) from the wake tools, or None to keep the schedule."""
        task = next((t for t in self.list_wakes(agent_id) if t['id'] == task_id), None)
        if task is None: raise ValueError('Wake not found for this agent')
        if task_id in self.wake_running and task['task_kind'] == 'one_off': raise ValueError('Wake is running')
        fields = {}
        if title: fields['description'] = description(title)
        if wake is not None: fields['wake'] = wake_value(wake, self.wake_targets())
        if timing:
            at, every, cron = timing
            if at is not None:
                fields.update(task_kind='one_off', schedule_type='once', schedule_value=None, scheduled_at=at,
                              one_off_trigger='scheduled', one_off_state='pending', enabled=1)
            else:
                fields.update(task_kind='recurring', schedule_type='cron' if cron else 'interval',
                              schedule_value=cron or str(every), scheduled_at=None, one_off_trigger=None,
                              one_off_state=None, enabled=1)
        self.db.update_task(task_id, **fields)
        fresh = self.db.get_task(task_id)
        if timing:
            self.db.update_task(task_id, next_run_at=compute_next_run(fresh) if fresh['enabled'] else None)
        self.emit()
        return view(self.db.get_task(task_id), self.wake_running)

    def prune(self):
        """Delete finished runs older than log_retention_days and their log files; keeps each task's last run."""
        days = self.cfg.get('log_retention_days') or 0
        if days <= 0: return 0
        paths = self.db.prune_runs(time.time() - days*86400)
        for path in paths:
            try: os.unlink(path)
            except OSError: pass
        # Log files no run points to any more (deleted tasks, crashes) also go once they are old enough.
        keep = self.db.log_paths()
        cutoff = time.time() - days*86400
        try:
            with os.scandir(self.cfg['logs_dir']) as entries:
                for entry in entries:
                    if entry.is_file() and entry.path not in keep and entry.stat().st_mtime < cutoff:
                        try: os.unlink(entry.path)
                        except OSError: pass
        except OSError: pass
        if len(paths) > 1000: self.db.vacuum()
        return len(paths)

    async def pruner(self):
        while True:
            try:
                removed = await asyncio.to_thread(self.prune)
                if removed: log.info('Pruned %d old automation runs', removed)
            except Exception: log.exception('Run pruning failed')
            await asyncio.sleep(3600)

    async def changed(self):
        self.cfg.update(resolved(self.config.data, self.core.paths.root))
        ensure_dirs(self.cfg)
        self.emit()


def mount(app, core):
    from .routes import router
    config = config_file(core)
    manager = Automations(core, config)
    core.modules['automations'] = manager
    app.include_router(router(core, manager))
    config.on_change(manager.changed)
    core.on_startup(manager.startup)
    core.background(config.watch)
    core.background(manager.poll)
    core.background(manager.pruner)
    core.on_shutdown(manager.shutdown)
