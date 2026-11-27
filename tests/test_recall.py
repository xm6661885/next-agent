"""Unit tests for server/recall: chunking, vector index, incremental sync, error tolerance, and REST."""
import asyncio
import hashlib
import math
from pathlib import Path
import httpx
import pytest
from server.paths import DataDir
from server.recall.chunk import entry_chunks, markdown_chunks
from server.recall.config import ApiConfig, RecallConfig, config_file
from server.recall.embed import embed, embed_strict, normalize
from server.recall.index import Index
from server.recall.service import RecallService, format_block, strip_block


def fake_vec(text: str, dim: int = 16) -> list[float]:
    """Deterministic keyword-sensitive pseudo-embedding for tests."""
    vec = [0.0] * dim
    tokens = [t.strip('.,!?:;()[]{}"\'').lower() for t in text.split() if t.strip()]
    for tok in tokens or ['empty']:
        digest = hashlib.sha256(tok.encode()).digest()
        idx = digest[0] % dim
        sign = 1.0 if digest[1] % 2 == 0 else -1.0
        vec[idx] += sign * (1.0 + (digest[2] / 255.0))
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


def make_transport(counter: dict, *, fail_status: int | None = None, delay: float = 0.0, dim_override: int | None = None):
    async def handler(request: httpx.Request) -> httpx.Response:
        counter['calls'] = counter.get('calls', 0) + 1
        if delay:
            await asyncio.sleep(delay)
        if fail_status is not None:
            return httpx.Response(fail_status, text='upstream failure')
        import json
        body = json.loads(request.content.decode())
        inputs = body['input']
        dim = dim_override or body.get('dimensions') or 16
        counter['texts'] = counter.get('texts', 0) + len(inputs)
        data = [{'index': i, 'embedding': fake_vec(t, dim)} for i, t in enumerate(inputs)]
        return httpx.Response(200, json={'object': 'list', 'model': body['model'], 'data': data})
    return httpx.MockTransport(handler)


def test_markdown_chunks_frontmatter_headings_overlap():
    md = '''---
name: deploy
description: Production reverse proxy notes
type: topic
---

# Deploy

Intro paragraph about deployment.

## Reverse proxy

We use caddy instead of nginx because automatic TLS works out of the box.

```markdown
# Not a heading inside code fence
```

### Ports

''' + ('Port configuration detail sentence. ' * 30)

    chunks = markdown_chunks('topics/deploy.md', md, size=220, overlap=40)
    assert len(chunks) >= 3
    # Frontmatter stripped and description prepended to first chunk
    assert chunks[0]['text'].startswith('Production reverse proxy notes\n\n')
    assert 'type: topic' not in chunks[0]['text']
    # Headings tracked properly and fenced heading ignored
    titles = [c['title'] for c in chunks]
    assert 'Deploy' in titles
    assert 'Deploy / Reverse proxy' in titles
    assert 'Deploy / Reverse proxy / Ports' in titles
    assert not any('Not a heading' in t for t in titles)
    # Long section split with overlap
    port_chunks = [c for c in chunks if c['title'] == 'Deploy / Reverse proxy / Ports']
    assert len(port_chunks) >= 2


def test_index_insert_search_threshold_and_wipe(tmp_path):
    db = tmp_path / '.recall.db'
    idx = Index(db)
    v_caddy = normalize([1.0, 0.0, 0.0, 0.0])
    v_docker = normalize([0.0, 1.0, 0.0, 0.0])
    v_mixed = normalize([0.6, 0.8, 0.0, 0.0])
    idx.apply_sync(
        wipe=False, delete_refs=[], delete_files=[], upsert_files=[('a.md', 1, 10)],
        replace_refs={'a.md': [
            {'id': 'c1', 'ref': 'a.md', 'title': 'Caddy', 'text': 'Use caddy', 'text_hash': 'h1', 'vec': v_caddy},
            {'id': 'c2', 'ref': 'a.md', 'title': 'Docker', 'text': 'Use docker', 'text_hash': 'h2', 'vec': v_docker},
            {'id': 'c3', 'ref': 'a.md', 'title': 'Mixed', 'text': 'Caddy in docker', 'text_hash': 'h3', 'vec': v_mixed},
        ]},
        meta_updates={'model': 'm1', 'dim': '4', 'requested_dim': '4'},
    )
    hits = idx.search(v_caddy, top_k=5, min_score=0.5)
    assert [h['id'] for h in hits] == ['c1', 'c3']
    assert hits[0]['score'] == pytest.approx(1.0, abs=1e-3)
    assert hits[1]['score'] == pytest.approx(0.6, abs=1e-3)

    # Exclude works (session dedupe)
    hits2 = idx.search(v_caddy, top_k=5, min_score=0.5, exclude_ids={'c1'})
    assert [h['id'] for h in hits2] == ['c3']


