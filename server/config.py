"""Validated TOML configuration for core.toml and unified agents.toml."""
import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Any, Literal

import bcrypt
from croniter import croniter
import tomlkit
from tomlkit.items import SingleKey, KeyType
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
from .paths import DataDir, atomic_write
from .memory import DEFAULT_DREAM_CRON, DEFAULT_DREAM_PROMPT, DEFAULT_MEMORY_PROMPT
from .recall.config import ModuleRecallConfig
from .agents.config import (
    AGENT_CLASSES, Agent, AcpAgent, AcpStdioAgent, AntigravityAgent, ClaudeAgent, ClaudeSettings, CodexAgent,
    DEFAULT_FILE_OUTPUT_PROMPT, DEFAULT_GENUI_PROMPT, DEFAULT_TITLE_PROMPT, EFFORT_VALUES, GENUI_WIDGETS, GROUPS, GenUIWidget,
    TEMP_AGENT, THINKING_VALUES, TempAgent, clean_widgets, claude_code_defaults, effective, genui_text,
    genui_widgets_default, now, resolve_widgets, stamp, temp_agent,
)

log = logging.getLogger(__name__)

DEFAULT_WAKE_GUIDE = '''# Wake-ups (wake_create)
wake_create schedules a wake-up: at that time the server starts a brand-new session of this agent whose only
input is the stored prompt plus whatever is on disk. It has no memory of this conversation. Write the prompt as a
handoff note to a capable colleague who knows nothing about the work:
1. Goal and done-criteria: what must be true when the work is finished.
2. Context: absolute paths, branches, PR/issue numbers, exact commands, URLs, people involved.
3. Current state: what is already done, what was tried, what is pending and why it waits.
4. Concrete steps and decision rules: if X then do Y; if Z or anything unexpected, notify the user instead of guessing.
5. How to finish: how to report to the user (and through which channel), and whether to cancel this wake
   (wake_cancel), adjust it (wake_edit) or schedule another one.
Put long context in a file and reference its absolute path. A recurring wake runs the same prompt every time: make it
idempotent, check the current state first, and keep cross-run state in files. Never write "continue what we were
doing" or anything else that relies on this conversation. Use a wake when a model has to think again later; use the
autotask CLI when a script just needs to run on a schedule.'''

DEFAULT_WAKE_HEADER = ('[Wake-up] This session was started automatically by wake task #{task_id} "{title}" '
    '(run {run}{max_runs}). It is {now}. You have no memory of the session that scheduled it '
    '(source session: {source_session_id}); everything you know is below. Use history_read on the source '
    'session if you need more context. Use wake_list / wake_edit / wake_cancel to manage this wake.')

BUILTIN_DEFAULTS = dict(enabled=False, history=True, collab=True, channels=True, wake=True)
BUILTIN_TEXTS = ('wake_guide', 'wake_header', 'mcp_url')


class ServerConfig(BaseModel):
    model_config = ConfigDict(extra='ignore')
    host: str = '::'
    port: int = Field(default=18793, ge=1, le=65535)
    password_hash: str
    max_concurrent: int = Field(default=3, ge=1)
    cli_path: str = ''
    api_key: str = ''
    anthropic_base_url: str = ''
    anthropic_api_key: str = ''

    @field_validator('password_hash')
    @classmethod
    def valid_hash(cls, value):
        if value != '***' and not re.fullmatch(r'\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}', value):
            raise ValueError('password_hash must be a bcrypt hash')
        return value


