"""More Agents configuration for ACP and native Codex agents."""
from datetime import datetime, timezone
from typing import Annotated, Any, Literal
from pydantic import BaseModel, Field, StrictBool, field_validator, model_validator
from ..tomlstore import TomlFile


def now(): return datetime.now(timezone.utc).isoformat()


def _validate_mcp_servers(value):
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


def _drop_removed_builtin(value):
    return {k: v for k, v in value.items() if k != 'schedules'} if isinstance(value, dict) else value


BuiltinSwitches = dict[Literal['enabled', 'history', 'collab', 'channels', 'wake'], StrictBool]


class AgentCommon(BaseModel):
    id: str = Field(pattern=r'^[a-z0-9-]{1,40}$')
    kind: Literal['acp', 'acp_stdio', 'codex']
    name: str = Field(min_length=1)
    avatar: str = 'crab:blue'
    description: str = ''
    group: str = ''
    order: int = 0
    reachable: bool = False
    timestamp: bool = False
    builtin_tools: bool = False   # give Codex sessions the built-in collaboration tools over HTTP MCP
    created_at: str = Field(default_factory=now)
    cwd: str

class AcpAgent(AgentCommon):
    kind: Literal['acp'] = 'acp'
    host: str = Field(min_length=1)
    port: int = Field(ge=1, le=65535)
    token: str = ''
    cwd: str = '/'
    config_defaults: dict[str, str] = Field(default_factory=dict)
    mcp_servers: dict[str, dict[str, Any]] = Field(default_factory=dict)
    builtin_mcp: BuiltinSwitches = Field(default_factory=dict)
    @field_validator('token')
    @classmethod
    def auth_line(cls, value):
        if '\n' in value or '\r' in value: raise ValueError('token must be a single line')
        return value
    @field_validator('mcp_servers')
    @classmethod
    def valid_mcp(cls, value): return _validate_mcp_servers(value)
    @field_validator('builtin_mcp', mode='before')
    @classmethod
    def valid_builtin(cls, value): return _drop_removed_builtin(value)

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
    @field_validator('env')
    @classmethod
    def env_values(cls, value):
        if any('\x00' in k or '\x00' in v or '=' in k for k, v in value.items()): raise ValueError('Invalid environment')
        return value

class AcpStdioAgent(AgentCommon):
    kind: Literal['acp_stdio'] = 'acp_stdio'
    command: str = Field(min_length=1)
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str = '~'
    config_defaults: dict[str, str] = Field(default_factory=dict)
    mcp_servers: dict[str, dict[str, Any]] = Field(default_factory=dict)
    builtin_mcp: BuiltinSwitches = Field(default_factory=dict)
    @field_validator('env')
    @classmethod
    def env_values(cls, value):
        if any('\x00' in k or '\x00' in v or '=' in k for k, v in value.items()): raise ValueError('Invalid environment')
        return value
    @field_validator('mcp_servers')
    @classmethod
    def valid_mcp(cls, value): return _validate_mcp_servers(value)
    @field_validator('builtin_mcp', mode='before')
    @classmethod
    def valid_builtin(cls, value): return _drop_removed_builtin(value)

Agent = Annotated[AcpAgent | AcpStdioAgent | CodexAgent, Field(discriminator='kind')]

class MoreAgentsServer(BaseModel):
    idle_timeout_min: float = Field(default=10, ge=0, allow_inf_nan=False)

class MoreAgentsConfig(BaseModel):
    groups: list[str] = Field(default_factory=list)
    server: MoreAgentsServer = Field(default_factory=MoreAgentsServer)
    agents: list[Agent] = Field(default_factory=list)
    @field_validator('groups')
    @classmethod
    def group_names(cls, groups):
        groups = [g.strip() for g in groups]
        if any(not g or len(g)>40 for g in groups) or len(groups)!=len(set(groups)): raise ValueError('group names must be unique, non-empty and at most 40 characters')
        return groups
    @model_validator(mode='after')
    def agents_valid(self):
        if len({a.id for a in self.agents}) != len(self.agents): raise ValueError('Duplicate agent id')
        if any(a.group and a.group not in self.groups for a in self.agents): raise ValueError('Unknown group')
        return self


def config_file(core):
    directory = getattr(core.paths, 'config_dir', core.paths.root / 'config')
    directory.mkdir(parents=True, exist_ok=True)
    config = TomlFile(directory / 'more_agents.toml', MoreAgentsConfig,
                      'groups = []\n\n[server]\nidle_timeout_min = 10\n')
    if isinstance(core.modules.get('raw_configs'), dict): core.modules['raw_configs']['more_agents'] = config
    return config