async def test_service_sync_dir_incremental_excludes_memory_md_and_dotfiles(tmp_path):
    class FakeCore:
        def __init__(self, root):
            self.paths = DataDir(root)
            self.paths.prepare()
            self.modules = {}

    core = FakeCore(tmp_path / 'data')
    cfg = config_file(core)
    cfg.data.api.url = 'http://embed.local/v1'
    cfg.data.api.model = 'test-embed'
    cfg.data.api.dimensions = 16
    service = RecallService(core, cfg)
    counter = {}
    service.transport = make_transport(counter)

    mem_dir = tmp_path / 'work' / 'memory'
    (mem_dir / 'topics').mkdir(parents=True)
    (mem_dir / 'MEMORY.md').write_text('# Index\nAlways loaded index should not be embedded.')
    (mem_dir / '.hidden.md').write_text('# Hidden\nSecret dotfile')
    (mem_dir / 'topics' / 'deploy.md').write_text('# Deploy\nReverse proxy uses caddy with automatic TLS.')
    (mem_dir / 'topics' / 'db.md').write_text('# Database\nSQLite WAL mode keeps memory low.')

    db = mem_dir / '.recall.db'
    stats1 = await service.sync_dir(db, mem_dir)
    assert stats1['files'] == 2
    assert stats1['chunks'] == 2
    assert counter['texts'] == 2
    # .gitignore created automatically
    assert (mem_dir / '.gitignore').read_text().strip() == '.recall.db*'

    # Second sync without changes makes zero embed calls
    prev_calls = counter['calls']
    stats2 = await service.sync_dir(db, mem_dir)
    assert counter['calls'] == prev_calls
    assert stats2['chunks'] == 2

    # Modify only one file -> embeds only the changed chunk
    (mem_dir / 'topics' / 'db.md').write_text('# Database\nSQLite WAL mode keeps memory very low indeed.')
    await service.sync_dir(db, mem_dir)
    assert counter['calls'] == prev_calls + 1
    assert counter['texts'] == 3

    # Delete a file -> removes its chunks without embedding
    prev_calls = counter['calls']
    (mem_dir / 'topics' / 'db.md').unlink()
    stats3 = await service.sync_dir(db, mem_dir)
    assert counter['calls'] == prev_calls
    assert stats3['files'] == 1
    assert stats3['chunks'] == 1

    # Model change wipes and re-embeds
    cfg.data.api.model = 'test-embed-v2'
    stats4 = await service.sync_dir(db, mem_dir)
    assert stats4['model'] == 'test-embed-v2'
    assert counter['calls'] == prev_calls + 1


async def test_service_recall_dedupe_and_error_tolerance(tmp_path):
    class FakeCore:
        def __init__(self, root):
            self.paths = DataDir(root)
            self.paths.prepare()
            self.modules = {}

    core = FakeCore(tmp_path / 'data')
    cfg = config_file(core)
    cfg.data.api.url = 'http://embed.local/v1'
    cfg.data.api.model = 'test-embed'
    cfg.data.api.dimensions = 16
    cfg.data.retrieval.min_score = 0.2
    service = RecallService(core, cfg)
    counter = {}
    service.transport = make_transport(counter)

    mem_dir = tmp_path / 'work' / 'memory'
    (mem_dir / 'topics').mkdir(parents=True)
    (mem_dir / 'topics' / 'deploy.md').write_text('# Proxy\nCaddy reverse proxy handles automatic HTTPS.')
    db = mem_dir / '.recall.db'

    seen = set()
    res1 = await service.recall_dir(db, mem_dir, 'caddy reverse proxy', seen_ids=seen)
    assert res1 is not None
    assert len(res1['hits']) == 1
    assert '<recalled_memory' in res1['block']
    assert 'topics/deploy.md § Proxy' in res1['block']

    # Same query in same session is deduped
    res2 = await service.recall_dir(db, mem_dir, 'caddy reverse proxy', seen_ids=seen)
    assert res2 is None

    # Short query skipped
    assert await service.recall_dir(db, mem_dir, 'ok', seen_ids=set()) is None

    # API error returns None gracefully
    service.transport = make_transport({}, fail_status=503)
    assert await service.recall_dir(db, mem_dir, 'caddy reverse proxy', seen_ids=set()) is None

    # Timeout returns None gracefully
    cfg.data.api.timeout = 1.0
    service.transport = make_transport({}, delay=2.0)
    assert await service.recall_dir(db, mem_dir, 'caddy reverse proxy', seen_ids=set()) is None


