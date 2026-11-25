# Connecting a remote ACP agent

This is the integration guide for agent authors. next-agent is the ACP **client**; your agent is the ACP **server**.
`protocol.md` covers the UI/REST/WS side of the Agents module. This document covers what a remote or local ACP agent must
implement, how next-agent behaves toward it, and how to register it. Source of truth: `server/agents/kinds/acp/`
(`client.py` transport, `adapter.py` lifecycle, `items.py` update mapping, `encode.py` prompt building) and `server/agents/kinds/antigravity/` (`kind.py`).

## 1. Registering an agent

An ACP agent is one `[[agents]]` entry in `data/config/agents.toml` with `kind = "acp"`, `kind = "acp_stdio"`, or `kind = "antigravity"`.

| Field | Default | Notes |
|---|---|---|
| `kind` | required | `"acp"`. Immutable. |
| `name` | required | Display name. |
| `host`, `port` | required | TCP endpoint reachable from the next-agent server. Port 1..65535. |
| `token` | `''` | Sent as the first line `AUTH <token>\n` when non-empty. Must be a single line. |
| `cwd` | `'/'` | Default working directory **on the remote machine**. Passed to `session/new` unchanged. |
| `config_defaults` | `{}` | `{config_id: value}` applied with `session/set_config_option` after each new remote session (not after a successful load). ACP error responses log a warn notice instead of failing connect. |
| `mode_default` | `''` | Default mode ID applied with `session/set_mode` after each new remote session when non-empty and different from `currentModeId`. |
| `id` | derived from name | `^[a-z0-9-]{1,40}$`. Immutable. |
| `avatar`, `description`, `group`, `order` | see protocol.md | UI only. |
| `reachable` | `false` | When true, other agents can message it through the built-in collab tools (`agent_message` needs an explicit `cwd` for a new session). |
| `builtin_mcp` | `{}` | Per-agent overrides (`enabled, history, collab, channels, wake`) for built-in tools over HTTP MCP (needs `mcpCapabilities.http`). |
| `mcp_servers` | `{}` | Custom MCP servers (`{name: {command, args?, env?}}` or `{name: {type:"http"|"sse", url, headers?}}`) sent in `session/new` and `session/load` `mcpServers`. |
| `timestamp` | `false` | Prefix every prompt with `[system] <local date time>`. |

```toml
[[agents]]
id = "my-agent"
kind = "acp"
name = "My Agent"
host = "10.0.0.5"
port = 7700
token = "s3cret"
cwd = "/srv/work"
reachable = true
[agents.config_defaults]
model = "large"
```

REST (cookie auth: `POST /api/login {password}` sets cookie `na_auth`):

```bash
curl -c jar -X POST http://HOST/api/login -H 'content-type: application/json' -d '{"password":"..."}'
curl -b jar -X POST http://HOST/api/agents -H 'content-type: application/json' \
  -d '{"kind":"acp","name":"My Agent","host":"10.0.0.5","port":7700,"token":"s3cret","cwd":"/srv/work"}'
curl -b jar -X POST http://HOST/api/agents/my-agent/test
# -> {"ok":true,"info":{...agentInfo},"config_options":[...]}  or {"ok":false,"error":"..."}
```

Errors: 422 invalid body or unknown group, 409 duplicate id, 400 on changing `id`/`kind`, 404 unknown agent.
PATCH with `token` omitted or null keeps the stored token; an empty string clears it. Other endpoints (sessions,
uploads, WebSocket) are in `protocol.md`.

`POST /agents/{aid}/test` has a 10 second limit. It connects, runs `initialize`, then `session/new` with the agent's
`cwd`, and closes. Each test therefore creates one throwaway remote session that is never prompted.

## 2. Transport

- Plain TCP, no TLS. Use a tunnel (SSH, WireGuard, stunnel) across untrusted networks. The token travels in clear.
- Newline-delimited JSON-RPC 2.0: one UTF-8 JSON object per line, terminated by `\n`, no embedded raw newlines.
  Maximum line length is 16 MiB in both directions.
- If `token` is set, the very first bytes are `AUTH <token>\n`. next-agent does not wait for or read a reply to it.
  Validate it, and close the socket on mismatch. If the token is empty no AUTH line is sent, so a server that
  requires auth fails on the first JSON line.
