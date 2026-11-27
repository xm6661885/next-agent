import json
from server import memory
from server.agents.kinds.claude.options import build_options
from server.config import ConfigStore, Defaults, ServerConfig
from server.paths import DataDir


def test_memory_files(logged, tmp_path, monkeypatch):
    root = tmp_path / 'claude'; monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(root))
    proj = root / 'projects' / '-w-app'; (proj / 'memory').mkdir(parents=True)
    (proj / 's.jsonl').write_text(json.dumps({'type': 'user', 'cwd': '/w/app'}) + '\n')
    (proj / 'memory' / 'MEMORY.md').write_text('- [A](a.md)\n')
    (proj / 'memory' / 'a.md').write_text('---\nname: a\ndescription: the a fact\nmetadata:\n  type: user\n---\nbody\n')
    (root / 'projects' / '-empty' / 'memory').mkdir(parents=True)
    (root / 'CLAUDE.md').write_text('global')
    l = logged.get('/api/memory').json()
    assert l['global']['path'] == 'CLAUDE.md' and len(l['projects']) == 1
    p = l['projects'][0]
    assert p['cwd'] == '/w/app' and [f['name'] for f in p['files']] == ['MEMORY.md', 'a.md']
    assert p['files'][1]['description'] == 'the a fact' and p['files'][1]['type'] == 'user'
    assert logged.get('/api/memory/file', params={'path': 'CLAUDE.md'}).json()['content'] == 'global'
    assert logged.put('/api/memory/file', json={'path': 'CLAUDE.md', 'content': 'new'}).json()['content'] == 'new'
    assert (root / 'CLAUDE.md').read_text() == 'new'
    rel = 'projects/-w-app/memory/b.md'
    assert logged.put('/api/memory/file', json={'path': rel, 'content': 'x', 'create': True}).status_code == 200
    assert logged.put('/api/memory/file', json={'path': rel, 'content': 'x', 'create': True}).status_code == 409
    assert logged.put('/api/memory/file', json={'path': 'projects/-nope/memory/b.md', 'content': 'x'}).status_code == 404
    for bad in ['../x.md', 'settings.json', 'projects/../CLAUDE.md', 'projects/a/memory/x.txt']:
        assert logged.get('/api/memory/file', params={'path': bad}).status_code == 400
    assert logged.delete('/api/memory/file', params={'path': rel}).status_code == 200
    assert not (root / 'projects' / '-w-app' / 'memory' / 'b.md').exists()


def test_memory_requires_auth(client):
    assert client.get('/api/memory').status_code == 401


