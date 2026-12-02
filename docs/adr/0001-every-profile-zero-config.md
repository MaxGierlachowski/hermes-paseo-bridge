# ADR 0001: Every Hermes profile, no setup

- Status: accepted (0.3.0)
- Date: 2026-12-02

## Context

The bridge used to run in one profile and needed four manual steps: a paseo-mcp token in Paseo's
managed settings file, the token in `.env`, `paseo_mcp_url` and `allow_gateway_injection` in
`config.yaml`, and a gateway restart. Agents started by sessions of other profiles (bot profiles like
`work` or `research`, usually run as `hermes -p <name> chat -q …` from a `terminal` call of a main
chat, or as crons) ended up in the fallback log.

Two questions:

1. How does a profile without a gateway of its own get its agent updates?
2. How does an install work with nothing but `hermes plugins install`?

## What Hermes v0.23.4 does (checked in its code)

- **One gateway per host serves every profile** (`gateway.multiplex_profiles`, default `true`;
  `gateway/host_topology.py`). `hermes -p <name> gateway install|start` refuses for a served profile
  unless forced; `gateway.standalone` is a temporary compatibility shim. The one gateway runs every
  profile's crons (one ticker, a lock per profile home) and its messaging adapters.
- **Plugins load once per served profile** in that process, each with its own plugin manager, home
  and module copy (`hermes_cli/plugins.py`, `gateway/run_adapters.py`). `inject_message` carries the
  manager's home; the gateway only admits keys of that profile (`gateway/run_plugin_injection.py`).
- **`hermes -p <name> chat -q` is a gateway session**, not a local agent (`hermes_cli/gateway_chat.py`):
  the client connects to the gateway and creates a session with `source=oneshot`, stored in the
  profile's `state.db` with `ended_at` once the client closes. Cron runs are local sessions too. Both can
  be brought back from their receipt and take another turn.
- The client passes no `HERMES_*` variables to the gateway (`agent/session_client_env.py`), so a
  one-shot chat does not know the session that ran it.
- **`allow_gateway_injection`** is read only from `plugins.entries.<id>` in the profile's
  `config.yaml`. It is not one of the manifest `capabilities` Hermes asks consent for on install, and
  no install/enable flag sets it.
- `hermes plugins enable` (and `install --enable`) hot-loads the plugin into the running gateway.

## Options for question 1

| Option | Verdict |
|---|---|
| A gateway per profile (launchd) | Rejected. Hermes refuses it for served profiles and would run their crons and adapters twice. |
| One profile delivers for the others | Rejected. A plugin may only inject into sessions of its own profile; the default profile's bridge cannot start turns in `work`. |
| One-shot chats report to their parent: inherited variable, or the nearest awake ancestor | Adopted, together with the next row. Hermes does not pass variables through, so the parent's bridge notes the `terminal` call. |
| **The bridge in every profile, inside the one gateway** | **Adopted.** It is what Hermes already runs. |

## Decision

- **Enable the bridge in each profile.** Each instance has its own store, long-poll cursor,
  `wake-state.json` and webhook port (8645 for `default`, a stable port in 8646–8745 otherwise). It
  captures its home at load time, because its threads run in the gateway's root scope.
- **Every instance decides the same way who takes an event.** The inputs are the agent's labels, the
  profiles' `state.db` (read-only: does the session exist, is it over) and the other profiles' bridge
  heartbeats (`wake-state.json`).
  - A session's own profile takes its agents.
  - An agent of a one-shot chat or cron run that is over goes to the session that ran that chat, if it
    still runs. Otherwise it goes to the ended session, which the gateway brings back.
  - An agent known only by session id goes to the profile that has the id.
  - A profile without an active bridge is logged once, by the default profile's bridge.
  - Every other instance skips the event.
- **Linking one-shot chats.** A `pre_tool_call` on `terminal` parses `hermes [-p X] chat -q …`. It
  notes the profile, the time, a hash of the prompt and the calling session in `handoffs.json`, which
  lives in the default profile's plugin data with mode 600 and keeps entries for 24 h. When the
  one-shot chat starts an agent, its profile's bridge matches the note: same prompt first, else the
  only chat started in a 3-minute window. It then adds `hermes_parent_session_key`, `_id` and
  `_profile` to the agent.
- **No setup.**
  - paseo-mcp 0.8 writes `~/.paseo/paseo-mcp.local.json`, mode 600. It holds the loopback URL and a
    generated read token, and keeps a loopback listener on.
  - The bridge reads the file when it has no URL and token of its own. It reads it again on 401 or a
    failed call, so rotation takes care of itself.
  - Long-poll is the default intake, and `log` is the default fallback.
- **Permission.** `allow_gateway_injection` stays a deliberate step: one documented line per profile,
  `hermes -p <name> config set plugins.entries.hermes-paseo-bridge.allow_gateway_injection true`.
  - The bridge warns at load if the permission is missing. `/paseo-bridge` shows the exact command.
  - A Hermes patch (a manifest permission with consent on install) would remove that line. It is noted
    as an upstream proposal, not done here.

## Consequences

- An install is two commands per profile, with no restart.
- Nothing about one-shot chats needs the model's cooperation.
- Every profile polls paseo-mcp: n long-polls instead of one. They are cheap, local and idle most of
  the time.
- Linking a one-shot chat to its parent is a heuristic: the `terminal` call plus the prompt. Chats
  started by scripts or crons have no parent. Their agents wake the chat itself, which the gateway
  brings back.
- Steering an agent across profiles is remembered only by the steering profile.

## Upstream proposal (not implemented)

Let a plugin declare `gateway.inject_messages` as a capability in `plugin.yaml`. That would put it under
Hermes' existing consent flow (`hermes plugins install|enable` asks once, and
`hermes plugins capabilities` shows it), with `allow_gateway_injection` as its legacy mirror, like
`allow_platform_actions` and `gateway.platform_actions` today.
