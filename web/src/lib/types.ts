// Mirrors docs/protocol.md. Keep in sync with the backend.

export type AgentKind = 'claude' | 'antigravity' | 'codex' | 'acp' | 'acp_stdio'
export type MemoryMode = 'off' | 'claude' | 'workspace'
export type SessionState = 'offline' | 'queued' | 'starting' | 'connecting' | 'idle' | 'running' | 'interrupting'

export interface LastSession {
  id: string
  title: string
  updated_at: string
  preview: string
}

export interface AgentStatus {
  running: number
  live: number
  pending: number
  last_session: LastSession | null
}

export interface AgentCapabilities {
  images: boolean
  steer: boolean
  modes: boolean
  local_cwd: boolean
  keepalive?: boolean
  edit?: boolean
  rewind?: boolean
  fork?: boolean
  btw?: boolean
  compact?: boolean
  importable?: boolean
  claude_md?: boolean
  agents_md?: boolean
  test?: boolean
  options?: boolean
  models_api?: boolean
  artifacts?: boolean
  genui?: boolean
}

export interface AgentKindInfo {
  kind: AgentKind
  name: string
  description: string
  capabilities?: AgentCapabilities
}

export interface ConfigOption {
  id: string
  name: string
  category?: string
  type: 'select' | 'boolean'
  currentValue: string | boolean
  options?: { value: string; name: string; description?: string; group?: string }[]
}

export interface AgentModes {
  currentModeId: string
  availableModes: { id: string; name: string; description?: string }[]
}

export interface AgentOptions {
  config_options: ConfigOption[]
  modes: AgentModes | null
  updated_at: string | null
}

export interface CodexModel {
  id: string
  model: string
  displayName: string
  description: string
  supportedReasoningEfforts: { reasoningEffort: string; description: string }[]
  defaultReasoningEffort: string
}

export interface AcpPermission {
  id: string
  session_id: string
  tool_call: Record<string, any>
  options: { option_id: string; name: string; kind: string }[]
  created_at: string
}

export interface AcpQuestion {
  id: string
  session_id: string
  questions: {
    id: string
    header: string
    question: string
    options: { label: string; description?: string }[]
    is_other: boolean
    is_secret: boolean
  }[]
  created_at: string
}

export interface Agent {
  id: string
  kind: AgentKind
  name: string
  avatar: string
  description: string
  cwd: string
  group: string
  reachable: boolean
  timestamp: boolean
  created_at: string
  order: number
  capabilities?: AgentCapabilities
  status?: AgentStatus
  info?: { name: string; title?: string; version?: string } | null
  recent?: Session[]
  /** Claude-specific fields */
  model: string
  fallback_model: string
  effort: string
  thinking: string
  thinking_budget: number
  permission_mode: string
  system_prompt_mode: 'preset' | 'custom'
  system_prompt: string
  claude_md: 'inherit' | 'custom'
  setting_sources: string[]
  tools: string[]
  memory_mode?: MemoryMode
  recall?: boolean
  allowed_tools: string[]
  disallowed_tools: string[]
  add_dirs: string[]
  max_turns: number
  max_budget_usd: number
  env: Record<string, string>
  mcp_servers: Record<string, any>
  agents: Record<string, unknown>
  enable_file_checkpointing: boolean
  file_output: boolean
  file_output_prompt: string
  genui: boolean
  genui_prompt: string
  genui_widgets: GenUIWidgets
  idle_mode: IdleMode
  idle_timeout_min: number
  adaptive_keep: number
  override_groups: OverrideGroup[]
  extra_args: Record<string, string | null>
  builtin_mcp: Partial<BuiltinSwitches>
  effective?: Effective
  /** Antigravity / ACP / Codex fields */
  command?: string
  args?: string[]
  process_per_session?: boolean
  sandbox?: boolean
  dangerously_skip_permissions?: boolean
  host?: string
  port?: number
  token?: string
  config_defaults?: Record<string, string | boolean>
  mode_default?: string
  mode?: 'full-access' | 'auto' | 'read-only'
  instructions?: string
  builtin_tools?: boolean
}

/** Per-widget switch and prompt; prompt '' = built-in. Keys: ask, chart, mermaid, mindmap, svg, html. */
export type GenUIWidgets = Record<string, { on: boolean; prompt: string }>

export type IdleMode = 'timer' | 'adaptive' | 'never'
export type OverrideGroup = 'model' | 'permissions' | 'system_prompt' | 'file_output' | 'genui' | 'idle'

export interface Effective {
  model: string; effort: string; fallback_model: string; thinking: 'adaptive' | 'enabled' | 'disabled'; thinking_budget: number
  permission_mode: string
  system_prompt_mode: 'preset' | 'custom'; system_prompt: string
  file_output: boolean; file_output_prompt: string; genui: boolean; genui_prompt: string; genui_widgets: GenUIWidgets
  idle_mode: IdleMode; idle_timeout_min: number; adaptive_keep: number
}

