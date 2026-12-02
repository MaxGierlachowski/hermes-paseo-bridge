"""Hermes wiring: the pre_tool_call hook that labels new agents, the receiver that takes their events,
and the injector that turns them into a turn of the session that started the agent."""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from .config import Settings, SettingsError, load_settings, with_env
from .dispatcher import Dispatcher
from .labels import SessionRef, bridge_labels, tool_matches
from .poller import McpHttpClient, Poller
from .receiver import Receiver
from .store import Store
from .version import VERSION
from .wake_state import WakeState

log = logging.getLogger("hermes_paseo_bridge")

PLUGIN_NAME = "hermes-paseo-bridge"
BIND_RETRY_SECONDS = 15.0
LOOP_CALL_TIMEOUT = 10.0
PARENT_CACHE_SECONDS = 5.0
LOCAL_ROUTE = ":local:dm:"


def _session_env(name: str) -> str:
    try:
        from gateway.session_context import get_session_env
        return get_session_env(name, "") or ""
    except Exception:
        return os.environ.get(name, "")


def current_session(profile: str, session_id: str = "") -> SessionRef:
    """The session the running tool call belongs to, read from Hermes' per-turn context.

    ``get_session_env`` is Hermes' public reader of the task-local session context (the same ContextVar
    ``bound_session_key()`` reads; the hook runs in a copy of the tool call's context). Its
    ``HERMES_SESSION_KEY`` is exactly the key ``inject_message(session_key=...)`` routes by: the gateway
    route (``agent:<profile>:<platform>:...``) for messaging chats and gateway-local Desktop/TUI/web UI
    sessions, the durable key for a standalone TUI host."""
    return SessionRef(
        session_key=_session_env("HERMES_SESSION_KEY"),
        profile=profile,
        session_id=session_id or _session_env("HERMES_SESSION_ID"),
        platform=_session_env("HERMES_SESSION_PLATFORM") or _session_env("HERMES_SESSION_SOURCE"),
        chat_id=_session_env("HERMES_SESSION_CHAT_ID"),
        thread_id=_session_env("HERMES_SESSION_THREAD_ID"),
    )


