"""Telegram Bot API over long polling (no public URL needed)."""
import asyncio
import hashlib
import logging
import mimetypes
import tempfile
from pathlib import Path
import httpx
from pydantic import BaseModel, ConfigDict
from ..base import ChannelKind, Incoming

log = logging.getLogger(__name__)
PHOTO_TYPES = {'.jpg', '.jpeg', '.png', '.webp'}
COMMANDS = [('new', 'Start a new session'), ('model', 'Show or switch the model'), ('effort', 'Show or switch the reasoning effort'),
            ('compact', 'Compact the conversation'), ('stop', 'Stop the current turn'), ('help', 'Show help')]


class TelegramError(Exception):
    def __init__(self, description, code=0, retry_after=0):
        super().__init__(description)
        self.code, self.retry_after = code, retry_after


class Settings(BaseModel):
    model_config = ConfigDict(extra='ignore')
    token: str = ''
    proxy: str = ''


class Telegram(ChannelKind):
    type = 'telegram'
    label = 'Telegram'
    Settings = Settings
    fields = [{'key': 'token', 'label': 'Bot token', 'kind': 'text', 'placeholder': '123456:ABC...'},
              {'key': 'proxy', 'label': 'HTTP proxy', 'kind': 'text', 'placeholder': 'http://127.0.0.1:7890'}]
    max_text = 3800
    download_limit = 20 * 1024 * 1024

    def __init__(self, config, service, all_messages=False):
        # Telegram itself decides what a bot sees in groups (privacy mode), so all_messages changes nothing here.
        super().__init__(config, service, all_messages)
        self.client = httpx.AsyncClient(proxy=self.settings.proxy or None, timeout=httpx.Timeout(70, connect=15))
        self.base = f'https://api.telegram.org/bot{self.settings.token}'
        self.groups = {}   # media_group_id -> (Incoming, flush task)

    def bot_key(self): return self.settings.token

    async def call(self, method, files=None, timeout=None, **params):
        for _ in range(3):
            if files:
                response = await self.client.post(f'{self.base}/{method}', data={k: str(v) for k, v in params.items()},
                                                   files=files, timeout=timeout or 300)
            else:
                response = await self.client.post(f'{self.base}/{method}', json=params, timeout=timeout or 70)
            data = response.json()
            if data.get('ok'): return data['result']
            retry = (data.get('parameters') or {}).get('retry_after', 0)
            if data.get('error_code') == 429 and retry:
                await asyncio.sleep(min(retry, 30)); continue
            raise TelegramError(data.get('description', 'Telegram error'), data.get('error_code', 0), retry)
        raise TelegramError('Too many requests', 429)

    async def run(self):
        if not self.settings.token: raise TelegramError('Bot token is empty')
        offset = None
        while True:
            try:
                if not self.identity:
                    me = await self.call('getMe')
                    self.identity = '@' + me.get('username', '')
                    self.mention_id = self.identity.lower()
                    await self.call('setMyCommands', commands=[{'command': c, 'description': d} for c, d in COMMANDS])
                self.set_status('running')
                params = {'timeout': 50, 'allowed_updates': ['message', 'callback_query']}
                if offset is not None: params['offset'] = offset
                for update in await self.call('getUpdates', **params):
                    offset = update['update_id'] + 1
                    try: await self.update(update)
                    except Exception: log.exception('Telegram update failed')
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if isinstance(exc, TelegramError) and exc.code in (401, 404):
                    self.set_status('error', 'Invalid bot token'); raise
                self.set_status('error', str(exc) or type(exc).__name__)
                await asyncio.sleep(10)

    def set_status(self, status, error=''):
        if (self.status, self.error) != (status, error):
            self.status, self.error = status, error
            self.service.changed()

    async def close(self):
        for _, task in self.groups.values(): task.cancel()
        await self.client.aclose()

    async def update(self, update):
        if 'callback_query' in update:
            query = update['callback_query']
            message = query.get('message') or {}
            await self.service.on_callback(self, str(message.get('chat', {}).get('id', '')),
                                           str(query['from']['id']), query.get('data', ''), query['id'])
            return
        message = update.get('message')
        if not message or 'from' not in message: return
        sender = message['from']
        if sender.get('is_bot'): return   # other bots (e.g. the other members of a group chat) are never input
        incoming = Incoming(chat_id=str(message['chat']['id']), user_id=str(sender['id']),
                            user_name=sender.get('username') or sender.get('first_name', ''),
                            text=message.get('text') or message.get('caption') or '',
                            reply_to=str(message['reply_to_message']['message_id']) if message.get('reply_to_message') else None,
                            message_id=self.dedupe_id(message), mentions=self.mentions(message))
        if not self.service.allowed(self, incoming.user_id):
            await self.service.on_message(self, incoming)   # the service replies with the "not allowed" notice
            return
        text = incoming.text
        if text.startswith('/') and not message.get('caption'):
            name, _, arg = text[1:].partition(' ')
            name = name.split('@')[0].lower()
            await self.service.on_command(self, incoming, name, arg.strip())
            return
        await self.download(message, incoming)
        group = message.get('media_group_id')
        if group:
            # An album arrives as one update per item; deliver it as one message.
            if group in self.groups:
                first, task = self.groups[group]
                task.cancel()
                first.files += incoming.files
                first.errors += incoming.errors
                first.text = first.text or incoming.text
                incoming = first
            self.groups[group] = (incoming, asyncio.create_task(self.flush(group)))
            return
        await self.service.on_message(self, incoming)

    @staticmethod
    def dedupe_id(message):
        """Same for every bot that receives this message. message_id is not: in basic groups each bot numbers
        messages on its own (only supergroups share ids)."""
        media = [message['photo'][-1]] if message.get('photo') else []
        media += [message[k] for k in ('document', 'voice', 'audio', 'video') if k in message]
        files = [m.get('file_unique_id', '') for m in media]
        body = (message.get('text') or message.get('caption') or '') + '|'.join(files)
        return f"{message['chat']['id']}:{message['from']['id']}:{message['date']}:{hashlib.sha1(body.encode()).hexdigest()[:12]}"

    def mentions(self, message):
        text = (message.get('text') or message.get('caption') or '').encode('utf-16-le')
        found = []
        for entity in message.get('entities') or message.get('caption_entities') or []:
            if entity['type'] == 'mention':
                found.append(text[entity['offset'] * 2:(entity['offset'] + entity['length']) * 2].decode('utf-16-le').lower())
            elif entity['type'] == 'text_mention' and entity['user'].get('username'):
                found.append('@' + entity['user']['username'].lower())
        replied = (message.get('reply_to_message') or {}).get('from') or {}
        if replied.get('username') and '@' + replied['username'].lower() == self.mention_id: found.append(self.mention_id)
        return list(dict.fromkeys(found))

    async def flush(self, group):
        await asyncio.sleep(1.5)
        incoming, _ = self.groups.pop(group)
        await self.service.on_message(self, incoming)

    async def download(self, message, incoming):
        found = []
        if message.get('photo'):
            photo = message['photo'][-1]
            found.append((f"photo-{message['message_id']}.jpg", photo))
        for key in ('document', 'video', 'audio', 'voice', 'video_note', 'animation'):
            value = message.get(key)
            if value:
                ext = mimetypes.guess_extension(value.get('mime_type') or '') or ('.ogg' if key == 'voice' else '.bin')
                found.append((value.get('file_name') or f"{key}-{message['message_id']}{ext}", value))
        for name, value in found:
            if value.get('file_size', 0) > self.download_limit:
                incoming.errors.append(f'{name} is larger than 20 MB, which bots cannot download')
                continue
            try:
                info = await self.call('getFile', file_id=value['file_id'])
                handle, path = tempfile.mkstemp(prefix='tg-', dir=self.service.tmp)
                with open(handle, 'wb') as out:
                    async with self.client.stream('GET', f"https://api.telegram.org/file/bot{self.settings.token}/{info['file_path']}") as response:
                        response.raise_for_status()
                        async for chunk in response.aiter_bytes(1 << 16): out.write(chunk)
                incoming.files.append((name, path))
            except Exception as exc:
                incoming.errors.append(f'{name}: download failed ({exc})')

    @staticmethod
    def markup(buttons):
        if not buttons: return None
        return {'inline_keyboard': [[{'text': label, 'callback_data': data} for label, data in row] for row in buttons]}

    async def send_text(self, chat_id, html, plain, buttons=None, reply_to=None, live=False):
        params = {'chat_id': chat_id, 'link_preview_options': {'is_disabled': True}}
        if buttons: params['reply_markup'] = self.markup(buttons)
        if reply_to: params['reply_parameters'] = {'message_id': int(reply_to), 'allow_sending_without_reply': True}
        try: result = await self.call('sendMessage', text=html, parse_mode='HTML', **params)
        except TelegramError as exc:
            if exc.code != 400: raise
            result = await self.call('sendMessage', text=plain[:4096], **params)
        return str(result['message_id'])

    async def edit_text(self, chat_id, message_id, html, plain, buttons=None):
        params = {'chat_id': chat_id, 'message_id': int(message_id), 'link_preview_options': {'is_disabled': True}}
        if buttons is not None: params['reply_markup'] = self.markup(buttons) or {'inline_keyboard': []}
        try: await self.call('editMessageText', text=html, parse_mode='HTML', **params)
        except TelegramError as exc:
            if 'not modified' in str(exc): return
            if exc.code != 400: raise
            try: await self.call('editMessageText', text=plain[:4096], **params)
            except TelegramError as again:
                if 'not modified' not in str(again): raise

    async def delete(self, chat_id, message_id):
        try: await self.call('deleteMessage', chat_id=chat_id, message_id=int(message_id))
        except TelegramError: pass

    async def send_file(self, chat_id, path, caption=''):
        path = Path(path)
        size = path.stat().st_size
        if size > 50 * 1024 * 1024: raise TelegramError(f'{path.name} is larger than 50 MB, the bot upload limit')
        photo = path.suffix.lower() in PHOTO_TYPES and size <= 10 * 1024 * 1024
        method, field = ('sendPhoto', 'photo') if photo else ('sendDocument', 'document')
        params = {'chat_id': chat_id}
        if caption: params['caption'] = caption[:1000]
        with open(path, 'rb') as handle:
            try: result = await self.call(method, files={field: (path.name, handle)}, **params)
            except TelegramError as exc:
                if not photo or exc.code != 400: raise
                handle.seek(0)   # e.g. PHOTO_INVALID_DIMENSIONS: send the original as a document
                result = await self.call('sendDocument', files={'document': (path.name, handle)}, **params)
        return str(result['message_id'])

    async def typing(self, chat_id):
        try: await self.call('sendChatAction', chat_id=chat_id, action='typing', timeout=15)
        except Exception: pass

    async def answer_callback(self, callback, text=''):
        try: await self.call('answerCallbackQuery', callback_query_id=callback, text=text[:200])
        except Exception: pass
