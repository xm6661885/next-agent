"""Wake-ups: schedule new sessions of the calling agent through the Automations service."""
from datetime import datetime
from croniter import croniter
from pydantic import Field
from . import Input, epoch, mcp_tool

MIN_INTERVAL, MAX_RECURRING, MIN_PROMPT = 300, 5, 80
NOTE = (' It starts a NEW session with no memory of this conversation; follow the wake-up guidance in your system '
        'prompt. Not for running scripts on a schedule (use the autotask CLI for that).')


class Create(Input):
    title: str = Field(min_length=1, max_length=200)
    prompt: str
    at: str | None = None
    in_minutes: float | None = Field(default=None, gt=0)
    every_minutes: float | None = Field(default=None, gt=0)
    cron: str | None = None
    max_runs: int | None = Field(default=None, ge=1)
    until: str | None = None


class Edit(Input):
    id: int
    title: str | None = Field(default=None, min_length=1, max_length=200)
    prompt: str | None = None
    at: str | None = None
    in_minutes: float | None = Field(default=None, gt=0)
    every_minutes: float | None = Field(default=None, gt=0)
    cron: str | None = None
    max_runs: int | None = Field(default=None, ge=1)
    until: str | None = None


class Empty(Input):
    pass


class Cancel(Input):
    id: int


def iso(ts): return datetime.fromtimestamp(ts).astimezone().isoformat(timespec='minutes') if ts else None


def schedule(t):
    if t['task_kind'] == 'one_off': return 'once at ' + iso(t['scheduled_at'])
    if t['schedule_type'] == 'interval': return f"every {float(t['schedule_value']) / 60:g} minutes"
    return t['schedule_type'] if t['schedule_type'] == 'manual' else 'cron ' + t['schedule_value']