def test_workspace_memory_crud_and_injection(logged, tmp_path):
    ws = tmp_path / 'bot'; ws.mkdir()
    a = logged.post('/api/agents', json={'name': 'Bot', 'kind': 'claude', 'cwd': str(ws), 'memory_mode': 'workspace'}).json()
    aid = a['id']
    assert a['memory_mode'] == 'workspace'

    # Empty initially
    listing = logged.get(f'/api/agents/{aid}/memory').json()
    assert listing['mode'] == 'workspace' and listing['supported'] is True
    assert listing['root'] == str((ws / 'memory').resolve())
    assert listing['index'] is None and listing['files'] == []

    # Create MEMORY.md and nested topic file
    r1 = logged.put(f'/api/agents/{aid}/memory/file', json={'path': 'MEMORY.md', 'content': '# Index\n- Prefer concise replies\n', 'create': True})
    assert r1.status_code == 200 and (ws / 'memory' / 'MEMORY.md').is_file()
    assert logged.put(f'/api/agents/{aid}/memory/file', json={'path': 'MEMORY.md', 'content': 'dup', 'create': True}).status_code == 409

    r2 = logged.put(f'/api/agents/{aid}/memory/file', json={
        'path': 'topics/deploy.md',
        'content': '---\nname: Deploy\ndescription: Release steps\ntype: reference\n---\nRun pytest first.\n',
        'create': True,
    })
    assert r2.status_code == 200 and r2.json()['title'] == 'Deploy'

    listing = logged.get(f'/api/agents/{aid}/memory').json()
    assert [f['path'] for f in listing['files']] == ['MEMORY.md', 'topics/deploy.md']
    assert listing['index']['lines'] == 2 and listing['index']['truncated'] is False

    # Global /api/memory includes workspace agents
    g = logged.get('/api/memory').json()
    assert any(x['id'] == aid and len(x['files']) == 2 for x in g['agents'])

    # Context injection via core.prompts includes guidance, MEMORY.md, and subfile list
    app = logged.app
    agents_mgr = app.state.agents
    cfg_store = app.state.config
    injected = memory.prompt_for(agents_mgr, cfg_store, 'agents', aid, {})
    assert str((ws / 'memory').resolve()) in injected
    assert 'Prefer concise replies' in injected
    assert 'topics/deploy.md' in injected and 'Release steps' in injected

    # Claude options disable native auto-memory in workspace mode and include workspace prompt
    agent_obj = agents_mgr.agent(aid)
    opts = build_options(agent_obj, {}, Defaults(genui=False, file_output=False), ServerConfig(password_hash='***'), None,
                         prompts=app.state.core.prompts)
    assert opts.env['CLAUDE_CODE_DISABLE_AUTO_MEMORY'] == '1'
    assert 'Prefer concise replies' in opts.system_prompt['append']

    # Updating MEMORY.md immediately changes injected prompt (for re-injection)
    logged.put(f'/api/agents/{aid}/memory/file', json={'path': 'MEMORY.md', 'content': '# Index\n- Updated rule\n'})
    injected2 = memory.prompt_for(agents_mgr, cfg_store, 'agents', aid, {})
    assert 'Updated rule' in injected2 and 'Prefer concise replies' not in injected2

    # Path validation
    for bad in ['../escape.md', '/abs.md', '.secret.md', 'topics/.hidden.md', 'note.txt']:
        assert logged.get(f'/api/agents/{aid}/memory/file', params={'path': bad}).status_code == 400
        assert logged.put(f'/api/agents/{aid}/memory/file', json={'path': bad, 'content': 'x'}).status_code == 400

    # Delete nested file cleans up empty parent subdir
    assert logged.delete(f'/api/agents/{aid}/memory/file', params={'path': 'topics/deploy.md'}).status_code == 200
    assert not (ws / 'memory' / 'topics').exists()

    # Remote TCP ACP agent does not support workspace memory
    tcp = logged.post('/api/agents', json={'name': 'Remote', 'kind': 'acp', 'host': '127.0.0.1', 'port': 9999}).json()
    tcp_mem = logged.get(f"/api/agents/{tcp['id']}/memory").json()
    assert tcp_mem['supported'] is False and tcp_mem['mode'] == 'off'
    assert logged.put(f"/api/agents/{tcp['id']}/memory/file", json={'path': 'MEMORY.md', 'content': 'x'}).status_code == 400

    # Local adapter agent (Antigravity) supports workspace memory
    agy = logged.post('/api/agents', json={'name': 'Agy', 'kind': 'antigravity', 'cwd': str(ws), 'memory_mode': 'workspace'}).json()
    assert agy['memory_mode'] == 'workspace'
    agy_mem = logged.get(f"/api/agents/{agy['id']}/memory").json()
    assert agy_mem['supported'] is True and agy_mem['mode'] == 'workspace'
    assert 'Updated rule' in memory.prompt_for(agents_mgr, cfg_store, 'agents', agy['id'], {})