- **One TCP connection serves exactly one session.** Every next-agent session opens its own connection and runs
  `initialize` then `session/new` or `session/load` on it. Your server must accept many concurrent connections.
- Requests and responses may interleave. While a `session/prompt` is in flight, next-agent can also send
  `session/set_config_option`, `session/set_mode` and the `session/cancel` notification on the same connection.
  Handle them concurrently and answer out of order.
- Request ids from next-agent are integers starting at 1. Your own request ids (permission requests) may be int or string.

### Strictness: protocol violations close the connection

next-agent validates every incoming line. Any of these makes it drop the connection, fail pending requests and mark the
session offline (a running turn ends with stop reason `disconnected`):

- Not a JSON object, or `jsonrpc` is not `"2.0"`.
- A request/notification whose `method` is not a string or whose `params` is present but not an object.
- A response whose `id` is not int/str, which has both or neither of `result` and `error`, or whose `result` is not
  a JSON **object** (use `{}`, never `null`).
- An `error` that is not `{code:int, message:string}`.
- A `session/update` notification with missing required fields (for example a `tool_call` without `toolCallId`, or an
  `agent_message_chunk` without `content`). Update handling is not fault tolerant, so send well-formed updates only.

A response to a request whose id is unknown is ignored. Unknown notification methods are ignored.

## 3. Methods your agent must implement

next-agent calls these on your agent.

| Method | Kind | Required |
|---|---|---|
| `initialize` | request | yes |
| `session/new` | request | yes |
| `session/prompt` | request | yes |
| `session/cancel` | notification | yes (no response, no id) |
| `session/load` | request | only if you advertise `agentCapabilities.loadSession` |
| `session/set_config_option` | request | only if you return `configOptions` |
| `session/set_mode` | request | only if you return `modes` |

Reply to any other method with `-32601 Method not found`. next-agent also treats a `-32601` error from an optional
method as an ordinary failure for that action (shown as an error notice, connection stays open).

### 3.1 `initialize`

Request:
```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{
  "protocolVersion":1,
  "clientCapabilities":{"fs":{"readTextFile":false,"writeTextFile":false},"terminal":false},
  "clientInfo":{"name":"next-agent","version":"<server version>"}}}
```
Filesystem and terminal capabilities are always disabled. Do not send `fs/*` or `terminal/*` requests; they are answered
with `-32601`. Do file and shell work on your own side.

Result:
```json
{"protocolVersion":1,
 "agentCapabilities":{"loadSession":true,"promptCapabilities":{"image":true,"embeddedContext":true}},
 "agentInfo":{"name":"my-agent","title":"My Agent","version":"1.0"}}
```
- `agentCapabilities` must be an object (use `{}` if empty). `promptCapabilities`, when present, must be an object.
- `loadSession`: enables `session/load` for reconnects (section 3.3).
- `promptCapabilities.image`: allows image blocks in prompts. `embeddedContext`: allows `resource` blocks.
- `agentInfo` is stored verbatim and shown in the agent view as `info` (and returned by `/test`). Optional.

### 3.2 `session/new`

Params: `{"cwd":"<remote path>","mcpServers":[...]}`. `cwd` is the session's fixed working directory (the agent's `cwd`
unless the UI, workflow or sub-agent caller chose another; next-agent does not validate it). `mcpServers` contains any
custom `mcp_servers` configured on the agent (stdio `{name, command, args, env}`, or `http`/`sse` `{type, name, url, headers}`
when advertised in `agentCapabilities.mcpCapabilities`) plus the built-in `next` HTTP MCP server when enabled.

Result (all but `sessionId` optional):
```json
{"sessionId":"s-123",
 "modes":{"currentModeId":"ask","availableModes":[{"id":"ask","name":"Ask","description":"..."}]},
 "configOptions":[{"id":"model","name":"Model","category":"model","type":"select","currentValue":"small",
   "options":[{"value":"small","name":"Small"},{"value":"large","name":"Large","description":"..."}]}]}
```
`sessionId` must be a string. It is stored as the session's `remote_id`. After creation next-agent applies the agent's
`config_defaults` with `session/set_config_option`, one call per key.

### 3.3 `session/load`

Only called when the local session already has a `remote_id` **and** you advertised `loadSession`. Params:
`{"sessionId":"<stored id>","cwd":"<session cwd>","mcpServers":[]}`. Result is `{}` or may carry `modes` and
`configOptions` like `session/new`.

