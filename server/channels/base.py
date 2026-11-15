"""What every channel type implements. The service talks to channels only through this interface."""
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


class ChannelKind:
    """Subclasses set `type`, `label`, `Settings` (pydantic model for ChannelConfig.settings), `fields`
    (UI form: [{key, label, kind: text|secret, placeholder}]) and `max_text`, and implement the async methods.

    `run()` loops until cancelled and reports to the service:
      await service.on_message(self, Incoming)
      await service.on_command(self, Incoming, name, arg)
      await service.on_callback(self, chat_id, user_id, data, callback_id)
    Text is passed as `html` (the service's limited HTML: b, i, code, pre, a, blockquote) plus a `plain` fallback.
    Buttons are rows of (label, data) with data at most 32 ASCII chars.
    """
    type = ''
    label = ''
    Settings = NoSettings
    fields = []
    max_text = 4000

    def __init__(self, config, service):
        self.config, self.service = config, service
        self.settings = self.Settings.model_validate(config.settings)
        self.status, self.error, self.identity = 'starting', '', ''

    @property
    def id(self): return self.config.id

    async def run(self): raise NotImplementedError
    async def close(self): pass
    async def send_text(self, chat_id, html, plain, buttons=None, reply_to=None) -> str: raise NotImplementedError
    async def edit_text(self, chat_id, message_id, html, plain, buttons=None): raise NotImplementedError
    async def delete(self, chat_id, message_id): raise NotImplementedError
    async def send_file(self, chat_id, path, caption='') -> str: raise NotImplementedError
    async def typing(self, chat_id): pass
    async def answer_callback(self, callback, text=''): pass
