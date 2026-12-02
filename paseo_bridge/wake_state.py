"""Which Hermes sessions still wait for a wake: a small JSON file next to the store, for boards.

A chat whose agent just finished is not idle yet: its events wait in the coalescing window (or for a
live host), and once injected, the follow-up turn still has to start. A board that only looks at
running agents and running turns shows such a chat as waiting for the user for those seconds. This
file closes the gap. It is rewritten (atomically, mode 0600) whenever the pending set changes and at
least every ``HEARTBEAT_SECONDS``, so a reader can tell a live bridge from a stale file.

Shape (``version`` 1)::

    {"version": 1, "source": "hermes-paseo-bridge", "plugin_version": "...", "profile": "default",
     "pid": 123, "updated_at": 1764670000.0, "heartbeat_seconds": 30,
     "sessions": [{"session_key": "agent:main:local:dm:local-…" | "", "session_id": "local-…",
                   "pending": 2, "since": 1764669990.0, "injected_at": null | 1764669995.0,
                   "agents": ["<agent id>", …]}]}

``pending`` counts events stored for the session and not yet handed to Hermes; ``injected_at`` is
the time the last batch was accepted by Hermes (kept for ``hold_seconds``). Readers treat the session
as busy while ``pending > 0``, or while ``injected_at`` is newer than the session's last activity;
they ignore the file once ``updated_at`` is older than a few heartbeats (bridge or gateway gone).
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .version import VERSION

log = logging.getLogger("hermes_paseo_bridge")

HEARTBEAT_SECONDS = 30.0
SCHEMA_VERSION = 1


class WakeState:
    def __init__(self, path: Path | str | None, *, profile: str = "", hold_seconds: float = 600.0,
                 clock: Callable[[], float] = time.time, active: Callable[[], bool] = lambda: True):
        self.path = Path(path) if path else None
        # Only the process that hosts sessions (the gateway, a TUI host) owns the file: every other Hermes
        # process that loads the plugin (a CLI chat, `hermes plugins ...`) leaves it alone.
        self.active = active
        self._wrote = False
        self.profile = profile
        self.hold_seconds = hold_seconds
        self.clock = clock
        self._lock = threading.Lock()
        # target -> {"session_key", "session_id", "pending", "since", "injected_at", "agents"}
        self._entries: dict[str, dict] = {}
        self._last_write = 0.0
        self._dirty = True

    def set_pending(self, target: str, *, session_key: str, session_id: str, pending: int, since: float,
                    agents: list[str]) -> None:
        with self._lock:
            e = self._entries.setdefault(target, {"injected_at": None})
            new = {"session_key": session_key, "session_id": session_id, "pending": pending,
                   "since": since if pending else None, "agents": sorted(set(agents))}
            if any(e.get(k) != v for k, v in new.items()):
                e.update(new)
                self._dirty = True

    def injected(self, target: str, *, session_key: str, session_id: str, agents: list[str]) -> None:
        with self._lock:
            e = self._entries.setdefault(target, {})
            e.update({"session_key": session_key, "session_id": session_id, "pending": 0, "since": None,
                      "injected_at": self.clock(), "agents": sorted(set(agents))})
            self._dirty = True

    def targets(self) -> set[str]:
        with self._lock:
            return set(self._entries)

    def done(self, target: str) -> None:
        """No more events wait for this target (fallback, skipped): keep only a recent injection."""
        with self._lock:
            e = self._entries.get(target)
            if e is None:
                return
            if e.get("injected_at"):
                if e.get("pending"):
                    e.update({"pending": 0, "since": None})
                    self._dirty = True
            else:
                del self._entries[target]
                self._dirty = True

    def snapshot(self) -> dict:
        now = self.clock()
        with self._lock:
            for target in [t for t, e in self._entries.items()
                           if not e.get("pending") and (not e.get("injected_at") or now - e["injected_at"] > self.hold_seconds)]:
                del self._entries[target]
            sessions = [{"session_key": e.get("session_key") or "", "session_id": e.get("session_id") or "",
                         "pending": int(e.get("pending") or 0), "since": e.get("since"),
                         "injected_at": e.get("injected_at"), "agents": list(e.get("agents") or [])}
                        for e in self._entries.values()]
        return {"version": SCHEMA_VERSION, "source": "hermes-paseo-bridge", "plugin_version": VERSION,
                "profile": self.profile, "pid": os.getpid(), "updated_at": now,
                "heartbeat_seconds": HEARTBEAT_SECONDS, "sessions": sessions}

    def due(self) -> float:
        """Seconds until the next write is due (0: now)."""
        if self.path is None:
            return HEARTBEAT_SECONDS
        if self._dirty:
            return 0.0
        return max(0.0, self._last_write + HEARTBEAT_SECONDS - self.clock())

    def write(self, force: bool = False) -> bool:
        if self.path is None or (not force and self.due() > 0):
            return False
        try:
            if not self.active():
                return False
        except Exception:
            return False
        data = self.snapshot()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".wake-state.", dir=str(self.path.parent))
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(data, f, separators=(",", ":"))
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
        except OSError:
            log.warning("paseo-bridge: writing %s failed", self.path, exc_info=True)
            return False
        with self._lock:
            self._dirty = False
        self._last_write = self.clock()
        self._wrote = True
        return True

    def clear(self) -> None:
        """On unload: an empty file says nothing waits here any more (a stale one would expire anyway).
        Only by the process that wrote it."""
        with self._lock:
            self._entries.clear()
            self._dirty = True
        if self._wrote:
            self.write(force=True)