Any JSON-RPC error response makes next-agent log a warn notice ("Remote session was gone...") and fall back to
`session/new` with a fresh `remote_id`, keeping local history but losing remote context. Use an error response, for
example `-32602`, when you do not know the id. Notifications you send while handling `session/load` (history replay)
are discarded, so replay is optional and harmless. Without `loadSession`, every reconnect creates a new remote session.
Reconnects happen after a manual sleep, a dropped connection or a server restart. ACP connections are not closed by the idle timeout.

### 3.4 `session/prompt`

Params: `{"sessionId":"...","prompt":[ContentBlock,...]}`. Block types sent:

| Block | When |
|---|---|
| `{"type":"text","text":"..."}` | The user text, when non-empty. |
| `{"type":"image","mimeType":"image/png","data":"<base64>"}` | Image attachment <= 3,750,000 bytes and `promptCapabilities.image`. |
| `{"type":"resource","resource":{"uri":"file:///...","mimeType":"...","text":"..."}}` | Non-image UTF-8 file <= 200,000 bytes without NUL and `promptCapabilities.embeddedContext`. |
| `{"type":"text","text":"The user sent a file: <name>"}` | Any other attachment (fallback, content not sent). |

Stream progress with `session/update` notifications (section 4), then answer the request:
```json
{"jsonrpc":"2.0","id":7,"result":{"stopReason":"end_turn"}}
```
`stopReason` must be one of `end_turn`, `max_tokens`, `max_turn_requests`, `refusal`, `cancelled`. Anything else, or a
missing key, ends the turn as `disconnected` and drops the connection.

A JSON-RPC **error** response ends the turn as `error`: its `message` is shown as an error notice and the connection
stays usable. Use it for failures of this prompt, not for protocol problems.

Turns are sequential per session. next-agent never sends a second `session/prompt` before the first one is answered
(follow-up messages queue locally; ACP agents have no steering). Because the turn lasts until you answer, there is no
timeout: a prompt you never answer keeps the session `running`.

### 3.5 `session/cancel`

Notification `{"sessionId":"..."}` sent on user interrupt. Stop work, resolve any pending permission request, and answer the
outstanding `session/prompt` with `stopReason:"cancelled"`. next-agent shows the session as `interrupting` until that
response arrives, so always answer it. It also answers your pending `session/request_permission` requests with
`{"outcome":{"outcome":"cancelled"}}` right before sending the cancel.

### 3.6 `session/set_config_option`

Params `{"sessionId":"...","configId":"model","value":"large"}` (value is always a string). Result should be
`{"configOptions":[...full list...]}`; if present it **replaces** the stored list. Called on UI changes, for
`config_defaults`, and before a turn when a caller (workflow, sub-agent) requests a model or effort. Those callers
pick the option whose `category` is `model` or `thought_level`; an unoffered category is silently skipped.
Reject unknown ids or values with an error response.

### 3.7 `session/set_mode`

Params `{"sessionId":"...","modeId":"auto"}`. Result `{}`. next-agent sets `currentModeId` locally on success.
Keep `modes.availableModes` consistent with what you accept.

## 4. `session/update` notifications (agent to next-agent)

Shape: `{"jsonrpc":"2.0","method":"session/update","params":{"sessionId":"<id>","update":{"sessionUpdate":"<type>",...}}}`.
Updates whose `sessionId` differs from the connection's session are ignored. Send them only for the session on this
connection and only between receiving a prompt and answering it (updates sent outside a turn still render but are
not attached to a turn).

| `sessionUpdate` | Fields | Effect in the transcript |
|---|---|---|
| `agent_message_chunk` | `content` | Appends to the current `text` item (streaming); creates one when the previous item was not text. |
| `agent_thought_chunk` | `content` | Same for a `thinking` item. |
| `tool_call` | `toolCallId`, `title`, `kind`, `status`, `rawInput`, `locations`, `content` | Creates a `tool` item keyed by `toolCallId`. |
| `tool_call_update` | `toolCallId` plus any changed fields | Patches that item. Unknown ids create it. |
| `plan` | `entries:[{content,status,priority?}]` | One `plan` item per turn, replaced on every update. Send the full list each time. |
| `available_commands_update` | `availableCommands` | Stored as session `commands`. |
| `current_mode_update` | `currentModeId` | Updates the current mode. |
| `config_option_update` | `configOptions` | Replaces the option list. |
| `session_info_update` | `title?` | Sets the session title when `title` is present. |
| `user_message_chunk`, `usage_update` | any | Ignored (usage is not shown for ACP). |
| anything else | any | Ignored. |