class Bridge:
    def __init__(self, ctx: Any, settings: Settings, store: Store, wake_state: WakeState | None = None):
        self.ctx = ctx
        self.settings = settings
        self.store = store
        self.profile = getattr(ctx, "profile_name", "") or ""
        self.wake_state = wake_state or WakeState(None, profile=self.profile)
        self.dispatcher = Dispatcher(settings, store, self.inject, own_profile=self.profile,
                                     inject_home=self.inject_home, resolve_session=self.resolve_session,
                                     agent_info=self.agent_info, wake_state=self.wake_state,
                                     session_id_for=self.session_id_for)
        self._lookup_client: McpHttpClient | None = None
        self._lookup_lock = threading.Lock()
        self._agent_cache: dict[str, tuple[float, dict | None]] = {}
        self.restored = 0
        self.receiver = Receiver(settings, self.dispatcher, self.secret, self.status_counts)
        self.poller: Poller | None = None
        self._stop = threading.Event()
        self._listener_thread: threading.Thread | None = None
        self.listener_state = "not started"
        self.labelled = 0
        self.steered = 0

    # ------------------------------------------------------------------ host access

    def _manager(self) -> Any:
        return getattr(self.ctx, "_manager", None)

    def host_ready(self) -> bool:
        """Is a gateway or TUI host live to take injected turns? If this Hermes does not expose the
        flags, assume yes and let inject_message decide (a refusal then goes to the fallback)."""
        m = self._manager()
        flags = ("has_gateway_message_injector", "has_tui_message_injector")
        if m is None or not any(hasattr(m, f) for f in flags):
            return True
        return any(bool(getattr(m, f, False)) for f in flags)

    def hosts_sessions(self) -> bool:
        """Does this process host sessions (a live gateway or TUI host)? Unlike host_ready, an unknown
        Hermes counts as no: a CLI process must not take over the wake-state file."""
        m = self._manager()
        flags = ("has_gateway_message_injector", "has_tui_message_injector")
        return m is not None and any(bool(getattr(m, f, False)) for f in flags)

    def _gateway_runner(self) -> Any:
        host = getattr(self._manager(), "_gateway_message_injector", None)
        return host[0] if host else None

    def home_channels(self) -> list[dict]:
        """Home channels of the live gateway's platforms (``/sethome``, ``platforms.<p>.home_channel``,
        ``<PLATFORM>_HOME_CHANNEL``), as origin mappings for ``inject_message(origin=...)``."""
        out: list[dict] = []
        try:
            platforms = getattr(getattr(self._gateway_runner(), "config", None), "platforms", None) or {}
            for platform, pconf in platforms.items():
                home = getattr(pconf, "home_channel", None)
                if home is None or not getattr(pconf, "enabled", True):
                    continue
                name = getattr(platform, "value", platform)
                origin = {"platform": str(name), "chat_id": str(home.chat_id)}
                if getattr(home, "thread_id", None):
                    origin["thread_id"] = str(home.thread_id)
                out.append(origin)
        except Exception:
            log.debug("paseo-bridge: reading home channels failed", exc_info=True)
        return out

    def inject_home(self, platform: str, text: str) -> "tuple[bool | None, str]":
        if not self.host_ready():
            return None, "no live Hermes gateway"
        homes = [h for h in self.home_channels() if not platform or h["platform"] == platform]
        if not homes:
            return False, "no home channel configured" + (f" for {platform}" if platform else "")
        origin = homes[0]
        where = f"{origin['platform']}/{origin['chat_id']}"
        if self.ctx.inject_message(text, role="user", origin=origin):
            return True, where
        return False, f"inject_message refused {where}"

    def _session_known(self, key: str) -> bool | None:
        """Best effort: is a gateway route key in the gateway's session store? None = cannot tell.

        Only for ``agent:...`` route keys; other keys belong to a TUI host and are left to inject_message."""
        if not key.startswith("agent:"):
            return None
        try:
            host = getattr(self._manager(), "_gateway_message_injector", None)
            store = getattr(host[0], "session_store", None) if host else None
            if store is None:
                return None
            return store.lookup_by_session_key(key) is not None
        except Exception:
            return None

    # ------------------------------------------------------------------ gateway-local sessions

    def _authority(self, runner: Any) -> Any:
        """The gateway's session authority for this plugin's profile home (Hermes internals, guarded)."""
        from gateway.session_authorities import active_authority, authority_for_home
        home = getattr(self._manager(), "home_path", None)
        return authority_for_home(runner, home) if home is not None else active_authority(runner)

    def _on_gateway_loop(self, fn: Any) -> Any:
        """Run ``fn(runner)`` on the gateway's event loop and wait for it (None without a gateway)."""
        runner = self._gateway_runner()
        loop = getattr(runner, "_gateway_loop", None)
        if runner is None or loop is None or loop.is_closed():
            return None
        try:
            if asyncio.get_running_loop() is loop:
                return fn(runner)
        except RuntimeError:
            pass
        done: concurrent.futures.Future = concurrent.futures.Future()

        def call() -> None:
            try:
                done.set_result(fn(runner))
            except BaseException as exc:  # handed back to the caller's thread
                done.set_exception(exc)

        loop.call_soon_threadsafe(call)
        return done.result(timeout=LOOP_CALL_TIMEOUT)

    def resolve_session(self, session_id: str) -> "tuple[bool | None, str]":
        """The gateway route key of a Hermes session id (an agent labelled only with origin_ref or
        hermes_session_id). Gateway-local ids (``local-…``) are found in the session authority even
        when the gateway let the conversation go; other ids in the gateway's session store."""
        if not self.host_ready():
            return None, "no live Hermes gateway"
        if self._gateway_runner() is None:
            return False, "no gateway to look up session ids (TUI host only)"

        def lookup(runner: Any) -> str:
            authority = self._authority(runner)
            if authority is not None:
                live = authority.sessions.get(session_id)
                if live is not None and getattr(live, "route", None):
                    return str(live.route)
                retired = getattr(authority, "retired_routes", {}).get(session_id)
                if retired:
                    return str(retired)
            entry = runner.session_store.lookup_by_session_id(session_id)
            if entry is not None and entry.session_key:
                return str(entry.session_key)
            if authority is not None and session_id.startswith("local-"):
                from gateway.session_local_recovery import owned_receipt
                return str(owned_receipt(authority, session_id)[2])
            return ""

        try:
            key = self._on_gateway_loop(lookup)
        except Exception as exc:
            log.debug("paseo-bridge: looking up session %s failed", session_id, exc_info=True)
            return False, f"not a session of this Hermes profile ({type(exc).__name__})"
        if key is None:
            return None, "no live Hermes gateway"
        if not key:
            return False, "not a session of this Hermes profile"
        return True, key

    def session_id_for(self, key: str) -> str:
        if LOCAL_ROUTE in key:
            return key.rpartition(LOCAL_ROUTE)[2]
        runner = self._gateway_runner()
        try:
            return str(runner.session_store.peek_session_id(key) or "") if runner is not None else ""
        except Exception:
            return ""

    def _restore_local(self, key: str) -> None:
        """A gateway-local conversation nobody viewed for a while is retired (or, after a gateway
        restart, not loaded); Hermes refuses injections into it. Bring it back the way Hermes does for
        a read or a wake, so the queued turn pins it. Hermes internals: any failure leaves it to
        inject_message (which then refuses, and the events go to the fallback)."""
        if not self.settings.restore_sessions or LOCAL_ROUTE not in key or self._gateway_runner() is None:
            return
        session_id = key.rpartition(LOCAL_ROUTE)[2]

        def restore(runner: Any) -> bool:
            authority = self._authority(runner)
            if authority is None or session_id in authority.sessions:
                return False
            from gateway.session_retirement import restore_retired, touch_restored
            restore_retired(authority, session_id)
            if session_id not in authority.sessions:
                from gateway.session_local_recovery import restore_local_session
                restore_local_session(authority, session_id)
                touch_restored(authority, session_id)
            return session_id in authority.sessions

        try:
            if self._on_gateway_loop(restore):
                self.restored += 1
                log.info("paseo-bridge: brought session %s back to take the agent update", key)
        except Exception as exc:
            log.info("paseo-bridge: could not bring session %s back (%s)", key, exc)

    # ------------------------------------------------------------------ parent agents

    def agent_info(self, agent_id: str) -> dict | None:
        """Status and labels of another agent (a parent), asked from paseo-mcp's HTTP endpoint (the
        long-poll one), cached a few seconds. None when there is no endpoint or it cannot tell; a
        deleted agent counts as closed."""
        if not self.settings.paseo_mcp_url or not self.poll_token():
            return None
        now = time.time()
        hit = self._agent_cache.get(agent_id)
        if hit and now - hit[0] < PARENT_CACHE_SECONDS:
            return hit[1]
        with self._lookup_lock:
            if self._lookup_client is None:
                self._lookup_client = McpHttpClient(self.settings.paseo_mcp_url, self.poll_token())
            try:
                agent = self._lookup_client.call_tool("paseo_get_agent", {"agent_id": agent_id}, timeout=10)
                info = ({"status": str(agent.get("status") or "") or None, "labels": dict(agent.get("labels") or {})}
                        if isinstance(agent, dict) else None)
            except Exception as exc:
                self._lookup_client.session_id = None
                info = {"status": "closed", "labels": {}} if "not found" in str(exc).lower() else None
        self._agent_cache[agent_id] = (now, info)
        return info

    def inject(self, key: str, text: str) -> "tuple[bool | None, str]":
        if not self.host_ready():
            return None, "no live Hermes gateway or TUI host"
        if self._session_known(key) is False:
            return False, "no such session in the gateway's session store"
        self._restore_local(key)
        ok = self.ctx.inject_message(text, role="user", session_key=key)
        if ok:
            return True, ""
        return False, "inject_message refused it (gateway.log names the reason; check allow_gateway_injection)"

    def secret(self) -> str:
        return os.environ.get(self.settings.secret_env, "") if self.settings.secret_env else ""

    # ------------------------------------------------------------------ hooks

    def on_pre_tool_call(self, tool_name: str = "", args: Any = None, task_id: str = "", **kwargs: Any) -> Any:
        name = str(tool_name or "")
        if self.settings.steer_tools and tool_matches(name, self.settings.steer_tools):
            self._record_steer(name, args, str(kwargs.get("session_id") or ""))
            return None
        if not tool_matches(name, self.settings.tools):
            return None
        session = current_session(self.profile, str(kwargs.get("session_id") or ""))
        labels = bridge_labels((args or {}).get("labels") if isinstance(args, dict) else None, session, self.settings)
        if labels is None:
            log.info("paseo-bridge: %s called outside a session; agent gets no session label", tool_name)
            return None
        self.labelled += 1
        log.info("paseo-bridge: labelled new agent for session %s (%s)", session.session_key, tool_name)
        return {"action": "modify", "args": {"labels": labels}}

    def _record_steer(self, tool_name: str, args: Any, session_id: str) -> None:
        """paseo_send_message takes no labels: remember that this session now waits for the agent."""
        agent_id = str((args or {}).get("agent_id") or "") if isinstance(args, dict) else ""
        session = current_session(self.profile, session_id)
        if not agent_id or not session.session_key:
            return
        self.store.set_route(agent_id, session.session_key, self.profile)
        self.steered += 1
        log.info("paseo-bridge: events of agent %s now go to session %s (%s)", agent_id, session.session_key, tool_name)

    def on_post_compaction(self, session_id: str = "", old_session_id: str = "", **kwargs: Any) -> None:
        if old_session_id and session_id and old_session_id != session_id:
            self.store.add_alias(old_session_id, session_id)

    # ------------------------------------------------------------------ listener

    def _intake_ready(self) -> bool:
        return self.settings.listener != "auto" or self.host_ready()

    def poll_token(self) -> str:
        env = self.settings.paseo_mcp_token_env
        return os.environ.get(env, "") if env else ""

    def start(self) -> None:
        self.dispatcher.restore()
        self.dispatcher.start()
        if self.settings.listener == "never":
            self.listener_state = "off (listener: never)"
            return
        if self.settings.paseo_mcp_url:
            if not self.poll_token():
                log.error("paseo-bridge: paseo_mcp_url is set but %s is empty; not polling",
                          self.settings.paseo_mcp_token_env)
            else:
                client = McpHttpClient(self.settings.paseo_mcp_url, self.poll_token())
                self.poller = Poller(client, self.store, self.dispatcher.submit,
                                     timeout_seconds=self.settings.poll_timeout_seconds,
                                     # turn_started never starts a turn, but tells a close mid-turn from
                                     # a clean-up after the turn (Dispatcher._closed_after_turn)
                                     types=tuple(dict.fromkeys((*self.settings.event_types, "agent.turn_started"))),
                                     ready=self._intake_ready)
                self.poller.start()
        if not self.secret() and self.poller is not None:
            self.listener_state = f"off ({self.settings.secret_env} not set; long-poll only)"
            return
        self._listener_thread = threading.Thread(target=self._listen, name="paseo-bridge-listen", daemon=True)
        self._listener_thread.start()

    def _listen(self) -> None:
        warned_wait = warned_bind = False
        while not self._stop.is_set():
            if self.settings.listener == "auto" and not self.host_ready():
                if not warned_wait:
                    self.listener_state = "waiting for the gateway"
                    warned_wait = True
                self._stop.wait(1.0)
                continue
            if not self.secret():
                self.listener_state = f"off: {self.settings.secret_env} is not set"
                log.error("paseo-bridge: %s is not set; not listening for Paseo events", self.settings.secret_env)
                return
            try:
                self.receiver.start()
                host, port = self.receiver.address
                self.listener_state = f"listening on http://{host}:{port}{self.settings.path}"
                return
            except OSError as exc:
                self.listener_state = f"cannot bind {self.settings.listen_host}:{self.settings.listen_port}: {exc}"
                if not warned_bind:
                    log.warning("paseo-bridge: %s; retrying every %.0fs", self.listener_state, BIND_RETRY_SECONDS)
                    warned_bind = True
                self._stop.wait(BIND_RETRY_SECONDS)

    def stop(self) -> None:
        self._stop.set()
        if self.poller is not None:
            self.poller.stop()
        self.receiver.stop()
        self.dispatcher.stop()
        self.wake_state.clear()
        self.store.close()

    # ------------------------------------------------------------------ status

    def status_counts(self) -> dict:
        c = self.store.counts()
        return {"events": c["events"], "deliveries": c["deliveries"], "waiting": self.dispatcher.pending_targets()}

    def status_text(self, raw_args: str = "", **kwargs: Any) -> str:
        c = self.store.counts()
        p = self.poller
        poll = f"{p.state} ({p.polled} events, {p.gaps} gaps)" if p else "off"
        lines = [
            f"hermes-paseo-bridge {VERSION} (profile {self.profile or '?'})",
            f"Listener: {self.listener_state}",
            f"Long-poll: {poll}",
            f"Injection host: {'ready' if self.host_ready() else 'none'}",
            f"Agents labelled since start: {self.labelled}; steered: {self.steered}; sessions brought back: {self.restored}",
            f"Deliveries kept: {c['deliveries']}; events: "
            + (", ".join(f"{k} {v}" for k, v in sorted(c["events"].items())) or "none"),
            f"Fallback mode: {self.settings.fallback.mode}",
        ]
        waiting = self.dispatcher.pending_targets()
        if waiting:
            lines.append("Waiting: " + ", ".join(f"{t} ({n})" for t, n in waiting.items()))
        for f in c["recent_fallbacks"]:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(f["at"] or 0))
            lines.append(f"Fallback {when} agent {f['agent_id']}: {f['reason']}")
        return "\n".join(lines)


def _data_dir() -> Path:
    try:
        from plugins.plugin_storage import plugin_data_dir
        return plugin_data_dir(PLUGIN_NAME)
    except Exception:
        home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
        path = home / "plugin-data" / PLUGIN_NAME
        path.mkdir(parents=True, exist_ok=True)
        return path


def register(ctx: Any) -> None:
    try:
        settings = load_settings(with_env(lambda key, default: ctx.get_config(key, default=default)))
    except SettingsError as exc:
        log.error("paseo-bridge: invalid settings (%s); plugin stays inactive", exc)
        return
    data = _data_dir()
    wake_path = (data / settings.wake_state_file) if settings.wake_state_file else None
    wake = WakeState(wake_path, profile=getattr(ctx, "profile_name", "") or "")
    bridge = Bridge(ctx, settings, Store(data / "bridge.db"), wake)
    wake.active = bridge.hosts_sessions
    ctx.register_hook("pre_tool_call", bridge.on_pre_tool_call)
    ctx.register_hook("post_compaction", bridge.on_post_compaction)
    ctx.register_command("paseo-bridge", bridge.status_text, description="Status of the Paseo event bridge")
    bridge.start()
    ctx.on_unload(bridge.stop)
