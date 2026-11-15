"""Feishu / Lark bot over the long connection (no public callback URL needed).

The `lark-oapi` WebSocket client keeps its event loop in a module global and blocks, so every Feishu bot shares
one daemon thread running that loop; events are handed to the main loop with run_coroutine_threadsafe.
REST calls (send, edit, upload, download) use httpx with a cached tenant access token.
"""
import asyncio
import html as htmllib
import json
import logging
import mimetypes
import re
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
import httpx
from pydantic import BaseModel, ConfigDict
from ..base import ChannelKind, Incoming

log = logging.getLogger(__name__)
DOMAINS = {'feishu': 'https://open.feishu.cn', 'lark': 'https://open.larksuite.com'}
IMAGE_TYPES = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp'}
FILE_TYPES = {'.pdf': 'pdf', '.doc': 'doc', '.docx': 'doc', '.xls': 'xls', '.xlsx': 'xls', '.ppt': 'ppt', '.pptx': 'ppt',
              '.mp4': 'mp4', '.opus': 'opus'}
_loop = None


def lark_loop():
    """The shared event loop thread for every lark-oapi WebSocket client (imports lark-oapi on first use)."""
    global _loop
    if _loop is None:
        import lark_oapi.ws.client as wsclient
        _loop = asyncio.new_event_loop()
        wsclient.loop = _loop
        threading.Thread(target=_loop.run_forever, name='lark-ws', daemon=True).start()
    return _loop


def to_markdown(text):
    """The service's limited HTML (b, i, code, pre, a, blockquote) -> Feishu markdown."""
    text = re.sub(r'<pre><code[^>]*>(.*?)</code></pre>', lambda m: '```\n' + m.group(1) + '\n```', text, flags=re.S)
    text = re.sub(r'<a href="([^"]*)">(.*?)</a>', r'[\2](\1)', text, flags=re.S)
    text = re.sub(r'<blockquote[^>]*>(.*?)</blockquote>',
                  lambda m: '\n'.join('> ' + line for line in m.group(1).split('\n')), text, flags=re.S)
    text = re.sub(r'</?(b|strong)>', '**', text)
    text = re.sub(r'</?(i|em)>', '*', text)
    text = re.sub(r'</?code>', '`', text)
    text = re.sub(r'</?s>', '~~', text)
    return htmllib.unescape(re.sub(r'<[^>]+>', '', text))


class FeishuError(Exception):
    pass


class Settings(BaseModel):
    model_config = ConfigDict(extra='ignore')
    app_id: str = ''
    app_secret: str = ''
    domain: str = 'feishu'