def test_format_and_strip_block_roundtrip():
    hits = [
        {'ref': 'topics/deploy.md', 'title': 'Reverse proxy', 'score': 0.71, 'text': 'Uses caddy.'},
        {'ref': 'mem:abc123', 'title': '', 'score': 0.65, 'text': 'Prefers Chinese replies.'},
    ]
    block = format_block(hits)
    combined = f'{block}\n\nHow do I configure TLS?'
    cleaned, recall = strip_block(combined)
    assert cleaned == 'How do I configure TLS?'
    assert recall is not None
    assert len(recall['hits']) == 2
    assert recall['hits'][0]['ref'] == 'topics/deploy.md'
    assert recall['hits'][0]['title'] == 'Reverse proxy'
    assert recall['hits'][1]['ref'] == 'mem:abc123'
    assert recall['hits'][1]['title'] == ''


# ---------- Full-stack integration tests ----------

def test_recall_config_and_test_endpoint(logged, app):
    svc = app.state.core.recall
    # Unconfigured test fails gracefully (ok: false, no 500)
    r = logged.post('/api/recall/test')
    assert r.status_code == 200
    assert r.json()['ok'] is False

    # PATCH config sets api_key, GET masks as has_api_key
    p = logged.patch('/api/recall/config', json={
        'api': {'url': 'http://embed.local/v1', 'api_key': 'secret-123', 'model': 'qwen-embed', 'dimensions': 16},
        'retrieval': {'min_score': 0.2},
    })
    assert p.status_code == 200
    body = p.json()
    assert body['api']['has_api_key'] is True
    assert 'api_key' not in body['api']
    assert svc.config.data.api.api_key == 'secret-123'

    # PATCH omitting api_key preserves stored key
    p2 = logged.patch('/api/recall/config', json={'api': {'timeout': 10}})
    assert p2.status_code == 200
    assert p2.json()['api']['has_api_key'] is True
    assert svc.config.data.api.api_key == 'secret-123'

    # Test connection succeeds with mocked transport
    counter = {}
    svc.transport = make_transport(counter)
    t = logged.post('/api/recall/test').json()
    assert t['ok'] is True and t['dim'] == 16

    # Explicit empty string clears api_key
    p3 = logged.patch('/api/recall/config', json={'api': {'api_key': ''}})
    assert p3.status_code == 200
    assert p3.json()['api']['has_api_key'] is False
    assert svc.config.data.api.api_key == ''