class Defaults(BaseModel):
    model_config = ConfigDict(extra='ignore')
    model: str = Field(default_factory=lambda: claude_code_defaults()['model'], min_length=1)
    effort: str = Field(default_factory=lambda: claude_code_defaults()['effort'])
    fallback_model: str = ''
    thinking: str = 'adaptive'
    thinking_budget: int = Field(default=8000, ge=0)
    permission_mode: str = 'bypassPermissions'
    system_prompt_mode: Literal['preset', 'custom'] = 'preset'
    system_prompt: str = ''
    custom_models: list[str] = Field(default_factory=list)
    file_output: StrictBool = True
    file_output_prompt: str = DEFAULT_FILE_OUTPUT_PROMPT
    genui: StrictBool = True
    genui_prompt: str = DEFAULT_GENUI_PROMPT
    genui_widgets: dict[str, GenUIWidget] = Field(default_factory=genui_widgets_default)
    idle_mode: Literal['timer', 'adaptive', 'never'] = 'timer'
    idle_timeout_min: float = Field(default=10, ge=0, allow_inf_nan=False)
    adaptive_keep: int = Field(default=1, ge=1)
    artifacts: StrictBool = True

    @field_validator('custom_models')
    @classmethod
    def clean_models(cls, value):
        return list(dict.fromkeys(v.strip() for v in value if v.strip()))

    @field_validator('file_output_prompt')
    @classmethod
    def prompt_default(cls, value):
        return value or DEFAULT_FILE_OUTPUT_PROMPT

    @field_validator('genui_prompt')
    @classmethod
    def genui_default(cls, value):
        return value or DEFAULT_GENUI_PROMPT

    @field_validator('genui_widgets')
    @classmethod
    def widgets_clean(cls, value):
        return clean_widgets(value)

    @field_validator('effort')
    @classmethod
    def valid_effort(cls, value):
        if value not in EFFORT_VALUES: raise ValueError('invalid effort')
        return value

    @field_validator('thinking')
    @classmethod
    def valid_thinking(cls, value):
        if value not in THINKING_VALUES: raise ValueError('invalid thinking mode')
        return value

    @field_validator('permission_mode')
    @classmethod
    def valid_mode(cls, value):
        if value not in ('default', 'acceptEdits', 'plan', 'bypassPermissions', 'dontAsk', 'auto'):
            raise ValueError('invalid permission mode')
        return value


class Price(BaseModel):
    model_config = ConfigDict(extra='ignore')
    input: float = Field(default=0, ge=0)
    output: float = Field(default=0, ge=0)
    cache_write: float = Field(default=0, ge=0)
    cache_read: float = Field(default=0, ge=0)


class Titles(BaseModel):
    """Auto titles for agent sessions, generated by an OpenAI-compatible chat completions API."""
    model_config = ConfigDict(extra='ignore')
    enabled: StrictBool = False
    base_url: str = ''
    api_key: str = ''
    model: str = ''
    prompt: str = ''


class MemoryConfig(BaseModel):
    """Workspace memory injection limits, guidance prompt, and default dream settings."""
    model_config = ConfigDict(extra='ignore')
    prompt: str = ''
    max_lines: int = Field(default=200, ge=20, le=2000)
    max_chars: int = Field(default=16000, ge=1000, le=200000)
    dream_prompt: str = ''
    dream_cron: str = DEFAULT_DREAM_CRON

    @field_validator('dream_cron')
    @classmethod
    def valid_cron(cls, value):
        value = (value or '').strip() or DEFAULT_DREAM_CRON
        try:
            croniter(value)
        except Exception as exc:
            raise ValueError('dream_cron must be a valid 5-field cron expression') from exc
        return value


class Config(BaseModel):
    model_config = ConfigDict(extra='ignore')
    server: ServerConfig
    defaults: Defaults = Field(default_factory=Defaults)
    pricing: dict[str, Price] = Field(default_factory=dict)
    groups: list[str] = Field(default_factory=list)
    agents: list[Agent] = Field(default_factory=list)
    temp_agent: TempAgent | None = None
    extensions: dict[str, Any] = Field(default_factory=dict)
    builtin_mcp: dict[str, Any] = Field(default_factory=lambda: dict(BUILTIN_DEFAULTS))
    titles: Titles = Field(default_factory=Titles)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    recall: ModuleRecallConfig = Field(default_factory=ModuleRecallConfig)

    @field_validator('agents', mode='before')
    @classmethod
    def default_agent_kind(cls, value):
        if isinstance(value, list):
            return [{**a, 'kind': a.get('kind') or 'claude'} if isinstance(a, dict) else a for a in value]
        return value

    @field_validator('builtin_mcp')
    @classmethod
    def builtin_switches(cls, value):
        if any(key in value and type(value[key]) is not bool for key in BUILTIN_DEFAULTS):
            raise ValueError('builtin_mcp switches must be booleans')
        if any(key in value and type(value[key]) is not str for key in BUILTIN_TEXTS):
            raise ValueError('builtin_mcp wake_guide, wake_header and mcp_url must be strings')
        return {**BUILTIN_DEFAULTS, **value} if not value or value.keys() & {*BUILTIN_DEFAULTS, *BUILTIN_TEXTS} else value


