"""REST endpoints for global Semantic Recall config and connection test."""
import tomlkit
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError
from .config import RecallConfig


def config_view(cfg: RecallConfig) -> dict:
    data = cfg.model_dump()
    api = data['api']
    has_key = bool(api.pop('api_key', ''))
    api['has_api_key'] = has_key
    return data


def router(core, service):
    api = APIRouter(dependencies=[Depends(core.require)])

    @api.get('/api/recall/config')
    async def recall_config_get():
        return config_view(service.config.data)

    @api.patch('/api/recall/config')
    async def recall_config_patch(request: Request):
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(422, 'Expected a JSON object')
        merged = service.config.data.model_dump()
        for section in ('api', 'retrieval', 'chunk'):
            if section in body:
                if not isinstance(body[section], dict):
                    raise HTTPException(422, f'{section} must be an object')
                patch_sec = dict(body[section])
                if section == 'api':
                    patch_sec.pop('has_api_key', None)
                    # Omitted or None api_key keeps the stored key; explicit "" clears it.
                    if 'api_key' in patch_sec and patch_sec['api_key'] is None:
                        patch_sec.pop('api_key')
                merged[section].update(patch_sec)
        try:
            validated = RecallConfig.model_validate(merged)
        except ValidationError as exc:
            raise HTTPException(422, str(exc)) from exc
        dumped = validated.model_dump(mode='json')
        for section in ('api', 'retrieval', 'chunk'):
            if section not in service.config.doc:
                service.config.doc[section] = tomlkit.table()
            for key, value in dumped[section].items():
                service.config.doc[section][key] = value
        service.config.save()
        core.emit({'type': 'recall_changed', 'module': 'recall'})
        return config_view(service.config.data)

    @api.post('/api/recall/test')
    async def recall_test():
        return await service.test_connection()

    return api
