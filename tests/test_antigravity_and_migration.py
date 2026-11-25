"""Tests for the Antigravity agent kind, ACP protocol enhancements, and unified data migration."""
import json
import sys
from pathlib import Path
import pytest

from server.agents.config import AntigravityAgent
from server.agents.kinds.antigravity.kind import AntigravityKind
from server.agents.kinds.acp.encode import prompt as encode_prompt
from server.agents.kinds.acp.items import AcpItems
from server.agents.kinds.adapter_items import Items
from server.agents.migration import migrate_data
from server.paths import DataDir


def test_antigravity_launch_spec_flags_and_env(tmp_path):
    kind = AntigravityKind(None)
    default_agent = AntigravityAgent(id='agy1', name='Agy', cwd=str(tmp_path))
    assert default_agent.command == 'agy'
    assert default_agent.process_per_session is True
    cmd, args = kind.launch_spec(default_agent)
    assert cmd == 'agy'
    assert args == ['acp', '--process-per-session']
    assert default_agent.env == {}

    custom = AntigravityAgent(
        id='agy2', name='Agy Custom', cwd=str(tmp_path),
        process_per_session=False,
        sandbox=True,
        dangerously_skip_permissions=True,
        add_dirs=['/srv/a', '/srv/b'],
        args=['--extra', 'val'],
        env={'HTTPS_PROXY': 'http://127.0.0.1:7890'},
    )
    cmd, args = kind.launch_spec(custom)
    assert cmd == 'agy'
    assert '--process-per-session' not in args
    assert args == [
        'acp', '--sandbox', '--dangerously-skip-permissions',
        '--add-dir', '/srv/a', '--add-dir', '/srv/b', '--extra', 'val',
    ]
    assert custom.env == {'HTTPS_PROXY': 'http://127.0.0.1:7890'}


def test_antigravity_crud_via_api(logged, tmp_path):
    kinds = logged.get('/api/agents/kinds').json()
    assert [k['kind'] for k in kinds] == ['claude', 'antigravity', 'codex', 'acp', 'acp_stdio']

    res = logged.post('/api/agents', json={
        'kind': 'antigravity', 'id': 'gemini-agy', 'name': 'Gemini',
        'cwd': str(tmp_path), 'env': {'https_proxy': 'http://127.0.0.1:7890'},
    })
    assert res.status_code == 200, res.text
    body = res.json()
    assert body['kind'] == 'antigravity'
    assert body['command'] == 'agy'
    assert body['process_per_session'] is True
    assert body['env'] == {'https_proxy': 'http://127.0.0.1:7890'}

    patched = logged.patch('/api/agents/gemini-agy', json={'process_per_session': False, 'sandbox': True}).json()
    assert patched['process_per_session'] is False and patched['sandbox'] is True


def test_acp_encode_resource_link_and_items_enhancements(tmp_path):
    f = tmp_path / 'notes.bin'
    f.write_bytes(b'\x00\x01\x02')
    att = {'name': 'notes.bin', 'mime': 'application/octet-stream', 'path': str(f), 'size': f.stat().st_size, 'is_image': False}
    blocks = encode_prompt('check', [att], {}, local_cwd=True)
    assert blocks[1]['type'] == 'resource_link' and blocks[1]['uri'].startswith('file://')

    store = Items([], lambda ev: None)
    mapper = AcpItems(store)
    mapper.consume({'sessionUpdate': 'tool_call', 'toolCallId': 't1', 'title': 'Shot', 'kind': 'other', 'status': 'pending'})
    mapper.consume({
        'sessionUpdate': 'tool_call_update', 'toolCallId': 't1', 'status': 'completed',
        'content': [
            {'type': 'content', 'content': {'type': 'image', 'mimeType': 'image/png', 'data': 'AAAA'}},
            {'type': 'content', 'content': {'type': 'resource_link', 'name': 'out.txt', 'uri': 'file:///tmp/out.txt'}},
        ],
    })
    tool = next(i for i in store.items if i['kind'] == 'tool')
    assert tool['result']['images'] == ['data:image/png;base64,AAAA']
    assert 'out.txt' in tool['result']['content']
    mapper.consume({'sessionUpdate': 'compaction_update', 'status': 'completed'})
    assert any(i['kind'] == 'notice' and 'compacted' in i['text'].lower() for i in store.items)