class Feishu(ChannelKind):
    type = 'feishu'
    label = 'Feishu'
    Settings = Settings
    fields = [{'key': 'app_id', 'label': 'App ID', 'kind': 'text', 'placeholder': 'cli_...'},
              {'key': 'app_secret', 'label': 'App secret', 'kind': 'secret', 'placeholder': ''},
              {'key': 'domain', 'label': 'Domain', 'kind': 'text', 'placeholder': 'feishu or lark'}]
    max_text = 8000
    download_limit = 100 * 1024 * 1024

    def bot_key(self): return self.settings.app_id

    def __init__(self, config, service, all_messages=False):
        super().__init__(config, service, all_messages)
        self.base = DOMAINS.get(self.settings.domain.strip().lower() or 'feishu', DOMAINS['feishu'])
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=15))
        self.access, self.expires = '', 0.0
        self.cards = deque(maxlen=500)   # message ids sent as interactive cards (edited with PATCH)
        self.sent = deque(maxlen=500)    # message ids sent by this bot (reply detection)
        self.toasts = {}
        self.ws = self.future = self.main = None

    async def token(self):
        if time.time() > self.expires:
            response = await self.client.post(self.base + '/open-apis/auth/v3/tenant_access_token/internal',
                                              json={'app_id': self.settings.app_id, 'app_secret': self.settings.app_secret})
            data = response.json()
            if data.get('code'): raise FeishuError(f"{data.get('msg')} ({data['code']})")
            self.access, self.expires = data['tenant_access_token'], time.time() + data['expire'] - 120
        return self.access

    async def api(self, method, path, **kwargs):
        response = await self.client.request(method, self.base + path, headers={'Authorization': 'Bearer ' + await self.token()}, **kwargs)
        data = response.json()
        if data.get('code'): raise FeishuError(f"{data.get('msg')} ({data['code']})")
        return data.get('data', data)

    def set_status(self, status, error=''):
        if (self.status, self.error) != (status, error):
            self.status, self.error = status, error
            self.service.changed()

    async def run(self):
        if not self.settings.app_id or not self.settings.app_secret: raise FeishuError('App ID and secret are required')
        self.main = asyncio.get_running_loop()
        try: info = (await self.api('GET', '/open-apis/bot/v3/info'))['bot']
        except FeishuError as exc:
            self.set_status('error', str(exc)); raise
        self.identity, self.mention_id = info.get('app_name', ''), info.get('open_id', '')
        import lark_oapi as lark
        handler = (lark.EventDispatcherHandler.builder('', '')
                   .register_p2_im_message_receive_v1(self.on_event)
                   .register_p2_card_action_trigger(self.on_card).build())
        loop = lark_loop()
        self.ws = lark.ws.Client(self.settings.app_id, self.settings.app_secret, event_handler=handler, domain=self.base,
                                 log_level=lark.LogLevel.WARNING)
        self.ws.on_reconnecting = lambda: self.main.call_soon_threadsafe(self.set_status, 'error', 'Reconnecting')
        self.ws.on_reconnected = lambda: self.main.call_soon_threadsafe(self.set_status, 'running')
        self.future = asyncio.run_coroutine_threadsafe(self.connect(), loop)
        self.set_status('running')
        await asyncio.wrap_future(self.future)

    async def connect(self):
        """Runs on the lark loop: what lark.ws.Client.start() does, without blocking a thread per bot."""
        from lark_oapi.ws.exception import ClientException
        try: await self.ws._connect()
        except ClientException: raise
        except Exception:
            await self.ws._disconnect()
            await self.ws._reconnect()
        await self.ws._ping_loop()

    async def close(self):
        if self.future:
            self.ws._auto_reconnect = False
            self.future.cancel()
            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(self.ws._disconnect(), _loop))
        await self.client.aclose()

    # Inbound (lark thread -> main loop)
    def on_event(self, data):
        import lark_oapi as lark
        asyncio.run_coroutine_threadsafe(self.message(json.loads(lark.JSON.marshal(data.event))), self.main)

    def on_card(self, data):
        import lark_oapi as lark
        from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse
        event = json.loads(lark.JSON.marshal(data.event))
        key = event.get('token') or str(time.time())
        try: asyncio.run_coroutine_threadsafe(self.card(event, key), self.main).result(timeout=2.5)
        except Exception as exc: log.warning('Feishu card action failed: %s', exc)
        toast = self.toasts.pop(key, '')
        return P2CardActionTriggerResponse({'toast': {'type': 'info', 'content': toast}} if toast else {})

    async def card(self, event, key):
        value = (event.get('action') or {}).get('value') or {}
        await self.service.on_callback(self, (event.get('context') or {}).get('open_chat_id', ''),
                                       (event.get('operator') or {}).get('open_id', ''), value.get('d', ''), key)

    async def message(self, event):
        try: await self.handle(event)
        except Exception: log.exception('Feishu message failed')

    async def handle(self, event):
        sender, msg = event.get('sender') or {}, event['message']
        if sender.get('sender_type') != 'user': return
        mentions = msg.get('mentions') or []
        ids = [(m.get('id') or {}).get('open_id', '') for m in mentions]
        if msg.get('chat_type') != 'p2p' and not self.all_messages and self.mention_id not in ids: return
        text, keys = self.content(msg)
        for mention, oid in zip(mentions, ids):
            own = oid == self.mention_id and not self.all_messages
            text = text.replace(mention['key'], '' if own else '@' + mention.get('name', ''))
        if msg.get('parent_id') and msg['parent_id'] in self.sent: ids.append(self.mention_id)
        incoming = Incoming(chat_id=msg['chat_id'], user_id=(sender.get('sender_id') or {}).get('open_id', ''),
                            text=text.strip(), reply_to=msg.get('parent_id') or None, message_id=msg['message_id'],
                            mentions=list(dict.fromkeys(i for i in ids if i)))
        if not self.service.allowed(self, incoming.user_id):
            await self.service.on_message(self, incoming)   # the service replies with the "not allowed" notice
            return
        if incoming.text.startswith('/') and not keys:
            name, _, arg = incoming.text[1:].partition(' ')
            await self.service.on_command(self, incoming, name.lower(), arg.strip())
            return
        await self.download(msg['message_id'], keys, incoming)
        await self.service.on_message(self, incoming)

    @staticmethod
    def content(msg):
        """-> (text, [(resource type, key, file name)])"""
        data, mid, typ = json.loads(msg.get('content') or '{}'), msg['message_id'], msg.get('message_type')
        if typ == 'text': return data.get('text', ''), []
        if typ == 'image': return '', [('image', data['image_key'], f'image-{mid}')]
        if typ in ('file', 'media'): return '', [('file', data['file_key'], data.get('file_name') or f'file-{mid}')]
        if typ == 'audio': return '', [('file', data['file_key'], f'audio-{mid}.opus')]
        if typ == 'post':
            lines, keys = [data.get('title', '')], []
            for row in data.get('content') or []:
                line = ''
                for part in row:
                    tag = part.get('tag')
                    if tag in ('text', 'a', 'md'): line += part.get('text', '')
                    elif tag == 'at': line += part.get('user_id', '')
                    elif tag == 'img': keys.append(('image', part['image_key'], f'image-{mid}-{len(keys)}'))
                    elif tag == 'media': keys.append(('file', part['file_key'], f'video-{mid}-{len(keys)}.mp4'))
                lines.append(line)
            return '\n'.join(line for line in lines if line), keys
        return '', []

    async def download(self, mid, keys, incoming):
        for typ, key, name in keys:
            try:
                handle, path = tempfile.mkstemp(prefix='fs-', dir=self.service.tmp)
                with open(handle, 'wb') as out:
                    async with self.client.stream('GET', f'{self.base}/open-apis/im/v1/messages/{mid}/resources/{key}',
                                                  params={'type': typ}, headers={'Authorization': 'Bearer ' + await self.token()}) as response:
                        response.raise_for_status()
                        if typ == 'image' and '.' not in name:
                            name += mimetypes.guess_extension(response.headers.get('content-type', '').split(';')[0]) or '.png'
                        size = 0
                        async for chunk in response.aiter_bytes(1 << 16):
                            size += len(chunk)
                            if size > self.download_limit: raise FeishuError('larger than 100 MB')
                            out.write(chunk)
                incoming.files.append((name, path))
            except Exception as exc:
                Path(path).unlink(missing_ok=True)
                incoming.errors.append(f'{name}: download failed ({exc})')

    # Outbound
    @staticmethod
    def card_content(text, buttons=None):
        elements = [{'tag': 'markdown', 'content': text or ' '}]
        for row in buttons or []:
            for label, data in row:
                elements.append({'tag': 'button', 'text': {'tag': 'plain_text', 'content': label}, 'type': 'default',
                                 'width': 'fill', 'behaviors': [{'type': 'callback', 'value': {'d': data}}]})
        return {'schema': '2.0', 'config': {'update_multi': True}, 'body': {'elements': elements}}

    @staticmethod
    def post_content(text):
        return {'zh_cn': {'content': [[{'tag': 'md', 'text': text or ' '}]]}}

    async def send_text(self, chat_id, html, plain, buttons=None, reply_to=None, live=False):
        text = to_markdown(html)
        card = bool(buttons) or live
        body = {'msg_type': 'interactive' if card else 'post',
                'content': json.dumps(self.card_content(text, buttons) if card else self.post_content(text), ensure_ascii=False)}
        if reply_to: data = await self.api('POST', f'/open-apis/im/v1/messages/{reply_to}/reply', json=body)
        else: data = await self.api('POST', '/open-apis/im/v1/messages', params={'receive_id_type': 'chat_id'},
                                    json={'receive_id': chat_id, **body})
        mid = data['message_id']
        self.sent.append(mid)
        if card: self.cards.append(mid)
        return mid

    async def edit_text(self, chat_id, message_id, html, plain, buttons=None):
        text = to_markdown(html)
        if message_id in self.cards:
            await self.api('PATCH', f'/open-apis/im/v1/messages/{message_id}',
                           json={'content': json.dumps(self.card_content(text, buttons), ensure_ascii=False)})
        else:
            await self.api('PUT', f'/open-apis/im/v1/messages/{message_id}',
                           json={'msg_type': 'post', 'content': json.dumps(self.post_content(text), ensure_ascii=False)})

    async def delete(self, chat_id, message_id):
        try: await self.api('DELETE', f'/open-apis/im/v1/messages/{message_id}')
        except FeishuError: pass

    async def send_file(self, chat_id, path, caption=''):
        path = Path(path)
        size = path.stat().st_size
        image = path.suffix.lower() in IMAGE_TYPES and size <= 10 * 1024 * 1024
        if not image and size > 30 * 1024 * 1024: raise FeishuError(f'{path.name} is larger than 30 MB, the bot upload limit')
        with open(path, 'rb') as handle:
            if image:
                key = (await self.api('POST', '/open-apis/im/v1/images', data={'image_type': 'message'},
                                      files={'image': (path.name, handle)}))['image_key']
                body = {'msg_type': 'image', 'content': json.dumps({'image_key': key})}
            else:
                key = (await self.api('POST', '/open-apis/im/v1/files', files={'file': (path.name, handle)},
                                      data={'file_type': FILE_TYPES.get(path.suffix.lower(), 'stream'), 'file_name': path.name}))['file_key']
                body = {'msg_type': 'file', 'content': json.dumps({'file_key': key})}
        data = await self.api('POST', '/open-apis/im/v1/messages', params={'receive_id_type': 'chat_id'},
                              json={'receive_id': chat_id, **body})
        self.sent.append(data['message_id'])
        if caption: await self.send_text(chat_id, htmllib.escape(caption), caption)
        return data['message_id']

    async def answer_callback(self, callback, text=''):
        self.toasts[callback] = text
