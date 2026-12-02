# Overview

How the plugin is put together, for contributors and reviewers. User documentation is in [README.md](README.md).

## Layout

| Path | What it does |
|---|---|
| `plugin.yaml` | Manifest: name, hooks, `config_schema` for the settings form. |
| `__init__.py` | Entry point Hermes imports; re-exports `register`. |
| `paseo_bridge/plugin.py` | The only module that touches Hermes: reads settings (config.yaml + `HERMES_PASEO_BRIDGE_*`), registers the hooks and `/paseo-bridge`, reads the session from Hermes' per-turn context, records steering routes, injects turns (session key or home channel), starts the intake once a host is live. |
| `paseo_bridge/labels.py` | Which tool calls get labels, and the merged `labels` argument. |
| `paseo_bridge/receiver.py` | `ThreadingHTTPServer` on loopback: verifies the signature over the raw body, hands the delivery to the dispatcher, `/healthz`. |
| `paseo_bridge/poller.py` | Long-poll intake: a minimal MCP Streamable HTTP client (JSON or SSE answers) calling `paseo_wait_for_events`; the cursor is saved after the events are stored. |
| `paseo_bridge/signature.py` | Standard Webhooks and paseo-mcp's own scheme, verify and sign. |
| `paseo_bridge/store.py` | SQLite (WAL): deliveries, events with status and reason, compaction aliases, steering routes, the poll cursor, pruning. |
| `paseo_bridge/dispatcher.py` | Filter → store → coalesce per session → rate limit → inject → fallback. Worker thread. |
| `paseo_bridge/wake_state.py` | `wake-state.json`: sessions waiting for a wake (pending or just injected), for boards. |
| `paseo_bridge/messages.py` | The text of an injected turn. |
| `paseo_bridge/config.py` | Settings with defaults and validation; the receiver port per profile. |
| `paseo_bridge/discovery.py` | paseo-mcp's local discovery file: URL and read token, loopback only. |
| `paseo_bridge/profiles.py` | The profiles on the machine: homes, session state from `state.db` (read-only), bridge heartbeats, one-shot handoffs (`hermes -p X chat -q` in a `terminal` call). |
| `tests/` | `unittest`-style, run with `uv run pytest`; `fake_paseo_mcp.py` plays paseo-mcp's HTTP endpoint. No Hermes needed. |
| `e2e/` | `run-s5.sh`: real Hermes v0.23.4 in Docker with a mock LLM, a fake paseo MCP server and a gateway WebSocket client. |
| `scripts/release-tarball.sh` | Reproducible `dist/hermes-paseo-bridge-<version>.tar.gz` + `.sha256`. |
| `docs/` | GitHub Page. |

## Flow of one event

1. **Start.** The model calls `mcp__<server>__paseo_create_agent` (directly or through Hermes' deferred `tool_call`, which Hermes unwraps before hooks run). `pre_tool_call` returns `{"action": "modify", "args": {"labels": …}}`; Hermes shallow-merges it, so only `labels` changes. A `paseo_send_message` call is not changed; the plugin stores `agent_id → session key` instead.
2. **Event.** paseo-mcp sends a signed delivery `{delivery_id, type, summary, event, events: [...]}`, or the poller gets `{events, next_cursor, gap}` from `paseo_wait_for_events`.
3. **Receive.** Webhook: signature and timestamp (±300 s) are checked; a `webhook.test` is acknowledged and dropped. Poll: one batch becomes one delivery `poll:<first id>..<last id>`.
4. **Classify.** Per event: `agent.turn_started`, another type or outcome → `skipped`. A steering route wins; otherwise the label filter applies. A descendant (`parent_agent`) whose parent still runs → `skipped` (unless it asks for a permission). The session key label is the target (`session:<key>`); without one, a `hermes_session_id`/`origin_ref` label → `session-id:<id>`, resolved when due. Nothing to go by → pending for the fallback. With several profiles, `Bridge.place` first decides which profile takes the event (own session, the parent of an ended one-shot chat, the profile that has a bare session id); another profile with an active bridge → `skipped`, one without → the default profile's bridge logs it.
5. **Store.** Delivery id and events are written in one transaction before the HTTP answer. A known delivery id → HTTP 200 `duplicate`; a known event id inside a new delivery is ignored.
6. **Coalesce.** Pending events wait per target `coalesce_seconds` after the newest one, at most four windows after the first.
7. **Rate limit.** At most `max_turns_per_minute` turns per session; the rest waits and is merged.
8. **Inject.** No live host → stays pending, retried every 10 s. A `session-id:` target is looked up in the gateway first (unknown → fallback). A route key (`agent:…`) the gateway's session store does not know → fallback. A gateway-local session the gateway let go is brought back on the gateway loop. Then `ctx.inject_message(text, session_key=key)`; `False` → fallback.
9. **Mark.** `injected` or `fallback` with the reason; `/paseo-bridge` shows the last fallbacks. `wake-state.json` follows every step (pending per session, then `injected_at`).

## Hermes surfaces used

| Surface | Why |
|---|---|
| `ctx.register_hook("pre_tool_call")` | Add labels; `modify` is documented to merge into the tool arguments. |
| `ctx.register_hook("post_compaction")` | Follow a session id that compaction replaced. |
| `ctx.inject_message(session_key=…)` | Start or queue the turn; needs `allow_gateway_injection`. |
| `ctx.get_config`, `ctx.register_command`, `ctx.on_unload`, `ctx.profile_name` | Settings, status, cleanup, profile check. |
| `gateway.session_context.get_session_env` (public API) | The calling session's route key and ids. |
| `plugins.plugin_storage.plugin_data_dir` | Where `bridge.db` lives. |
| `gateway.session_authorities`, `gateway.session_retirement.restore_retired`, `gateway.session_local_recovery` (`restore_local_session`, `owned_receipt`), `session_store.lookup_by_session_id` / `peek_session_id` (guarded, on the gateway loop) | Find a session by id, and bring back a local chat the gateway let go, which `inject_message` would refuse. On any failure the event goes to the fallback with the reason. |
| `ctx._manager` (read only, guarded) | Whether a gateway or TUI host is live, and the gateway's session store for the unknown-key check. If these internals change, the plugin degrades instead of breaking: it treats the host as live (a refused injection goes to the fallback), and unknown keys are left to Hermes. |

## Design choices

- **Own receiver instead of a Hermes webhook route.** A route starts its own agent run; injection is what continues the original session. A loopback port keeps paseo-mcp's signed deliveries, retries and filters.
- **Push or poll, both on loopback.** Webhooks are retried by the sender, and the store makes them idempotent, but paseo-mcp pauses an endpoint after five failures in a row. The poller talks to paseo-mcp's HTTP endpoint directly (not `ctx.call_mcp`, which would need `mcp_allowlist` and Hermes' MCP client for a call held open for minutes) and keeps its own cursor, so a long Hermes outage loses nothing paseo-mcp still holds.
- **Threads, not `ctx.spawn_task`.** Intake and dispatch run in daemon threads with blocking stdlib I/O; they stop on unload. `spawn_task` would need the gateway's running loop at `register()` time.
- **Labels in a hook instead of in paseo-mcp.** Hermes sends no session id to MCP servers (no `_meta`, one stdio process for all sessions), so only Hermes knows which session calls.
- **Store before answering.** A 202 means the event is on disk; a crash after that loses nothing.
