# Changelog

## 0.2.3

- **Fixed:** archiving agents whose result the session had already read still woke the session ("the agent was closed"): reading an agent clears paseo-mcp's attention reason, which 0.2.1 relied on. Whether an agent was between turns when it closed now comes from the bridge's own history first: the long-poll also asks for `agent.turn_started` (stored, never delivered), and a close whose last known event is a turn end is skipped. Without history the attention reason decides, as before. A close during a turn or while a permission waits still wakes the session.

## 0.2.2

- **Fixed:** every Hermes process that loads the plugin wrote `wake-state.json`, not only the gateway: a CLI command (`hermes plugins enable`, a terminal `hermes chat -q` run) replaced the gateway's file with its own empty one and, on exit, emptied it. Only a process that hosts sessions (a live gateway or TUI host) writes or clears the file now (seen in the live probe of 0.2.1).

## 0.2.1

- **Fixed:** closing an agent whose turn had already ended (a clean-up job archiving finished agents, Paseo reaping an idle one) woke its session with "the agent was closed", long after its result was handled. `agent.closed` with `attentionReason` `finished`/`error` is now skipped; a close during a turn or while a permission waits still wakes the session. Setting `closed_after_turn` (default `false`) restores the old behaviour.

## 0.2.0

Every end of a session's helpers wakes that session, and boards can tell the wake is on its way. Tested against Hermes v0.23.4.

- **Routing by session id.** An agent without `hermes_session_key` but with `hermes_session_id` or `origin_ref` naming a Hermes session id (e.g. started before the plugin was installed) reaches that session. The gateway looks the id up when the batch is due: session authority (live and let-go local chats), session store, local session receipts. Unknown ids and free-text references go to the fallback. Setting `session_id_labels`.
- **Descendants.** An agent with `parent_agent` (paseo-mcp 0.7) or Paseo's `paseo.parent-agent-id` wakes the session only when it is blocked (permission) or its parent no longer runs; while the parent runs, the parent orchestrates it. The parent's status comes from the event (`parent`), else from `paseo_get_agent` on the long-poll endpoint, else counts as not running. An agent without routing labels (started through Paseo's own `create_agent`: only `paseo.parent-agent-id`) takes them from its nearest labelled ancestor (up to 5 levels, `paseo_get_agent`). Settings `parent_label`, `descendants` (`parent_idle` | `always`).
- **Quiet local chats wake up.** Hermes v0.23.4 refuses injections into a gateway-local conversation it let go (no viewer for 300 s, or not loaded after a gateway restart). The plugin brings it back on the gateway loop before injecting. Setting `restore_sessions`.
- **`wake-state.json`** in the plugin's data dir: sessions whose agent update waits (`pending`) or was just injected (`injected_at`, kept 10 minutes), rewritten on change and every 30 s, emptied on unload. For boards that keep a chat in Doing until its follow-up turn runs. Setting `wake_state_file`.
- `/paseo-bridge` counts sessions brought back.
- e2e: upstream Hermes v0.23.4 by default; an agent labelled only with `origin_ref` reaches its session.

## 0.1.0

First release. Tested against Hermes v0.23.3 (`e2e/run-s5.sh`).

- Long-poll intake: `paseo_mcp_url` + a read token; `paseo_wait_for_events` with a cursor saved in the store, so events that happen while Hermes is down arrive after a restart.
- Steering: a `paseo_send_message` call routes that agent's next events to the calling session.
- Defaults: `agent.closed` and the `limit` outcome start a turn; `agent.turn_started` never does.
- Fallback `home` (default): a summary into the profile's home channel, else the log.
- `HERMES_PASEO_BRIDGE_<KEY>` environment variables override settings; `listen_host` must be loopback.
- The session key is read with Hermes' public `gateway.session_context.get_session_env`.
- `scripts/release-tarball.sh` (reproducible tarball + sha256), `pyproject.toml` (uv, pytest, ruff), `e2e/run-s5.sh`.

- `pre_tool_call` hook adds `hermes_session_key`, `hermes_profile`, `hermes_session_id`, `hermes_platform` (plus `origin_ref`, `hermes_chat_id`, `hermes_thread_id` when empty) to every `paseo_create_agent` call, also when the model calls it through Hermes' deferred `tool_call`.
- Local receiver for paseo-mcp webhooks (Standard Webhooks or paseo signature), `/healthz`.
- `agent.turn_ended` and `agent.permission_requested` become a turn of the session that started the agent (`ctx.inject_message(session_key=…)`), for messaging threads and gateway-local Desktop/TUI/CLI sessions.
- SQLite store: deduplication by delivery and event id, pending events survive restarts, compaction aliases.
- Coalescing per session, per-session rate limit, fallback `log` / `forward` / `session` with stored reasons.
- `/paseo-bridge` status command.
