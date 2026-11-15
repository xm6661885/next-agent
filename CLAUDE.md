# next-agent: maintainer notes

Web console with Chat, Claude Agents, More Agents, Workflow, Automations, speech to text and image generation, plus a built-in MCP server. See README.md for usage and `docs/architecture.md` for the module map.

## Read first
- `docs/protocol.md` (core + Claude agents), `protocol-more-agents.md`, `protocol-channels.md`, `protocol-groupchat.md`, `protocol-chat.md`, `protocol-workflow.md`, `protocol-automations.md`, `protocol-apps.md` and `builtin-mcp.md` are the contracts between `server/` and `web/`. Change both sides together and update the doc.
- Modules never import each other's internals. Cross-module work goes through `core.bridge` (`server/bridge.py`); Workflow cards and collab tools never start their own CLI.
- `docs/sdk-notes.md` has the SDK facts. Section 9 was verified against the real CLI and wins over the earlier sections.
- `docs/backend-spec.md` is the original backend design. The code is the source of truth now.

## Layout
- `server/runtime.py`: `SessionRuntime` (one per session) and `RuntimeManager` (concurrency gate, idle reaper, global feed). Each runtime has one worker task that owns the `ClaudeSDKClient`. All client calls must happen inside that task (SDK issue #576). Other code sends commands through `runtime.submit(...)`.
- `server/items.py`: converts SDK messages into transcript items and item/patch/delta events. `server/history.py` builds items from transcripts on disk (`get_session_messages`). Changes to one usually need the matching change in the other.
- `server/permissions.py`: `can_use_tool` creates a pending request and waits on a future with no timeout. It handles AskUserQuestion answers and ExitPlanMode.
- `server/options.py`: Agent + session overrides become `ClaudeAgentOptions`. It always sets `extra_args["replay-user-messages"]` (steering confirmation needs it) and `allow-dangerously-skip-permissions` (so a session can switch to bypassPermissions later).
- `server/extensions.py`: `ExtensionBus`, the hook point for future webhooks, notifications and agent groups. Events: `session_state`, `turn_result`, `permission_request`, `agent_changed`.
- `server/messaging/`: shared bot kinds (`ChannelKind`, Telegram, Feishu) and `render.py`, used by Channels and GroupChat. Feishu imports `lark-oapi` lazily (~135 MB RSS) and runs all its WebSocket clients in one thread.
- `core.prompts`: system prompt providers consulted by `server/options.py` and Chat; Channels and GroupChat add theirs there.
- `server/more_agents/`, `server/channels/`, `server/groupchat/`, `server/chat/`, `server/workflow/`, `server/builtin/`, `server/automations/`, `server/asr/`, `server/imagegen/`: one package per module, each with `mount(app, core)`. Each owns a `data/config/*.toml` file except Built-in MCP, which uses `agents.toml`.
- `web/src/modules/<module>/`: each module's pages and its own copy of the chat UI (`chat/`, with `conn.ts` resuming by `seq`). Never import chat components across modules. Shared primitives live in `web/src/components` and `web/src/lib`. Styles live in `web/src/styles/` and use the CSS variables in `base.css`.
- Tab roots are listed in `isTabRoot` (`web/src/lib/router.ts`); the route wrapper adds `with-tabbar`, so pages must not add it again.

## Rules
- After a backend change, run `uv run pytest -q`, then restart the service.
- After a frontend change, run `cd web && npm run build`. Bump `CACHE` in `web/public/sw.js` when the shell itself changes.
- The UI must not use emoji. Icons are inline SVG in `web/src/components/icons.tsx`. Accent pink is `#fbc7d1`, the background is warm ivory, and dark mode follows `prefers-color-scheme`.
- Closing a WebSocket must never interrupt or stop a runtime. Only an explicit `interrupt`, the idle reaper or shutdown can do that.
- Tests mock the SDK; `scripts/e2e.py` is the only test that calls the real model.
- Treat `data/` as user data: central `config/` (including the password hash) and per-module `core/`, `agents/`, `builtin/`, `channels/`, `groupchat/`, `chat/`, `workflow/`, `more_agents/`, `automations/`, `asr/`, `imagegen/` folders for generated data.
- An empty model means the CLI default.
