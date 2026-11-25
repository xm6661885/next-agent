# Built-in MCP

An in-process MCP server (`claude_agent_sdk.create_sdk_mcp_server`) named **`next`** that the Agents module injects
into Claude sessions. Tools appear to the model as `mcp__next__<tool>`. Adapter agents (`antigravity`, `acp`, `acp_stdio`, `codex`) get the built-in tools over HTTP (see below). Code: `server/builtin/`.

## Config
Global, in `agents.toml`:
```toml
[builtin_mcp]
enabled = false      # master switch
history = true       # category switches (only matter when enabled)
collab = true
channels = true
wake = true
wake_guide = ""      # system prompt guidance for sessions with the wake tools; "" = DEFAULT_WAKE_GUIDE
wake_header = ""     # header prepended to a woken session's prompt; "" = DEFAULT_WAKE_HEADER
mcp_url = ""         # base URL adapter agents use for /mcp/next; "" = loopback on <server.port> ([::1] when server.host is IPv6)
```
`GET /api/config` returns `builtin_mcp` with `wake_guide`/`wake_header`/`mcp_url` always present (`""` = built-in) plus
`default_wake_guide` and `default_wake_header`. Header placeholders: `{title} {task_id} {run} {max_runs}` (`"/N"` or
`""`) `{source_session_id}` (`none` if absent) `{now}` (local ISO, minutes); unknown placeholders stay literal.
Per agent (`[[agents]]` and `[temp_agent]`), new `AgentSettings` fields:
- `builtin_mcp: {enabled?, history?, collab?, channels?, wake?}`: each key that is present overrides the global value;
  absent keys follow the global value. Default `{}`.
- `reachable: bool = false`: whether other agents may message this agent (`agent_message`). All agent kinds in
  `agents.toml` share this field. ACP (`antigravity` / `acp` / `acp_stdio`) agents also have the same per-agent `builtin_mcp` overrides
  (`enabled, history, collab, channels, wake`) and custom `mcp_servers`; Codex keeps `builtin_tools` (collab only).

Effective categories for a session = master && category, after the agent override. If none are on, no server is
injected. `channels` is only on when the agent has an enabled channel not bound to this session. Sessions with `origin == "subagent"` never get `collab` (no nested delegation). `wake` needs the Automations
module and is available to every session (also `origin == "wake"`); when it is on, the wake guide is appended to
the system prompt through a `core.prompts` provider. Every `mcp__next__*` tool is
added to `allowed_tools`, so it never asks for permission. The in-process server instance is excluded from
`options_key`; the effective category set stands in for it, so toggling a category restarts an idle CLI like any other
option change.

Each session gets its own server instance whose tools close over the calling session (`module "agents"`, agent id,
session id).

## Tools
Results are JSON text (`{"content":[{"type":"text","text": json}]}`). Errors return `is_error: true` with a message.

### history (same agent only)
| Tool | Input | Result |
|---|---|---|
| `history_list` | `{limit?: 20, before?: <epoch>, after?: <epoch>, origin?}` | `[{session_id, title, preview, updated_at, origin}]` of this agent, newest first, excluding the calling session |
| `history_search` | `{query, limit?: 20}` | `[{session_id, title, snippet, updated_at}]` (same search as `GET /api/agents/{id}/search`) |
| `history_read` | `{session_id, offset?: 0, limit?: 40 (max 500), detail?: "summary", since?: <epoch>, until?: <epoch>, max_chars?: 20000}` | `{title, total, offset, items}` |

`history_read` flattens items, each with `ts`. `detail` picks how much comes back:
- `brief`: user and assistant text only.
- `summary` (default): plus each tool call as `{role: "tool", text: "<name>: <one-line input> -> <first 300 chars of result>"}`.
- `full`: plus thinking (`role: "thinking"`) and each tool call as `{role: "tool", name, input, output?, is_error?, images?}`
  with the complete input object and result text.

`max_chars` caps each text and tool output (0 = no cap; the result itself is already capped at 200 KB when stored).
`since`/`until` keep only items whose `ts` falls in the window; items without `ts` are kept. `total` counts items after
filtering. Reading a session of another agent is an error. For the temporary agent "same agent" means every `_temp` session.

### collab (agents message each other)
| Tool | Input | Result |
|---|---|---|
| `agents_list` | `{}` | `[{module, agent_id, name, description, kind, needs_cwd, models?}]`: agents with `reachable = true` (all kinds), never the caller's own agent |
| `agent_message` | `{module, agent_id, text, session_id?, title?, wait?: false, model?, effort?, cwd?}` | `Session` plus `delivered`, and `result` when `wait` |
| `agent_status` | `{module, session_id}` | `Session` plus `last_text` (up to 4000 chars) |
| `agent_stop` | `{module, session_id}` | `Session`; only sessions the caller started |
| `agent_sessions` | `{}` | `[Session]` the caller started or exchanged messages with |

`Session`: `{module, agent_id, session_id, title, state, created_at}`. `delivered` is `started` (a new turn),
`steered` (a running Claude turn got it mid-turn; Codex too, through `turn/steer`) or `interrupted` (a running ACP
turn was cancelled with `session/cancel` and the message went next).

