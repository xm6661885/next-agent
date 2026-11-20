# Built-in MCP

An in-process MCP server (`claude_agent_sdk.create_sdk_mcp_server`) named **`next`** that the Agents module injects
into Claude sessions. Tools appear to the model as `mcp__next__<tool>`. More Agents agents never get it. Code: `server/builtin/`.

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
```
`GET /api/config` returns `builtin_mcp` with `wake_guide`/`wake_header` always present (`""` = built-in) plus
`default_wake_guide` and `default_wake_header`. Header placeholders: `{title} {task_id} {run} {max_runs}` (`"/N"` or
`""`) `{source_session_id}` (`none` if absent) `{now}` (local ISO, minutes); unknown placeholders stay literal.
Per agent (`[[agents]]` and `[temp_agent]`), new `AgentSettings` fields:
- `builtin_mcp: {enabled?, history?, collab?, channels?, wake?}`: each key that is present overrides the global value;
  absent keys follow the global value. Default `{}`.
- `as_subagent: bool = false`: whether collaboration tools may start tasks on this agent. More Agents agents use the existing
  `as_subagent` in `more_agents.toml`.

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

### collab (other agents as subagents)
| Tool | Input | Result |
|---|---|---|
| `agents_list` | `{}` | `[{module, agent_id, name, description, kind, needs_cwd, models?}]`: Claude agents with `as_subagent`, More Agents agents with `as_subagent`, never the caller's own agent |
| `task_create` | `{module, agent_id, prompt, title?, wait?: false, model?, effort?, cwd?}` | `Task` (when `wait`, after the turn ends) |
| `task_status` | `{task_id}` | `Task` plus `last_text` (last assistant text, up to 4000 chars) |
| `task_send` | `{task_id, prompt}` | `Task`. Sends a follow-up message into the task's session |
| `task_stop` | `{task_id}` | `Task` |
| `task_list` | `{}` | `[Task]` started by the calling session |

`agents_list.kind` is `claude|acp|codex`; `needs_cwd` is true for More Agents. Codex rows include cached
`models:[{id,name,efforts:[string],default_effort}]` when available. `task_create.cwd` is required for More Agents and
rejected for Claude named agents, whose cwd is fixed. Both kinds accept optional model and effort. Results always
include stop_reason (Claude defaults to completed when no native reason is available).

A task is one session on the target agent, created by `core.bridge.start_claude` / `start_more` with
`origin = "subagent"` and `parent = {module: "agents", session_id: <caller>, task_id}`. `Task`:
`{task_id, module, agent_id, session_id, title, state, result: {text, stop_reason, is_error, error} | null, created_at}`; `state`
is the target session state. Tasks live in memory in the builtin module (the session itself is durable, and
`parent` on it records the link); after a restart `task_status` falls back to looking up sessions by `parent`.

### channels (message the user through the agent's channels)
| Tool | Input | Result |
|---|---|---|
| `channels_list` | `{}` | `[{channel_id, name, type, default_chat, chats: [id]}]`: enabled channels whose target is the caller's agent (`target_kind = "agent"`), except the one bound to the calling session |
| `channel_send` | `{channel_id, text?, files?: [abs path], chat_id?}` | `{channel_id, chat_id, messages}` |

The message starts with `[<agent name> · <session title>]`. `chat_id` defaults to the chat that last wrote to the
channel, else the first `allow_from` id, and must be one of those. A reply to these messages in the chat app is routed
back to the calling session as a new turn. See `protocol-channels.md`.

### wake (schedule new sessions of the caller's agent)
Backed by Automations wake tasks (`protocol-automations.md`) through the service API `create_wake / list_wakes /
cancel_wake`. A wake starts a NEW session (`origin = "wake"`, `parent` = source session) with header + prompt.
| Tool | Input | Result |
|---|---|---|
| `wake_create` | `{title, prompt, at?: local ISO, in_minutes?, every_minutes?, cron?, max_runs?, until?: local ISO}` | `{id, title, next_run_at (ISO), kind: one_off\|recurring}` |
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
`mcp__next__task_*` tool items show a compact card with the target agent avatar and state; tapping opens the
subagent session in a bottom sheet (read-only live view through the normal session socket of the target module).
