"""Unified discriminated agent configuration models for all agent kinds."""
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

EFFORT_VALUES = ('low', 'medium', 'high', 'xhigh', 'max')
THINKING_VALUES = ('adaptive', 'enabled', 'disabled')
AVATAR_VALUES = ('file', 'crab:pink', 'crab:orange', 'crab:blue', 'crab:green', 'crab:purple', 'crab:gray')
TEMP_AGENT = '_temp'
DEFAULT_TITLE_PROMPT = ('Write only a short title for this conversation, at most 15 characters, '
                        'in the language of the message.')

DEFAULT_FILE_OUTPUT_PROMPT = '''# Sharing files with the user
The user reads your replies in a web chat that renders Markdown. When you create or find a file the user should see or
download (images, charts, screenshots, PDFs, archives, documents, generated code files), share it with an absolute
file URL in Markdown:
- Images (png, jpg, gif, webp) are shown inline: ![short caption](<file:///absolute/path/to/image.png>)
- Any other file becomes a download link: [report.pdf](<file:///absolute/path/to/report.pdf>)
Always wrap the URL in angle brackets as shown. Use the real absolute path on this machine and only link files that
exist. Copy the path exactly as it is on disk, with no escaping or percent-encoding at all: spaces, quotes,
parentheses and non-ASCII characters (e.g. Chinese) stay as they are. Do not paste
file contents just so the user can download them; link the file instead.'''

DEFAULT_GENUI_PROMPT = '''# Visual and interactive replies
The chat renders some fenced blocks as UI. Use them when showing beats telling; use plain Markdown otherwise,
and still say in text what the block shows.
Write ```genui, then the widget name on the first line, then its body. Other code blocks (```html included) stay
plain code, so use them only to show code. Everything shows on phones (~360px wide): no fixed pixel widths, no inner
scrolling, tap targets at least 40px. Keep blocks compact and valid; JSON must parse.
Pick the lightest widget that works:'''

GENUI_WIDGETS = {
'ask': '''- ask: a question card. Tapping an option sends it as the user's next message.
  ```genui
  ask
  {"question": "Which platform?", "options": ["Web", "Desktop", {"label": "Mobile", "description": "iOS and Android"}]}
  ```
  Optional: "multi": true for several picks, "other": false to hide the free-text field, "header": "Short tag".
  Several questions: {"questions": [{...}, {...}]}; the user answers all, then sends once.
  End your turn after an ask block and wait for the answer.''',
'chart': '''- chart: {"type": "line|bar|area|pie", "title": "...", "x": ["Jan", "Feb"], "series": [{"name": "Sales", "data": [3, 5]}], "unit": "%"}
  pie uses x as labels and the first series as values.''',
'mermaid': '''- mermaid: any Mermaid diagram (flowchart TD, sequenceDiagram, stateDiagram-v2, classDiagram, erDiagram, gantt,
  timeline, journey, pie, quadrantChart). A plain ```mermaid block works too. Prefer top-down (TD) flowcharts,
  short labels, and quote labels with punctuation: A["Load (cached)"].''',
'mindmap': '''- mindmap: an indented Markdown list; the first line is the root.
  ```genui
  mindmap
  - Topic
    - Branch
      - Leaf
  ```''',
'svg': '''- svg: a static <svg viewBox="..."> illustration (no script). Use currentColor or var(--fg) var(--muted) var(--accent)
  var(--border) var(--bg) so it follows dark mode; no fixed width.''',
'html': '''- html: a self-contained HTML fragment in a sandboxed frame. Only when you need custom interaction the
  widgets above can't do (calculators, sliders, simulations, games, sortable/filterable tables).
  ```genui
  html
  <div id="app">...</div><style>...</style><script>...</script>
  ```
  Markup first, <style>/<script> last (it renders live while you write; scripts run when the block is complete).
  No fetch or storage; scripts may load from https://cdn.jsdelivr.net or https://unpkg.com.
  Colors: var(--bg) var(--fg) var(--muted) var(--border) var(--accent) (dark mode safe).
  Bridge: host.send(text) sends text as the user's next message (only on an explicit click; include the values),
  host.copy(text), host.open(url). Keep local interactions local.''',
}

GROUPS = {
    'model': ('model', 'effort', 'fallback_model', 'thinking', 'thinking_budget'),
    'permissions': ('permission_mode',),
    'system_prompt': ('system_prompt_mode', 'system_prompt'),
    'file_output': ('file_output', 'file_output_prompt'),
    'genui': ('genui', 'genui_prompt', 'genui_widgets'),
    'idle': ('idle_mode', 'idle_timeout_min', 'adaptive_keep'),
}