def test_memory_config_and_migration(logged, tmp_path):
    form = logged.get('/api/config').json()
    assert 'memory' in form and form['memory']['max_lines'] == 200 and form['memory']['dream_cron'] == '0 4 * * *'
    assert form['default_memory_prompt'] and form['default_dream_prompt']

    updated = logged.patch('/api/config', json={'memory': {
        'prompt': 'Custom guide for {memory_dir}',
        'max_lines': 50,
        'max_chars': 2000,
        'dream_cron': '30 2 * * *',
        'dream_prompt': 'Custom dream for {agent_name}',
    }}).json()
    assert updated['memory']['max_lines'] == 50 and updated['memory']['dream_cron'] == '30 2 * * *'
    assert logged.patch('/api/config', json={'memory': {'dream_cron': 'not-a-cron'}}).status_code == 422

    # Legacy auto_memory migrates to memory_mode on load
    paths = DataDir(tmp_path / 'mig')
    store = ConfigStore(paths)
    raw = paths.agents_config.read_text().replace('memory_mode = "claude"', 'auto_memory = false')
    paths.agents_config.write_text(raw)
    store.load()
    assert store.config.agents[0].memory_mode == 'off'
    assert 'auto_memory' not in paths.agents_config.read_text()


def test_dream_wake_lifecycle(logged, tmp_path, monkeypatch):
    ws = tmp_path / 'dream-bot'; ws.mkdir()
    a = logged.post('/api/agents', json={'name': 'Dreamer', 'kind': 'claude', 'cwd': str(ws), 'memory_mode': 'workspace'}).json()
    aid = a['id']

    # Off initially
    assert logged.get(f'/api/agents/{aid}/memory').json()['dream'] is None

    # Enable Dream -> creates recurring wake task in Automations
    res = logged.put(f'/api/agents/{aid}/memory/dream', json={'enabled': True, 'cron': '15 3 * * *'}).json()
    dream = res['dream']
    assert dream['enabled'] is True and dream['name'] == f'dream-{aid}' and dream['schedule_value'] == '15 3 * * *'
    tid = dream['task_id']

    tasks = logged.get('/api/automations/tasks').json()
    assert any(t['id'] == tid and t['action'] == 'wake' and t['name'] == f'dream-{aid}' for t in tasks)

    # Deleting it in Automations turns Dream off
    assert logged.delete(f'/api/automations/tasks/{tid}').status_code == 200
    assert logged.get(f'/api/agents/{aid}/memory').json()['dream'] is None

    # Re-enable, then run Dream now (mock bridge.start_agent)
    started = []
    def fake_start(agent_id, prompt, **kw):
        started.append((agent_id, prompt, kw))
        return 'dream-sid-1'
    async def fake_wait(sid):
        return {'is_error': False}
    monkeypatch.setattr(logged.app.state.core.bridge, 'start_agent', fake_start)
    monkeypatch.setattr(logged.app.state.core.bridge, 'wait_agent', fake_wait)

    res2 = logged.put(f'/api/agents/{aid}/memory/dream', json={'enabled': True}).json()
    tid2 = res2['dream']['task_id']
    run_res = logged.post(f'/api/agents/{aid}/memory/dream/run').json()
    assert run_res['ok'] is True and run_res['session_id'] == 'dream-sid-1' and run_res['task_id'] == tid2
    assert started and started[0][0] == aid

    # Disable Dream -> deletes wake task
    logged.app.state.core.modules['automations'].wake_running.discard(tid2)
    off = logged.put(f'/api/agents/{aid}/memory/dream', json={'enabled': False}).json()
    assert off['dream'] is None
    assert not any(t['id'] == tid2 for t in logged.get('/api/automations/tasks').json())

    # Run Dream now even when scheduled Dream is off
    run_one = logged.post(f'/api/agents/{aid}/memory/dream/run').json()
    assert run_one['ok'] is True and run_one['session_id'] == 'dream-sid-1'

    # Switching memory_mode off removes any active Dream wake task
    res3 = logged.put(f'/api/agents/{aid}/memory/dream', json={'enabled': True}).json()
    tid3 = res3['dream']['task_id']
    logged.patch(f'/api/agents/{aid}', json={'memory_mode': 'off'})
    assert not any(t['id'] == tid3 for t in logged.get('/api/automations/tasks').json())