def wake_tools(builtin, caller):
    module = caller['module']
    def service(): return builtin.core.modules['automations']

    def check_prompt(prompt):
        if len(prompt.strip()) < MIN_PROMPT:
            raise ValueError(f'prompt is too short (minimum {MIN_PROMPT} characters). The woken session knows nothing about '
                             'this conversation: include the goal and done-criteria, context (paths, commands, URLs), the '
                             'current state, concrete steps and decision rules, and how to finish and report.')

    def timing(a):
        """Validate the schedule fields of a; returns (at, every_seconds, cron) or None when none is given."""
        given = [x is not None for x in (a.at, a.in_minutes, a.every_minutes, a.cron)]
        if not any(given): return None
        if sum(given) != 1: raise ValueError('give exactly one of at, in_minutes, every_minutes or cron')
        at = epoch(a.at) if a.at else datetime.now().timestamp() + a.in_minutes * 60 if a.in_minutes else None
        if at is not None and at <= datetime.now().timestamp(): raise ValueError('at must be in the future')
        if a.every_minutes is not None and a.every_minutes * 60 < MIN_INTERVAL:
            raise ValueError(f'minimum interval is {MIN_INTERVAL // 60} minutes')
        if a.cron:
            try: it = croniter(a.cron, datetime.now().astimezone())
            except Exception: raise ValueError('invalid cron expression') from None
            first = it.get_next(float)
            if it.get_next(float) - first < MIN_INTERVAL: raise ValueError(f'minimum interval is {MIN_INTERVAL // 60} minutes')
        return at, a.every_minutes * 60 if a.every_minutes else None, a.cron

    def check_recurring_cap(skip=None):
        if sum(1 for t in service().list_wakes(caller['agent_id'], module=module)
               if t['task_kind'] == 'recurring' and t['enabled'] and t['id'] != skip) >= MAX_RECURRING:
            raise ValueError(f'at most {MAX_RECURRING} enabled recurring wakes per agent; cancel one first (wake_list)')

    async def create(a):
        check_prompt(a.prompt)
        when = timing(a)
        if when is None: raise ValueError('give exactly one of at, in_minutes, every_minutes or cron')
        at, every, cron = when
        if at is not None and (a.max_runs or a.until): raise ValueError('max_runs and until only apply to recurring wakes')
        if at is None: check_recurring_cap()
        cwd = None
        if module == 'more_agents':
            try: cwd = builtin.core.bridge.view('more_agents', caller['session_id']).get('cwd')
            except Exception: cwd = None
        t = await service().create_wake(caller['agent_id'], a.title.strip(), a.prompt, module=module, cwd=cwd,
                                        at=at, every=every, cron=cron,
                                        source_session_id=caller['session_id'], max_runs=a.max_runs,
                                        until=epoch(a.until) if a.until else None)
        return dict(id=t['id'], title=t['description'], next_run_at=iso(t['next_run_at']), kind=t['task_kind'])

    async def edit(a):
        sent = a.model_fields_set - {'id'}
        if not sent: raise ValueError('nothing to change')
        current = next((t for t in service().list_wakes(caller['agent_id'], module=module) if t['id'] == a.id), None)
        if current is None: raise ValueError('Wake not found for this agent')
        if a.prompt is not None: check_prompt(a.prompt)
        if 'title' in sent and a.title is None or 'prompt' in sent and a.prompt is None:
            raise ValueError('title and prompt cannot be null')
        when = timing(a)
        one_off = when[0] is not None if when else current['task_kind'] == 'one_off'
        wake = dict(current['wake'])
        if a.prompt is not None: wake['prompt'] = a.prompt
        if 'max_runs' in sent: wake['max_runs'] = a.max_runs          # null clears
        if 'until' in sent: wake['until'] = epoch(a.until) if a.until else None
        if one_off:
            if ('max_runs' in sent and a.max_runs) or ('until' in sent and a.until):
                raise ValueError('max_runs and until only apply to recurring wakes')
            wake['max_runs'] = wake['until'] = None
        elif current['task_kind'] == 'one_off' or not current['enabled']: check_recurring_cap(a.id)
        t = service().update_wake(caller['agent_id'], a.id, module=module, title=a.title.strip() if a.title else None, wake=wake,
                                  timing=when)
        return dict(id=t['id'], title=t['description'], kind=t['task_kind'], schedule=schedule(t),
                    next_run_at=iso(t['next_run_at']), max_runs=t['wake'].get('max_runs'),
                    until=iso(t['wake'].get('until')))

    async def listing(a):
        return [dict(id=t['id'], title=t['description'], kind=t['task_kind'], schedule=schedule(t),
                     next_run_at=iso(t['next_run_at']), runs=t['run_count'],
                     source_session_id=t['wake'].get('source_session_id'), prompt=t['wake']['prompt'][:200])
                for t in service().list_wakes(caller['agent_id'], module=module)
                if t['enabled'] and (t['task_kind'] == 'recurring' or t['one_off_state'] == 'pending')]

    async def cancel(a):
        service().cancel_wake(caller['agent_id'], a.id, module=module)
        return {'ok': True}

    return [
        mcp_tool('wake_create', 'Schedule a wake-up of your agent: at a time (at = local ISO datetime, or in_minutes) or '
                 'repeatedly (every_minutes >= 5, or a 5-field cron; optional max_runs / until as local ISO datetime). '
                 'Give exactly one of at, in_minutes, every_minutes, cron. The prompt is everything the new session gets.'
                 + NOTE, Create, create),
        mcp_tool('wake_edit', 'Edit one of your agent\'s pending or recurring wake-ups (id from wake_list). Only the '
                 'fields you pass change: title, prompt (full replacement), the schedule (at to keep it one-off or switch to '
                 'one-off; every_minutes/cron to make it recurring; give at most one of at, in_minutes, every_minutes, '
                 'cron), max_runs and until (null clears them). Same rules as wake_create.', Edit, edit),
        mcp_tool('wake_list', 'List your agent\'s pending and recurring wake-ups.' + NOTE, Empty, listing),
        mcp_tool('wake_cancel', 'Cancel a pending one-off wake-up or disable a recurring one (id from wake_list).', Cancel, cancel),
    ]
