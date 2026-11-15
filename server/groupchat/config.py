"""data/config/groupchat.toml: group chats of Claude agents, More Agents and Chat assistants."""
import re
from datetime import datetime, timezone
from typing import Any, Literal
import tomlkit
from pydantic import BaseModel, ConfigDict, Field, field_validator
from ..tomlstore import TomlFile

SLUG = r'^[a-z0-9][a-z0-9_-]{0,39}$'
DEFAULT_PROMPT = '''# Group chat
You are {me}, a member of the group chat "{group}" on {platform}. The other members (mention them exactly as written):
{members}
- New group messages reach you as a batch, each line prefixed with the speaker and time.
- Your final reply is posted to the group under your name. Tool calls and thinking stay private.
- {mode}
- Never @mention yourself, and do not speak for other members.
- To stay silent, reply exactly NO_REPLY (nothing else). Do this when you have nothing useful to add or the message is not for you.
- Be concise and do not repeat what others already said.'''
MENTION = ('To ask another member to answer, write their @Name in your reply (for example "@Name what do you think?"); '
           'they speak right after you. Only mention someone when you really want their answer.')
MODES = {'mention': 'Members speak when @mentioned; the host answers messages that mention nobody. ' + MENTION,
         'sequential': 'Every member answers each user message in turn. You may address someone with @Name, but it does '
                       'not give them an extra turn.',
         'parallel': "All members answer each user message at the same time, without seeing each other's answer first. "
                     'You may address someone with @Name, but it does not give them an extra turn.',
         'free': 'Members discuss in rounds; answer NO_REPLY when you have nothing to add. You may address someone with '
                 '@Name, but it does not give them an extra turn.'}
KIND_LABELS = {'agent': 'Claude agent', 'more_agent': 'coding agent', 'assistant': 'chat assistant'}


def room_host(group):
    """The host member id (mention mode): `host`, else the first member."""
    ids = [m.id for m in group.members]
    return group.host if group.host in ids else (ids[0] if ids else None)


def now(): return datetime.now(timezone.utc).isoformat()


class Member(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(pattern=SLUG)
    kind: Literal['agent', 'more_agent', 'assistant']
    ref: str = Field(min_length=1)
    name: str = ''
    description: str = ''
    session_id: str = ''
    bot: dict[str, Any] = Field(default_factory=dict)


class Group(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str = Field(pattern=SLUG)
    name: str = ''
    enabled: bool = True
    mode: Literal['mention', 'sequential', 'parallel', 'free'] = 'mention'
    host: str = ''
    prompt: str = ''
    max_hops: int = Field(default=0, ge=0)
    max_rounds: int = Field(default=0, ge=0)
    platform: Literal['', 'telegram', 'feishu'] = ''
    chat_id: str = ''
    allow_from: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=now)
    order: int = 0
    members: list[Member] = Field(default_factory=list)

    @field_validator('allow_from', mode='before')
    @classmethod
    def as_strings(cls, value):
        return [str(v).strip() for v in value if str(v).strip()] if isinstance(value, list) else value

    @field_validator('chat_id')
    @classmethod
    def one_chat(cls, value):
        value = value.strip()
        if value and not re.fullmatch(r'-?[\w.:-]+', value):
            raise ValueError('Chat ID must be one chat id (wildcards are not allowed); leave it empty to use the first chat that messages a bot')
        return value

    @field_validator('members')
    @classmethod
    def unique(cls, value):
        ids = [m.id for m in value]
        if len(ids) != len(set(ids)): raise ValueError('Member ids must be unique')
        return value


class Defaults(BaseModel):
    model_config = ConfigDict(extra='forbid')
    prompt: str = ''
    max_hops: int = Field(default=8, ge=1)
    max_rounds: int = Field(default=3, ge=1)


class GroupChatConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')
    defaults: Defaults = Field(default_factory=Defaults)
    groups: list[Group] = Field(default_factory=list)

    @field_validator('groups')
    @classmethod
    def unique(cls, value):
        ids = [g.id for g in value]
        if len(ids) != len(set(ids)): raise ValueError('Group ids must be unique')
        return value


TEMPLATE = '''# Group chats: several members (kind agent | more_agent | assistant) talk with the user in one conversation.
# [defaults] prompt ("" = built-in), max_hops, max_rounds.
# [[groups]] id, name, enabled, mode (mention | sequential | parallel | free), host, prompt, max_hops, max_rounds,
# platform ("" | telegram | feishu), chat_id, allow_from, and [[groups.members]] id, kind, ref, name, description,
# session_id, with a [groups.members.bot] table when platform is set (telegram: token, proxy; feishu: app_id,
# app_secret, domain). See docs/protocol-groupchat.md.
'''


def open_config(paths):
    return TomlFile(paths.config_dir / 'groupchat.toml', GroupChatConfig, TEMPLATE)


def slug(name, taken, fallback='group'):
    base = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')[:30] or fallback
    if not re.match(r'^[a-z0-9]', base): base = 'g' + base
    candidate, n = base, 2
    while candidate in taken:
        candidate, n = f'{base}-{n}', n + 1
    return candidate


def write(config, groups=None, defaults=None):
    """Replace the groups array and/or the defaults table, keeping the header comments."""
    if groups is not None:
        array = tomlkit.aot()
        for group in groups:
            table = tomlkit.table()
            for key, value in group.model_dump(exclude={'members'}).items():
                table[key] = tomlkit.string(value, multiline=True) if isinstance(value, str) and '\n' in value else value
            members = tomlkit.aot()
            for member in group.members:
                row = tomlkit.table()
                for key, value in member.model_dump(exclude={'bot'}).items(): row[key] = value
                if member.bot:
                    bot = tomlkit.table()
                    for key, value in member.bot.items(): bot[key] = value
                    row['bot'] = bot
                members.append(row)
            table['members'] = members
            array.append(table)
        config.doc['groups'] = array
    if defaults is not None:
        table = tomlkit.table()
        for key, value in defaults.model_dump().items():
            table[key] = tomlkit.string(value, multiline=True) if isinstance(value, str) and '\n' in value else value
        config.doc['defaults'] = table
    config.save()
