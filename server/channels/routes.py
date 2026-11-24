"""REST API for channels. See docs/protocol-channels.md."""
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError
from .config import DEFAULT_PROMPT, ChannelConfig, slug, write
from ..messaging.kinds import KINDS

EDITABLE = {'name', 'type', 'enabled', 'target_kind', 'target_id', 'session_id', 'allow_from', 'stream', 'show_thinking', 'show_tools', 'settings'}


TARGET_KEY = {'agent': 'agents', 'more_agent': 'more_agents', 'assistant': 'assistants'}
TARGET_ERR = {'agent': 'Unknown agent', 'more_agent': 'Unknown more agent', 'assistant': 'Unknown assistant'}


def router(core, service):
    api = APIRouter(prefix='/api/channels', dependencies=[Depends(core.require)])

    def check(channel):
        if channel.type not in KINDS: raise HTTPException(422, f'Unknown channel type {channel.type}')
        targets = service.targets()[TARGET_KEY[channel.target_kind]]
        if channel.target_id and channel.target_id not in {t['id'] for t in targets}:
            raise HTTPException(422, TARGET_ERR[channel.target_kind])
        if channel.session_id and not service.session(channel, channel.session_id):
            raise HTTPException(422, 'Session does not belong to the target')

    async def save(channels):
        write(service.config, channels=channels)
        await service.config_changed()

    def build(data):
        try: return ChannelConfig.model_validate(data)
        except ValidationError as exc: raise HTTPException(422, exc.errors()[0]['msg'])

    async def body(request):
        data = await request.json()
        if not isinstance(data, dict): raise HTTPException(422, 'Expected an object')
        unknown = set(data) - EDITABLE
        if unknown: raise HTTPException(422, f'Unknown fields: {", ".join(sorted(unknown))}')
        return data

    @api.get('')
    async def listing():
        return {'channels': [service.view(c) for c in service.channels()],
                'types': [{'type': k.type, 'label': k.label, 'fields': k.fields} for k in KINDS.values()],
                'default_prompt': DEFAULT_PROMPT, 'targets': service.targets()}

    @api.post('')
    async def create(request: Request):
        data = await body(request)
        taken = {c.id for c in service.channels()}
        channel = build({'type': 'telegram', **data, 'id': slug(data.get('name') or data.get('type') or 'channel', taken)})
        check(channel)
        await save([*service.channels(), channel])
        return service.view(service.find(channel.id))

    @api.patch('/{cid}')
    async def patch(cid: str, request: Request):
        current = find(cid)
        data = await body(request)
        retarget = any(k in data and data[k] != getattr(current, k) for k in ('target_kind', 'target_id'))
        if retarget and 'session_id' not in data: data['session_id'] = ''
        if 'settings' in data:
            if not isinstance(data['settings'], dict): raise HTTPException(422, 'settings must be an object')
            data['settings'] = {**current.settings, **data['settings']}
        channel = build({**current.model_dump(), **data})
        check(channel)
        await save([channel if c.id == cid else c for c in service.channels()])
        return service.view(service.find(cid))

    @api.delete('/{cid}')
    async def delete(cid: str):
        find(cid)
        await save([c for c in service.channels() if c.id != cid])
        service.state.pop(cid, None)
        service.save_state()
        return {'ok': True}

    @api.get('/target/{kind}/{tid}')
    async def target(kind: Literal['agent', 'more_agent', 'assistant'], tid: str):
        return {'channels': [service.view(c) for c in service.channels() if c.target_kind == kind and c.target_id == tid],
                'prompt': service.prompt(kind, tid), 'default_prompt': DEFAULT_PROMPT}

    @api.put('/target/{kind}/{tid}/prompt')
    async def prompt(kind: Literal['agent', 'more_agent', 'assistant'], tid: str, request: Request):
        data = await request.json()
        if not isinstance(data.get('prompt'), str): raise HTTPException(422, 'prompt must be a string')
        prompts = {**service.config.data.prompts, f'{kind}:{tid}': data['prompt'].strip()}
        write(service.config, prompts={k: v for k, v in prompts.items() if v})
        await service.config_changed()
        return {'prompt': service.prompt(kind, tid)}

    def find(cid):
        try: return service.find(cid)
        except KeyError: raise HTTPException(404, 'Channel not found')

    return api
