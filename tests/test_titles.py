import httpx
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
