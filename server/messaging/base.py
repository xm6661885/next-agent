"""What every bot type implements. Channels and GroupChat talk to bots only through this interface."""
from dataclasses import dataclass, field
from pydantic import BaseModel, ConfigDict


class NoSettings(BaseModel):
    model_config = ConfigDict(extra='ignore')


@dataclass
class Incoming:
    chat_id: str
    user_id: str
    user_name: str = ''
    text: str = ''
    files: list = field(default_factory=list)   # [(display name, local temp path)]
    reply_to: str | None = None                  # id of the channel message this one replies to
    errors: list = field(default_factory=list)   # e.g. files that could not be downloaded
    message_id: str = ''                         # IM id of this message (dedupe across bots)
    mentions: list = field(default_factory=list) # `mention_id`s of bots @mentioned, plus this bot when replying to it


class ChannelKind:
    """Subclasses set `type`, `label`, `Settings` (pydantic model for ChannelConfig.settings), `fields`
    (UI form: [{key, label, kind: text|secret, placeholder}]) and `max_text`, and implement the async methods.

    `run()` loops until cancelled and reports to the service, any object providing:
      await service.on_message(self, Incoming)
      await service.on_command(self, Incoming, name, arg)
      await service.on_callback(self, chat_id, user_id, data, callback_id)
      service.allowed(self, user_id) -> bool   (cheap pre-check before downloading files)
      service.changed()                         (status / identity changed)
      service.tmp                               (Path for downloads; the service deletes the files)
    `config` needs `id`, `type` and `settings`. `all_messages=False`: in group chats only messages that @mention
    the bot are reported (where the platform delivers more). `mention_id` is set once connected and is what
    Incoming.mentions contains for this bot.
    Text is passed as `html` (the service's limited HTML: b, i, code, pre, a, blockquote) plus a `plain` fallback.
    Buttons are rows of (label, data) with data at most 32 ASCII chars. `live=True` marks a message that will be
    edited while a reply streams (Feishu sends it as a card).
    """
    type = ''
    label = ''
    Settings = NoSettings
    fields = []
    max_text = 4000
    running = {}   # (type, bot key) -> kind: one bot account can only be connected once (Telegram getUpdates conflicts)

    def __init__(self, config, service, all_messages=False):
        self.config, self.service, self.all_messages = config, service, all_messages
        self.settings = self.Settings.model_validate(config.settings)
        self.status, self.error, self.identity, self.mention_id = 'starting', '', '', ''

    @property
    def id(self): return self.config.id

    def bot_key(self):
        """Identifies the bot account; two instances with the same key would steal each other's updates."""
        return str(sorted(self.settings.model_dump().items()))

    async def serve(self, owner):
        """Run unless the same bot account already runs elsewhere. `owner` names this use, e.g. 'channel X'."""
        key = (self.type, self.bot_key())
        other = ChannelKind.running.get(key)
        if other is not None and other is not self:
            self.status, self.error = 'error', f'This bot is already used by {other.owner}. A bot can only be used in one place.'
            raise RuntimeError(self.error)
        ChannelKind.running[key], self.owner = self, owner
        try: await self.run()
        finally:
            if ChannelKind.running.get(key) is self: del ChannelKind.running[key]

    async def run(self): raise NotImplementedError
    async def close(self): pass
    async def send_text(self, chat_id, html, plain, buttons=None, reply_to=None, live=False) -> str: raise NotImplementedError
    async def edit_text(self, chat_id, message_id, html, plain, buttons=None): raise NotImplementedError
    async def delete(self, chat_id, message_id): raise NotImplementedError
    async def send_file(self, chat_id, path, caption='') -> str: raise NotImplementedError
    async def typing(self, chat_id): pass
    async def answer_callback(self, callback, text=''): pass