/** A file touched or shared in a conversation (GET /api/sessions/{sid}/artifacts). */
export interface Artifact {
  path: string; name: string; mime: string; is_image: boolean; exists: boolean; size: number | null
  sources: ('link' | 'write' | 'edit' | 'upload')[]; first_ts: string; last_ts: string; url: string
}

export interface Session {
  id: string
  agent_id: string
  kind: AgentKind
  sdk_session_id?: string | null
  remote_id?: string | null
  title: string
  preview: string
  created_at: string
  updated_at: string
  total_cost_usd?: number
  turns: number
  fork_of?: { session_id: string; at_uuid: string | null } | null
  imported?: boolean
  cwd?: string
  overrides?: { model: string | null; effort: string | null; permission_mode: string | null }
  config_options?: ConfigOption[]
  modes?: AgentModes | null
  commands?: { name: string; description?: string }[]
  usage?: { input: number; cached_input: number; output: number; reasoning: number }
  context: { used: number; max: number; percent?: number; cost?: { amount: number; currency: string } } | null
  state: SessionState
  pending: number
  unread?: boolean
  origin?: 'ui' | 'workflow' | 'schedule' | 'subagent' | 'external' | 'channel' | 'group' | 'wake' | 'agent' | string
  parent?: Record<string, string> | null
}

/** One row of GET /api/running: a session that is working or waiting for the user. */
export interface RunningRow {
  module: 'agents'
  kind?: AgentKind
  session_id: string
  agent_id: string
  agent_name: string
  avatar: string
  title: string
  state: SessionState
  pending: number
  unread: boolean
  updated_at: string
  preview: string
  cwd: string
}

export interface SearchHit {
  session: Session
  snippet: string
}

export interface Attachment {
  id: string
  name: string
  mime: string
  size: number
  path: string
  url: string
  is_image: boolean
  is_text?: boolean
  chars?: number
  lines?: number
}

interface ItemBase {
  id: string
  ts?: string
  parent_tool_use_id?: string | null
}

export interface RecallHit {
  ref: string
  title: string
  score: number
  text: string
}

export interface RecallMeta {
  hits: RecallHit[]
  ms: number
}

export interface UserItem extends ItemBase {
  kind: 'user'
  text: string
  attachments: Attachment[]
  uuid?: string | null
  pending: boolean
  queued?: boolean
  cancelled?: boolean
  steered?: boolean
  client_id?: string
  recall?: RecallMeta
}

export interface TextItem extends ItemBase {
  kind: 'text'
  text: string
  streaming: boolean
  phase?: 'commentary' | 'final' | null
}

export interface ThinkingItem extends ItemBase {
  kind: 'thinking'
  text: string
  streaming: boolean
  started_at?: number
  duration_ms?: number
}

export interface ToolResult {
  content: string
  is_error: boolean
  images?: string[]
  diffs?: { path: string; old_text?: string | null; new_text: string }[]
}

export interface ToolItem extends ItemBase {
  kind: 'tool'
  tool_use_id: string
  name: string
  tool_kind?: string
  status?: string
  locations?: { path: string; line?: number }[]
  input: Record<string, any>
  input_partial?: string
  streaming: boolean
  result: ToolResult | null
  duration_ms?: number
}

export interface NoticeItem extends ItemBase {
  kind: 'notice'
  level: 'info' | 'warn' | 'error'
  text: string
}

export interface ResultItem extends ItemBase {
  kind: 'result'
  subtype?: string
  stop_reason?: string
  is_error?: boolean
  duration_ms: number
  num_turns?: number
  cost_usd?: number
  total_cost_usd?: number
  usage?: Record<string, any>
  terminal_reason?: string | null
}

export type Item = UserItem | TextItem | ThinkingItem | ToolItem | NoticeItem | ResultItem

export interface QuestionOption { label: string; description?: string }
export interface Question { question: string; header?: string; options: QuestionOption[]; multiSelect?: boolean }

export interface PermissionRequest {
  id: string
  session_id: string
  kind: 'tool' | 'question' | 'plan'
  tool_name: string
  tool_use_id: string
  input: Record<string, any>
  title?: string
  description?: string
  decision_reason?: string
  blocked_path?: string | null
  suggestions: unknown[]
  created_at: string
}

export interface InitInfo {
  model?: string
  permission_mode?: string
  tools?: string[]
  slash_commands?: string[]
  mcp_servers?: { name: string; status: string }[]
  agents?: string[]
  skills?: string[]
  claude_code_version?: string
  cwd?: string
}

