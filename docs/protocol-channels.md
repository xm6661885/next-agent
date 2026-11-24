# Channels protocol

Message channels let a chat app talk to a Claude agent session, a More Agent session, or a Chat assistant session. Types: Telegram.
Code: `server/channels/`; the bot implementations (`ChannelKind`, `render.py`) live in the shared package
`server/messaging/` because GroupChat (`protocol-groupchat.md`) runs bots too.
A channel is bound to one target: a named Claude agent (never `_temp`), a More Agent (`acp`, `acp_stdio`, `codex`), or a
Chat assistant (never `_default`), and one of its sessions.

## Layout
- `config.py`: `data/config/channels.toml` (also in the raw config editor as `channels`).
- `server/messaging/base.py`: `ChannelKind`, the interface every type implements (`run`, `send_text`, `edit_text`,
  `delete`, `send_file`, `typing`, `answer_callback`) and `Incoming` (also carries `message_id` and `mentions`, the bot
  identities (`ChannelKind.mention_id`: Telegram `@username` lowercased) @mentioned or replied to).
  `send_text(..., live=True)` marks a streamed message. `server/messaging/kinds/__init__.py` registers types by `type`
  (`telegram`); add a type by adding a file there. `server/messaging/render.py`: Markdown subset, chunking,
  `<send-file>` tags.
- `service.py`: lifecycle, routing, commands, the built-in tool entry point. `relay.py`: forwards turns back to the chat
  (Claude runtimes and Chat runtimes both expose `subscribers`, `items`, `state`). `prompts.py`: permission / question /
  plan buttons (Claude targets only).
- Sessions are reached only through `core.bridge` (`create_claude`, `deliver`, `control`, `permission_reply`, `upload`,
  `runtime`, and the Chat equivalents `create_chat`, `deliver_chat`, `control_chat`, `chat_runtime`).
- `data/channels/state.json`: per channel `last_chat` and `threads` (channel message id -> session id, last 500).
  `data/channels/tmp/`: downloads in flight.

## Config
```toml
[[channels]]
id = "my-bot"            # slug from the name, fixed after creation
name = "My bot"
type = "telegram"
enabled = true
target_kind = "agent"     # agent | more_agent | assistant
target_id = "claude"      # Claude agent id, More Agent id, or Chat assistant id
session_id = ""          # bound session; "" = created (origin "channel") and bound on the first message
allow_from = ["12345"]   # sender ids; "*" = everyone; empty = nobody (the bot answers unknown senders once with their id)
stream = false           # edit one message while the turn runs instead of "typing" + final reply
show_thinking = false
show_tools = false
[channels.settings]      # per type; telegram: token, proxy
token = "123:ABC"
proxy = "http://127.0.0.1:7890"

[prompts]
"agent:claude" = "..."     # "<target_kind>:<target_id>" -> prompt injected into bound sessions; absent = built-in
"assistant:writer" = "..."
```
Old files (`agent_id`, plain agent-id prompt keys) are converted on load and rewritten.
The token is stored and returned in plain text. Changing `type` or `settings` restarts the channel worker; other
fields apply live. Any change asks live CLIs to reconfigure (the prompt and tool set depend on bindings).

## Behaviour
- Inbound text, photos, documents, voice, audio and video (Telegram download limit 20 MB; albums are merged) become one
  user message. Files are stored as session uploads. The model sees `[system] Via Telegram:\n` before the text (the time
  prefix is the agent's `timestamp` setting). Messages other sessions sent to the chat with `channel_send` since then are
  kept in `state.json` (`outbox`, at most 20, 2000 chars each, 8000 in total, older ones counted as omitted) and put in
  front of the next message that goes to the bound session, as `[system]` lines naming the agent, session title and
  session_id. A reply in a thread to such a message goes to that session instead and leaves the outbox alone.
  A message while a turn runs is steering, same as typing in the web chat.
- A reply (the chat app's reply feature) to a message sent by `channel_send` goes to the session that sent it;
  everything else goes to the bound session.
- Only turns started from the channel are sent back. Without `stream`, finished text (plus the thinking and tool lines
  before it) is sent as soon as a newer item follows it, so text between tool calls arrives mid-turn; the rest is sent
  at the result. Output: text items (plus thinking and tool lines when enabled) of
  that turn, Markdown converted, split under the size limit. `<send-file path="/abs"/>` tags are removed and the files
  sent (images up to 10 MB as photos, otherwise documents, max 50 MB).
- Permission requests, AskUserQuestion and ExitPlanMode on a relayed turn are sent with inline buttons; the web UI can
  answer too (the first answer wins, the channel message then shows the outcome). A text message while a question waits
  is a custom answer; while a plan waits it is "keep planning" feedback.
- Commands: `/new` (creates a session, origin `channel`, and binds it as `session_id`), `/model [name]`,
  `/effort [level]` (no argument: buttons), `/compact`, `/stop`, `/help` (`/start`). Other `/x` commands are sent to
  Claude unchanged.
- The bound session gets the target's channel prompt appended to its system prompt (`{channel}` is replaced with the type label).
- Assistant targets: no permissions/questions; `/compact` answers "Not supported"; `/model` lists Chat models and
  `/effort` Chat efforts (session overrides). Chat cannot steer, so a message that arrives while a reply runs is queued
  and sent when it ends (several queued messages are joined with blank lines). Files become Chat session uploads
  (images, or UTF-8 text when the assistant's files are on; other files are refused with a notice). The
  `[system] Via <type>:` prefix is part of the stored Chat message text. Chat sessions created by a channel have
  `origin = "channel"`.

## REST (auth required)
| Method | Path | Body / result |
|---|---|---|
| GET | `/api/channels` | `{channels: [Channel], types: [{type, label, fields: [{key, label, kind, placeholder}]}], default_prompt, targets: {agents: [Target], more_agents: [Target], assistants: [Target]}}` |
| POST | `/api/channels` | editable fields (below) -> `Channel` |
| PATCH | `/api/channels/{id}` | editable fields -> `Channel`. `settings` is merged. Changing the target clears `session_id` unless given. |
| DELETE | `/api/channels/{id}` | `{ok: true}` |
| GET | `/api/channels/target/{kind}/{id}` | `{channels: [Channel] bound to the target, prompt, default_prompt}` |
| PUT | `/api/channels/target/{kind}/{id}/prompt` | `{prompt}` ("" = built-in) -> `{prompt}` |

`Target` = `{id, name, avatar, avatar_url}` (`avatar_url` set when `avatar == "file"`).
Editable fields: `name, type, enabled, target_kind, target_id, session_id, allow_from, stream, show_thinking, show_tools, timestamp, settings`.
`Channel` = config fields + `status` (`starting|running|error|stopped|disabled`), `error`, `identity` (e.g. `@my_bot`),
`session_title`, `session_missing`. Errors are 422 with `detail`.

`GET /api/agents/{id}/sessions` accepts `offset` and `limit` (0 = all) for paged pickers. Assistant session pickers use
`GET /api/chat/assistants/{id}/sessions`.

Global feed: `{type: "channels_changed", module: "channels"}` on any config or status change.

## Built-in tools
Category `channels` of the built-in MCP (see `builtin-mcp.md`): `channels_list`, `channel_send`. A Claude session sees
only channels whose target is its own agent, and never the channel it is itself bound to. Chat assistants get no tools.