Without `session_id` a new session starts on the target with `origin = "agent"` and
`parent = {module, session_id}` of the caller. With `session_id` the target must be a session the caller started, or
one that messaged the caller before (links kept in `data/builtin/links.json`, both directions on every message). The
text the target sees starts with `[system] Message from agent <name> (module, agent_id), session "<title>" (session_id ...).
To reply, call agent_message with ...`, plus a line saying the previous turn was interrupted when it was.

`wait` is refused when the target is, directly or through others, waiting on the caller (an in-memory wait graph), so
two agents never block on each other. Replies without `wait` are always allowed. `cwd` is optional for adapter agents
(defaults to the agent's configured `cwd`) and rejected for Claude agents. Every session with the collab category gets these tools, including sessions
started by another agent.

### HTTP endpoint for adapter agents
`POST /mcp/next` is a stateless streamable HTTP MCP server. ACP (`antigravity`, `acp`, `acp_stdio`) sessions get all effective
categories (`history`, `collab`, `channels`, `wake`) using the same global `[builtin_mcp]` + per-agent `builtin_mcp`
overrides as Claude agents; when `wake` is on, `wake_guide` is injected via `core.prompts` on the first turn (or when
changed). Codex sessions get the `collab` tools when `[builtin_mcp] enabled` and `collab` are on and the agent has
`builtin_tools = true`. Auth is `Authorization: Bearer <token>`, a token signed with the app secret naming
`[module, agent_id, session_id]`; the caller identity comes from it. ACP sends it in `session/new` and `session/load`
`mcpServers` as `{type: "http", name: "next", url, headers}` when the agent declares `mcpCapabilities.http` (otherwise a
warning notice), alongside any custom `mcp_servers` configured on the agent.
Codex gets it in `thread/start` / `thread/resume` `config.mcp_servers.next = {url, http_headers}`; that table replaces
the user's, so servers from `$CODEX_HOME/config.toml` are copied in.

The URL is `[builtin_mcp] mcp_url` + `/mcp/next`; empty `mcp_url` means `http://[::1]:<server.port>` when `server.host` is IPv6, else `http://127.0.0.1:<server.port>`. Set it
when an ACP agent runs on another host or the server is reached through a domain or another port.

### channels (message the user through the agent's channels)
| Tool | Input | Result |
|---|---|---|
| `channels_list` | `{}` | `[{channel_id, name, type, default_chat, chats: [id]}]`: enabled channels whose target is the caller's agent (`target_kind = "agent"`), except the one bound to the calling session |
| `channel_send` | `{channel_id, text?, files?: [abs path], chat_id?}` | `{channel_id, chat_id, messages}` |

The message starts with `[<agent name> · <session title>]`. `chat_id` defaults to the chat that last wrote to the
channel, else the first `allow_from` id, and must be one of those. A reply to these messages in the chat app is routed
back to the calling session as a new turn. See `protocol-channels.md`.

### wake (schedule new sessions of the caller's agent)
Backed by Automations wake tasks (`protocol-automations.md`) through the service API `create_wake / update_wake /
list_wakes / cancel_wake`. A wake starts a NEW session (`origin = "wake"`, `parent` = source session) with header + prompt.
| Tool | Input | Result |
|---|---|---|
| `wake_create` | `{title, prompt, at?: local ISO, in_minutes?, every_minutes?, cron?, max_runs?, until?: local ISO}` | `{id, title, next_run_at (ISO), kind: one_off\|recurring}` |
| `wake_edit` | `{id, title?, prompt?, at?, in_minutes?, every_minutes?, cron?, max_runs?, until?}` | `{id, title, kind, schedule, next_run_at, max_runs, until}`; only sent fields change, at most one schedule field (may switch one-off/recurring), `null` clears `max_runs`/`until`; same rules as `wake_create` |
| `wake_list` | `{}` | `[{id, title, kind, schedule, next_run_at, runs, source_session_id, prompt (first 200 chars)}]` enabled/pending only |
| `wake_cancel` | `{id}` | `{ok}`; cancels a pending one-off or disables a recurring wake of the caller's agent |

Rules: exactly one of `at`/`in_minutes` (one-off) or `every_minutes`/`cron` (recurring); `max_runs`/`until` only for
recurring; minimum interval 5 minutes (cron: gap between the next two runs); at most 5 enabled recurring wakes per
agent; prompt at least 80 characters.

## REST
| Method | Path | Body | Result |
|---|---|---|---|
| GET | `/api/builtin/tasks?session_id=<sid>` | | `[Task]` started by that session (small-window list in the chat) |

The global switches go through the existing `PATCH /api/config` (`builtin_mcp`); the per-agent fields through the
normal agent PATCH.

## Chat UI
`mcp__next__agent_message` / `agent_status` / `agent_stop` tool items show a compact card with the target agent avatar and state; tapping opens the
subagent session in a bottom sheet (read-only live view through the normal session socket of the target module).