DEFAULT_CORE = '''# next-agent core settings: login, external API, and the Claude CLI shared by Agents and Workflow
[server]
host = "::"
port = 18793
password_hash = "HASH"   # change via: uv run python -m server set-password
max_concurrent = 3           # max simultaneously connected Claude CLI processes (~200 MB each)
cli_path = ""                # empty = CLI bundled with claude-agent-sdk
api_key = ""                 # key for /api/external/send and /api/external/asr; empty = external API disabled
anthropic_base_url = ""      # ANTHROPIC_BASE_URL for every CLI; empty = CLI default
anthropic_api_key = ""       # ANTHROPIC_API_KEY for every CLI; empty = CLI login
'''

DEFAULT_AGENTS = '''# next-agent configuration. Edited by the web UI and safe to edit by hand; changes are picked up automatically.
[defaults]                   # used unless a Claude agent overrides a group (idle_timeout_min also applies to local agents)
model = "MODEL"
effort = "EFFORT"
fallback_model = ""          # empty = no fallback
thinking = "adaptive"        # adaptive | enabled | disabled
thinking_budget = 8000       # tokens when thinking = "enabled"
permission_mode = "bypassPermissions"
system_prompt_mode = "preset"
system_prompt = ""
custom_models = []          # extra model IDs in the picker
file_output = true          # share files with file URLs
file_output_prompt = ""    # empty = built-in prompt
genui = true                # interactive UI blocks in replies
genui_prompt = ""          # empty = built-in prompt
idle_mode = "timer"         # timer | adaptive | never
idle_timeout_min = 10       # 0 disables timer sleep
adaptive_keep = 1           # live CLIs kept per agent in adaptive mode
artifacts = true            # show conversation artifacts in the client

[builtin_mcp]
# enabled = false
# history = true
# collab = true
# channels = true
# wake = true
# wake_guide = ""            # empty = built-in wake-up guidance
# wake_header = ""           # empty = built-in header of woken sessions
# mcp_url = ""               # base URL HTTP MCP agents use for built-in tools; empty = loopback on the server port

[memory]
# prompt = ""                # empty = built-in workspace memory guidance
# max_lines = 200            # max lines of MEMORY.md injected into conversations
# max_chars = 16000          # max characters of MEMORY.md injected into conversations
# dream_cron = "0 4 * * *"   # default cron schedule when enabling Dream on an agent
# dream_prompt = ""          # empty = built-in memory consolidation prompt

[recall]
# enabled = false            # enable semantic recall for workspace-memory agents
# top_k = 5                  # optional override of recall.toml [retrieval]
# min_score = 0.45
# max_chars = 3000

[[agents]]
id = "claude"
kind = "claude"
name = "Claude"
avatar = "crab:pink"
cwd = "HOME_DIR"
description = ""
override_groups = []
model = "MODEL"
fallback_model = ""
effort = "EFFORT"
thinking = "adaptive"
thinking_budget = 8000
permission_mode = "bypassPermissions"
system_prompt_mode = "preset"
system_prompt = ""
claude_md = "inherit"
setting_sources = ["user", "project", "local"]
tools = ["*"]                # "*" = all built-in tools, [] = none
memory_mode = "claude"       # off | claude | workspace
allowed_tools = []
disallowed_tools = []
add_dirs = []
max_turns = 0
max_budget_usd = 0
enable_file_checkpointing = true
file_output = true
file_output_prompt = ""    # empty = built-in prompt when overridden
genui = true
genui_prompt = ""          # empty = built-in prompt when overridden
idle_mode = "timer"
idle_timeout_min = 10
adaptive_keep = 1
order = 0
created_at = "CREATED_AT"

[agents.env]

[agents.mcp_servers]

[agents.agents]

[agents.extra_args]
'''


