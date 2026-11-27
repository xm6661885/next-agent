# next-agent architecture

One FastAPI process (`server/`) and one Preact PWA (`web/`). The app is made of independent modules, shown as the
bottom tabs **Chat · Agents · Automations · Workflow · More**. Modules do not import each other's internals; the only shared code
is the core (auth, paths, TOML store helpers, global event feed) and a few narrow bridges listed below.

| Module | Backend | Frontend | Config file | Data |
|---|---|---|---|---|
| core | `server/app.py`, `core.py`, `auth.py`, `paths.py`, `tomlstore.py`, `bridge.py` | `web/src/lib`, `web/src/components` | `data/config/core.toml` | `data/core/secret.key` |
| Agents | `server/agents/` (`kinds/claude`, `antigravity`, `codex`, `acp`) | `web/src/modules/agents` | `data/config/agents.toml` | `data/agents/` (`sessions.json`, `items/`, `profiles/`, `uploads/`, `cache/`) |
| Built-in MCP | `server/builtin/` | settings pages + tool cards in the agent chat | `data/config/agents.toml` (`builtin_mcp`) | none |
| Chat | `server/chat/` | `web/src/modules/chat` | `data/config/chat.toml` | `data/chat/` (sessions/messages/uploads; `assistants/<aid>/files/`; `memory/<aid>.json`) |
| Workflow | `server/workflow/` (core/extra/user cards, HTTP triggers) | `web/src/modules/workflow` | `data/config/workflow.toml` | `data/workflow/` (`app.db` incl. per-workflow trigger tokens, `plugins/`, `workspace/`) |
| Channels | `server/channels/` (Telegram bots -> one Claude agent or Chat assistant session each) | Settings > Channels, agent settings | `data/config/channels.toml` | `data/channels/` (`state.json`, `tmp/`) |
| Messaging (shared) | `server/messaging/` (bot kinds `ChannelKind`/`Incoming`, Telegram, `render.py`) used by Channels and GroupChat | | | |
| GroupChat | `server/groupchat/` (config, store, `room.py` scheduler + IM bots, service, routes) | `web/src/modules/groupchat` (More tab) | `data/config/groupchat.toml` | `data/groupchat/<gid>/` (`messages.jsonl`, `state.json`, `uploads/`), `tmp/` |
| Automations | `server/automations/` | `web/src/modules/automations` | `data/config/automations.toml` | `data/automations/` |
| Speech to text | `server/asr/` | More tab | `data/config/asr.toml` | `data/asr/` |
| Image generation | `server/imagegen/` | More tab | `data/config/imagegen.toml` | `data/imagegen/` |
| Semantic recall | `server/recall/` (`core.recall`) | `web/src/modules/recall` (Settings) + `RecallBlock.tsx` per chat copy | `data/config/recall.toml` | `<cwd>/memory/.recall.db`, `data/chat/memory/<aid>.recall.db` |
| Settings / More | `/api/settings/*` in `server/app.py` | `web/src/modules/settings`, `web/src/modules/more` | all of the above | |

## Shared Claude CLI
Agents and Workflow share one Claude Code CLI setup (`[server]` in core.toml: cli path, concurrency, API base URL/key).
Workflow never starts a CLI itself: its agent cards create normal Agents sessions through `server/bridge.py`
(`AgentBridge`), so the concurrency gate, idle reaper and chat UI are the Agents ones.
Workflow scans shipped `plugins_core/` and `plugins_extra/` cards plus `data/workflow/plugins/` user cards.
The `extra.notify` card invokes the local notification CLI without a shell. Public HTTP triggers authenticate
with per-workflow tokens stored in `app.db`'s `triggers` table; their management uses normal Workflow auth.

## Bridges (the only cross-module calls)
- `server/bridge.py` `AgentBridge`: run a turn on any agent session (temporary or named: `claude`, `antigravity`, `codex`, `acp`, `acp_stdio`) and
  wait for the result. Used by Workflow cards, Channels, GroupChat, Automations wakes, and built-in collaboration tools.
- `core.prompts` (`server/core.py`): system prompt providers `fn(module, agent/assistant id, session) -> str`,
  appended by `server/agents/kinds/claude/options.py` (Claude), `AdapterRuntime` (ACP/Antigravity/Codex), and `ChatManager.resolve` (Chat). Channels and GroupChat register one each,
  so neither Agents nor Chat imports them.
