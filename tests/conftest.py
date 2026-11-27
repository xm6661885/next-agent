import asyncio
import base64
import hashlib
import os
import pytest
from fastapi.testclient import TestClient
from claude_agent_sdk import UserMessage

os.environ.setdefault("NEXT_AGENT_PASSWORD", "070827")
from server.app import create_app


class FakeClaudeSDKClient:
    instances = []

    def __init__(self, options):
        self.options = options; self.messages = asyncio.Queue(); self.connected = False; self.queries = []
        self.mode = None; self.model = None; self.interrupted = False; self.stopped = []; self.rewound = []
        self.instances.append(self)

    async def connect(self): self.connected = True
    async def disconnect(self): self.connected = False; self.messages.put_nowait(None)

    async def receive_messages(self):
        while True:
            msg = await self.messages.get()
            if msg is None: return
            if isinstance(msg, Exception): raise msg
            yield msg

    async def query(self, prompt, session_id='default'):
        async for msg in prompt: self.queries.append(msg)
        self.messages.put_nowait(UserMessage(content=self.queries[-1]['message']['content'], uuid='echo-' + str(len(self.queries))))

    async def interrupt(self): self.interrupted = True
    async def set_permission_mode(self, mode): self.mode = mode
    async def set_model(self, model): self.model = model
    async def get_context_usage(self): return {'totalTokens': 100, 'maxTokens': 1000, 'percentage': 10}
    async def stop_task(self, task_id): self.stopped.append(task_id)
    async def rewind_files(self, uuid): self.rewound.append(uuid)
    def push(self, msg): self.messages.put_nowait(msg)


def _fast_hash(password: bytes, salt: bytes) -> bytes:
    digest = base64.b64encode(hashlib.sha256(password).digest()).decode().replace('+', '.').replace('=', '.')
    return ('$2b$04$' + (digest * 2)[:53]).encode()


@pytest.fixture(autouse=True)
def fast_bcrypt(request, monkeypatch):
    import bcrypt
    if request.path.name == 'test_auth.py':
        orig = bcrypt.gensalt
        monkeypatch.setattr(bcrypt, 'gensalt', lambda rounds=12, prefix=b'2b': orig(rounds=4, prefix=prefix))
    else:
        monkeypatch.setattr(bcrypt, 'gensalt', lambda rounds=12, prefix=b'2b': b'$2b$04$0000000000000000000000')
        monkeypatch.setattr(bcrypt, 'hashpw', _fast_hash)
        monkeypatch.setattr(bcrypt, 'checkpw', lambda pw, hashed: _fast_hash(pw, b'') == hashed)


_STATIC_PLUGIN_CACHE: dict[tuple[str, str], tuple[dict, dict, list]] = {}


@pytest.fixture(autouse=True)
def cache_static_workflow_plugins(monkeypatch):
    """Cache built-in core/extra workflow plugins once per process; always load user plugins fresh."""
    from server.workflow.plugins.manager import PluginManager
    orig_load_all = PluginManager.load_all

    def fast_load_all(self):
        static_dirs = [(d, s) for d, s in self.dirs if s in ('core', 'extra')]
        user_dirs = [(d, s) for d, s in self.dirs if s not in ('core', 'extra')]
        key = tuple((str(d), s) for d, s in static_dirs)
        if key not in _STATIC_PLUGIN_CACHE:
            tmp = PluginManager(static_dirs)
            orig_load_all(tmp)
            _STATIC_PLUGIN_CACHE[key] = (dict(tmp.plugins), dict(tmp.sources), list(tmp.errors))
        base_plugins, base_sources, base_errors = _STATIC_PLUGIN_CACHE[key]
        has_user = any(d.is_dir() and any(d.iterdir()) for d, _ in user_dirs)
        if not has_user:
            self.plugins, self.sources, self.errors = dict(base_plugins), dict(base_sources), list(base_errors)
            return
        tmp_user = PluginManager(user_dirs)
        orig_load_all(tmp_user)
        plugins, sources, errors = dict(base_plugins), dict(base_sources), list(base_errors)
        for pid, inst in tmp_user.plugins.items():
            if pid in plugins:
                errors.append({'folder': tmp_user.sources[pid], 'name': pid, 'error': f'RuntimeError: Duplicate plugin id: {pid}', 'trace': '', 'missing_deps': False})
            else:
                plugins[pid] = inst
                sources[pid] = tmp_user.sources[pid]
        errors.extend(tmp_user.errors)
        self.plugins, self.sources, self.errors = plugins, sources, errors

    monkeypatch.setattr(PluginManager, 'load_all', fast_load_all)


@pytest.fixture
def app(tmp_path, monkeypatch):
    import server.agents.kinds.claude.runtime as claude_runtime
    FakeClaudeSDKClient.instances.clear()
    monkeypatch.setattr(claude_runtime, 'ClaudeSDKClient', FakeClaudeSDKClient)
    return create_app(tmp_path)


@pytest.fixture
def client(app):
    with TestClient(app, base_url='http://testserver') as c:
        yield c


@pytest.fixture
def logged(client):
    assert client.post('/api/login', json={'password': '070827'}).status_code == 200
    return client