class ConfigStore:
    def __init__(self, paths: DataDir):
        self.paths = paths
        paths.prepare()
        if not paths.core_config.exists():
            password = os.environ.get('NEXT_AGENT_PASSWORD') or '100200'
            password_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
            print(f'next-agent: first start, login password: {password} (change it with: uv run python -m server set-password)', flush=True)
            atomic_write(paths.core_config, DEFAULT_CORE.replace('HASH', password_hash))
        if not paths.agents_config.exists():
            cc = claude_code_defaults()
            atomic_write(paths.agents_config, DEFAULT_AGENTS.replace('HOME_DIR', str(Path.home())).replace('CREATED_AT', now()).replace('MODEL', cc['model']).replace('EFFORT', cc['effort']))
        self.core_doc = None
        self.doc = None
        self.config = None
        self.mtime = 0
        self.load()

    def parse(self, content: str, file='agents'):
        doc = tomlkit.parse(content)
        core, agents = (doc, self.doc) if file == 'core' else (self.core_doc, doc)
        return doc, self.validate(core, agents)

    def validate(self, core, agents):
        if set(core) - {'server'}: raise ValueError('core.toml only contains [server]')
        if 'server' in agents: raise ValueError('[server] belongs in core.toml')
        config = Config.model_validate({**agents.unwrap(), **core.unwrap()})
        ids = [a.id for a in config.agents]
        if len(ids) != len(set(ids)):
            raise ValueError('duplicate agent id')
        if len(config.groups) != len(set(config.groups)) or any(not g.strip() for g in config.groups):
            raise ValueError('invalid groups')
        if any(a.group and a.group not in config.groups for a in config.agents):
            raise ValueError('agent group not in groups')
        return config

    def migrate(self, doc, core):
        changed = False
        if 'defaults' not in doc:
            doc['defaults'] = tomlkit.table()
            changed = True
        defaults = doc['defaults']
        cc = claude_code_defaults()
        for key, value in (('model', cc['model']), ('effort', cc['effort']), ('thinking', 'adaptive')):
            if not defaults.get(key): defaults[key] = value; changed = True
        for entry in doc.get('agents', []):
            if 'kind' not in entry:
                entry['kind'] = 'claude'
                changed = True
            if 'auto_memory' in entry:
                if 'memory_mode' not in entry:
                    entry['memory_mode'] = 'claude' if entry['auto_memory'] else 'off'
                del entry['auto_memory']
                changed = True
        temp = doc.get('temp_agent')
        if temp and 'auto_memory' in temp:
            if 'memory_mode' not in temp:
                temp['memory_mode'] = 'claude' if temp['auto_memory'] else 'off'
            del temp['auto_memory']
            changed = True
        return changed

    def load(self):
        core = tomlkit.parse(self.paths.core_config.read_text())
        doc = tomlkit.parse(self.paths.agents_config.read_text())
        changed = self.migrate(doc, core)
        config = self.validate(core, doc)
        if changed: self.write(core, doc)
        self.core_doc, self.doc, self.config = core, doc, config
        self.mtime = self.stamp()

    def tidy(self, doc):
        return tomlkit.dumps(doc)

    def write(self, core, doc):
        for path, content in ((self.paths.core_config, tomlkit.dumps(core)), (self.paths.agents_config, self.tidy(doc))):
            if path.read_text() != content: atomic_write(path, content)

    def save(self):
        config = self.validate(self.core_doc, self.doc)
        self.write(self.core_doc, self.doc)
        self.config = config
        self.mtime = self.stamp()

    def replace_raw(self, content: str, file='agents'):
        doc, config = self.parse(content, file)
        if file == 'core':
            if config.server.password_hash == '***': doc['server']['password_hash'] = self.config.server.password_hash
            self.core_doc = doc
        else: self.doc = doc
        self.save()

    def masked(self):
        doc = tomlkit.parse(tomlkit.dumps(self.core_doc))
        doc['server']['password_hash'] = '***'
        return tomlkit.dumps(doc)

    def form(self):
        return {'server': self.config.server.model_dump(exclude={'password_hash'}),
                'defaults': self.config.defaults.model_dump(),
                'pricing': {k: v.model_dump() for k, v in self.config.pricing.items()},
                'builtin_mcp': {**dict.fromkeys(BUILTIN_TEXTS, ''), **self.config.builtin_mcp},
                'titles': self.config.titles.model_dump(),
                'memory': self.config.memory.model_dump(),
                'recall': self.config.recall.model_dump(),
                'default_title_prompt': DEFAULT_TITLE_PROMPT,
                'default_memory_prompt': DEFAULT_MEMORY_PROMPT,
                'default_dream_prompt': DEFAULT_DREAM_PROMPT,
                'default_file_output_prompt': DEFAULT_FILE_OUTPUT_PROMPT,
                'default_wake_guide': DEFAULT_WAKE_GUIDE,
                'default_wake_header': DEFAULT_WAKE_HEADER,
                'default_genui_prompt': DEFAULT_GENUI_PROMPT,
                'default_genui_widgets': GENUI_WIDGETS}

    def update_form(self, data):
        if not isinstance(data, dict): raise ValueError('Expected a JSON object')
        values = self.config.model_dump(mode='json')
        if 'builtin_mcp' in data:
            if not isinstance(data['builtin_mcp'], dict): raise ValueError('builtin_mcp must be an object')
            values['builtin_mcp'].update(data['builtin_mcp'])
        sections = (('server', {'max_concurrent', 'cli_path', 'api_key', 'anthropic_base_url', 'anthropic_api_key'}),
                    ('defaults', set(Defaults.model_fields)), ('titles', set(Titles.model_fields)),
                    ('memory', set(MemoryConfig.model_fields)), ('recall', set(ModuleRecallConfig.model_fields)))
        for section, allowed in sections:
            if section in data:
                if not isinstance(data[section], dict): raise ValueError(f'{section} must be an object')
                values[section].update({k: v for k, v in data[section].items() if k in allowed})
        if 'pricing' in data:
            if not isinstance(data['pricing'], dict): raise ValueError('pricing must be an object')
            values['pricing'] = {k.strip(): v for k, v in data['pricing'].items() if isinstance(k, str) and k.strip()}
        try:
            validated = Config.model_validate(values)
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        doc = tomlkit.parse(tomlkit.dumps(self.doc))
        core = tomlkit.parse(tomlkit.dumps(self.core_doc))
        for section, allowed in sections:
            if section in data:
                target = core if section == 'server' else doc
                if section not in target: target[section] = tomlkit.table()
                for key in data[section]:
                    if key in allowed:
                        value = getattr(validated, section).model_dump(mode='json')[key]
                        if section == 'defaults' and key in ('file_output_prompt', 'genui_prompt') and data[section][key] == '': value = ''
                        if value is None:
                            if key in target[section]: del target[section][key]
                        else:
                            target[section][key] = value
        if 'builtin_mcp' in data:
            if 'builtin_mcp' not in doc: doc['builtin_mcp'] = tomlkit.table()
            for key, value in data['builtin_mcp'].items(): doc['builtin_mcp'][key] = value
        if 'pricing' in data:
            if 'pricing' in doc: del doc['pricing']
            pricing = tomlkit.table()
            for key, value in validated.pricing.items():
                pricing.append(SingleKey(key, KeyType.Basic), tomlkit.table())
                for field, number in value.model_dump().items(): pricing[key][field] = number
            doc['pricing'] = pricing
        self.validate(core, doc)
        self.core_doc, self.doc = core, doc
        self.save()

    def stamp(self):
        return tuple((st.st_mtime_ns, st.st_size) for st in
                     (self.paths.core_config.stat(), self.paths.agents_config.stat()))

    async def watch(self, on_change, interval=2):
        while True:
            await asyncio.sleep(interval)
            try:
                mtime = self.stamp()
                if mtime != self.mtime:
                    self.load()
                    await on_change()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning('Invalid config reload: %s', exc)
                self.mtime = self.stamp()


class RawConfig:
    def __init__(self, store, file, on_change):
        self.store, self.file, self.changed = store, file, on_change
        self.path = store.paths.core_config if file == 'core' else store.paths.agents_config

    @property
    def doc(self):
        return self.store.core_doc if self.file == 'core' else self.store.doc

    def replace_raw(self, content):
        self.store.replace_raw(content, self.file)