- `core.emit` (`server/core.py`, served by `/ws/events` in `app.py`): the global feed. Every module emits `session_state` events tagged with `module`.
- `GET /api/running`: combines the synchronous `running()` providers exposed by `core.modules` (Agents, etc.) and sorts their session rows by `updated_at` descending. See `docs/protocol.md` for the row contract.

## Frontend rule
Each module owns a full copy of the chat UI it needs (`modules/*/chat/`). Copies may diverge; never import a chat
component from another module. Shared primitives (buttons, sheets, icons, avatars, markdown renderer is NOT shared)
live in `web/src/components`.

## Contracts
- `docs/protocol.md`: core + unified Agents REST/WS, config layout, settings API.
- `docs/protocol-acp-agent.md`, `docs/protocol-channels.md`, `docs/protocol-groupchat.md`, `docs/protocol-chat.md`, `docs/protocol-recall.md`, `docs/protocol-workflow.md`, `docs/protocol-automations.md`, `docs/protocol-apps.md`, `docs/builtin-mcp.md`.

## AgentBridge (`server/bridge.py`, `core.bridge`)
Runs work on Agents-module sessions for other modules through the unified `AgentManager` (`server/agents/manager.py`).
```python
async def run_agent(agent_id, prompt, *, session_id=None, title='', origin='workflow', parent=None,
                    cwd=None, overrides=None, extra=None, uploads=None, on_session=None) -> dict
def start_agent(...same args...) -> str         # session id; does not wait
async def wait_agent(session_id) -> dict        # wait for the current/next turn result
def create_agent(agent_id, title, origin, cwd=None) -> str
async def send(module, session_id, prompt)      # module 'agents' | 'chat'; like typing in the chat
async def stop(module, session_id)              # interrupt
def view(module, session_id) -> dict            # Session
def items(module, session_id) -> list           # transcript items
# For message channels & GroupChat: upload(sid, name, path), deliver(sid, text, uploads, prefix),
# control(sid, set_model|set_effort|compact|interrupt, value), permission_reply(...), runtime(sid),
# entities() -> {agent, assistant: [{id, name, description, avatar, avatar_url}]},
# live(module, sid), live_items(module, sid), waiting(module, sid).
# Chat assistants: create_chat, chat_runtime, upload_chat, deliver_chat, control_chat, chat_options, run_chat.
```
All 5 agent kinds live under `server/agents/kinds/`: `claude`, `antigravity` (ACP stdio using `agy`, `--process-per-session` default on), `codex`, `acp`, and `acp_stdio`.
Option and model caches live under `data/agents/cache/`.

`text` is `ResultMessage.result` when non-empty, else the top-level `text` items produced in that turn joined by
blank lines. `is_error` is true on a failed result, a CLI connection failure or a disconnect.

## More tab apps
Speech to text keeps recording metadata and audio under `data/asr/recordings/<id>/`; its `routes.py`, `jobs.py`,
`store.py` and `transcribe.py` separate HTTP contracts, resumable processing, locked metadata and upstream/audio work.
Image generation keeps job JSON, references/masks and outputs under `data/imagegen/jobs/<id>/`; `routes.py`,
`jobs.py` and `client.py` separate validation, the two-job concurrency gate and OpenAI-compatible requests.
Both register TOML files in the raw editor, honor HTTP proxy environment variables and invalidate the global feed
with `asr_changed` / `imagegen_changed`. ASR resumes interrupted/stale work; image jobs interrupted by a restart
become errors for explicit retry. Full client contracts are in `docs/protocol-apps.md`.

## Automations workers
`server/automations/` retains AutoTask's SQLite v5 schema in `data/automations/autotask.db`, with logs, scripts and task
Python environment alongside it. Its scheduler runs in a core-managed thread; every run goes through a detached
`server.automations.cli` worker in a transient system scope, launched with passwordless
`sudo -n systemd-run --scope --collect --quiet --unit autotask-<task>-<run> --uid=<current uid> --gid=<current gid>`.
The worker runs as the launching user; `/usr/bin/env` explicitly restores its full environment after sudo filtering.
Workers persist PID/results themselves and survive backend shutdown and service restart because their
`/system.slice/autotask-<task>-<run>.scope` cgroups are separate from `next-agent.service`. No user bus is needed.
Scope launch failures warn and fall back to detached Popen without the restart-survival guarantee; stop still sends
SIGTERM to the same-UID script process group. A DB poller emits `automations_changed` on the global feed for CLI and
worker changes. Configuration is registered in the raw editor; migration/cutover is handled by
`scripts/migrate/automations.py`, never at service start.
