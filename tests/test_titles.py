import asyncio
from types import SimpleNamespace
import httpx
from server.agents.kinds.adapter_runtime import AdapterSessionRuntime
from server.agents.kinds.claude import titles
from server.config import Titles


async def test_generate_calls_openai_compatible_api(monkeypatch):
    seen = {}
    def handler(request):
        seen['url'], seen['auth'] = str(request.url), request.headers.get('authorization')
        return httpx.Response(200, json={'choices': [{'message': {'content': '<think>x</think> "Trip  plan"\n'}}]})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: real(transport=httpx.MockTransport(handler)))
    settings = Titles(enabled=True, base_url='https://x/v1/', api_key='k', model='m')
    assert await titles.generate(settings, 'plan my trip') == 'Trip plan'
    assert seen == {'url': 'https://x/v1/chat/completions', 'auth': 'Bearer k'}
    assert await titles.generate(Titles(enabled=False, base_url='u', model='m'), 'hi') == ''


async def test_generate_truncates_to_15_chars(monkeypatch):
    def handler(request):
        return httpx.Response(200, json={'choices': [{'message': {'content': '12345678901234567890'}}]})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: real(transport=httpx.MockTransport(handler)))
    settings = Titles(enabled=True, base_url='https://x/v1', api_key='k', model='m')
    assert await titles.generate(settings, 'hello') == '123456789012345'


async def test_adapter_runtime_auto_title_on_first_message(monkeypatch):
    async def fake_generate(settings, text):
        return 'Short title'
    monkeypatch.setattr(titles, 'generate', fake_generate)

    session = {'id': 's1', 'title': '', 'updated_at': ''}
    store = SimpleNamespace(
        sessions={'s1': session},
        load_items=lambda sid: [],
        save_items=lambda sid, items: None,
        update=lambda sid, **kw: session.update(kw),
    )
    manager = SimpleNamespace(
        store=store,
        config=SimpleNamespace(config=SimpleNamespace(titles=Titles(enabled=True, base_url='https://x/v1', model='m'))),
        view=lambda sid: dict(session),
        session_state=lambda sid: None,
    )
    kind_obj = SimpleNamespace(capabilities={}, adapter=lambda rt: SimpleNamespace())
    rt = AdapterSessionRuntime(manager, kind_obj, 's1')
    monkeypatch.setattr(rt, 'submit', lambda typ, payload=None: asyncio.get_running_loop().create_future())

    rt.enqueue('hello world first message')
    assert session['title'] == 'hello world first message'
    assert len(rt.title_tasks) == 1
    await asyncio.gather(*list(rt.title_tasks))
    assert session['title'] == 'Short title'


def test_retitle_endpoint(logged, monkeypatch):
    seen = []
    async def fake_generate(settings, text):
        seen.append(text)
        return 'New Title'
    monkeypatch.setattr(titles, 'generate', fake_generate)

    assert logged.patch('/api/config', json={'titles': {'enabled': True, 'base_url': 'https://x/v1', 'model': 'm'}}).status_code == 200
    agent = logged.post('/api/agents', json={'name': 'Test', 'cwd': '~'}).json()
    sess = logged.post(f"/api/agents/{agent['id']}/sessions", json={'title': 'Old long title'}).json()

    res = logged.post(f"/api/sessions/{sess['id']}/retitle")
    assert res.status_code == 200, res.text
    assert res.json()['title'] == 'New Title'
    assert seen == ['Old long title']