def test_agent_recall_switch_matrix_rest_and_hidden_db(logged, app, tmp_path):
    svc = app.state.core.recall
    counter = {}
    svc.transport = make_transport(counter)
    logged.patch('/api/recall/config', json={
        'api': {'url': 'http://embed.local/v1', 'model': 'qwen-embed', 'dimensions': 16},
        'retrieval': {'min_score': 0.2},
    })

    ws = tmp_path / 'ws-bot'
    ws.mkdir()
    a = logged.post('/api/agents', json={
        'name': 'RecallBot', 'kind': 'claude', 'cwd': str(ws), 'memory_mode': 'workspace', 'recall': False,
    }).json()
    aid = a['id']

    # Matrix 1: global off, agent off -> not effective
    assert logged.get(f'/api/agents/{aid}/recall').json()['effective'] is False

    # Matrix 2: global off, agent on -> not effective
    logged.patch(f'/api/agents/{aid}', json={'recall': True})
    assert logged.get(f'/api/agents/{aid}/recall').json()['effective'] is False

    # Matrix 3: global on, agent on, memory_mode != workspace -> not effective
    logged.patch('/api/config', json={'recall': {'enabled': True}})
    logged.patch(f'/api/agents/{aid}', json={'memory_mode': 'claude'})
    assert logged.get(f'/api/agents/{aid}/recall').json()['effective'] is False
    assert logged.post(f'/api/agents/{aid}/recall/rebuild').status_code == 400

    # Matrix 4: global on, agent off, workspace -> not effective
    logged.patch(f'/api/agents/{aid}', json={'memory_mode': 'workspace', 'recall': False})
    assert logged.get(f'/api/agents/{aid}/recall').json()['effective'] is False

    # Matrix 5: all on -> effective
    logged.patch(f'/api/agents/{aid}', json={'recall': True})
    st = logged.get(f'/api/agents/{aid}/recall').json()
    assert st['effective'] is True and st['db'].endswith('/memory/.recall.db')

    # Write memory files, rebuild, search, and verify .recall.db* is never listed
    logged.put(f'/api/agents/{aid}/memory/file', json={'path': 'MEMORY.md', 'content': '# Index\nAlways loaded', 'create': True})
    logged.put(f'/api/agents/{aid}/memory/file', json={'path': 'topics/proxy.md', 'content': '# Proxy\nWe run caddy with automatic HTTPS.', 'create': True})

    reb = logged.post(f'/api/agents/{aid}/recall/rebuild').json()
    assert reb['ok'] is True and reb['chunks'] == 1 and reb['files'] == 1
    assert (ws / 'memory' / '.recall.db').is_file()
    assert (ws / 'memory' / '.gitignore').is_file()

    # Memory listing must never include .recall.db* or .gitignore
    mem_list = logged.get(f'/api/agents/{aid}/memory').json()
    paths = [f['path'] for f in mem_list['files']]
    assert all(not p.startswith('.') and '.recall.db' not in p for p in paths)
    assert paths == ['MEMORY.md', 'topics/proxy.md']

    sr = logged.post(f'/api/agents/{aid}/recall/search', json={'query': 'caddy HTTPS'}).json()
    assert len(sr['hits']) == 1 and sr['hits'][0]['ref'] == 'topics/proxy.md'


