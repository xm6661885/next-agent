"""data/config/channels.toml: message channels bound to Claude agents or Chat assistants, plus per-target prompts."""
import re
from typing import Any, Literal
import tomlkit
from pydantic import model_validator, BaseModel, ConfigDict, Field, field_validator
from ..paths import atomic_write
from ..tomlstore import TomlFile

DEFAULT_PROMPT = '''# Message channel
The user is talking to you through a chat app ({channel}), usually from a phone. Messages from the channel start with "[system] Via {channel}". Lines starting with [system] are added by the system, not typed by the user.
- Keep replies short and readable on a small screen. Markdown is converted, but avoid wide tables.
- Files the user sends are saved locally; their paths are given in the message.
- To send a file back, put a tag on its own line: <send-file path="/absolute/path/to/file"/>
  The tag is removed from your reply and the file is delivered (images as photos). Use one tag per file.'''


class ChannelConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    @model_validator(mode='before')
    @classmethod
    def removed_fields(cls, value):
        # timestamp moved to the agent settings
        return {k: v for k, v in value.items() if k != 'timestamp'} if isinstance(value, dict) else value

    id: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]{0,39}$')
    name: str = ''
    type: str = 'telegram'
    enabled: bool = True
    target_kind: Literal['agent', 'more_agent', 'assistant'] = 'agent'
    target_id: str = ''           # Claude agent id, More Agent id, or Chat assistant id
    session_id: str = ''          # bound session; empty = created on the first message
    allow_from: list[str] = Field(default_factory=list)   # sender ids; "*" = everyone; empty = nobody
    stream: bool = False
    show_thinking: bool = False
    show_tools: bool = False
    settings: dict[str, Any] = Field(default_factory=dict)  # type specific (telegram: token, proxy)

    @field_validator('allow_from', mode='before')
    @classmethod
    def as_strings(cls, value):
        return [str(v).strip() for v in value if str(v).strip()] if isinstance(value, list) else value


class ChannelsConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')
    channels: list[ChannelConfig] = Field(default_factory=list)
    prompts: dict[str, str] = Field(default_factory=dict)   # "<target_kind>:<target_id>" -> channel prompt

    @field_validator('channels')
    @classmethod
    def unique(cls, value):
        ids = [c.id for c in value]
        if len(ids) != len(set(ids)): raise ValueError('Channel ids must be unique')
        return value


TEMPLATE = '''# Message channels (Telegram bots) that talk to a Claude agent, More Agent, or Chat assistant session.
# [[channels]] id, name, type, enabled, target_kind (agent | more_agent | assistant), target_id, session_id, allow_from, stream,
# show_thinking, show_tools, and a [channels.settings] table for the type
# (telegram: token, proxy).
# [prompts] maps "<target_kind>:<target_id>" to the prompt injected into bound sessions ("" = built-in).
'''


def migrate(path):
    """Old files bound channels with `agent_id` and keyed prompts by agent id: convert and rewrite."""
    if not path.exists(): return
    doc = tomlkit.parse(path.read_text())
    raw = doc.unwrap()
    if not any('agent_id' in c for c in raw.get('channels', [])) and all(':' in k for k in raw.get('prompts', {})): return
    for channel in raw.get('channels', []):
        if 'agent_id' in channel: channel.update(target_kind='agent', target_id=channel.pop('agent_id'))
    fill(doc, [ChannelConfig.model_validate(c) for c in raw.get('channels', [])],
         {k if ':' in k else 'agent:' + k: v for k, v in raw.get('prompts', {}).items()})
    atomic_write(path, tomlkit.dumps(doc))


def open_config(paths):
    path = paths.config_dir / 'channels.toml'
    migrate(path)
    return TomlFile(path, ChannelsConfig, TEMPLATE)


def slug(name, taken):
    base = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')[:30] or 'channel'
    if not re.match(r'^[a-z0-9]', base): base = 'c' + base
    candidate, n = base, 2
    while candidate in taken:
        candidate, n = f'{base}-{n}', n + 1
    return candidate


def write(config, channels=None, prompts=None):
    """Replace the channels array and/or prompts table, keeping the header comments."""
    fill(config.doc, channels, prompts)
    config.save()


def fill(doc, channels=None, prompts=None):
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
