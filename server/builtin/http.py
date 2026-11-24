"""The built-in tools over streamable HTTP, for More Agents (ACP, Codex) sessions.

Each session gets a bearer token signed with the app secret that names its module, agent and session, so the
endpoint knows the caller without any per-session server state. Tools are the same functions Claude sessions get.
"""
import json
import logging
from contextlib import asynccontextmanager
from itsdangerous import BadSignature, URLSafeSerializer
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

log = logging.getLogger(__name__)
PATH = '/mcp/next'


class HttpMcp:
    def __init__(self, builtin):
        self.builtin = builtin
        self.signer = URLSafeSerializer(builtin.core.paths.secret.read_text().strip(), salt='builtin-mcp')
        server = Server('next')

        @server.list_tools()
        async def list_tools():
            return [types.Tool(name=t.name, description=t.description, inputSchema=t.input_schema)
                    for t in self.tools_for(self.caller())]

        @server.call_tool(validate_input=False)
        async def call_tool(name, arguments):
            tool = next((t for t in self.tools_for(self.caller()) if t.name==name), None)
            if tool is None: return types.CallToolResult(content=[types.TextContent(type='text', text=json.dumps({'error': 'Unknown tool'}))], isError=True)
            result = await tool.handler(arguments or {})
            return types.CallToolResult(content=[types.TextContent(type='text', text=c['text']) for c in result['content']],
                                        isError=bool(result.get('is_error')))

        self.server = server
        self.manager = StreamableHTTPSessionManager(server, stateless=True, json_response=True)
        self.running = None

    def token(self, caller):
        return self.signer.dumps([caller['module'], caller['agent_id'], caller['session_id']])

    def caller(self):
        request = self.server.request_context.request
        auth = request.headers.get('authorization', '') if request else ''
        try: module, aid, sid = self.signer.loads(auth.removeprefix('Bearer ').strip())
        except (BadSignature, ValueError): raise ValueError('Invalid token')
        return dict(module=module, agent_id=aid, session_id=sid)

    def tools_for(self, caller):
        more = self.builtin.core.modules.get('more_agents')
        if caller['module']!='more_agents' or more is None: return []
        try: session = more.view(caller['session_id'])
        except Exception: return []
        if session['agent_id']!=caller['agent_id']: return []
        return self.builtin.more_tools(caller, session)

    def url(self):
        return self.builtin.public_url()+PATH

    def config_for(self, session):
        """{name, url, token} for a More Agents session, or None when it has no built-in tools."""
        caller = dict(module='more_agents', agent_id=session['agent_id'], session_id=session['id'])
        if not self.builtin.more_tools(caller, session): return None
        return dict(name='next', url=self.url(), token=self.token(caller))

    async def start(self):
        self.running = self.manager.run()
        await self.running.__aenter__()

    async def stop(self):
        if self.running: await self.running.__aexit__(None, None, None)
        self.running = None

    async def __call__(self, scope, receive, send):
        if scope['type']!='http' or self.running is None:
            await send({'type': 'http.response.start', 'status': 503, 'headers': []})
            return await send({'type': 'http.response.body', 'body': b''})
        headers = dict(scope.get('headers') or [])
        try: self.signer.loads(headers.get(b'authorization', b'').decode().removeprefix('Bearer ').strip())
        except (BadSignature, ValueError):
            await send({'type': 'http.response.start', 'status': 401, 'headers': [(b'content-type', b'text/plain')]})
            return await send({'type': 'http.response.body', 'body': b'Invalid token'})
        await self.manager.handle_request(scope, receive, send)
