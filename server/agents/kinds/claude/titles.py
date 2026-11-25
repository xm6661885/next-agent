"""Auto titles for Claude agent sessions via an OpenAI-compatible chat completions API (agents.toml [titles])."""
import httpx
from ...config import DEFAULT_TITLE_PROMPT


async def generate(settings, text):
    """A short title for `text`, or '' when disabled or not configured. Raises on API errors."""
    if not (settings.enabled and settings.base_url and settings.model and text.strip()): return ''
    url = settings.base_url.rstrip('/')
    if not url.endswith('/chat/completions'): url += '/chat/completions'
    headers = {'Authorization': f'Bearer {settings.api_key}'} if settings.api_key else {}
    body = {'model': settings.model, 'stream': False,
            'messages': [{'role': 'system', 'content': settings.prompt or DEFAULT_TITLE_PROMPT},
                         {'role': 'user', 'content': text[:4000]}]}
    async with httpx.AsyncClient(trust_env=True, timeout=60) as client:
        res = await client.post(url, json=body, headers=headers)
        res.raise_for_status()
        title = res.json()['choices'][0]['message']['content'] or ''
    if '</think>' in title: title = title.rsplit('</think>', 1)[1]
    return ' '.join(title.split()).strip('"\'“”‘’#*').strip()[:30]