export interface TaskInfo {
  task_id: string
  kind?: 'task' | 'cron'
  tool_use_id?: string
  description: string
  status: string
  task_type?: string
  last_tool_name?: string
  summary?: string
  usage?: { total_tokens: number; tool_uses: number; duration_ms: number }
  cron?: string
  schedule?: string
  subagent_type?: string
  parent_tool_use_id?: string | null
  recurring?: boolean
  started_at?: string
  updated_at?: string
}

export interface Defaults {
  model: string
  effort: string
  fallback_model: string
  thinking: 'adaptive' | 'enabled' | 'disabled'
  thinking_budget: number
  permission_mode: string
  custom_models: string[]
  file_output: boolean
  file_output_prompt: string
  genui: boolean
  genui_prompt: string
  genui_widgets: GenUIWidgets
  system_prompt_mode: 'preset' | 'custom'
  system_prompt: string
  idle_mode: IdleMode
  idle_timeout_min: number
  adaptive_keep: number
  artifacts: boolean
}

export interface Meta {
  models: string[]
  efforts: string[]
  permission_modes: string[]
  version: string
  defaults: Defaults
  default_genui_widgets: Record<string, string>
}

export interface Price { input: number; output: number; cache_write: number; cache_read: number }

export interface MemorySettingsConfig {
  prompt: string
  max_lines: number
  max_chars: number
  dream_prompt: string
  dream_cron: string
}

export interface ModuleRecallConfig {
  enabled: boolean
  top_k: number | null
  min_score: number | null
  max_chars: number | null
}

export interface RecallConfig {
  api: {
    url: string
    has_api_key: boolean
    model: string
    dimensions: number
    timeout: number
    batch: number
  }
  retrieval: {
    top_k: number
    min_score: number
    max_chars: number
    min_query_chars: number
    dedupe_session: boolean
  }
  chunk: {
    size: number
    overlap: number
  }
}

export interface RecallStatus {
  enabled: boolean
  global_enabled: boolean
  effective: boolean
  db: string
  chunks: number
  files: number
  model: string
  dim: number
  updated_at: number | null
}

export interface ConfigForm {
  server: { host: string; port: number; max_concurrent: number; cli_path: string; api_key: string; anthropic_base_url: string; anthropic_api_key: string }
  defaults: Defaults
  pricing: Record<string, Price>
  default_file_output_prompt: string
  default_genui_prompt: string
  default_genui_widgets: Record<string, string>
  builtin_mcp: BuiltinSwitches & { wake_guide: string; wake_header: string; mcp_url: string }
  default_wake_guide: string
  default_wake_header: string
  titles: { enabled: boolean; base_url: string; api_key: string; model: string; prompt: string }
  default_title_prompt: string
  memory: MemorySettingsConfig
  recall: ModuleRecallConfig
  default_memory_prompt: string
  default_dream_prompt: string
}

export type Activity =
  | { kind: 'requesting'; at: string }
  | { kind: 'compacting'; at: string; manual?: boolean }
  | { kind: 'retry'; at: string; attempt: number; max_retries: number; retry_delay_ms: number; error_status: number | null; error: string; no_response?: { waited_ms: number; retry_wait_ms: number } }
  | { kind: 'thinking_tokens'; at: string; estimated_tokens: number }

export interface DirEntry { name: string; path: string; git: boolean }

export interface DirListing {
  path: string
  parent: string | null
  home: string
  dirs: DirEntry[]
  recent: string[]
}

export interface Importable {
  id?: string
  sdk_session_id: string
  summary: string
  first_prompt: string
  last_modified: string | number
  git_branch?: string | null
  cwd?: string
}

export interface MemoryFile {
  path: string
  name: string
  size: number
  mtime: number
  lines?: number
  chars?: number
  truncated?: boolean
  title?: string
  description?: string
  type?: string
}

export interface DreamStatus {
  enabled: boolean
  task_id: number
  name: string
  schedule_type: string
  schedule_value: string | null
  next_run_at: number | null
  last_run_at: number | null
  last_exit_code: number | null
  running: boolean
  prompt: string
}

export interface AgentMemoryListing {
  agent_id: string
  mode: MemoryMode
  supported: boolean
  root: string
  exists: boolean
  index: MemoryFile | null
  limits: { max_lines: number; max_chars: number }
  files: MemoryFile[]
  dream: DreamStatus | null
  dream_defaults: { cron: string; prompt: string }
}

export interface WorkspaceAgentMemory {
  id: string
  name: string
  kind: AgentKind
  avatar: string
  order: number
  cwd: string
  root: string
  exists: boolean
  index: MemoryFile | null
  files: MemoryFile[]
  mtime: number
  dream_enabled: boolean
}

export interface MemoryListing {
  root: string
  global: MemoryFile | null
  projects: { id: string; cwd: string | null; mtime: number; files: MemoryFile[] }[]
  agents?: WorkspaceAgentMemory[]
}

export interface BuiltinSwitches { enabled: boolean; history: boolean; collab: boolean; channels: boolean; wake: boolean }
