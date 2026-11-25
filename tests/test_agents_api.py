def test_crud_reorder_md(logged,tmp_path):
    cwd=tmp_path/'work'; cwd.mkdir()
    response=logged.post('/api/agents',json={'name':'Test Agent','cwd':str(cwd)})
    assert response.status_code==200,response.text
    aid=response.json()['id']; assert aid=='test-agent'
    assert logged.post('/api/agents',json={'name':'Test Agent','cwd':str(cwd)}).status_code==409
    assert logged.patch(f'/api/agents/{aid}',json={'description':'hello'}).json()['description']=='hello'
    assert logged.patch(f'/api/agents/{aid}',json={'effective':{'model':'fake'},'override_groups':['model'],
                                                  'model':'opus'}).json()['effective']['model']=='opus'
    assert 'effective' not in logged.app.state.config.doc['agents'][1]
    assert logged.patch(f'/api/agents/{aid}',json={'id':'other'}).status_code==400
    assert logged.post('/api/agents/reorder',json={'ids':[aid,'claude']}).status_code==200
    assert logged.get('/api/agents').json()[0]['id']==aid
    assert logged.post('/api/agents/reorder',json={'orders':{'claude':1,aid:3}}).status_code==200
    assert [a['id'] for a in logged.get('/api/agents').json()]==['claude',aid]
    assert logged.put(f'/api/agents/{aid}/claude-md',json={'content':'inherit'}).json()['path']==str(cwd/'CLAUDE.md')
    logged.patch(f'/api/agents/{aid}',json={'claude_md':'custom'})
    assert logged.put(f'/api/agents/{aid}/claude-md',json={'content':'custom'}).json()['path'].endswith(f'agents/profiles/{aid}/CLAUDE.md')
    assert logged.delete(f'/api/agents/{aid}').json()=={'ok':True}

def test_avatar_limits(logged,tmp_path):
    aid=logged.post('/api/agents',json={'name':'Avatar','cwd':str(tmp_path)}).json()['id']
    url=f'/api/agents/{aid}/avatar'
    assert logged.post(url,files={'file':('a.txt',b'x','text/plain')}).status_code==415
    assert logged.post(url,files={'file':('a.png',b'x'*(2*1024*1024+1),'image/png')}).status_code==413
    assert logged.post(url,files={'file':('a.png',b'PNG','image/png')}).json()['avatar']=='file'
    assert logged.get(url).content==b'PNG'

def test_global_mcp(logged,tmp_path,monkeypatch):
    monkeypatch.setenv('HOME',str(tmp_path))
    path=tmp_path/'.claude.json'
    expected={'path':str(path),'servers':{}}
    assert logged.get('/api/mcp/global').json()==expected
    for content in ('not json','{}','{"mcpServers":null}'):
        path.write_text(content)
        assert logged.get('/api/mcp/global').json()==expected
    path.write_text('{"mcpServers":{"fetch":{"type":"http","url":"https://mcp.test"}},"other":true}')
    response=logged.get('/api/mcp/global')
    assert response.status_code==200
    assert response.json()=={'path':str(path),'servers':{'fetch':{'type':'http','url':'https://mcp.test'}}}
    logged.cookies.clear()
    assert logged.get('/api/mcp/global').status_code==401

def test_groups(logged,tmp_path):
    assert logged.get('/api/groups').json()=={'groups':[]}
    assert logged.put('/api/groups',json={'groups':['Work','Home']}).json()=={'groups':['Work','Home']}
    assert logged.put('/api/groups',json={'groups':['A','A']}).status_code==422
    assert logged.patch('/api/agents/claude',json={'group':'Nope'}).status_code==422
    assert logged.patch('/api/agents/claude',json={'group':'Work'}).json()['group']=='Work'
    aid=logged.post('/api/agents',json={'name':'G','cwd':str(tmp_path),'group':'Home'}).json()['id']
    more=logged.post('/api/more-agents/agents',json={'kind':'acp','name':'Remote','host':'127.0.0.1','port':9000,'group':'Work'}).json()
    assert more['group']=='Work'
    logged.put('/api/groups',json={'groups':['Job'],'renames':{'Work':'Job'}})
    agents={a['id']:a['group'] for a in logged.get('/api/agents').json()}
    assert agents=={'claude':'Job',aid:''}
    assert logged.get(f'/api/more-agents/agents/{more["id"]}').json()['group']=='Job'
    logged.put('/api/groups',json={'groups':[]})
    assert logged.get(f'/api/more-agents/agents/{more["id"]}').json()['group']==''
    store=logged.app.state.config
    store.load()
    assert store.config.groups==[]


def test_more_agents_legacy_groups_migrated(tmp_path):
    from server.app import create_app
    cfg_dir = tmp_path / 'config'
    cfg_dir.mkdir(parents=True)
    (cfg_dir / 'more_agents.toml').write_text('groups = ["Remote", "Lab"]\n\n[server]\nidle_timeout_min = 10\n')
    app = create_app(tmp_path)
    assert app.state.agents.groups() == ['Remote', 'Lab']
    assert 'groups' not in (cfg_dir / 'more_agents.toml').read_text()

def test_create_without_model_override(logged,tmp_path):
    # The new-agent form sends empty model/effort when the model group follows the global defaults.
    response=logged.post('/api/agents',json={'name':'Plain','cwd':str(tmp_path),'model':'','effort':'','override_groups':[]})
    assert response.status_code==200,response.text
    body=response.json()
    assert body['model'] and body['effort']
    assert body['effective']['model']==logged.app.state.config.config.defaults.model

def test_override_off_drops_values(logged,tmp_path):
    aid=logged.post('/api/agents',json={'name':'Perm','cwd':str(tmp_path)}).json()['id']
    on=logged.patch(f'/api/agents/{aid}',json={'override_groups':['permissions'],'permission_mode':'acceptEdits'}).json()
    assert on['effective']['permission_mode']=='acceptEdits'
    off=logged.patch(f'/api/agents/{aid}',json={'override_groups':[],'permission_mode':'acceptEdits'}).json()
    entry=next(e for e in logged.app.state.config.doc['agents'] if e['id']==aid)
    assert 'permission_mode' not in entry
    assert off['effective']['permission_mode']==logged.app.state.config.config.defaults.permission_mode

def test_options_key_ignores_session_fields():
    from claude_agent_sdk import ClaudeAgentOptions
    from server.options import options_key
    a=ClaudeAgentOptions(system_prompt='x',resume='r1',can_use_tool=lambda *a:None)
    assert options_key(a)==options_key(ClaudeAgentOptions(system_prompt='x',resume='r2'))
    assert options_key(a)!=options_key(ClaudeAgentOptions(system_prompt='y'))
