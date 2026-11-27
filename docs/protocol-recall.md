# Semantic Recall (vector memory) protocol

Optional vector-retrieval layer (`server/recall/`) shared by **Agents** (workspace memory in `<cwd>/memory/*.md`) and **Chat** (assistant memory in `data/chat/memory/<aid>.json`).

Vector indexes are derived caches stored as on-demand SQLite files; the original Markdown files and JSON entries remain the source of truth. No index or SQLite connection stays resident in memory.

## Config: `data/config/recall.toml`

```toml
[api]
url = ""                     # OpenAI-compatible base URL; POST {url}/embeddings
api_key = ""                 # optional Bearer token; GET masks as has_api_key
model = "qwen3-vl-embedding"
dimensions = 512             # sent as `dimensions` when > 0; 0 omits the parameter
timeout = 8                  # seconds; on timeout or error the turn proceeds without recall
batch = 16                   # max texts per embedding request

[retrieval]
top_k = 5
min_score = 0.45             # cosine similarity threshold; hits below are dropped
max_chars = 3000             # character budget for the injected <recalled_memory> block
min_query_chars = 4          # skip trivially short queries
dedupe_session = true        # do not re-inject chunks already recalled in the same session

[chunk]
size = 600                   # target characters per Markdown chunk
overlap = 80                 # overlap characters (< size); applies on next rebuild
```

## Module switches & overrides

Recall is effective only when every applicable layer is enabled:
- **Agents**: `agents.toml [recall] enabled = true`, `agent.memory_mode == "workspace"`, and `agent.recall = true`.
- **Chat**: `chat.toml [recall] enabled = true`, effective `memory` on, and `assistant.recall = true`.

Both `agents.toml [recall]` and `chat.toml [recall]` accept optional `top_k`, `min_score`, and `max_chars` overrides (omitted / `null` inherits from `recall.toml`).

## Index location & sync

- **Agents**: `<cwd>/memory/.recall.db` (hidden from memory listings; `<cwd>/memory/.gitignore` is created with `.recall.db*` if missing). Excludes `MEMORY.md` (already injected in the system prompt) and dot-files.
- **Chat**: `data/chat/memory/<aid>.recall.db` (deleted when the assistant is deleted). When recall is effective and an assistant has more than 30 memory entries, the Memory system prompt omits the full entry list and relies on per-turn recall; at <= 30 entries all entries remain in the system prompt and per-turn recall is skipped.
- Incremental sync diffs by `(mtime_ns, size)` and chunk `sha1(text)`, embedding only new or changed text. Changing `api.model` or `api.dimensions` wipes cached vectors on the next sync.

## Injection & item shape

Triggered at each runtime's turn dispatch choke point (covering UI, external API, wake, automation, workflow, channels, group chat, and bridge). Slash commands (`/...`) are skipped.

Model-facing user text is prefixed with:
```xml
<recalled_memory note="Automatically retrieved from your memory; may be outdated. Verify before relying on it.">
[topics/deploy.md § Reverse proxy] (0.71) The user uses caddy, not nginx...
</recalled_memory>

<original user text>
```

The persisted/emitted `user` item keeps the original `text` and attaches an optional `recall` field:
```jsonc
{
  "recall": {
    "hits": [{"ref": "topics/deploy.md", "title": "Reverse proxy", "score": 0.71, "text": "..."}],
    "ms": 42
  }
}
```

Any embedding API error or timeout is swallowed and the turn proceeds normally without a `recall` field.

## REST

All endpoints require cookie auth.

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/recall/config` | | `{api: {url, has_api_key, model, dimensions, timeout, batch}, retrieval, chunk}` |
| PATCH | `/api/recall/config` | partial `{api, retrieval, chunk}` (omitted `api_key` keeps stored key; `""` clears it) | same as GET; emits `recall_changed` |
| POST | `/api/recall/test` | `{}` | `{ok, dim, ms, error?}` (embeds `"ping"` with current config) |
| GET | `/api/agents/{aid}/recall` | | `{enabled, global_enabled, effective, db, chunks, files, model, dim, updated_at}` |
| POST | `/api/agents/{aid}/recall/rebuild` | `{}` | `{ok, chunks, files, model, dim, updated_at}` (`400` if not workspace memory, `502` on API error) |
| POST | `/api/agents/{aid}/recall/search` | `{query, k?}` | `{hits: [{ref, title, score, text}], ms}` (`422` bad query/k, `502` on API error) |
| GET | `/api/chat/assistants/{aid}/recall` | | `{enabled, global_enabled, effective, db, chunks, files, model, dim, updated_at}` |
| POST | `/api/chat/assistants/{aid}/recall/rebuild` | `{}` | `{ok, chunks, files, model, dim, updated_at}` (`502` on API error) |
| POST | `/api/chat/assistants/{aid}/recall/search` | `{query, k?}` | `{hits: [{ref, title, score, text}], ms}` (`422` bad query/k, `502` on API error) |
