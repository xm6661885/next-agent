"""Forward the turns a channel started on one session back to that channel's chat."""
import asyncio
import html
import logging
import time
from pathlib import Path
from ..messaging import render

log = logging.getLogger(__name__)
EDIT_INTERVAL = 1.5
TYPING_INTERVAL = 4.5


class Relay:
    """Lives while a session has turns started from a channel. `track(iid)` adds a delivered user item;
    output after each result is sent, and the relay ends when no tracked item is waiting any more."""

    def __init__(self, service, kind, chat_id, sid, module='agents', thread=False):
        self.service, self.kind, self.chat_id, self.sid, self.module = service, kind, chat_id, sid, module
        self.thread = thread   # replies of a tool-started thread: map sent messages back to this session
        self.runtime = service.bridge.live(module, sid)
        self.queue = asyncio.Queue(maxsize=10000)
        self.runtime.subscribers.add(self.queue)
        self.waiting = set()      # our user item ids not yet answered by a result
        self.cursor = None        # id of the first item not sent yet
        self.live = None          # streaming message id
        self.live_text = ''
        self.prompts = {}         # permission id -> channel message id
        self.sent = set()         # item ids already sent mid-turn (non-stream mode)
        self.task = asyncio.create_task(self.run())

    def track(self, iid, chat_id=None):
        if chat_id: self.chat_id = chat_id
        self.waiting.add(iid)
        if self.cursor is None: self.cursor = iid

    @property
    def done(self): return self.task.done()

    def pending_items(self):
        items = list(self.runtime.items if self.module == 'chat' else self.runtime.items.items)
        start = next((i for i, x in enumerate(items) if x['id'] == self.cursor), None)
        return [] if start is None else items[start:]

    def body(self, items):
        cfg = self.kind.config
        out = []
        for kind, text in render.blocks([x for x in items if x['kind'] != 'user' and x['id'] not in self.sent], cfg.show_thinking, cfg.show_tools):
            if kind == 'text': text, _ = render.extract_files(text)
            if text.strip(): out.append((kind, text))
        return out

    async def run(self):
        try:
            if self.module == 'agents':
                perms = getattr(self.runtime, 'permissions', None)
                if hasattr(perms, 'pending'):
                    for request in [p.request for p in perms.pending.values()]:
                        await self.permission(request)
                elif isinstance(perms, dict):
                    for request, _ in list(perms.values()):
                        await self.permission(request)
            last_edit = last_typing = 0.0
            dirty = False
            while True:
                try: event = await asyncio.wait_for(self.queue.get(), timeout=1.0)
                except asyncio.TimeoutError: event = None
                if event:
                    typ = event.get('type')
                    if typ == 'item' and event['item']['kind'] == 'result' and not event['item'].get('parent_tool_use_id'):
                        await self.flush_result(event['item'])
                        if not self.waiting: return
                    elif typ == 'permission': await self.permission(event['request'])
                    elif typ == 'permission_resolved': await self.resolved(event['id'], event['decision'] if 'decision' in event else event.get('option_id'))
                    elif typ == 'state' and event['state'] == 'offline':
                        await self.flush_result(None)
                        return
                    elif typ == '__overflow__':
                        return
                    if typ in ('item', 'delta', 'patch'): dirty = True
                    if typ == 'item' and not self.kind.config.stream: await self.flush_done()
                now = time.monotonic()
                if self.runtime.state in ('running', 'queued', 'starting', 'connecting') and not self.kind.config.stream and now - last_typing > TYPING_INTERVAL:
                    last_typing = now
                    await self.kind.typing(self.chat_id)
                if self.kind.config.stream and dirty and now - last_edit > EDIT_INTERVAL:
                    dirty, last_edit = False, now
                    await self.stream()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('Channel relay failed')
        finally:
            self.runtime.subscribers.discard(self.queue)
            self.service.relay_done(self)

    async def stream(self):
        items = self.pending_items()
        if not items or items[0].get('pending'): return   # our message is still queued behind another turn
        parts = self.body(items)
        if not parts: return
        text = '\n\n'.join(t for _, t in parts)
        if len(text) > self.kind.max_text - 200: text = '...\n' + text[-(self.kind.max_text - 200):]
        if text == self.live_text: return
        self.live_text = text
        markup = html.escape(text, quote=False) + '\n<i>...</i>'
        try:
            if self.live: await self.kind.edit_text(self.chat_id, self.live, markup, text)
            else: self.live = await self.kind.send_text(self.chat_id, markup, text, live=True)
        except Exception as exc:
            log.warning('Channel stream edit failed: %s', exc)

    async def flush_done(self):
        """Non-stream mode: send the items that are finished (followed by a newer item) as they complete,
        so text written between tool calls reaches the chat before the turn ends."""
        items = self.pending_items()
        if not items or items[0].get('pending'): return
        done = [x for x in items[:-1] if x['id'] not in self.sent and x['kind'] != 'user']
        # Up to the last finished top-level text, so tool lines in between still merge into one message.
        last = max((i for i, x in enumerate(done) if x['kind'] == 'text' and not x.get('parent_tool_use_id')
                    and x.get('text', '').strip()), default=None)
        if last is None: return
        done = done[:last + 1]
        parts = self.body(done)
        files = [f for x in done if x['kind'] == 'text' and not x.get('parent_tool_use_id')
                 for f in render.extract_files(x['text'])[1]]
        self.sent.update(x['id'] for x in done)
        await self.send_parts(parts, files)

    async def send_parts(self, parts, files, live=None):
        sent = []
        for kind, text in parts:
            limit = self.kind.max_text - (60 if kind != 'text' else 0)
            for chunk in render.split(text, limit):
                html_text, plain = render.to_html(kind, chunk), chunk
                try:
                    if live:
                        await self.kind.edit_text(self.chat_id, live, html_text, plain)
                        sent.append(live); live = None
                    else: sent.append(await self.kind.send_text(self.chat_id, html_text, plain))
                except Exception as exc:
                    log.warning('Channel send failed: %s', exc)
        if live: await self.kind.delete(self.chat_id, live)
        for path in dict.fromkeys(files):
            try:
                if not Path(path).is_file(): raise FileNotFoundError(f'File not found: {path}')
                sent.append(await self.kind.send_file(self.chat_id, path))
            except Exception as exc:
                try: sent.append(await self.kind.send_text(self.chat_id, html.escape(str(exc)), str(exc)))
                except Exception: pass
        if self.thread: self.service.remember(self.kind, sent, self.sid)

    async def flush_result(self, result):
        items = self.pending_items()
        if result is not None:
            end = next((i for i, x in enumerate(items) if x['id'] == result['id']), None)
            items = items[:end + 1] if end is not None else []
            # Queued items move to the end when Claude reads them, so a result that came before ours
            # (a turn started elsewhere) is not an answer: keep waiting from our item.
            answered = {x['id'] for x in items if x['kind'] == 'user' and x['id'] in self.waiting and not x.get('pending')}
            if not answered: return
            self.waiting -= answered
            self.cursor = next(iter(self.waiting), None)
        else:
            self.waiting.clear()
        files = []
        for value in items:
            if value['kind'] == 'text' and not value.get('parent_tool_use_id') and value['id'] not in self.sent:
                files += render.extract_files(value['text'])[1]
        parts = self.body(items)
        if result is not None and result.get('is_error') and not any(k == 'text' for k, _ in parts):
            parts.append(('text', 'Error: ' + (result.get('error') or result.get('text') or 'turn failed')))
        if result is None and not parts: parts.append(('text', 'The session stopped.'))
        live, self.live, self.live_text = self.live, None, ''
        await self.send_parts(parts, files, live)

    # Interactive requests: tool permission, AskUserQuestion, ExitPlanMode.
    async def permission(self, request):
        if request['id'] in self.prompts: return
        self.prompts[request['id']] = None
        mid = await self.service.prompts.show(self.kind, self.chat_id, self.sid, request)
        if mid: self.prompts[request['id']] = mid

    async def resolved(self, pid, decision):
        await self.service.prompts.resolved(self.sid, pid, decision)
