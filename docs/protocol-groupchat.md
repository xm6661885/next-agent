# GroupChat protocol

A group chat puts several members (Agents and Chat assistants) in one conversation with the user.
Backend `server/groupchat/` (`mount(app, core)`), frontend `web/src/modules/groupchat/` (More tab). Config
`data/config/groupchat.toml` (raw config editor key `groupchat`), data `data/groupchat/`.

## Model
- The backend keeps the **group transcript**: who said what (user, member final replies, system notes). It is the only
  shared context.
- Every member has its own **backing session** in its own module (Agent session or Chat
  session), created on the member's first turn with `origin = "group"` and title `"<group> · <member>"`. Tools,
  thinking and private context stay there; each module compacts its own session. Sessions are reached only through
  `core.bridge`.
- When a member is due to speak it gets one user message with the transcript messages **since its last turn**
  (its `cursor`), excluding its own, then a turn line. The member's final text of that turn is posted to the group.
- Reply exactly `NO_REPLY` (or `[PASS]`, or nothing; surrounding backticks ignored) = stay silent: nothing is posted,
  the cursor still advances. While streaming, text that is (a prefix of) `NO_REPLY` is not shown.
- The same agent may be added twice as two members (different names, different sessions).

### Delivered message
```
[Group "Design review" · new messages]
Alex (user) · 14:03: Can we ship today?
Alice · 14:04: Tests pass. @Bob please check the docs.
[files: /abs/path/a.png]
---
Your turn, Bob. Reply to the group, or answer exactly NO_REPLY to stay silent.
```
At most the last 50 messages / 20000 chars; older ones become `(N earlier messages omitted)`. Attachments: Claude
members get them as session uploads (images as image blocks); others get the absolute paths in the text.

### Group prompt
Injected into every member: appended to the system prompt for Claude agents and Chat assistants (same mechanism as the
channel prompt), prepended to the first delivered message for adapter agents (`antigravity`, `acp`, `acp_stdio`, `codex`). Template = group `prompt`, else
`[defaults].prompt`, else the built-in one. Variables: `{group}`, `{me}`, `{members}` (one line per other member:
`- @Name (Claude agent | coding agent | chat assistant[, host][, Telegram bot @x]): description`), `{mode}` (mode rules sentence), `{platform}` (`web`, `Telegram`).
Built-in:
```
# Group chat
You are {me}, a member of the group chat "{group}" on {platform}. The other members (mention them exactly as written):
{members}
- New group messages reach you as a batch, each line prefixed with the speaker and time.
- Your final reply is posted to the group under your name. Tool calls and thinking stay private.
- {mode}
- Never @mention yourself, and do not speak for other members.
- To stay silent, reply exactly NO_REPLY (nothing else). Do this when you have nothing useful to add or the message is not for you.
- Be concise and do not repeat what others already said.
```

## Scheduling
One scheduler per group. User messages are processed FIFO: a user message that arrives while members are still working
on an earlier one is stored and shown immediately, and its scheduling starts when the earlier work ends (it never
interrupts or steers). Mentions are `@<display name>` (case-insensitive, longest name first), plus in IM a bot mention
or a reply to a member's bot message.

In every mode: if the user message mentions members, only those speak, in mention order (then mention mode rules for
hand-offs apply). Otherwise:

| mode | rule |
|---|---|
| `host` (default) | The `host` speaks (empty host = first member). After a member's reply, members it @mentions (not itself, not already queued) are queued in order. |
| `mention` | Plain user messages get no reply. Members only speak when @mentioned (and @ hand-offs apply). |
| `sequential` | All members speak once, in member order. Each sees the replies before it. |
| `parallel` | All members start at once on the same delta; replies are posted in finish order (a finished reply moves to the end of the transcript: `remove` then `message` events). When `max_hops > 0`, at most `max_hops` members run. |
| `free` | Rounds of all members in order; each may reply or stay silent (`NO_REPLY`). Stops after a round where everyone stayed silent, or after `max_rounds` rounds (`0` = unlimited). |