**Content blocks** in message/thought chunks: `{"type":"text","text":"..."}` is appended; `{"type":"image","mimeType","data"}`
is rendered inline as a Markdown data URI (image blocks are not added to the turn's returned text). Any other type
only closes the current stream. Chunks are concatenated verbatim, so include spaces and newlines yourself. A text item
stays open until a different update type arrives or the turn ends. Only `agent_message_chunk` text counts toward the
turn's `text` result that workflows and sub-agent tasks receive, and the last text item becomes the session preview.

**Tool items.** Field mapping: `title` to name, `kind` to `tool_kind`, `rawInput` to input (null becomes `{}`),
`status`, `locations`. `kind` must be one of `read, edit, delete, move, search, execute, think, fetch, mcp, other`;
anything else becomes `other` (`switch_mode` and similar are not special-cased). `status` is
`pending|in_progress|completed|failed`. Updates are merged: send only changed fields.

When `status` becomes `completed` or `failed`, the result is built from the accumulated `content` array:
text blocks `{"type":"content","content":{"type":"text","text":"..."}}` are joined with newlines; if there are none, the
result text is `rawOutput` serialized as JSON (so set `rawOutput` or text content to avoid a literal `null`).
Diff blocks `{"type":"diff","path","oldText"?,"newText"}` become `result.diffs`. `failed` sets `is_error`. Terminal
content blocks are not supported because the client advertises no terminal capability.

## 5. Permission requests (agent to next-agent)

Send a request (with an id) at any time during a turn:

```json
{"jsonrpc":"2.0","id":"p1","method":"session/request_permission","params":{
  "sessionId":"s-123",
  "toolCall":{"toolCallId":"t1","title":"Write /srv/x","kind":"edit","rawInput":{"path":"/srv/x"}},
  "options":[{"optionId":"allow","name":"Allow","kind":"allow_once"},
             {"optionId":"always","name":"Always allow","kind":"allow_always"},
             {"optionId":"deny","name":"Deny","kind":"reject_once"}]}}
```
Rules:
- `toolCall` must be an object and `options` an array; every option needs string `optionId`, `name`, `kind`
  (`allow_once|allow_always|reject_once|reject_always`). A violation returns `-32602`.
- `sessionId` must match this connection's session or the request gets `-32602`.
- `toolCall.kind` maps like tool kinds; a missing `title` becomes an empty string. Extra fields are passed through.
- The UI shows the dialog and waits with **no timeout**. The reply is
  `{"outcome":{"outcome":"selected","optionId":"allow"}}` or `{"outcome":{"outcome":"cancelled"}}`.
- Cancelled is returned immediately, without UI, if the session is interrupting or the request arrives while
  `session/load` replays. It is also returned when the user interrupts, the turn ends or the connection closes.
  Treat `cancelled` as a denial and stop the tool call.

next-agent has no question request. Use text messages or permission options for user decisions.

## 6. Lifecycle and failure behavior

| Event | Behavior |
|---|---|
| Session created, or UI WebSocket attached | Background `prepare`: connect, `initialize`, `session/new` or `session/load`. No prompt is sent. Failure adds an error notice and the session stays offline. |
| User sends a message | Connect if needed, apply model/effort overrides, send `session/prompt`. Messages sent during a turn queue locally and run afterwards, one prompt at a time. |
| Idle | The TCP connection stays open; the idle timeout does not apply to ACP. |
| Manual sleep / "fresh" connect | Closes and reopens; 409 if the session is running. |
| Socket closed by agent mid turn | Turn ends with stop reason `disconnected`, pending permissions are cancelled, the session goes offline. next-agent then reconnects in the background (`session/load`), retrying with backoff 1s doubling to a 30s cap, indefinitely, until it succeeds or the session is slept. The interrupted turn is not replayed. |
| Browser WebSocket closes | Nothing happens to the agent. Work continues and the transcript is stored. |
| Server restart | Connections drop. Persisted messages are never re-sent. |

Keep per-session state keyed by `sessionId`, and keep sessions alive across reconnects so `session/load` can resume
them if you advertise it.

## 7. Minimal reference agent

Python 3, standard library only. It echoes the prompt, streams two chunks and asks for permission when the text is
`ask`. Run it, add it with the REST call in section 1, then use `/test` and open a session.

```python
import asyncio, json, uuid

TOKEN = "s3cret"          # set to "" and omit token in next-agent to disable auth
sessions = set()

async def send(w, msg):
    w.write((json.dumps({"jsonrpc": "2.0", **msg}) + "\n").encode()); await w.drain()

async def update(w, sid, kind, **f):
    await send(w, {"method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": kind, **f}}})

async def prompt(w, msg, perms, cancelled):
    sid, blocks = msg["params"]["sessionId"], msg["params"]["prompt"]
    text = next((b["text"] for b in blocks if b["type"] == "text"), "")
    if text == "ask":
        pid = "p-" + uuid.uuid4().hex
        perms[pid] = asyncio.get_running_loop().create_future()
        await send(w, {"id": pid, "method": "session/request_permission", "params": {
            "sessionId": sid, "toolCall": {"toolCallId": "t1", "title": "Do thing", "kind": "execute"},
            "options": [{"optionId": "y", "name": "Allow", "kind": "allow_once"},
                        {"optionId": "n", "name": "Deny", "kind": "reject_once"}]}})
        outcome = (await perms[pid])["outcome"]
        await update(w, sid, "agent_message_chunk", content={"type": "text", "text": f"outcome: {outcome}"})
    else:
        for part in ("You said: ", text):
            if cancelled.is_set(): break
            await update(w, sid, "agent_message_chunk", content={"type": "text", "text": part})
    await send(w, {"id": msg["id"], "result": {"stopReason": "cancelled" if cancelled.is_set() else "end_turn"}})

async def handle(r, w):
    line = await r.readline()
    if TOKEN:
        if line.decode().strip() != "AUTH " + TOKEN: w.close(); return
        line = await r.readline()
    perms, tasks, cancelled, sid = {}, set(), asyncio.Event(), None
    while line:
        m = json.loads(line)
        if "method" not in m:                      # response to our permission request
            perms[m["id"]].set_result(m["result"])
        elif m["method"] == "initialize":
            await send(w, {"id": m["id"], "result": {"protocolVersion": 1,
                "agentCapabilities": {"promptCapabilities": {}}, "agentInfo": {"name": "echo", "version": "1"}}})
        elif m["method"] == "session/new":
            sid = str(uuid.uuid4()); sessions.add(sid)
            await send(w, {"id": m["id"], "result": {"sessionId": sid}})
        elif m["method"] == "session/prompt":
            cancelled.clear()
            t = asyncio.create_task(prompt(w, m, perms, cancelled)); tasks.add(t); t.add_done_callback(tasks.discard)
        elif m["method"] == "session/cancel":
            cancelled.set()
            for f in perms.values():
                if not f.done(): f.set_result({"outcome": {"outcome": "cancelled"}})
        elif "id" in m:
            await send(w, {"id": m["id"], "error": {"code": -32601, "message": "Method not found"}})
        line = await r.readline()
    for t in tasks: t.cancel()
    w.close()

async def main():
    server = await asyncio.start_server(handle, "0.0.0.0", 7700, limit=16 * 1024 * 1024)
    async with server: await server.serve_forever()

asyncio.run(main())
```

## 8. Integration checklist

1. The agent accepts concurrent TCP connections and validates `AUTH <token>` when configured.
2. Every response `result` is a JSON object; every `error` has int `code` and string `message`.
3. `initialize` returns `agentCapabilities` as an object; advertise `loadSession`, `image`, `embeddedContext` only if supported.
4. `session/new` returns a string `sessionId`. Return `modes`/`configOptions` only with matching `set_mode`/`set_config_option` support.
5. `session/prompt` is always answered with a valid `stopReason`, including after `session/cancel`.
6. `session/update` payloads are well formed, with `toolCallId` on every tool update and `content` on every message chunk.
7. Permission requests have string option fields and the agent treats `cancelled` as a denial.
8. `POST /api/agents/{id}/test` returns `ok:true`, then a real session shows `idle` and completes a turn.

Related tests: `tests/test_more_agents_acp.py` contains a complete fake ACP peer (`Peer`) that exercises every path above.
Run only that file after changing the ACP adapter.