def test_migration_merges_more_agents_and_converts_gemini_agy(tmp_path):
    paths = DataDir(tmp_path)
    paths.prepare()
    (paths.config_dir / 'agents.toml').write_text(
        'groups = ["Work"]\n\n[[agents]]\nid = "claude"\nname = "Claude"\ncwd = "/tmp"\n'
    )
    (paths.config_dir / 'more_agents.toml').write_text(
        'groups = ["Remote"]\n\n'
        '[[agents]]\nid = "gemini-agy"\nkind = "acp_stdio"\nname = "Gemini"\n'
        'command = "agyp"\nargs = ["acp"]\ncwd = "/tmp"\n\n'
        '[[agents]]\nid = "remote-mac"\nkind = "acp"\nname = "Mac"\n'
        'host = "10.0.0.1"\nport = 7700\n'
    )
    (paths.agents_root / 'sessions.json').write_text(json.dumps({
        'sessions': {'s1': {'id': 's1', 'agent_id': 'claude', 'title': 'Hi', 'updated_at': '2026-01-01T00:00:00+00:00'}},
        'uploads': {},
    }))
    ma = paths.root / 'more_agents'
    (ma / 'items').mkdir(parents=True)
    (ma / 'uploads' / 's2').mkdir(parents=True)
    (ma / 'uploads' / 's2' / 'u1').write_text('hello')
    (ma / 'uploads' / 's2' / 'index.json').write_text(json.dumps({
        'u1': {'id': 'u1', 'name': 'a.txt', 'mime': 'text/plain', 'size': 5, 'is_image': False, 'url': '/api/more-agents/uploads/s2/u1'},
    }))
    (ma / 'sessions.json').write_text(json.dumps({
        's2': {'id': 's2', 'agent_id': 'gemini-agy', 'kind': 'acp_stdio', 'title': 'G', 'updated_at': '2026-01-02T00:00:00+00:00'},
    }))
    (ma / 'items' / 's2.jsonl').write_text('{"id":"i1","kind":"text","text":"hello"}\n')
    (paths.config_dir / 'channels.toml').write_text(
        '[[channels]]\nid = "c1"\nname = "Bot"\ntarget_kind = "more_agent"\ntarget_id = "gemini-agy"\n\n[prompts]\n"more_agent:gemini-agy" = "Hi"\n'
    )
    (paths.config_dir / 'groupchat.toml').write_text(
        '[[groups]]\nid = "g1"\nname = "G"\n[[groups.members]]\nid = "m1"\nkind = "more_agent"\nref = "gemini-agy"\n'
    )

    summary = migrate_data(paths, convert_gemini_agy=True)
    assert len(summary) > 0
    assert not (paths.config_dir / 'more_agents.toml').exists()
    assert not ma.exists()

    import tomlkit
    agents_doc = tomlkit.parse((paths.config_dir / 'agents.toml').read_text())
    assert list(agents_doc['groups']) == ['Work', 'Remote']
    by_id = {a['id']: a for a in agents_doc['agents']}
    assert by_id['claude']['kind'] == 'claude'
    assert by_id['remote-mac']['kind'] == 'acp'
    g = by_id['gemini-agy']
    assert g['kind'] == 'antigravity'
    assert g['command'] == 'agy'
    assert g['process_per_session'] is True
    assert list(g['args']) == []
    assert g['env']['https_proxy'] == 'http://127.0.0.1:7890'
    assert g['env']['HTTPS_PROXY'] == 'http://127.0.0.1:7890'

    sessions_data = json.loads((paths.agents_root / 'sessions.json').read_text())
    assert set(sessions_data['sessions']) == {'s1', 's2'}
    assert sessions_data['sessions']['s2']['kind'] == 'antigravity'
    assert sessions_data['uploads']['u1']['url'] == '/api/uploads/s2/u1'
    assert (paths.items / 's2.jsonl').exists()

    ch_text = (paths.config_dir / 'channels.toml').read_text()
    assert 'target_kind = "agent"' in ch_text and '"agent:gemini-agy"' in ch_text
    gc_text = (paths.config_dir / 'groupchat.toml').read_text()
    assert 'kind = "agent"' in gc_text
