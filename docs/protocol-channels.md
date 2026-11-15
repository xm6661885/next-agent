# Channels protocol

Message channels let a chat app talk to a Claude agent session. Only Telegram exists today. Code: `server/channels/`.
A channel is bound to one named Claude agent (never `_temp`) and one of its sessions.

## Layout
- `config.py`: `data/config/channels.toml` (also in the raw config editor as `channels`).
- `base.py`: `ChannelKind`, the interface every type implements (`run`, `send_text`, `edit_text`, `delete`, `send_file`,
  `typing`, `answer_callback`) and `Incoming`. `kinds/__init__.py` registers types by `type`; add a type by adding a file there.
- `service.py`: lifecycle, routing, commands, the built-in tool entry point. `relay.py`: forwards turns back to the chat.
  `prompts.py`: permission / question / plan buttons. `render.py`: Markdown subset to HTML, chunking, `<send-file>` tags.
- Sessions are reached only through `core.bridge` (`create_claude`, `deliver`, `control`, `permission_reply`, `upload`, `runtime`).
- `data/channels/state.json`: per channel `last_chat` and `threads` (channel message id -> session id, last 500).
  `data/channels/tmp/`: downloads in flight.

## Config
```toml
[[channels]]
id = "my-bot"            # slug from the name, fixed after creation
name = "My bot"
type = "telegram"
enabled = true
agent_id = "claude"
session_id = ""          # bound session; "" = created (origin "channel") and bound on the first message
allow_from = ["12345"]   # sender ids; empty = nobody (the bot answers unknown senders once with their id)
stream = false           # edit one message while the turn runs instead of "typing" + final reply
show_thinking = false
show_tools = false
timestamp = false   # prefix incoming messages with "[system] YYYY-MM-DD HH:MM:SS Day TZ"
[channels.settings]      # per type; telegram: token, proxy
token = "123:ABC"
proxy = "http://127.0.0.1:7890"

[prompts]
claude = "..."           # prompt injected into sessions bound to a channel of this agent; absent = built-in
```
The token is stored and returned in plain text. Changing `type` or `settings` restarts the channel worker; other
fields apply live. Any change asks live CLIs to reconfigure (the prompt and tool set depend on bindings).

## Behaviour
- Inbound text, photos, documents, voice, audio and video (Telegram download limit 20 MB; albums are merged) become one
  user message. Files are stored as session uploads. The model sees `[via Telegram] ` before the text.
  A message while a turn runs is steering, same as typing in the web chat.
- A reply (the chat app's reply feature) to a message sent by `channel_send` goes to the session that sent it;
  everything else goes to the bound session.
- Only turns started from the channel are sent back. Output: text items (plus thinking and tool lines when enabled) of
  that turn, Markdown converted, split under the size limit. `<send-file path="/abs"/>` tags are removed and the files
  sent (images up to 10 MB as photos, otherwise documents, max 50 MB).
- Permission requests, AskUserQuestion and ExitPlanMode on a relayed turn are sent with inline buttons; the web UI can
  answer too (the first answer wins, the channel message then shows the outcome). A text message while a question waits
  is a custom answer; while a plan waits it is "keep planning" feedback.
- Commands: `/model [name]`, `/effort [level]` (no argument: buttons), `/compact`, `/stop`, `/help` (`/start`).
  There is no `/new`. Other `/x` commands are sent to Claude unchanged.
- The bound session gets the agent's channel prompt appended to its system prompt (`{channel}` is replaced with the type label).

## REST (auth required)
| Method | Path | Body / result |
|---|---|---|
| GET | `/api/channels` | `{channels: [Channel], types: [{type, label, fields: [{key, label, kind, placeholder}]}], default_prompt}` |
| POST | `/api/channels` | editable fields (below) -> `Channel` |
| PATCH | `/api/channels/{id}` | editable fields -> `Channel`. `settings` is merged. Changing `agent_id` clears `session_id` unless given. |
| DELETE | `/api/channels/{id}` | `{ok: true}` |
| GET | `/api/channels/agent/{agent_id}` | `{channels: [Channel] bound to the agent, prompt, default_prompt}` |
| PUT | `/api/channels/agent/{agent_id}/prompt` | `{prompt}` ("" = built-in) -> `{prompt}` |

Editable fields: `name, type, enabled, agent_id, session_id, allow_from, stream, show_thinking, show_tools, timestamp, settings`.
`Channel` = config fields + `status` (`starting|running|error|stopped|disabled`), `error`, `identity` (e.g. `@my_bot`),
`session_title`, `session_missing`. Errors are 422 with `detail`.

`GET /api/agents/{id}/sessions` accepts `offset` and `limit` (0 = all) for paged pickers.

Global feed: `{type: "channels_changed", module: "channels"}` on any config or status change.

## Built-in tools
Category `channels` of the built-in MCP (see `builtin-mcp.md`): `channels_list`, `channel_send`. A session sees only
channels bound to its own agent, and never the channel it is itself bound to.