def test_claude_runtime_recall_ws_external_wake_dedupe_and_error(logged, app, tmp_path):
    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock
    from conftest import FakeClaudeSDKClient

    def content_text(c):
        if isinstance(c, str):
            return c
        return '\n'.join(b.get('text', '') for b in c if isinstance(b, dict) and b.get('type') == 'text')

    svc = app.state.core.recall
    svc.transport = make_transport({})
    logged.patch('/api/recall/config', json={
        'api': {'url': 'http://embed.local/v1', 'model': 'qwen-embed', 'dimensions': 16},
        'retrieval': {'min_score': 0.2, 'dedupe_session': True},
    })
    logged.patch('/api/config', json={'recall': {'enabled': True}, 'server': {'api_key': 'ext-key'}})

    ws = tmp_path / 'claude-ws'
    (ws / 'memory' / 'topics').mkdir(parents=True)
    (ws / 'memory' / 'topics' / 'proxy.md').write_text('# Reverse proxy\nUse caddy instead of nginx for TLS.')
    a = logged.post('/api/agents', json={
        'name': 'ClaudeRecall', 'kind': 'claude', 'cwd': str(ws), 'memory_mode': 'workspace', 'recall': True,
    }).json()
    aid = a['id']

    # 1) WS turn + per-session dedupe
    ws_headers = {'origin': 'http://testserver'}
    sid = logged.post(f'/api/agents/{aid}/sessions', json={'title': 'Recall WS'}).json()['id']
    with logged.websocket_connect(f'/ws/sessions/{sid}', headers=ws_headers) as ws_conn:
        ws_conn.send_json({'type': 'resume'})
        assert ws_conn.receive_json()['type'] == 'snapshot'
        assert ws_conn.receive_json()['type'] == 'resumed'
        ws_conn.send_json({'type': 'send', 'text': 'How is caddy reverse proxy set up?', 'client_id': 'c1'})
        # Wait until FakeClaudeSDKClient receives the query
        import time
        deadline = time.monotonic() + 5
        while not FakeClaudeSDKClient.instances or not FakeClaudeSDKClient.instances[-1].queries:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        cli = FakeClaudeSDKClient.instances[-1]
        sent = content_text(cli.queries[0]['message']['content'])
        assert '<recalled_memory' in sent
        assert 'topics/proxy.md § Reverse proxy' in sent
        assert sent.endswith('How is caddy reverse proxy set up?')

        # Complete turn 1
        logged.portal.call(cli.push, AssistantMessage(content=[TextBlock(text='Caddy is used.')], model='sonnet'))
        logged.portal.call(cli.push, ResultMessage(subtype='success', duration_ms=10, duration_api_ms=5, is_error=False,
                                                   num_turns=1, session_id='sdk-1', total_cost_usd=0.0, usage={}))

        # Verify user item kept original text and got recall field
        items = logged.get(f'/api/sessions/{sid}/items').json()['items']
        user_item = next(i for i in items if i['kind'] == 'user')
        assert user_item['text'] == 'How is caddy reverse proxy set up?'
        assert user_item['recall']['hits'][0]['ref'] == 'topics/proxy.md'

        # Turn 2 in same session: same chunk is deduped -> no <recalled_memory>
        ws_conn.send_json({'type': 'send', 'text': 'Tell me again about caddy reverse proxy', 'client_id': 'c2'})
        deadline = time.monotonic() + 5
        while len(cli.queries) < 2:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        sent2 = content_text(cli.queries[1]['message']['content'])
        assert '<recalled_memory' not in sent2
        logged.portal.call(cli.push, ResultMessage(subtype='success', duration_ms=5, duration_api_ms=2, is_error=False,
                                                   num_turns=1, session_id='sdk-1', total_cost_usd=0.0, usage={}))

    # 2) External API send triggers recall too
    ext = logged.post('/api/external/send', json={
        'key': 'ext-key', 'agent_id': aid, 'prompt': 'Check caddy TLS configuration',
    })
    assert ext.status_code == 200
    import time
    deadline = time.monotonic() + 5
    while len(FakeClaudeSDKClient.instances) < 2 or not FakeClaudeSDKClient.instances[-1].queries:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    ext_cli = FakeClaudeSDKClient.instances[-1]
    assert '<recalled_memory' in content_text(ext_cli.queries[0]['message']['content'])
    logged.portal.call(ext_cli.push, ResultMessage(subtype='success', duration_ms=5, duration_api_ms=2, is_error=False,
                                                   num_turns=1, session_id='sdk-ext', total_cost_usd=0.0, usage={}))

    # 3) Embed error does not break the turn and leaves no recall field
    svc.transport = make_transport({}, fail_status=500)
    sid_err = logged.post(f'/api/agents/{aid}/sessions', json={'title': 'Err'}).json()['id']
    with logged.websocket_connect(f'/ws/sessions/{sid_err}', headers=ws_headers) as ws_conn:
        ws_conn.send_json({'type': 'resume'})
        ws_conn.receive_json(); ws_conn.receive_json()
        ws_conn.send_json({'type': 'send', 'text': 'Check caddy TLS again', 'client_id': 'e1'})
        deadline = time.monotonic() + 5
        while len(FakeClaudeSDKClient.instances) < 3 or not FakeClaudeSDKClient.instances[-1].queries:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        err_cli = FakeClaudeSDKClient.instances[-1]
        assert content_text(err_cli.queries[0]['message']['content']) == 'Check caddy TLS again'
        logged.portal.call(err_cli.push, ResultMessage(subtype='success', duration_ms=5, duration_api_ms=2, is_error=False,
                                                       num_turns=1, session_id='sdk-err', total_cost_usd=0.0, usage={}))
        items = logged.get(f'/api/sessions/{sid_err}/items').json()['items']
        u = next(i for i in items if i['kind'] == 'user')
        assert 'recall' not in u


async def test_adapter_runtime_recall_and_wake_origin(tmp_path):
    from server.app import create_app
    from server.agents.kinds.adapter_runtime import AdapterSessionRuntime

    app = create_app(tmp_path / 'data')
    core = app.state.core
    agents = app.state.agents
    core.recall.transport = make_transport({})
    core.recall.config.data.api.url = 'http://embed.local/v1'
    core.recall.config.data.api.model = 'qwen-embed'
    core.recall.config.data.api.dimensions = 16
    core.recall.config.data.retrieval.min_score = 0.2
    app.state.config.update_form({'recall': {'enabled': True}})

    ws = tmp_path / 'codex-ws'
    (ws / 'memory' / 'topics').mkdir(parents=True)
    (ws / 'memory' / 'topics' / 'deploy.md').write_text('# Deploy\nCaddy handles HTTPS termination.')

    created = await agents.create_agent({
        'name': 'CodexBot', 'kind': 'codex', 'cwd': str(ws), 'memory_mode': 'workspace', 'recall': True,
    })
    aid = created['id']

    captured = []

    class FakeAdapter:
        connected = False
        closed = None

        async def connect(self): self.connected = True
        async def disconnect(self): self.connected = False
        async def interrupt(self): pass
        async def set_option(self, cid, val): pass
        async def set_mode(self, mid): pass
        async def run_turn(self, text, attachments):
            captured.append(text)
            fut = asyncio.get_running_loop().create_future()
            fut.set_result({'reason': 'end_turn'})
            return fut

    kind_obj = agents.kind('codex')
    orig_adapter = kind_obj.adapter
    kind_obj.adapter = lambda rt: FakeAdapter()
    try:
        res = await core.bridge.run_agent(aid, 'How does caddy handle HTTPS?', origin='wake')
        assert not res['is_error']
        assert len(captured) == 1
        assert '<recalled_memory' in captured[0]
        assert 'topics/deploy.md § Deploy' in captured[0]
        items = agents.items(res['session_id'])
        user_item = next(i for i in items if i['kind'] == 'user')
        assert user_item['text'] == 'How does caddy handle HTTPS?'
        assert user_item['recall']['hits'][0]['ref'] == 'topics/deploy.md'
    finally:
        kind_obj.adapter = orig_adapter
        await agents.shutdown()


