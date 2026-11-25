"""Unified session index, local transcript items, uploads, profiles and metadata caches."""
import asyncio
import base64
import json
import mimetypes
import os
import re
import shutil
from pathlib import Path
from uuid import uuid4
from fastapi import HTTPException
from ..paths import atomic_write
from .config import now

IMAGE_MIMES = {'image/png', 'image/jpeg', 'image/gif', 'image/webp'}
_UNSET = object()


def safe_name(name):
    return re.sub(r'[^A-Za-z0-9._-]', '_', Path(name or 'file').name)[:80] or 'file'


def page_items(items, before=None, limit=200):
    limit = max(1, min(limit, 200))
    end = next((i for i, item in enumerate(items) if item['id'] == before), len(items)) if before else len(items)
    start = max(0, end - limit)
    return {'items': items[start:end], 'has_more': start > 0}


class AgentStore:
    """Single source of truth for all agent sessions, uploads, profiles, items and caches."""

    def __init__(self, paths):
        self.paths = paths
        self.root = paths.agents_root
        self.profiles = paths.agents
        self.items_dir = paths.items
        self.uploads_dir = paths.uploads
        self.options_dir = paths.cache / 'options'
        self.models_dir = paths.cache / 'models'
        self.data = json.loads(paths.sessions.read_text()) if paths.sessions.exists() else {'sessions': {}, 'uploads': {}}
        self.data.setdefault('sessions', {})
        self.data.setdefault('uploads', {})
        # Ensure every session carries `kind` (existing legacy sessions default to 'claude').
        dirty = False
        for s in self.data['sessions'].values():
            if 'kind' not in s:
                s['kind'] = 'claude'
                dirty = True
        if not paths.sessions.exists() or dirty:
            self.save()

    @property
    def sessions(self):
        return self.data['sessions']

    @property
    def uploads(self):
        return self.data['uploads']

    def save(self):
        atomic_write(self.paths.sessions, json.dumps(self.data, ensure_ascii=False, indent=2))

    def create_session(self, agent_id, kind, title='', *, cwd=None, origin='ui', parent=None, extra=None, sid=None, **extras):
        sid = sid or str(uuid4())
        if kind == 'claude':
            session = dict(
                id=sid, agent_id=agent_id, kind='claude', sdk_session_id=None, title=title, preview='',
                created_at=now(), updated_at=now(), total_cost_usd=0.0, turns=0, unread=False,
                fork_of=None, imported=False, origin=origin, parent=parent, extra=extra,
                overrides={'model': None, 'effort': None, 'permission_mode': None}, context=None,
            )
            if cwd is not None:
                session['cwd'] = cwd
        else:
            session = dict(
                id=sid, agent_id=agent_id, kind=kind, cwd=cwd or '~', remote_id=None, title=title, preview='',
                created_at=now(), updated_at=now(), turns=0, unread=False, origin=origin,
                parent=parent, config_options=[], modes=None, commands=[], context=None,
            )
        session.update(extras)
        self.sessions[sid] = session
        self.save()
        return session

    def update(self, sid, **values):
        self.sessions[sid].update(values)
        self.sessions[sid]['updated_at'] = now()
        self.save()
        return self.sessions[sid]

    def delete_session(self, sid):
        self.remove_uploads(sid)
        self.sessions.pop(sid, None)
        (self.items_dir / f'{sid}.jsonl').unlink(missing_ok=True)
        self.save()

    # Local JSONL transcript items (used by adapter-based kinds: antigravity, acp, acp_stdio, codex)
    def load_items(self, sid):
        path = self.items_dir / f'{sid}.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines() if line] if path.exists() else []

    def save_items(self, sid, items):
        atomic_write(self.items_dir / f'{sid}.jsonl', ''.join(json.dumps(i, ensure_ascii=False) + '\n' for i in items))

    # Unified uploads (stored in cwd/uploads for local Claude sessions when valid, or data/agents/uploads/<sid>/)
    def upload_folder(self, sid, agent=None):
        session = self.sessions.get(sid)
        if session and session.get('kind') == 'claude' and agent is not None:
            try:
                cwd = Path(session.get('cwd') or agent.cwd).expanduser()
                if cwd.is_dir() and os.access(cwd, os.W_OK):
                    target = cwd / 'uploads'
                    target.mkdir(parents=True, exist_ok=True, mode=0o700)
                    return target
            except OSError:
                pass
        return self.uploads_dir / sid

    @staticmethod
    def _write_stream(path, source):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(path, 'wb') as out:
            shutil.copyfileobj(source, out, 1024 * 1024)
        os.chmod(path, 0o600)
        return path.stat().st_size

    async def save_upload(self, sid, file, agent=None):
        fid = uuid4().hex
        name = safe_name(getattr(file, 'filename', None) or 'file')
        folder = self.upload_folder(sid, agent)
        path = folder / f'{fid[:8]}-{name}'
        if hasattr(file, 'file') and file.file is not None:
            size = await asyncio.to_thread(self._write_stream, path, file.file)
        else:
            content = await file.read(50 * 1024 * 1024 + 1)
            if len(content) > 50 * 1024 * 1024: raise HTTPException(413, 'File is too large')
            atomic_write(path, content)
            size = len(content)
        if size > 50 * 1024 * 1024:
            path.unlink(missing_ok=True)
            raise HTTPException(413, 'File is too large')
        mime = mimetypes.guess_type(name)[0] or 'application/octet-stream'
        record = dict(id=fid, name=name, mime=mime, size=size, path=str(path.resolve()),
                      url=f'/api/uploads/{sid}/{fid}', is_image=mime in IMAGE_MIMES)
        self.uploads[fid] = {'session_id': sid, **record}
        self.save()
        return record

    async def save_upload_path(self, sid, name, source_path, agent=None):
        from types import SimpleNamespace
        with open(source_path, 'rb') as source:
            return await self.save_upload(sid, SimpleNamespace(filename=name, file=source), agent=agent)

    def get_upload(self, sid, fid):
        record = self.uploads.get(fid)
        if not record or record['session_id'] != sid:
            raise HTTPException(404, 'Upload not found')
        return record

    def remove_uploads(self, sid):
        for fid, record in list(self.uploads.items()):
            if record['session_id'] == sid:
                Path(record['path']).unlink(missing_ok=True)
                del self.uploads[fid]
        shutil.rmtree(self.uploads_dir / sid, ignore_errors=True)

    @staticmethod
    def build_claude_content(text, attachments):
        blocks = []
        if text:
            blocks.append({'type': 'text', 'text': text})
        for a in attachments:
            if a['mime'] in IMAGE_MIMES and a['size'] <= 3750000:
                blocks.append({'type': 'image', 'source': {'type': 'base64', 'media_type': a['mime'],
                               'data': base64.b64encode(Path(a['path']).read_bytes()).decode()}})
        if attachments:
            blocks.append({'type': 'text', 'text': '\n'.join('The user sent a file: ' + a['path'] for a in attachments)})
        return blocks

    # Unified avatars under data/agents/profiles/<aid>/avatar.<ext>
    def avatar_file(self, aid):
        directory = self.profiles / aid
        if not directory.is_dir(): return None
        files = sorted(directory.glob('avatar.*'))
        return files[0] if files else None

    def save_avatar(self, aid, content_type, data):
        ext = {'image/png': '.png', 'image/jpeg': '.jpg', 'image/webp': '.webp', 'image/gif': '.gif'}.get(content_type)
        if not ext: raise HTTPException(415, 'Unsupported avatar type')
        if len(data) > 2 * 1024 * 1024: raise HTTPException(413, 'Avatar is too large')
        directory = self.profiles / aid
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        for old in directory.glob('avatar.*'): old.unlink()
        atomic_write(directory / ('avatar' + ext), data)

    def delete_profile(self, aid):
        shutil.rmtree(self.profiles / aid, ignore_errors=True)
        self.delete_options(aid)
        self.delete_models(aid)

    # Cached ACP/Antigravity configOptions & modes
    def load_options(self, aid):
        path = self.options_dir / f'{aid}.json'
        if path.exists():
            try:
                data = json.loads(path.read_text())
                return {
                    'config_options': data.get('config_options') or [],
                    'modes': data.get('modes'),
                    'updated_at': data.get('updated_at'),
                }
            except (OSError, ValueError):
                pass
        for s in sorted(self.sessions.values(), key=lambda x: x.get('updated_at', ''), reverse=True):
            if s.get('agent_id') == aid and (s.get('config_options') or s.get('modes')):
                return {
                    'config_options': s.get('config_options') or [],
                    'modes': s.get('modes'),
                    'updated_at': s.get('updated_at'),
                }
        return {'config_options': [], 'modes': None, 'updated_at': None}

    def save_options(self, aid, *, config_options=_UNSET, modes=_UNSET):
        path = self.options_dir / f'{aid}.json'
        current = {'config_options': [], 'modes': None, 'updated_at': None}
        if path.exists():
            try:
                data = json.loads(path.read_text())
                current = {
                    'config_options': data.get('config_options') or [],
                    'modes': data.get('modes'),
                    'updated_at': data.get('updated_at'),
                }
            except (OSError, ValueError):
                pass
        if config_options is not _UNSET:
            current['config_options'] = config_options or []
        if modes is not _UNSET:
            current['modes'] = modes
        current['updated_at'] = now()
        atomic_write(path, json.dumps(current, ensure_ascii=False, indent=2))
        return current

    def delete_options(self, aid):
        (self.options_dir / f'{aid}.json').unlink(missing_ok=True)

    # Cached Codex models
    def load_models(self, aid):
        path = self.models_dir / f'{aid}.json'
        if path.exists():
            try: return json.loads(path.read_text())
            except (OSError, ValueError): pass
        return None

    def save_models(self, aid, models):
        atomic_write(self.models_dir / f'{aid}.json', json.dumps(models, ensure_ascii=False))

    def delete_models(self, aid):
        (self.models_dir / f'{aid}.json').unlink(missing_ok=True)
