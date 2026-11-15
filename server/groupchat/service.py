"""Group chats: config edits, views, prompt injection, backing sessions (through core.bridge) and rooms."""
import logging
from ..messaging.kinds import KINDS
from .config import DEFAULT_PROMPT, KIND_LABELS, MODES, open_config, room_host, write
from .room import MODULES, Room
from .store import GroupStore

log = logging.getLogger(__name__)
PLATFORMS = {'': 'web', 'telegram': 'Telegram', 'feishu': 'Feishu'}


class GroupService:
    def __init__(self, core):
        self.core = core
        self.config = open_config(core.paths)
        core.modules.setdefault('raw_configs', {})['groupchat'] = self.config
        self.store = GroupStore(core.paths.root)
        self.tmp = self.store.root / 'tmp'
        self.tmp.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.rooms = {}
        core.prompts.append(self.prompt_for)

    @property
    def bridge(self): return self.core.bridge

    def groups(self): return sorted(self.config.data.groups, key=lambda g: (g.order, g.created_at))

    def group(self, gid):
        group = next((g for g in self.config.data.groups if g.id == gid), None)
        if group is None: raise KeyError(gid)
        return group

    def room(self, gid):
        self.group(gid)
        if gid not in self.rooms: self.rooms[gid] = Room(self, gid)
        return self.rooms[gid]

    # Lifecycle
    async def startup(self):
        for path in self.tmp.iterdir(): path.unlink(missing_ok=True)
        await self.sync()

    async def sync(self):
        ids = {g.id for g in self.config.data.groups}
        for gid in [gid for gid in self.rooms if gid not in ids]: await self.rooms.pop(gid).close()
        for group in self.config.data.groups:
            if group.enabled and group.platform or group.id in self.rooms: await self.room(group.id).sync_bots()

    async def shutdown(self):
        for room in list(self.rooms.values()): await room.close()

    def changed(self):
        self.core.emit({'type': 'groupchat_changed', 'module': 'groupchat'})

    async def config_changed(self):
        await self.sync()
        for gid, room in self.rooms.items(): room.emit({'type': 'group', 'group': self.view(self.group(gid))})
        self.changed()
        self.core.modules['agents'].reconfigure()

    def save(self, groups):
        write(self.config, groups=groups)

    def update_group(self, gid, **values):
        """Small backend-made edits (learned chat_id); no bot restart."""
        self.save([g.model_copy(update=values) if g.id == gid else g for g in self.config.data.groups])
        if gid in self.rooms: self.rooms[gid].emit({'type': 'group', 'group': self.view(self.group(gid))})
        self.changed()

    def set_session(self, gid, mid, sid):
        group = self.group(gid)
        members = [m.model_copy(update={'session_id': sid}) if m.id == mid else m for m in group.members]
        self.save([g.model_copy(update={'members': members}) if g.id == gid else g for g in self.config.data.groups])

    # Members and their backing sessions
    def entities(self):
        return self.bridge.entities()

    def entity(self, member, entities=None):
        entities = entities or self.entities()
        return next((e for e in entities[member.kind] if e['id'] == member.ref), None)

    def display_name(self, member, entities=None):
        if member.name: return member.name
        entity = self.entity(member, entities)
        return entity['name'] if entity else member.ref

    def ensure_session(self, gid, member):
        """The member's backing session, created (origin "group") when missing. -> (session id, created)"""
        module = MODULES[member.kind]
        if member.session_id:
            try:
                self.bridge.view(module, member.session_id)
                return member.session_id, False
            except Exception: pass
        title = f'{self.group(gid).name or gid} · {self.display_name(member)}'
        if module == 'agents': sid = self.bridge.create_claude(member.ref, title, origin='group')
        elif module == 'chat': sid = self.bridge.create_chat(member.ref, title, origin='group')
        else: sid = self.bridge.create_more(member.ref, title, origin='group')
        self.set_session(gid, member.id, sid)
        return sid, True

    async def run(self, member, module, sid, text, attachments):
        """One turn on the backing session; attachments become uploads where the module supports them."""
        if module == 'agents':
            uploads = [await self.bridge.upload(sid, a['name'], a['path']) for a in attachments]
            return await self.bridge.run_claude(member.ref, text, session_id=sid, uploads=uploads)
        if module == 'chat':
            uploads = [await self.bridge.upload_chat(sid, a['name'], a['path']) for a in attachments if a['is_image']]
            return await self.bridge.run_chat(member.ref, text, session_id=sid, uploads=uploads)
        return await self.bridge.run_more(member.ref, text, session_id=sid)

    # Prompt
    def render_prompt(self, group, member):
        entities = self.entities()
        room = self.rooms.get(group.id)
        def line(m):
            tags = [KIND_LABELS[m.kind]] + (['host'] if group.mode == 'mention' and m.id == room_host(group) else [])
            bot = room.bot_status(m.id)['identity'] if room and group.platform else ''
            if bot: tags.append(f'{PLATFORMS[group.platform]} bot {bot}')
            return f'- @{self.display_name(m, entities)} ({", ".join(tags)})' + (f': {m.description}' if m.description else '')
        others = '\n'.join(line(m) for m in group.members if m.id != member.id) or '- (nobody yet)'
        template = group.prompt or self.config.data.defaults.prompt or DEFAULT_PROMPT
        values = {'{group}': group.name or group.id, '{me}': self.display_name(member, entities), '{members}': others,
                  '{mode}': MODES[group.mode], '{platform}': PLATFORMS[group.platform]}
        for key, value in values.items(): template = template.replace(key, value)
        return template

    def prompt_for(self, module, ref, session):
        """core.prompts provider for Claude agents and Chat assistants that back a group member."""
        kind = 'agent' if module == 'agents' else 'assistant'
        for group in self.config.data.groups:
            for member in group.members:
                if member.kind == kind and member.ref == ref and member.session_id == session['id']:
                    return self.render_prompt(group, member)
        return ''

    # Views
    def view(self, group, entities=None):
        entities = entities or self.entities()
        room = self.rooms.get(group.id)
        members = []
        for member in group.members:
            entity = self.entity(member, entities)
            row = {**member.model_dump(), 'display_name': self.display_name(member, entities),
                   'avatar': entity['avatar'] if entity else '', 'avatar_url': entity['avatar_url'] if entity else '',
                   'missing': entity is None}
            if group.platform: row['bot_status'] = room.bot_status(member.id) if room else {'status': 'stopped', 'error': '', 'identity': ''}
            members.append(row)
        messages = self.store.messages(group.id)
        last = next((m for m in reversed(messages) if m['status'] != 'streaming' and m['text']), None)
        return {**group.model_dump(), 'members': members,
                'running': bool(room and (room.running or room.queue or room.pending)),
                'unread': self.store.state(group.id)['unread'],
                'last_message': {'text': last['text'][:200], 'member': last['member'], 'ts': last['ts']} if last else None}

    def listing(self):
        entities = self.entities()
        return {'groups': [self.view(g, entities) for g in self.groups()], 'defaults': self.config.data.defaults.model_dump(),
                'default_prompt': DEFAULT_PROMPT,
                'platforms': [{'type': k.type, 'label': k.label, 'fields': k.fields} for k in KINDS.values()],
                'candidates': entities}
