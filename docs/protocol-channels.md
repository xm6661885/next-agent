# Channels protocol

Message channels let a chat app talk to a Claude agent session or a Chat assistant session. Types: Telegram and
Feishu. Code: `server/channels/`; the bot implementations (`ChannelKind`, `render.py`) live in the shared package
`server/messaging/` because GroupChat (`protocol-groupchat.md`) runs bots too.
A channel is bound to one target: a named Claude agent (never `_temp`) or a Chat assistant (never `_default`), and one
of its sessions.

## Layout
- `config.py`: `data/config/channels.toml` (also in the raw config editor as `channels`).
- `server/messaging/base.py`: `ChannelKind`, the interface every type implements (`run`, `send_text`, `edit_text`,
  `delete`, `send_file`, `typing`, `answer_callback`) and `Incoming` (also carries `message_id` and `mentions`, the bot
  identities (`ChannelKind.mention_id`: Telegram `@username` lowercased, Feishu open_id) @mentioned or replied to).
  `send_text(..., live=True)` marks a streamed message (Feishu sends it as a card so it can be edited). `server/messaging/kinds/__init__.py` registers types by `type`
  (`telegram`, `feishu`); add a type by adding a file there. `server/messaging/render.py`: Markdown subset, chunking,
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
target_kind = "agent"     # agent | assistant
target_id = "claude"      # Claude agent id or Chat assistant id
session_id = ""          # bound session; "" = created (origin "channel") and bound on the first message
allow_from = ["12345"]   # sender ids; "*" = everyone; empty = nobody (the bot answers unknown senders once with their id)
stream = false           # edit one message while the turn runs instead of "typing" + final reply
show_thinking = false
show_tools = false
timestamp = false   # prefix incoming messages with "[system] YYYY-MM-DD HH:MM:SS Day TZ"
[channels.settings]      # per type; telegram: token, proxy; feishu: app_id, app_secret, domain (feishu | lark)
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
- The bound session gets the target's channel prompt appended to its system prompt (`{channel}` is replaced with the type label).
- Assistant targets: no permissions/questions; `/compact` answers "Not supported"; `/model` lists Chat models and
  `/effort` Chat efforts (session overrides). Chat cannot steer, so a message that arrives while a reply runs is queued
  and sent when it ends (several queued messages are joined with blank lines). Files become Chat session uploads
  (images, or UTF-8 text when the assistant's files are on; other files are refused with a notice). The
  `[via <type>]` prefix is part of the stored Chat message text. Chat sessions created by a channel have
  `origin = "channel"`.
- Feishu: long connection (WebSocket via `lark-oapi`), so no public callback URL. Events `im.message.receive_v1` and
  card action callbacks. Replies are `post` messages; button prompts and streamed replies are interactive cards (cards
  can be patched). Images/files go through the upload APIs; inbound resources are downloaded with the message resource
  API. `allow_from` holds open_ids. In group chats only messages that @mention the bot are handled. Feishu has no
  typing indicator. REST calls use httpx with a tenant access token; only the long connection uses `lark-oapi`
  (imported when the first Feishu bot starts, about 135 MB RSS). All Feishu bots share one background thread that
  runs the SDK's event loop. Required app setup: bot capability, event `im.message.receive_v1` and the card
  callback `card.action.trigger` in long-connection mode, `im:message` / `im:resource` permissions.

## REST (auth required)
| Method | Path | Body / result |
|---|---|---|
| GET | `/api/channels` | `{channels: [Channel], types: [{type, label, fields: [{key, label, kind, placeholder}]}], default_prompt, targets: {agents: [Target], assistants: [Target]}}` |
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
