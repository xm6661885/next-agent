"""data/groupchat/<gid>/: messages.jsonl, state.json and uploads/."""
import json
import mimetypes
import re
import shutil
from pathlib import Path
from uuid import uuid4
from ..paths import atomic_write
from .config import now

IMAGE_MIMES = {'image/png', 'image/jpeg', 'image/gif', 'image/webp'}


class GroupStore:
    def __init__(self, root):
        self.root = root / 'groupchat'
        self.cache = {}    # gid -> messages
        self.states = {}   # gid -> state

    def dir(self, gid): return self.root / gid

    def messages(self, gid):
        if gid not in self.cache:
            path = self.dir(gid) / 'messages.jsonl'
            items = [json.loads(line) for line in path.read_text().splitlines() if line] if path.exists() else []
            # A restart ends streaming turns: keep partial text as stopped.
            items = [m if m.get('status') != 'streaming' else {**m, 'status': 'stopped', 'activity': ''}
                     for m in items if m.get('status') != 'streaming' or m.get('text')]
            self.cache[gid] = items
        return self.cache[gid]

    def save(self, gid):
        atomic_write(self.dir(gid) / 'messages.jsonl',
                     ''.join(json.dumps(m, ensure_ascii=False) + '\n' for m in self.messages(gid)))

    def add(self, gid, role, text='', member=None, **fields):
        message = dict(id=uuid4().hex, ts=now(), role=role, member=member, text=text, attachments=[], source='web',
                       user_name='', status='done', activity='', session_id='', error='')
        message.update(fields)
        self.messages(gid).append(message)
        self.save(gid)
        return message

    def find(self, gid, mid):
        return next((m for m in self.messages(gid) if m['id'] == mid), None)

    def remove(self, gid, mid):
        self.cache[gid] = [m for m in self.messages(gid) if m['id'] != mid]
        self.save(gid)

    def state(self, gid):
        if gid not in self.states:
            path = self.dir(gid) / 'state.json'
            self.states[gid] = {'cursors': {}, 'im_seen': [], 'im_map': {}, 'unread': False,
                                **(json.loads(path.read_text()) if path.exists() else {})}
        return self.states[gid]

    def save_state(self, gid):
        atomic_write(self.dir(gid) / 'state.json', json.dumps(self.state(gid), ensure_ascii=False))

    def upload(self, gid, name, content=None, mime='', source=None):
        """Store `content` bytes, or move the local file `source`, as an attachment."""
        fid = uuid4().hex
        name = re.sub(r'[/\\\x00]', '_', Path(name or 'file').name)[:120] or 'file'
        mime = mime or mimetypes.guess_type(name)[0] or 'application/octet-stream'
        path = self.dir(gid) / 'uploads' / fid / name
        if source is None: atomic_write(path, content)
        else:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.move(source, path)
        return dict(id=fid, name=name, mime=mime, size=path.stat().st_size, is_image=mime in IMAGE_MIMES,
                    url=f'/api/groupchat/{gid}/uploads/{fid}', path=str(path.resolve()))

    def attachment(self, gid, fid):
        folder = self.dir(gid) / 'uploads' / fid
        files = list(folder.iterdir()) if re.fullmatch(r'[0-9a-f]{32}', fid) and folder.is_dir() else []
        if not files: return None
        path = files[0]
        mime = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
        return dict(id=fid, name=path.name, mime=mime, size=path.stat().st_size, is_image=mime in IMAGE_MIMES,
                    url=f'/api/groupchat/{gid}/uploads/{fid}', path=str(path.resolve()))

    def history_dir(self, gid): return self.dir(gid) / 'history'

    def archive(self, gid):
        """Move current messages to history/<hid>.json and clear the active transcript and cursors."""
        items = list(self.messages(gid))
        summary = None
        if items:
            hid = uuid4().hex
            first_user = next((m.get('text', '').strip() for m in items if m.get('role') == 'user' and m.get('text', '').strip()), '')
            first_any = next((m.get('text', '').strip() for m in items if m.get('text', '').strip()), '')
            title = (first_user or first_any or 'Conversation').splitlines()[0][:80]
            record = {
                'id': hid,
                'created_at': items[0].get('ts') or now(),
                'archived_at': now(),
                'title': title,
                'count': len(items),
                'messages': items,
            }
            atomic_write(self.history_dir(gid) / f'{hid}.json', json.dumps(record, ensure_ascii=False))
            summary = {k: record[k] for k in ('id', 'created_at', 'archived_at', 'title', 'count')}
        self.cache[gid] = []
        self.save(gid)
        state = self.state(gid)
        state['cursors'] = {}
        state['unread'] = False
        self.save_state(gid)
        return summary

    def history_list(self, gid):
        folder = self.history_dir(gid)
        if not folder.is_dir(): return []
        out = []
        for path in folder.glob('*.json'):
            try: data = json.loads(path.read_text())
            except Exception: continue
            out.append({k: data.get(k) for k in ('id', 'created_at', 'archived_at', 'title', 'count')})
        return sorted(out, key=lambda x: x.get('archived_at') or '', reverse=True)

    def history_get(self, gid, hid):
        if not re.fullmatch(r'[0-9a-f]{32}', hid): return None
        path = self.history_dir(gid) / f'{hid}.json'
        if not path.is_file(): return None
        try: return json.loads(path.read_text())
        except Exception: return None

    def history_delete(self, gid, hid):
        if not re.fullmatch(r'[0-9a-f]{32}', hid): return False
        path = self.history_dir(gid) / f'{hid}.json'
        if not path.is_file(): return False
        path.unlink(missing_ok=True)
        return True

    def reset(self, gid):
        self.cache.pop(gid, None)
        self.states.pop(gid, None)
        shutil.rmtree(self.dir(gid), ignore_errors=True)