BuiltinSwitches = dict[Literal['enabled', 'history', 'collab', 'channels', 'wake'], StrictBool]


def now():
    return datetime.now(timezone.utc).isoformat()


def stamp():
    """The "[system] <local date time>" prefix of agents with `timestamp` on."""
    return datetime.now().astimezone().strftime('[system] %Y-%m-%d %H:%M:%S %a %Z\n')


def claude_code_defaults():
    """Model and effort from ~/.claude/settings.json, used wherever a value would otherwise be empty."""
    try: data = json.loads((Path.home() / '.claude' / 'settings.json').read_text())
    except Exception: data = {}
    effort = data.get('effortLevel') if data.get('effortLevel') in EFFORT_VALUES else 'high'
    return {'model': data.get('model') or 'opus', 'effort': effort}


class GenUIWidget(BaseModel):
    model_config = ConfigDict(extra='ignore')
    on: StrictBool = True
    prompt: str = ''


def genui_widgets_default():
    return {name: GenUIWidget() for name in GENUI_WIDGETS}


def clean_widgets(value):
    value = value or {}
    return {name: value.get(name) or GenUIWidget() for name in GENUI_WIDGETS}


def resolve_widgets(widgets):
    return {name: {'on': w.on, 'prompt': w.prompt or GENUI_WIDGETS[name]} for name, w in clean_widgets(widgets).items()}


def genui_text(base, widgets):
    parts = [w['prompt'] for w in widgets.values() if w['on']]
    return '\n'.join([base or DEFAULT_GENUI_PROMPT, *parts]) if parts else ''


def validate_mcp_servers(value):
    if not isinstance(value, dict): raise ValueError('mcp_servers must be an object')
    cleaned = {}
    for name, spec in value.items():
        if not isinstance(name, str) or not name.strip(): raise ValueError('MCP server name must be a non-empty string')
        if not isinstance(spec, dict): raise ValueError(f'MCP server "{name}" must be an object')
        if any(v is None for v in spec.values()): raise ValueError(f'MCP server "{name}" cannot contain null values')
        transport = spec.get('type') or ('http' if spec.get('url') and not spec.get('command') else 'stdio')
        if transport not in ('stdio', 'http', 'sse'): raise ValueError(f'MCP server "{name}" has invalid type')
        if transport == 'stdio':
            if not isinstance(spec.get('command'), str) or not spec['command'].strip():
                raise ValueError(f'MCP server "{name}" requires command')
            if 'args' in spec and (not isinstance(spec['args'], list) or not all(isinstance(a, str) for a in spec['args'])):
                raise ValueError(f'MCP server "{name}" args must be a list of strings')
            if 'env' in spec and not isinstance(spec['env'], (dict, list)):
                raise ValueError(f'MCP server "{name}" env must be an object or list')
        else:
            if not isinstance(spec.get('url'), str) or not spec['url'].startswith(('http://', 'https://')):
                raise ValueError(f'MCP server "{name}" requires an http(s) url')
            if 'headers' in spec and not isinstance(spec['headers'], (dict, list)):
                raise ValueError(f'MCP server "{name}" headers must be an object or list')
        cleaned[name.strip()] = spec
    return cleaned


def validate_env(value):
    if any('\x00' in k or '\x00' in v or '=' in k for k, v in value.items()):
        raise ValueError('Invalid environment')
    return value


class AgentCommon(BaseModel):
    model_config = ConfigDict(extra='ignore')
    id: str = Field(pattern=r'^[a-z0-9-]{1,40}$')
    kind: Literal['claude', 'antigravity', 'codex', 'acp', 'acp_stdio']
    name: str = Field(min_length=1)
    avatar: str = 'crab:blue'
    description: str = ''
    group: str = ''
    order: int = 0
    cwd: str = '~'
    reachable: StrictBool = False
    timestamp: StrictBool = False
    created_at: str = Field(default_factory=now)

    @field_validator('avatar')
    @classmethod
    def valid_avatar(cls, value):
        if value not in AVATAR_VALUES:
            raise ValueError('invalid avatar')
        return value


