"""One-time idempotent migration folding legacy more_agents data into unified agents."""
import json
import logging
import shutil
import sqlite3
from pathlib import Path
import tomlkit
from ..paths import atomic_write

log = logging.getLogger(__name__)
DEFAULT_PROXY_ENV = {
    'http_proxy': 'http://127.0.0.1:7890',
    'https_proxy': 'http://127.0.0.1:7890',
    'HTTP_PROXY': 'http://127.0.0.1:7890',
    'HTTPS_PROXY': 'http://127.0.0.1:7890',
    'no_proxy': 'localhost,127.0.0.1,::1',
    'NO_PROXY': 'localhost,127.0.0.1,::1',
}


def migrate_data(paths, *, convert_gemini_agy=False):
    """Fold legacy more_agents.toml + data/more_agents/ + cross-module references into unified agents."""
    report = []
    more_toml = paths.config_dir / 'more_agents.toml'
    more_root = paths.root / 'more_agents'

    # 1. Fold more_agents.toml -> agents.toml
    if more_toml.exists() and paths.agents_config.exists():
        adoc = tomlkit.parse(paths.agents_config.read_text())
        mdoc = tomlkit.parse(more_toml.read_text())
        existing_groups = list(adoc.get('groups') or [])
        for g in (mdoc.get('groups') or []):
            if isinstance(g, str) and g.strip() and g not in existing_groups:
                existing_groups.append(g)
        if existing_groups and 'groups' not in adoc:
            adoc['groups'] = tomlkit.array(existing_groups)
        elif existing_groups:
            adoc['groups'] = tomlkit.array(existing_groups)
        if 'agents' not in adoc:
            adoc['agents'] = tomlkit.aot()
        for entry in adoc['agents']:
            if 'kind' not in entry:
                entry['kind'] = 'claude'
        existing_ids = {e['id'] for e in adoc['agents']}
        for entry in (mdoc.get('agents') or []):
            plain = entry.unwrap() if hasattr(entry, 'unwrap') else dict(entry)
            aid = plain.get('id')
            if aid in existing_ids:
                log.warning('Skipping duplicate agent id %s during migration', aid)
                continue
            if convert_gemini_agy and aid == 'gemini-agy' and plain.get('kind') == 'acp_stdio':
                plain['kind'] = 'antigravity'
                plain['command'] = 'agy'
                plain['args'] = [a for a in (plain.get('args') or []) if a not in ('acp', '--process-per-session')]
                plain['process_per_session'] = True
                plain['env'] = {**DEFAULT_PROXY_ENV, **(plain.get('env') or {})}
                plain.pop('builtin_tools', None)
            adoc['agents'].append(tomlkit.item(plain))
            existing_ids.add(aid)
            report.append(f'Migrated agent {aid} ({plain.get("kind")}) into agents.toml')
        atomic_write(paths.agents_config, tomlkit.dumps(adoc))
        more_toml.unlink()
        report.append('Removed legacy more_agents.toml')
    elif convert_gemini_agy and paths.agents_config.exists():
        adoc = tomlkit.parse(paths.agents_config.read_text())
        changed = False
        for entry in adoc.get('agents', []):
            if entry.get('id') == 'gemini-agy' and entry.get('kind') == 'acp_stdio':
                entry['kind'] = 'antigravity'
                entry['command'] = 'agy'
                entry['args'] = [a for a in (entry.get('args') or []) if a not in ('acp', '--process-per-session')]
                entry['process_per_session'] = True
                env = dict(entry.get('env') or {})
                entry['env'] = {**DEFAULT_PROXY_ENV, **env}
                if 'builtin_tools' in entry: del entry['builtin_tools']
                changed = True
                report.append('Converted gemini-agy to antigravity with proxy env')
        if changed:
            atomic_write(paths.agents_config, tomlkit.dumps(adoc))

    # 2. Merge data/more_agents/ -> data/agents/
    if more_root.is_dir():
        paths.prepare()
        sessions_data = json.loads(paths.sessions.read_text()) if paths.sessions.exists() else {'sessions': {}, 'uploads': {}}
        sessions_data.setdefault('sessions', {})
        sessions_data.setdefault('uploads', {})
        for s in sessions_data['sessions'].values():
            s.setdefault('kind', 'claude')

        # Merge sessions.json
        old_sessions_path = more_root / 'sessions.json'
        if old_sessions_path.exists():
            old_sessions = json.loads(old_sessions_path.read_text())
            for sid, s in old_sessions.items():
                if convert_gemini_agy and s.get('agent_id') == 'gemini-agy' and s.get('kind') == 'acp_stdio':
                    s['kind'] = 'antigravity'
                if sid not in sessions_data['sessions']:
                    sessions_data['sessions'][sid] = s
                    report.append(f'Merged session {sid} ({s.get("agent_id")})')

        # Move items/
        old_items = more_root / 'items'
        if old_items.is_dir():
            for f in old_items.glob('*.jsonl'):
                dst = paths.items / f.name
                if not dst.exists():
                    shutil.move(str(f), str(dst))

        # Move uploads/ and register into unified sessions.json uploads index
        old_uploads = more_root / 'uploads'
        if old_uploads.is_dir():
            for sdir in old_uploads.iterdir():
                if not sdir.is_dir(): continue
                sid = sdir.name
                dst_dir = paths.uploads / sid
                dst_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                idx_file = sdir / 'index.json'
                if idx_file.exists():
                    try: idx = json.loads(idx_file.read_text())
                    except ValueError: idx = {}
                    for fid, rec in idx.items():
                        src_file = sdir / fid
                        dst_file = dst_dir / fid
                        if src_file.exists() and not dst_file.exists():
                            shutil.move(str(src_file), str(dst_file))
                        rec = dict(rec)
                        rec['path'] = str(dst_file.resolve())
                        rec['url'] = f'/api/uploads/{sid}/{fid}'
                        sessions_data['uploads'][fid] = {'session_id': sid, **rec}

        # Move avatars/ -> profiles/<aid>/avatar.<ext>
        old_avatars = more_root / 'avatars'
        if old_avatars.is_dir():
            mime_ext = {'image/png': '.png', 'image/jpeg': '.jpg', 'image/webp': '.webp', 'image/gif': '.gif'}
            for f in old_avatars.iterdir():
                if f.name.endswith('.mime') or not f.is_file(): continue
                aid = f.name
                mime_file = old_avatars / (aid + '.mime')
                ext = mime_ext.get(mime_file.read_text().strip() if mime_file.exists() else '', '.png')
                dst_dir = paths.agents / aid
                dst_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                dst = dst_dir / ('avatar' + ext)
                if not dst.exists():
                    shutil.move(str(f), str(dst))

        # Move options/ and models/ caches
        for sub, target in (('options', paths.cache / 'options'), ('models', paths.cache / 'models')):
            src_sub = more_root / sub
            if src_sub.is_dir():
                target.mkdir(parents=True, exist_ok=True, mode=0o700)
                for f in src_sub.glob('*.json'):
                    dst = target / f.name
                    if not dst.exists():
                        shutil.move(str(f), str(dst))

        atomic_write(paths.sessions, json.dumps(sessions_data, ensure_ascii=False, indent=2))
        shutil.rmtree(more_root, ignore_errors=True)
        report.append('Merged data/more_agents/ into data/agents/ and removed legacy directory')

    # 3. Rewrite channels.toml (target_kind 'more_agent' -> 'agent', prompts 'more_agent:*' -> 'agent:*')
    ch_path = paths.config_dir / 'channels.toml'
    if ch_path.exists():
        cdoc = tomlkit.parse(ch_path.read_text())
        changed = False
        for c in cdoc.get('channels', []):
            if c.get('target_kind') == 'more_agent':
                c['target_kind'] = 'agent'
                changed = True
        if 'prompts' in cdoc and isinstance(cdoc['prompts'], dict):
            for k in list(cdoc['prompts']):
                if k.startswith('more_agent:'):
                    new_k = 'agent:' + k.split(':', 1)[1]
                    cdoc['prompts'][new_k] = cdoc['prompts'].pop(k)
                    changed = True
        if changed:
            atomic_write(ch_path, tomlkit.dumps(cdoc))
            report.append('Migrated channels.toml target_kind references')

    # 4. Rewrite groupchat.toml (member kind 'more_agent' -> 'agent')
    gc_path = paths.config_dir / 'groupchat.toml'
    if gc_path.exists():
        gdoc = tomlkit.parse(gc_path.read_text())
        changed = False
        for g in gdoc.get('groups', []):
            for m in g.get('members', []):
                if m.get('kind') == 'more_agent':
                    m['kind'] = 'agent'
                    changed = True
        if changed:
            atomic_write(gc_path, tomlkit.dumps(gdoc))
            report.append('Migrated groupchat.toml member kind references')

    # 5. Rewrite automations/autotask.db wake tasks (module 'more_agents' -> 'agents')
    auto_db = paths.root / 'automations' / 'autotask.db'
    if auto_db.exists():
        with sqlite3.connect(auto_db) as conn:
            rows = conn.execute("SELECT id, wake FROM tasks WHERE action = 'wake' AND wake IS NOT NULL").fetchall()
            changed = 0
            for tid, wake_raw in rows:
                try: w = json.loads(wake_raw)
                except ValueError: continue
                if w.get('module') == 'more_agents':
                    w['module'] = 'agents'
                    conn.execute('UPDATE tasks SET wake = ? WHERE id = ?', (json.dumps(w, ensure_ascii=False), tid))
                    changed += 1
            if changed:
                conn.commit()
                report.append(f'Migrated {changed} automations wake task(s)')

    # 6. Rewrite workflow/app.db (builtin.more_agent_task -> builtin.agent_task)
    wf_db = paths.root / 'workflow' / 'app.db'
    if wf_db.exists():
        with sqlite3.connect(wf_db) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if 'workflows' in tables:
                cols = {r[1] for r in conn.execute('PRAGMA table_info(workflows)').fetchall()}
                if 'definition' in cols:
                    rows = conn.execute('SELECT id, definition FROM workflows').fetchall()
                    changed = 0
                    for wid, def_raw in rows:
                        if not def_raw or 'builtin.more_agent_task' not in def_raw: continue
                        updated = def_raw.replace('builtin.more_agent_task', 'builtin.agent_task')
                        conn.execute('UPDATE workflows SET definition = ? WHERE id = ?', (updated, wid))
                        changed += 1
                    if changed:
                        conn.commit()
                        report.append(f'Migrated {changed} workflow(s) from builtin.more_agent_task to builtin.agent_task')

    return report
