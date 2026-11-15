"""Bot types by `type` key. Add a new type by writing a ChannelKind subclass and registering it here."""
from .feishu import Feishu
from .telegram import Telegram

KINDS = {kind.type: kind for kind in (Telegram, Feishu)}