async def test_chat_recall_threshold_prompt_and_provider_history(tmp_path, monkeypatch):
    from server.app import create_app
    from server.chat import providers as chat_providers
    from server.chat.routes import ConfigPatch

    app = create_app(tmp_path / 'data')
    core = app.state.core
    chat_mgr = core.modules['chat']
    core.recall.transport = make_transport({})
    core.recall.config.data.api.url = 'http://embed.local/v1'
    core.recall.config.data.api.model = 'qwen-embed'
    core.recall.config.data.api.dimensions = 16
    core.recall.config.data.retrieval.min_score = 0.2

    chat_mgr.patch_config(ConfigPatch(
        memory={'enabled': True},
        recall={'enabled': True},
        providers=[{'id': 'p1', 'name': 'P1', 'format': 'openai', 'base_url': 'http://p1.local/v1', 'api_key': 'k', 'models': ['m1']}],
    ))
    asst = chat_mgr.create_assistant({'name': 'MemChat', 'memory': True, 'recall': True, 'model': 'p1/m1'})
    aid = asst['id']

    # <= 30 entries: listed directly in system prompt; per-turn recall skipped
    records_30 = [
        {'id': f'm{i}', 'text': f'Fact number {i} about python', 'created_at': 'now', 'updated_at': 'now', 'source': 'user'}
        for i in range(30)
    ]
    chat_mgr.resources.save_memories(aid, records_30)
    sid = chat_mgr.create_session(aid)['id']
    sys_30 = chat_mgr.resolve(sid)['system_prompt']
    assert '[m0] Fact number 0 about python' in sys_30

    # > 30 entries (31): system prompt switches to per-turn recall mode
    records_31 = records_30 + [
        {'id': 'caddy1', 'text': 'Production server uses caddy reverse proxy with TLS.', 'created_at': 'now', 'updated_at': 'now', 'source': 'user'}
    ]
    chat_mgr.resources.save_memories(aid, records_31)
    sys_31 = chat_mgr.resolve(sid)['system_prompt']
    assert '[m0]' not in sys_31
    assert 'retrieved automatically on each turn' in sys_31

    # Run a chat turn and verify provider gets combined text while item keeps original text + recall
    seen_messages = []

    async def fake_stream(provider, name, messages, system, tools, effort, temp, max_tokens):
        seen_messages.append(messages)
        yield {'type': 'text', 'text': 'Got it.'}
        yield {'type': 'stop', 'reason': 'stop'}

    monkeypatch.setattr(chat_providers, 'stream', fake_stream)
    res = await chat_mgr.run_turn(sid, 'Tell me about caddy reverse proxy')
    assert not res['is_error']
    assert len(seen_messages) == 1
    sent_text = seen_messages[0][0]['content'][0]['text']
    assert '<recalled_memory' in sent_text
    assert '[mem:caddy1]' in sent_text
    assert sent_text.endswith('Tell me about caddy reverse proxy')

    items = chat_mgr.items(sid)
    user_item = next(i for i in items if i['kind'] == 'user')
    assert user_item['text'] == 'Tell me about caddy reverse proxy'
    assert user_item['recall']['hits'][0]['ref'] == 'mem:caddy1'
    assert chat_mgr.resources.recall_db_path(aid).is_file()

    # Deleting assistant removes its .recall.db
    await chat_mgr.delete_assistant(aid)
    assert not chat_mgr.resources.recall_db_path(aid).exists()
    await chat_mgr.close()
