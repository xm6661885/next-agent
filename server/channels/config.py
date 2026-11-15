"""data/config/channels.toml: message channels bound to Claude agents, plus per-agent channel prompts."""
import re
from typing import Any
import tomlkit
from pydantic import BaseModel, ConfigDict, Field, field_validator
from ..tomlstore import TomlFile

DEFAULT_PROMPT = '''# Message channel
The user is talking to you through a chat app ({channel}), usually from a phone. Messages from the channel start with "[via {channel}]".
- Keep replies short and readable on a small screen. Markdown is converted, but avoid wide tables.
- Files the user sends are saved locally; their paths are given in the message.
- To send a file back, put a tag on its own line: <send-file path="/absolute/path/to/file"/>
  The tag is removed from your reply and the file is delivered (images as photos). Use one tag per file.'''


class ChannelConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]{0,39}$')
    name: str = ''
    type: str = 'telegram'
    enabled: bool = True
    agent_id: str = ''
    session_id: str = ''          # bound session; empty = created on the first message
    allow_from: list[str] = Field(default_factory=list)   # sender ids; empty = nobody
    stream: bool = False
    show_thinking: bool = False
    show_tools: bool = False
    timestamp: bool = False       # prefix incoming messages with "[system] <local date time>"
    settings: dict[str, Any] = Field(default_factory=dict)  # type specific (telegram: token, proxy)

    @field_validator('allow_from', mode='before')
    @classmethod
    def as_strings(cls, value):
        return [str(v).strip() for v in value if str(v).strip()] if isinstance(value, list) else value


class ChannelsConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')
    channels: list[ChannelConfig] = Field(default_factory=list)
    prompts: dict[str, str] = Field(default_factory=dict)   # agent id -> channel prompt ('' = built-in)

    @field_validator('channels')
    @classmethod
    def unique(cls, value):
        ids = [c.id for c in value]
        if len(ids) != len(set(ids)): raise ValueError('Channel ids must be unique')
        return value


TEMPLATE = '''# Message channels (Telegram bots, ...) that talk to a Claude agent session.
# [[channels]] id, name, type, enabled, agent_id, session_id, allow_from, stream, show_thinking, show_tools,
# timestamp, and a [channels.settings] table for the type (telegram: token, proxy).
# [prompts] maps agent ids to the prompt injected into bound sessions ("" = built-in).
'''


def open_config(paths):
    return TomlFile(paths.config_dir / 'channels.toml', ChannelsConfig, TEMPLATE)


def slug(name, taken):
    base = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')[:30] or 'channel'
    if not re.match(r'^[a-z0-9]', base): base = 'c' + base
    candidate, n = base, 2
    while candidate in taken:
        candidate, n = f'{base}-{n}', n + 1
    return candidate


def write(config, channels=None, prompts=None):
    """Replace the channels array and/or prompts table, keeping the header comments."""
    doc = config.doc
    if channels is not None:
        array = tomlkit.aot()
        for channel in channels:
            table = tomlkit.table()
            for key, value in channel.model_dump().items():
                if key != 'settings': table[key] = value
            settings = tomlkit.table()
            for key, value in channel.settings.items(): settings[key] = value
            table['settings'] = settings
            array.append(table)
        doc['channels'] = array
    if prompts is not None:
        table = tomlkit.table()
        for key, value in prompts.items():
            if value: table[key] = tomlkit.string(value, multiline='\n' in value)
        doc['prompts'] = table
    config.save()
