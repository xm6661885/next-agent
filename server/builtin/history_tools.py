"""Read and search only the calling agent's history."""
import json
from typing import Literal
from pydantic import Field
from . import Input, epoch, mcp_tool


class ListHistory(Input):
    limit: int = Field(default=20, ge=1, le=200)
    before: float | None = Field(default=None, allow_inf_nan=False, description='Only sessions updated before this epoch')
    after: float | None = Field(default=None, allow_inf_nan=False, description='Only sessions updated after this epoch')
    origin: str | None = Field(default=None, description='Only sessions with this origin, e.g. ui, wake, channel')


class SearchHistory(Input):
    query: str = Field(min_length=1)
    limit: int = Field(default=20, ge=1, le=200)


class ReadHistory(Input):
    session_id: str = Field(min_length=1)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=40, ge=1, le=500)
    detail: Literal['brief', 'summary', 'full'] = Field(
        default='summary',
        description='brief: user/assistant text only; summary: plus one-line tool calls with a short result; '
                    'full: plus complete tool input, output, errors and thinking')
    since: float | None = Field(default=None, allow_inf_nan=False, description='Only items at or after this epoch')
    until: float | None = Field(default=None, allow_inf_nan=False, description='Only items before this epoch')
    max_chars: int = Field(default=20000, ge=0, description='Per-field cap for text and tool output; 0 means no cap')


def cut(text, limit):
    text = text or ''
    return text if not limit or len(text)<=limit else text[:limit]+f'... [truncated {len(text)-limit} chars]'


def flatten(items, detail='summary', max_chars=4000):
    out = []
    for item in items:
        kind, ts = item['kind'], item.get('ts')
        if kind in ('user', 'text'):
            out.append({'role': 'user' if kind=='user' else 'assistant', 'text': cut(item['text'], max_chars), 'ts': ts})
        elif kind=='thinking' and detail=='full':
            out.append({'role': 'thinking', 'text': cut(item.get('text', ''), max_chars), 'ts': ts})
        elif kind=='tool' and detail!='brief':
            name, inp, res = item.get('name', ''), item.get('input') or {}, item.get('result')
            if detail=='full':
                entry = {'role': 'tool', 'name': name, 'input': inp, 'ts': ts}
                if res is not None:
                    entry['output'] = cut(res.get('content', ''), max_chars)
                    entry['is_error'] = bool(res.get('is_error'))
                    if res.get('images'): entry['images'] = len(res['images'])
                out.append(entry)
            else:
                text = name+': '+' '.join(json.dumps(inp, ensure_ascii=False).split())[:500]
                if res is not None:
                    text += (' -> error: ' if res.get('is_error') else ' -> ')+' '.join((res.get('content') or '').split())[:300]
                out.append({'role': 'tool', 'text': text, 'ts': ts})
    return out


def history_tools(builtin, caller):
    module = caller['module']

    def own():
        return sorted((s for s in builtin.sessions(module) if s['agent_id']==caller['agent_id']),
                      key=lambda s: s['updated_at'], reverse=True)

    async def listing(args):
        return [dict(session_id=s['id'], title=s['title'], preview=s['preview'], updated_at=s['updated_at'],
                     origin=s.get('origin', 'ui')) for s in own() if s['id']!=caller['session_id']
                and (args.before is None or epoch(s['updated_at'])<args.before)
                and (args.after is None or epoch(s['updated_at'])>args.after)
                and (args.origin is None or s.get('origin', 'ui')==args.origin)][:args.limit]

    async def search(args):
        if module == 'more_agents':
            hits = builtin.core.modules['more_agents'].search(caller['agent_id'], args.query, args.limit)
        else:
            hits = await builtin.agents.search(caller['agent_id'], args.query, args.limit)
        return [dict(session_id=h['session']['id'], title=h['session']['title'], snippet=h['snippet'],
                     updated_at=h['session']['updated_at']) for h in hits]

    def in_window(item, args):
        if args.since is None and args.until is None: return True
        try: at = epoch(item['ts'])
        except (KeyError, TypeError, ValueError): return True
        return (args.since is None or at>=args.since) and (args.until is None or at<args.until)

    async def read(args):
        session = next((s for s in own() if s['id']==args.session_id), None)
        if session is None: raise ValueError('Session does not belong to this agent')
        raw = [i for i in builtin.core.bridge.items(module, args.session_id) if in_window(i, args)]
        items = flatten(raw, args.detail, args.max_chars)
        return dict(title=session['title'], total=len(items), offset=args.offset,
                    items=items[args.offset:args.offset+args.limit])

    return [mcp_tool('history_list', 'List this agent\'s other sessions, newest first. Filter by updated time (before/after epoch) and origin.',
                     ListHistory, listing),
            mcp_tool('history_search', 'Search this agent\'s session titles and conversation text.', SearchHistory, search),
            mcp_tool('history_read', 'Read a session of this agent. Pick detail: brief (text only), summary (default, '
                     'one-line tool calls with short results) or full (complete tool input/output and thinking, '
                     'for reviewing exactly what was done). since/until narrow to a time window; page with offset/limit.',
                     ReadHistory, read)]