class ClaudeSettings(BaseModel):
    model_config = ConfigDict(extra='ignore')
    name: str = Field(min_length=1)
    avatar: str = 'crab:pink'
    description: str = ''
    group: str = ''
    override_groups: list[str] = Field(default_factory=list)
    model: str = Field(default_factory=lambda: claude_code_defaults()['model'], min_length=1)
    fallback_model: str = ''
    effort: str = Field(default_factory=lambda: claude_code_defaults()['effort'])
    thinking: str = 'adaptive'
    thinking_budget: int = Field(default=8000, ge=0)
    permission_mode: str = 'bypassPermissions'
    system_prompt_mode: str = 'preset'
    system_prompt: str = ''
    claude_md: str = 'inherit'
    setting_sources: list[str] = Field(default_factory=lambda: ['user', 'project', 'local'])
    tools: list[str] = Field(default_factory=lambda: ['*'])
    memory_mode: Literal['off', 'claude', 'workspace'] = 'claude'
    recall: StrictBool = False
    allowed_tools: list[str] = Field(default_factory=list)
    disallowed_tools: list[str] = Field(default_factory=list)
    add_dirs: list[str] = Field(default_factory=list)
    max_turns: int = Field(default=0, ge=0)
    max_budget_usd: float = Field(default=0, ge=0)
    env: dict[str, str] = Field(default_factory=dict)
    mcp_servers: dict[str, Any] = Field(default_factory=dict)
    builtin_mcp: BuiltinSwitches = Field(default_factory=dict)
    reachable: StrictBool = False
    timestamp: StrictBool = False
    agents: dict[str, dict[str, Any]] = Field(default_factory=dict)
    enable_file_checkpointing: bool = True
    file_output: StrictBool = True
    file_output_prompt: str = ''
    genui: StrictBool = True
    genui_prompt: str = ''
    genui_widgets: dict[str, GenUIWidget] = Field(default_factory=genui_widgets_default)
    idle_mode: Literal['timer', 'adaptive', 'never'] = 'timer'
    idle_timeout_min: float = Field(default=10, ge=0)
    adaptive_keep: int = Field(default=1, ge=1)
    extra_args: dict[str, str | None] = Field(default_factory=dict)

    @field_validator('builtin_mcp', mode='before')
    @classmethod
    def drop_legacy_builtin_keys(cls, value):
        if isinstance(value, dict):
            return {k: v for k, v in value.items() if k != 'schedules'}
        return value

    @field_validator('model', 'effort', mode='before')
    @classmethod
    def fill_empty(cls, value, info):
        return value or claude_code_defaults()[info.field_name]

    @field_validator('genui_widgets')
    @classmethod
    def widgets_clean(cls, value):
        return clean_widgets(value)

    @field_validator('override_groups')
    @classmethod
    def valid_groups(cls, value):
        if any(group not in GROUPS for group in value): raise ValueError('invalid override group')
        return list(dict.fromkeys(value))

    @field_validator('permission_mode')
    @classmethod
    def valid_mode(cls, v):
        if v not in ('default', 'acceptEdits', 'plan', 'bypassPermissions', 'dontAsk', 'auto'):
            raise ValueError('invalid permission mode')
        return v

    @field_validator('effort')
    @classmethod
    def valid_effort(cls, v):
        if v not in EFFORT_VALUES: raise ValueError('invalid effort')
        return v

    @field_validator('claude_md')
    @classmethod
    def valid_md(cls, v):
        if v not in ('inherit', 'custom'): raise ValueError('invalid claude_md')
        return v

    @field_validator('avatar')
    @classmethod
    def valid_avatar(cls, value):
        if value not in AVATAR_VALUES: raise ValueError('invalid avatar')
        return value

    @field_validator('thinking')
    @classmethod
    def valid_thinking(cls, value):
        if value not in THINKING_VALUES: raise ValueError('invalid thinking mode')
        return value

    @field_validator('system_prompt_mode')
    @classmethod
    def valid_prompt_mode(cls, value):
        if value not in ('preset', 'custom'): raise ValueError('invalid system prompt mode')
        return value

    @field_validator('setting_sources')
    @classmethod
    def valid_sources(cls, value):
        if any(source not in ('user', 'project', 'local') for source in value):
            raise ValueError('invalid setting source')
        return value


class ClaudeAgent(ClaudeSettings):
    id: str = Field(pattern=r'^[a-z0-9-]{1,40}$')
    kind: Literal['claude'] = 'claude'
    cwd: str = Field(min_length=1)
    created_at: str = Field(default_factory=now)
    order: int = 0