`max_hops` (default 8; `0` = unlimited) caps member turns per user message in every mode; on reaching it a system message
`Hop limit reached` is posted and the rest of the queue is dropped. `@` hand-offs only queue in `host` / `mention` modes
(and after an explicit user mention).

Mode sentences for `{mode}`: `MODES` in `server/groupchat/config.py`. Mention mode explains @Name hand-offs; the
other modes say that @Name addresses someone but gives no extra turn. Mentions also match a member bot's IM username.

### Stop
`/stop` (web composer, IM, or the stop button) clears the queue (including user messages still waiting for their
turn; they stay in the transcript and reach members with the next delta) and interrupts every running member session.
`/stop <name>` (or `@name`) interrupts that member only and removes it from the queue. Stopped member messages keep
their partial text with `status: "stopped"` (removed when empty).

### Permissions
A Claude member that waits for a permission / question / plan answer shows `activity: "waiting"`; the web group page
links to the member session to answer it. In IM the member's bot posts "Waiting for approval in the web console."

## IM mode (Telegram)
A group may have `platform = "telegram"`. Then **every member must have its own bot** configured in the
group (`members[].bot`, same settings as the channel type; independent of `channels.toml`). All bots join one IM
group chat.
- Each member bot runs while the group is enabled. Bot kinds come from `server/messaging/`.
- Inbound: every bot may receive the same user message; it is handled once (dedupe by IM message id). Senders not in
  `allow_from` get the allow-list notice once. `chat_id` empty = the first allowed chat becomes the group chat and is
  saved; messages from other chats are answered "This bot belongs to the group <name>." Private chats with a bot are
  treated the same way (only `chat_id` counts).
- @mentioning a member's bot or replying to one of its messages counts as mentioning that member.
- Outbound: a member's reply is sent by its own bot (Markdown converted, split, `<send-file>` tags honoured). While a
  member works its bot shows typing. System messages are sent by the host's bot. A user message typed in the web UI is
  mirrored to IM by the host's bot as `[web] text`.
- `user_name` is the Telegram username.
- Telegram bots only see all group messages with privacy mode disabled (BotFather `/setprivacy`). Otherwise only @mentions reach them. The settings UI says so.
- IM commands: `/stop [name]`, `/help`.

## Config: `data/config/groupchat.toml`
```toml
[defaults]
prompt = ""          # "" = built-in template
max_hops = 8         # 0 = unlimited
max_rounds = 3       # free mode; 0 = unlimited

[[groups]]
id = "design"        # slug, fixed after creation
name = "Design review"
enabled = true
mode = "host"        # host | mention | sequential | parallel | free
host = "alice"       # member id; host mode
prompt = ""          # "" = defaults.prompt
max_hops = 8         # 0 = unlimited
max_rounds = 3       # 0 = unlimited
platform = ""        # "" (web only) | telegram
chat_id = ""         # one IM chat id (no wildcards); "" = learned from the first allowed message. Other chats get "This bot belongs to ..." once
allow_from = []      # IM user ids allowed to talk; "*" = everyone; empty = nobody
created_at = "..."
order = 0

[[groups.members]]
id = "alice"         # slug unique in the group
kind = "agent"       # agent | assistant
ref = "claude"       # Agent id (not _temp) | Chat assistant id (not _default)
name = ""            # display name; "" = the referenced entity's name
description = ""     # shown to the other members
session_id = ""      # backing session; "" = created on the first turn
[groups.members.bot] # required when platform != ""; telegram: token, proxy
token = "..."
```

## Data: `data/groupchat/<gid>/`
- `messages.jsonl`: `Message`s.
- `state.json`: `{cursors: {member id: last seen message id}, im_seen: [recent IM message ids], im_map: {IM message id: member id}, unread: bool}`.
  A delta stops at another member's unfinished (`streaming`) message, so the cursor never skips it.
- On restart, `streaming` messages become `stopped` (removed when empty).
- `uploads/`: files sent to the group.
- `history/<hid>.json`: archived conversations created on reset (`{id, created_at, archived_at, title, count, messages}`).

