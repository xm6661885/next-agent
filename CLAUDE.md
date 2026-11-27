# next-agent: maintainer notes

Web console with Chat, Agents (Claude, Antigravity, Codex, ACP TCP, ACP stdio), Workflow, Automations, speech to text and image generation, plus a built-in MCP server. See README.md for usage and `docs/architecture.md` for the module map.

## Read first
- `docs/protocol.md` (core + unified agents), `protocol-acp-agent.md`, `protocol-channels.md`, `protocol-groupchat.md`, `protocol-chat.md`, `protocol-recall.md`, `protocol-workflow.md`, `protocol-automations.md`, `protocol-apps.md` and `builtin-mcp.md` are the contracts between `server/` and `web/`. Change both sides together and update the doc.
- Modules never import each other's internals. Cross-module work goes through `core.bridge` (`server/bridge.py`); Workflow cards and collab tools never start their own CLI.
- `docs/sdk-notes.md` has the Claude SDK facts. Section 9 was verified against the real CLI and wins over the earlier sections.
- `docs/backend-spec.md` is the original backend design. The code is the source of truth now.

## Layout
- `server/agents/`: unified agents package supporting 5 peer kinds under `server/agents/kinds/`: `claude`, `antigravity` (Antigravity CLI `agy` over ACP stdio, `--process-per-session` on by default), `codex`, `acp`, and `acp_stdio`.
  - `server/agents/config.py`: discriminated `Agent` union (`ClaudeAgent | AntigravityAgent | AcpAgent | AcpStdioAgent | CodexAgent`), `TempAgent`, `effective()`.
  - `server/agents/store.py`: unified `AgentStore` (`data/agents/sessions.json`, `items/<sid>.jsonl`, `uploads/`, `profiles/`, `cache/`).
  - `server/agents/manager.py` & `routes.py`: `AgentManager` and unified `/api/agents/*`, `/api/sessions/*`, `/ws/sessions/{sid}` endpoints.
  - `server/agents/kinds/claude/`: `SessionRuntime` (one worker task owning `ClaudeSDKClient` — SDK issue #576; callers use `runtime.submit(...)`), `items.py`, `history.py`, `permissions.py` (no timeout on `can_use_tool`), `options.py` (`replay-user-messages`, `allow-dangerously-skip-permissions`), `transcript.py`, `pricing.py`, `artifacts.py`, `titles.py`, `btw.py`, `ws.py`.
  - `server/agents/kinds/adapter_runtime.py`, `adapter_kind.py`, `adapter_items.py`: shared runtime/adapter base for non-Claude kinds (`antigravity`, `acp`, `acp_stdio`, `codex`).
  - `server/agents/kinds/acp/`: ACP JSON-RPC client, prompt encoder, item mapper, and `AcpAdapter`/`AcpKind`/`AcpStdioKind`.
  - `server/agents/kinds/antigravity/`: `AntigravityKind` subclassing `AcpStdioKind` (defaults `command = "agy"`, `process_per_session = True`).
  - `server/agents/kinds/codex/`: Codex app-server subprocess adapter.
- `server/extensions.py`: `ExtensionBus`, the hook point for webhooks, notifications and agent groups. Events: `session_state`, `turn_result`, `permission_request`, `agent_changed`.
- `server/messaging/`: shared bot kinds (`ChannelKind`, Telegram) and `render.py`, used by Channels and GroupChat.
- `core.prompts`: system prompt providers consulted by Claude `options.py`, adapter runtimes, and Chat; Channels and GroupChat add theirs there.
- `server/channels/`, `server/groupchat/`, `server/chat/`, `server/recall/`, `server/workflow/`, `server/builtin/`, `server/automations/`, `server/asr/`, `server/imagegen/`: one package per module, each with `mount(app, core)`. Each owns a `data/config/*.toml` file except Built-in MCP, which uses `agents.toml`.
- `web/src/modules/<module>/`: each module's pages and its own copy of the chat UI (`chat/` and `adapter-chat/` inside `agents/`, with `conn.ts` resuming by `seq`). Never import chat components across modules. Shared primitives live in `web/src/components` and `web/src/lib`. Styles live in `web/src/styles/` and use the CSS variables in `base.css`.
- Tab roots are listed in `isTabRoot` (`web/src/lib/router.ts`); the route wrapper adds `with-tabbar`, so pages must not add it again.

## Rules
- After a backend change, run `uv run pytest -q`, then restart the service.
- After a frontend change, run `cd web && npm run build`. Bump `CACHE` in `web/public/sw.js` when the shell itself changes.
- The UI must not use emoji. Icons are inline SVG in `web/src/components/icons.tsx`. Accent pink is `#fbc7d1`, the background is warm ivory, and dark mode follows `prefers-color-scheme`.
- Closing a WebSocket must never interrupt or stop a runtime. Only an explicit `interrupt`, the idle reaper or shutdown can do that.
- Tests mock the SDK; `scripts/e2e.py` is the only test that calls the real model.
- Treat `data/` as user data: central `config/` (including the password hash) and per-module `core/`, `agents/`, `builtin/`, `channels/`, `groupchat/`, `chat/`, `workflow/`, `automations/`, `asr/`, `imagegen/` folders for generated data.
- An empty model means the CLI default.
