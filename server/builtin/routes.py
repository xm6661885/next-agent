"""Authenticated built-in tool endpoints."""
from fastapi import APIRouter, Depends


def router(core, builtin):
    api = APIRouter(prefix='/api/builtin', dependencies=[Depends(core.require)])
    @api.get('/sessions')
    async def sessions(session_id: str, module: str = 'agents'):
        """Sessions this session started or exchanged messages with (agent_sessions)."""
        return builtin.collab.sessions({'module': module, 'session_id': session_id})

    return api
