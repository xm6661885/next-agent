"""OpenAI-compatible embedding client (stdlib array + httpx, zero heavy deps)."""
from array import array
import logging
import math
import time
import httpx
from .config import ApiConfig

log = logging.getLogger(__name__)


class EmbedError(Exception):
    pass


def normalize(vec: list[float] | array) -> array:
    arr = array('f', vec)
    norm = math.sqrt(sum(x * x for x in arr))
    if norm > 0.0:
        inv = 1.0 / norm
        for i in range(len(arr)):
            arr[i] *= inv
    return arr


def endpoint_url(base: str) -> str:
    clean = (base or '').strip().rstrip('/')
    if not clean:
        raise EmbedError('Embedding API URL is not configured')
    if clean.endswith('/embeddings'):
        return clean
    return clean + '/embeddings'


async def embed_strict(
    texts: list[str],
    api_cfg: ApiConfig,
    *,
    timeout: float | None = None,
    transport=None,
) -> tuple[list[array], int]:
    """Embed texts in batches; returns (normalized float32 arrays, elapsed_ms). Raises EmbedError on failure."""
    if not texts:
        return [], 0
    url = endpoint_url(api_cfg.url)
    if not api_cfg.model:
        raise EmbedError('Embedding model is not configured')
    headers = {'Content-Type': 'application/json'}
    if api_cfg.api_key:
        headers['Authorization'] = f'Bearer {api_cfg.api_key}'
    started = time.monotonic()
    out: list[array] = []
    batch_size = max(1, int(api_cfg.batch or 16))
    req_timeout = timeout if timeout is not None else float(api_cfg.timeout)
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(req_timeout), trust_env=True, transport=transport) as client:
            for start in range(0, len(texts), batch_size):
                batch = texts[start:start + batch_size]
                body = {'model': api_cfg.model, 'input': batch}
                if api_cfg.dimensions > 0:
                    body['dimensions'] = api_cfg.dimensions
                response = await client.post(url, headers=headers, json=body)
                if response.is_error:
                    detail = response.text[:300].strip()
                    raise EmbedError(f'HTTP {response.status_code}: {detail}')
                try:
                    data = response.json()
                except ValueError as exc:
                    raise EmbedError('Invalid JSON response from embedding API') from exc
                rows = data.get('data') if isinstance(data, dict) else None
                if not isinstance(rows, list) or len(rows) != len(batch):
                    raise EmbedError('Unexpected embedding response shape')
                rows = sorted(rows, key=lambda r: r.get('index', 0) if isinstance(r, dict) else 0)
                for row in rows:
                    vec = row.get('embedding') if isinstance(row, dict) else None
                    if not isinstance(vec, list) or not vec:
                        raise EmbedError('Missing embedding vector in response')
                    out.append(normalize(vec))
    except EmbedError:
        raise
    except httpx.TimeoutException as exc:
        raise EmbedError(f'Embedding request timed out after {req_timeout:.1f}s') from exc
    except httpx.HTTPError as exc:
        raise EmbedError(f'Embedding request failed: {exc}') from exc
    except Exception as exc:
        raise EmbedError(f'Embedding failed: {exc}') from exc
    elapsed_ms = int((time.monotonic() - started) * 1000)
    return out, elapsed_ms


async def embed(
    texts: list[str],
    api_cfg: ApiConfig,
    *,
    timeout: float | None = None,
    transport=None,
) -> list[array] | None:
    """Embed texts; returns None on any error and never raises to caller."""
    try:
        vecs, _ = await embed_strict(texts, api_cfg, timeout=timeout, transport=transport)
        return vecs
    except Exception as exc:
        log.debug('Embedding skipped: %s', exc)
        return None