class TempAgent(ClaudeSettings):
    name: str = Field(default='Claude Code', min_length=1)
    avatar: str = 'crab:gray'


class AntigravityAgent(AgentCommon):
    kind: Literal['antigravity'] = 'antigravity'
    command: str = Field(default='agy', min_length=1)
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str = '~'
    process_per_session: StrictBool = True
    sandbox: StrictBool = False
    dangerously_skip_permissions: StrictBool = False
    add_dirs: list[str] = Field(default_factory=list)
    system_prompt: str = ''
    memory_mode: Literal['off', 'workspace'] = 'off'
    recall: StrictBool = False
    config_defaults: dict[str, str | bool] = Field(default_factory=dict)
    mode_default: str = ''
    mcp_servers: dict[str, dict[str, Any]] = Field(default_factory=dict)
    builtin_mcp: BuiltinSwitches = Field(default_factory=dict)

    @field_validator('env')
    @classmethod
    def valid_env(cls, value): return validate_env(value)

    @field_validator('mcp_servers')
    @classmethod
    def valid_mcp(cls, value): return validate_mcp_servers(value)


class AcpAgent(AgentCommon):
    kind: Literal['acp'] = 'acp'
    host: str = Field(min_length=1)
    port: int = Field(ge=1, le=65535)
    token: str = ''
    cwd: str = '/'
    system_prompt: str = ''
    config_defaults: dict[str, str | bool] = Field(default_factory=dict)
    mode_default: str = ''
    mcp_servers: dict[str, dict[str, Any]] = Field(default_factory=dict)
    builtin_mcp: BuiltinSwitches = Field(default_factory=dict)

    @field_validator('token')
    @classmethod
    def auth_line(cls, value):
        if '\n' in value or '\r' in value: raise ValueError('token must be a single line')
        return value

    @field_validator('mcp_servers')
    @classmethod
    def valid_mcp(cls, value): return validate_mcp_servers(value)


class AcpStdioAgent(AgentCommon):
    kind: Literal['acp_stdio'] = 'acp_stdio'
    command: str = Field(min_length=1)
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str = '~'
    add_dirs: list[str] = Field(default_factory=list)
    system_prompt: str = ''
    memory_mode: Literal['off', 'workspace'] = 'off'
    recall: StrictBool = False
    config_defaults: dict[str, str | bool] = Field(default_factory=dict)
    mode_default: str = ''
    mcp_servers: dict[str, dict[str, Any]] = Field(default_factory=dict)
    builtin_mcp: BuiltinSwitches = Field(default_factory=dict)

    @field_validator('env')
    @classmethod
    def valid_env(cls, value): return validate_env(value)

    @field_validator('mcp_servers')
    @classmethod
    def valid_mcp(cls, value): return validate_mcp_servers(value)


class CodexAgent(AgentCommon):
    kind: Literal['codex'] = 'codex'
    command: str = 'codex'
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str = '~'
    model: str = ''
    effort: str = ''
    mode: Literal['full-access', 'auto', 'read-only'] = 'full-access'
    instructions: str = ''
    memory_mode: Literal['off', 'workspace'] = 'off'
    recall: StrictBool = False
    builtin_tools: StrictBool = False

    @field_validator('env')
    @classmethod
    def valid_env(cls, value): return validate_env(value)


Agent = Annotated[ClaudeAgent | AntigravityAgent | AcpAgent | AcpStdioAgent | CodexAgent, Field(discriminator='kind')]
AGENT_CLASSES = {
    'claude': ClaudeAgent,
    'antigravity': AntigravityAgent,
    'acp': AcpAgent,
    'acp_stdio': AcpStdioAgent,
    'codex': CodexAgent,
}


def effective(agent, defaults):
    values = {name: getattr(agent if group in agent.override_groups else defaults, name)
              for group, names in GROUPS.items() for name in names}
    for name, builtin in (('file_output_prompt', DEFAULT_FILE_OUTPUT_PROMPT), ('genui_prompt', DEFAULT_GENUI_PROMPT)):
        values[name] = values[name] or builtin
    values['genui_widgets'] = resolve_widgets(values['genui_widgets'])
    return values


def temp_agent(config):
    settings = config.temp_agent or TempAgent()
    return ClaudeAgent.model_construct(**dict(settings), id=TEMP_AGENT, kind='claude', cwd=str(Path.home()), created_at='', order=0)
