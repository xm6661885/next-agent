import asyncio
import json
import time
from types import SimpleNamespace
import pytest

BASE='/api/automations'
PROMPT='Check the CI of PR 12 in /repo and report the result to the user through the Telegram channel.'


class Bridge:
    def __init__(self): self.calls, self.stops, self.waits = [], [], {}
    def start_agent(self, aid, prompt, **kw):
        sid=f's{len(self.calls)+1}'; self.calls.append((aid, prompt, kw)); return sid
    async def wait_agent(self, sid):
        self.waits[sid]=asyncio.get_running_loop().create_future(); return await self.waits[sid]
    async def stop(self, module, sid): self.stops.append((module, sid)); self.waits[sid].set_result({'is_error': True})


@pytest.fixture
def wake(auto):
    settings={}
    auto.core.modules['agents']=SimpleNamespace(
        all_agents=lambda:[SimpleNamespace(id='claude', kind='claude', cwd='/')],
        agent=lambda aid: SimpleNamespace(id=aid, kind='claude', cwd='/'),
        settings=lambda:settings,
    )
    auto.core.bridge=Bridge(); auto.settings=settings
    auto.manager.loop=auto.client.portal.call(get_loop)
    return auto


async def get_loop(): return asyncio.get_running_loop()


def until(predicate):
    deadline=time.time()+3
    while not predicate():
        assert time.time()<deadline; time.sleep(.01)


def create(auto, **fields):
    body={'action':'wake','description':'Check CI','schedule_type':'interval','schedule_value':'600',
          'wake':{'agent_id':'claude','prompt':PROMPT,'source_session_id':'src','max_runs':2},**fields}
    response=auto.client.post(BASE+'/tasks',json=body)
    assert response.status_code==201,response.text
    return response.json()


def test_wake_create_validation_and_view(wake):
    task=create(wake)
    assert task['action']=='wake' and task['script']=='' and task['name']=='wake-check-ci' and task['run_count']==0
    assert task['wake']=={'agent_id':'claude','prompt':PROMPT,'source_session_id':'src','max_runs':2,'until':None,'cwd':None}
    assert create(wake)['name']=='wake-check-ci-2'
    bad=lambda **w: wake.client.post(BASE+'/tasks',json={'action':'wake','wake':{'agent_id':'claude','prompt':PROMPT,**w}}).status_code
    assert bad(agent_id='nobody')==422 and bad(prompt='  ')==422
    assert wake.client.post(BASE+'/tasks',json={'action':'wake','schedule_type':'webhook','wake':{'agent_id':'claude','prompt':PROMPT}}).status_code==422
    edited=wake.client.patch(f"{BASE}/tasks/{task['id']}",json={'wake':{'prompt':'new prompt'}}).json()
    assert edited['wake']['prompt']=='new prompt' and edited['wake']['max_runs']==2


def test_wake_fires_records_session_and_disables_at_max_runs(wake):
    task=create(wake); tid=task['id']; bridge=wake.core.bridge
    wake.settings['wake_header']='#{task_id} {title} run {run}{max_runs} from {source_session_id} {unknown}'
    assert wake.client.post(f'{BASE}/tasks/{tid}/run').status_code==200
    aid,prompt,kw=bridge.calls[0]
    assert aid=='claude' and prompt==f'#{tid} Check CI run 1/2 from src {{unknown}}\n\n'+PROMPT
    assert kw==dict(title='Check CI',origin='wake',parent={'module':'agents','session_id':'src'},cwd=None)
    run=wake.db.list_runs(tid)[0]
    assert run['session_id']=='s1' and run['log_path'] is None and run['finished_at'] is None
    assert wake.client.get(f'{BASE}/tasks/{tid}').json()['running'] is True
    assert wake.client.post(f'{BASE}/tasks/{tid}/run').status_code==409
    # A due recurring wake whose previous run is still open is skipped.
    wake.db.update_task(tid,next_run_at=time.time()-1); wake.manager.scheduler._tick()
    assert len(bridge.calls)==1 and wake.db.get_task(tid)['next_run_at']>time.time()
    until(lambda: 's1' in bridge.waits)
    assert wake.client.post(f'{BASE}/tasks/{tid}/stop').status_code==200 and bridge.stops==[('agents','s1')]
    until(lambda: wake.db.get_run(run['id'])['finished_at'])
    assert wake.db.get_run(run['id'])['exit_code']==1
    wake.db.update_task(tid,next_run_at=time.time()-1); wake.manager.scheduler._tick()
    assert len(bridge.calls)==2 and bridge.calls[1][1].startswith(f'#{tid} Check CI run 2/2')
    fresh=wake.db.get_task(tid)
    assert fresh['enabled']==0 and fresh['next_run_at'] is None


def test_wake_one_off_and_service_api(wake):
    async def make(): return await wake.manager.create_wake('claude','Later',PROMPT,at=time.time()+3600,source_session_id='src')
    task=wake.client.portal.call(make)
    assert task['task_kind']=='one_off' and task['one_off_state']=='pending'
    assert [t['id'] for t in wake.manager.list_wakes('claude')]==[task['id']] and wake.manager.list_wakes('x')==[]
    assert wake.client.post(f"{BASE}/tasks/{task['id']}/start").status_code==200
    until(lambda: 's1' in wake.core.bridge.waits)
    wake.client.portal.call(lambda: wake.core.bridge.waits['s1'].set_result({'is_error':False}) or asyncio.sleep(.05))
    until(lambda: wake.db.get_task(task['id'])['one_off_state']=='completed')
    with pytest.raises(ValueError): wake.manager.cancel_wake('claude', task['id'])
    with pytest.raises(ValueError): wake.manager.cancel_wake('other', task['id'])


def test_cli_lists_wakes_and_refuses_them(wake,cli):
    task=create(wake)
    code,out=cli('list')
    assert code==0 and '[wake] Check CI' in out
    code,out=cli('run',task['name'])
    assert code==1 and 'wake tasks are managed via the web UI' in out
    code,out=cli('edit',task['name'],'--description','x')
    assert code==1 and 'wake_*' in out
    assert cli('status')[0]==0
