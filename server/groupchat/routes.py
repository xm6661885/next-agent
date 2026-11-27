"""REST and WebSocket API for group chats. See docs/protocol-groupchat.md."""
import asyncio
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import ValidationError
from .config import Defaults, Group, Member, slug, write

EDITABLE = {'name', 'enabled', 'mode', 'host', 'prompt', 'max_hops', 'max_rounds', 'platform', 'chat_id', 'allow_from', 'members'}
REQUIRED_BOT = {'telegram': ('token',)}
UPLOAD_LIMIT = 50 * 1024 * 1024


def router(core, service):
    api = APIRouter(dependencies=[Depends(core.require)])

    def fail(message): raise HTTPException(422, message)

    async def body(request):
        data = await request.json()
        if not isinstance(data, dict): fail('Expected an object')
        unknown = set(data) - EDITABLE
        if unknown: fail(f'Unknown fields: {", ".join(sorted(unknown))}')
        return data

    def members(raw, current=()):
        """Validate the members list; keep id / session_id (and bot settings) of kept members."""
        if not isinstance(raw, list): fail('members must be a list')
        old = {m.id: m for m in current}
        taken, out = set(), []
        for value in raw:
            if not isinstance(value, dict): fail('Each member must be an object')
            value = dict(value)
            for key in ('display_name', 'avatar', 'avatar_url', 'missing', 'bot_status'): value.pop(key, None)
            kept = old.get(value.get('id'))
            if kept:
                same = (value.get('kind', kept.kind), value.get('ref', kept.ref)) == (kept.kind, kept.ref)
                value = {**kept.model_dump(), 'session_id': kept.session_id if same else '', **value}
                if isinstance(value.get('bot'), dict): value['bot'] = {**kept.bot, **value['bot']}
            else:
                value['id'] = value.get('id') or slug(value.get('name') or str(value.get('ref') or 'member'),
                                                      taken | set(old), 'member')
            if value['id'] in taken: fail(f'Duplicate member id {value["id"]}')
            taken.add(value['id'])
            try: out.append(Member.model_validate(value))
            except ValidationError as exc: fail(exc.errors()[0]['msg'])
        return out

    def check(group):
        entities = service.entities()
        names = set()
        for member in group.members:
            if not service.entity(member, entities): fail(f'Unknown {member.kind}: {member.ref}')
            name = service.display_name(member, entities).lower()
            if name in names: fail(f'Duplicate member name {name}')
            names.add(name)
            if group.platform and not all(str(member.bot.get(k) or '').strip() for k in REQUIRED_BOT[group.platform]):
                fail(f'Member {service.display_name(member, entities)} needs its own {group.platform} bot settings')
        if group.host and group.host not in {m.id for m in group.members}: fail('host must be a member id')

    def build(data):
        try: group = Group.model_validate(data)
        except ValidationError as exc: fail(exc.errors()[0]['msg'])
        check(group)
        return group

    async def save(groups):
        write(service.config, groups=groups)
        await service.config_changed()

    def find(gid):
        try: return service.group(gid)
        except KeyError: raise HTTPException(404, 'Group not found')

    @api.get('/api/groupchat')
    async def listing(): return service.listing()

    @api.patch('/api/groupchat/defaults')
    async def defaults(request: Request):
        data = await request.json()
        if not isinstance(data, dict) or set(data) - {'prompt', 'max_hops', 'max_rounds'}: fail('Expected {prompt, max_hops, max_rounds}')
        try: value = Defaults.model_validate({**service.config.data.defaults.model_dump(), **data})
        except ValidationError as exc: fail(exc.errors()[0]['msg'])
        write(service.config, defaults=value)
        await service.config_changed()
        return service.config.data.defaults.model_dump()

    @api.post('/api/groupchat')
    async def create(request: Request):
        data = await body(request)
        data['members'] = members(data.get('members', []))
        defs = service.config.data.defaults
        data.setdefault('max_hops', defs.max_hops)
        data.setdefault('max_rounds', defs.max_rounds)
        taken = {g.id for g in service.config.data.groups}
        order = max((g.order for g in service.config.data.groups), default=-1) + 1
        group = build({'order': order, **data, 'id': slug(data.get('name') or 'group', taken)})
        await save([*service.config.data.groups, group])
        return service.view(service.group(group.id))

    @api.patch('/api/groupchat/{gid}')
    async def patch(gid: str, request: Request):
        current = find(gid)
        data = await body(request)
        if 'members' in data: data['members'] = members(data['members'], current.members)
        group = build({**current.model_dump(), **data})
        await save([group if g.id == gid else g for g in service.config.data.groups])
        return service.view(service.group(gid))

    @api.delete('/api/groupchat/{gid}')
    async def delete(gid: str):
        find(gid)
        if gid in service.rooms: await service.rooms.pop(gid).close()
        await save([g for g in service.config.data.groups if g.id != gid])
        service.store.reset(gid)
        return {'ok': True}

    @api.post('/api/groupchat/{gid}/reset')
    async def reset(gid: str):
        """Archive the current transcript to history, clear the dialog, and reset member sessions."""
        group = find(gid)
        room = service.room(gid)
        await room.stop()
        cleared = group.model_copy(update={'members': [m.model_copy(update={'session_id': ''}) for m in group.members]})
        await save([cleared if g.id == gid else g for g in service.config.data.groups])
        archived = service.store.archive(gid)
        room.emit(room.snapshot())
        service.changed()
        return {'ok': True, 'archived': archived}

    @api.get('/api/groupchat/{gid}/history')
    async def history_list(gid: str):
        find(gid)
        return {'history': service.store.history_list(gid)}

    @api.get('/api/groupchat/{gid}/history/{hid}')
    async def history_get(gid: str, hid: str):
        find(gid)
        record = service.store.history_get(gid, hid)
        if not record: raise HTTPException(404, 'History not found')
        return record

    @api.delete('/api/groupchat/{gid}/history/{hid}')
    async def history_delete(gid: str, hid: str):
        find(gid)
        if not service.store.history_delete(gid, hid): raise HTTPException(404, 'History not found')
        return {'ok': True}

    @api.get('/api/groupchat/{gid}/messages')
    async def messages(gid: str, before: str | None = None, limit: int = Query(default=100, ge=1, le=500)):
        find(gid)
        items = service.store.messages(gid)
        end = next((i for i, m in enumerate(items) if m['id'] == before), len(items)) if before else len(items)
        start = max(0, end - limit)
        return {'messages': items[start:end], 'has_more': start > 0}

    @api.post('/api/groupchat/{gid}/messages')
    async def send(gid: str, request: Request):
        find(gid)
        data = await request.json()
        text = data.get('text') or ''
        if not isinstance(text, str) or not isinstance(data.get('attachments', []), list): fail('Invalid message')
        room = service.room(gid)
        if text.strip().startswith('/'):
            try:
                if await room.command(text): return {'ok': True}
            except ValueError as exc: fail(str(exc))
        attachments = [service.store.attachment(gid, fid) for fid in data.get('attachments', [])]
        if None in attachments: fail('Unknown attachment')
        if not text.strip() and not attachments: fail('Message is empty')
        return room.user_message(text, attachments)

    @api.post('/api/groupchat/{gid}/uploads')
    async def upload(gid: str, file: UploadFile = File(...)):
        find(gid)
        content = await file.read(UPLOAD_LIMIT + 1)
        if len(content) > UPLOAD_LIMIT: raise HTTPException(413, 'File is too large')
        return service.store.upload(gid, file.filename or 'file', content, file.content_type or '')

    @api.get('/api/groupchat/{gid}/uploads/{fid}')
    async def download(gid: str, fid: str):
        find(gid)
        record = service.store.attachment(gid, fid)
        if not record: raise HTTPException(404, 'Upload not found')
        return FileResponse(record['path'], media_type=record['mime'], filename=record['name'])

    @api.post('/api/groupchat/{gid}/stop')
    async def stop(gid: str, request: Request):
        group = find(gid)
        data = await request.json() if (await request.body()) else {}
        member = data.get('member') or None
        if member and member not in {m.id for m in group.members}: fail('Unknown member')
        await service.room(gid).stop(member)
        return {'ok': True}

    sockets = APIRouter()

    @sockets.websocket('/api/groupchat/{gid}/ws')
    async def socket(ws: WebSocket, gid: str):
        if not await core.auth.require_ws(ws): return
        await ws.accept()
        try: room = service.room(gid)
        except KeyError:
            await ws.close(code=4404)
            return
        queue = asyncio.Queue(maxsize=1000)
        room.subscribers.add(queue)
        room.viewers += 1
        room.mark_read()
        receiver = asyncio.create_task(drain(ws))
        try:
            await ws.send_json(room.snapshot())
            while True:
                getter = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait({getter, receiver}, return_when=asyncio.FIRST_COMPLETED)
                if receiver in done:
                    getter.cancel()
                    return
                event = getter.result()
                if event['type'] == '__overflow__':
                    await ws.close(code=1013)
                    return
                await ws.send_json(event)
        except (WebSocketDisconnect, RuntimeError): pass
        finally:
            room.viewers -= 1
            room.subscribers.discard(queue)
            receiver.cancel()

    async def drain(ws):
        """The client sends nothing; reading notices the disconnect."""
        try:
            while True: await ws.receive_text()
        except (WebSocketDisconnect, RuntimeError): pass

    sockets.include_router(api)
    return sockets