`Message`:
```jsonc
{"id": "hex", "ts": "ISO", "role": "user" | "member" | "system",
 "member": "alice" | null, "text": "...", "attachments": [{"id","name","mime","size","is_image","url","path"}],
 "source": "web" | "telegram", "user_name": "Alex" /* IM sender; "" for web */,
 "status": "streaming" | "done" | "stopped" | "error",   // member messages; others "done"
 "activity": "" | "thinking" | "tool:<name>" | "waiting", // live while streaming
 "session_id": "..." /* member messages: backing session */, "error": "",
 "divider": true /* reset marker (system); shown as a line */}
```
A member message is created with `status: "streaming"` when its turn starts and patched with the turn's current text
(throttled to ~0.5 s) and activity, then `done`. A silent (`NO_REPLY`) turn deletes it (`remove` event).

## REST (cookie auth)
| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/groupchat` | | `{groups: [Group], defaults, default_prompt, platforms: [{type, label, fields}], candidates: {agent: [Cand], assistant: [Cand]}}` |
| PATCH | `/api/groupchat/defaults` | `{prompt?, max_hops?, max_rounds?}` | `defaults` |
| POST | `/api/groupchat` | editable fields | `Group` |
| PATCH | `/api/groupchat/{gid}` | editable fields (`members` replaces the list; keep `id`/`session_id` of kept members) | `Group` |
| DELETE | `/api/groupchat/{gid}` | | `{ok}` (backing sessions are kept) |
| POST | `/api/groupchat/{gid}/reset` | | `{ok, archived}`: stops the group, clears members' `session_id`, archives the current transcript to `history/`, clears the active transcript, and broadcasts a fresh `snapshot`. |
| GET | `/api/groupchat/{gid}/history` | | `{history: [{id, created_at, archived_at, title, count}]}` (newest first) |
| GET | `/api/groupchat/{gid}/history/{hid}` | | `{id, created_at, archived_at, title, count, messages}` |
| DELETE | `/api/groupchat/{gid}/history/{hid}` | | `{ok}` |
| GET | `/api/groupchat/{gid}/messages?before=<id>&limit=100` | | `{messages, has_more}` (oldest first) |
| POST | `/api/groupchat/{gid}/messages` | `{text, attachments: [upload id]}` | `Message` (`/stop ...` text is a command: `{ok}`) |
| POST | `/api/groupchat/{gid}/uploads` | multipart `file` | attachment |
| GET | `/api/groupchat/{gid}/uploads/{id}` | | file |
| POST | `/api/groupchat/{gid}/stop` | `{member?}` | `{ok}` |

Editable fields: `name, enabled, mode, host, prompt, max_hops, max_rounds, platform, chat_id, allow_from, members`.
Errors are 422 with `detail` (e.g. IM platform with a member lacking bot settings, unknown ref, duplicate names).

`Cand` = `{id, name, description, avatar, avatar_url}`.
`Group` = config fields + `members[]` each extended with `display_name, avatar, avatar_url, missing` (ref deleted),
`bot_status: {status, error, identity}` (IM only) + `running: bool`, `unread: bool`,
`last_message: {text, member, ts} | null`.
`avatar` is the module's value (`crab:<color>` or `file`); `avatar_url` is set for `file`
(`/api/agents/{id}/avatar`, or the Chat assistant avatar URL).

## WebSocket `/api/groupchat/{gid}/ws`
On connect the server sends `{type: "snapshot", messages (last 100), has_more, running: {member: activity}, queue: [member ids]}`
and marks the group read. Reconnect = new snapshot. Events: `{type: "message", message}`,
`{type: "patch", id, patch}`, `{type: "remove", id}`, `{type: "status", running, queue}`,
`{type: "group", group}` (config changed). Client sends nothing (REST for actions).

Global feed: `{type: "groupchat_changed", module: "groupchat"}` on config, last message, unread or running changes.
