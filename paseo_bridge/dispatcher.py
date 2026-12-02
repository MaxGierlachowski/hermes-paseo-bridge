"""From stored events to turns: filter, coalesce per session, rate-limit, inject, fall back.

Every event that passes the filter is stored as ``pending`` before the HTTP request is answered. A
worker thread groups pending events by target session, waits ``coalesce_seconds`` after the last one
(at most four windows after the first), and injects one message per group. Whatever cannot reach its
session goes to the configured fallback, and the reason is logged and stored with the event."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from . import messages, signature
from .config import FallbackSettings, Settings
from .store import FALLBACK, INJECTED, PENDING, SKIPPED, Store, StoredEvent
from .version import VERSION
from .wake_state import WakeState

log = logging.getLogger("hermes_paseo_bridge")

FALLBACK_TARGET = "fallback"
SESSION_PREFIX = "session:"
# An agent with no session key label, but a label naming a Hermes session id: the key is looked up
# when the batch is due (the gateway may not be live when the event arrives).
SESSION_ID_PREFIX = "session-id:"
RETRY_LATER_SECONDS = 10.0
# Paseo's own parent label (agents its create_agent tool starts for another agent).
PASEO_PARENT_LABEL = "paseo.parent-agent-id"
# Parent states in which the parent agent itself handles its descendants' events.
PARENT_BUSY = ("running", "initializing")

# inject(session_key, text) -> (True, "") accepted | (False, reason) refused | (None, reason) try again later
Injector = Callable[[str, str], "tuple[bool | None, str]"]
# inject_home(platform, text) -> like Injector; (False, "no home channel ...") when the profile has none
HomeInjector = Callable[[str, str], "tuple[bool | None, str]"]
# resolve_session(session_id) -> (True, session_key) | (False, reason) unknown | (None, reason) try again later
SessionResolver = Callable[[str], "tuple[bool | None, str]"]
# agent_info(agent_id) -> {"status": "running" | "idle" | "closed" ..., "labels": {...}} of another agent (a
# parent), or None when unknown
AgentInfo = Callable[[str], "dict | None"]
# place(labels, session_key, profile) -> (profile, session_key, note): which profile's session takes an
# agent's events (a one-shot chat that is over hands them to the session that started it). The same
# answer in every profile's bridge, so exactly one of them delivers.
Placer = Callable[[dict, str, str], "tuple[str, str, str]"]
# How far up an agent's ancestry the bridge looks for the labels it routes by.
MAX_ANCESTRY = 5

# Event types that never start a turn, whatever event_types says.
NEVER_DELIVERED = ("agent.turn_started",)


def _session_id_of_key(key: str) -> str:
    """The session id a gateway-local route key ends with (``agent:<ns>:local:dm:<id>``), else ""."""
    head, sep, tail = key.rpartition(":local:dm:")
    return tail if sep and head.startswith("agent:") else ""


def event_key(event: dict, delivery_id: str, index: int) -> str:
    """paseo-mcp event ids ("<epoch>:<seq>") are unique per paseo-mcp process; fall back to the delivery."""
    eid = event.get("id")
    return f"evt:{eid}" if eid else f"dlv:{delivery_id}:{index}"


@dataclass
class Batch:
    target: str
    event_ids: list[str] = field(default_factory=list)
    first_at: float = 0.0
    due_at: float = 0.0
    reason: str = ""
    agents: set[str] = field(default_factory=set)


class Fallback:
    """What happens to events that cannot reach the session that started their agent."""

    def __init__(self, settings: FallbackSettings, inject: Injector, render: Callable[[list[dict], str], str], *,
                 getenv: Callable[[str], str | None] = os.environ.get,
                 post: Callable[[str, bytes, dict, float], int] | None = None,
                 inject_home: HomeInjector | None = None):
        self.settings = settings
        self.inject = inject
        self.render = render
        self.getenv = getenv
        self.post = post or _http_post
        self.inject_home = inject_home

    def _log(self, items: list[StoredEvent], reason: str, mode: str = "log") -> "tuple[bool | None, str]":
        agents = sorted({i.agent_id for i in items})
        summaries = "; ".join(str(i.event.get("summary") or i.event.get("type")) for i in items[:5])
        log.warning("paseo-bridge fallback (%s): %d event(s) of agent(s) %s not injected: %s. %s",
                    mode, len(items), ", ".join(agents), reason, summaries)
        return True, "logged"

    def handle(self, items: list[StoredEvent], reason: str) -> "tuple[bool | None, str]":
        mode = self.settings.mode
        agents = sorted({i.agent_id for i in items})
        if mode == "log":
            return self._log(items, reason)
        if mode == "home":
            if self.inject_home is None:
                return self._log(items, f"{reason}; no home channel injector", "home")
            note = f"Summary for the home channel: these agents have no Hermes session to report to ({reason})."
            ok, why = self.inject_home(self.settings.platform, self.render([i.event for i in items], note))
            if ok:
                log.info("paseo-bridge fallback (home): %d event(s) of agent(s) %s sent to the home channel (%s): %s",
                         len(items), ", ".join(agents), why, reason)
                return True, f"sent to home channel {why}".strip()
            if ok is None:
                return None, why
            self._log(items, f"{reason}; home channel: {why}", "home")
            return True, f"logged (home channel: {why})"
        if mode == "session":
            note = f"These agents could not reach the session that started them ({reason})."
            ok, why = self.inject(self.settings.session_key, self.render([i.event for i in items], note))
            if ok:
                log.warning("paseo-bridge fallback (session): %d event(s) of agent(s) %s sent to %s: %s",
                            len(items), ", ".join(agents), self.settings.session_key, reason)
                return True, f"sent to fallback session {self.settings.session_key}"
            if ok is None:
                return None, why
            log.error("paseo-bridge fallback session %s refused too (%s); events of %s only logged: %s",
                      self.settings.session_key, why, ", ".join(agents), reason)
            return False, f"fallback session refused: {why}"
        return self._forward(items, reason)

    def _forward(self, items: list[StoredEvent], reason: str) -> "tuple[bool | None, str]":
        s = self.settings
        secret = self.getenv(s.secret_env) if s.secret_env else ""
        if s.secret_env and not secret:
            log.error("paseo-bridge fallback (forward): %s is not set; %d event(s) only logged: %s",
                      s.secret_env, len(items), reason)
            return False, f"forward secret {s.secret_env} not set"
        failures = []
        for item in items:
            e = item.event
            msg_id = f"bridge-{item.event_id}"
            body = json.dumps({
                "delivery_id": msg_id,
                "sent_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "source": "hermes-paseo-bridge",
                "version": VERSION,
                "type": e.get("type"),
                "summary": e.get("summary") or "",
                "event": e,
                "events": [e],
                "bridge": {"reason": reason},
            }, separators=(",", ":")).encode()
            headers = {"Content-Type": "application/json", "User-Agent": f"hermes-paseo-bridge/{VERSION}"}
            if secret:
                headers.update(signature.signing_headers(s.signature, secret, msg_id, body))
            status, error = 0, ""
            for attempt in range(s.attempts):
                try:
                    status = self.post(s.url, body, headers, s.timeout_seconds)
                    error = "" if 200 <= status < 300 else f"HTTP {status}"
                except Exception as exc:  # network error, timeout
                    status, error = 0, str(exc)
                if not error:
                    break
                time.sleep(min(2 ** attempt, 8))
            if error:
                failures.append(f"{item.event_id}: {error}")
        if failures:
            log.error("paseo-bridge fallback (forward) to %s failed for %d event(s): %s; reason was: %s",
                      s.url, len(failures), "; ".join(failures), reason)
            return False, "forward failed: " + "; ".join(failures)
        log.warning("paseo-bridge fallback (forward): %d event(s) of agent(s) %s forwarded to %s: %s",
                    len(items), ", ".join(sorted({i.agent_id for i in items})), s.url, reason)
        return True, f"forwarded to {s.url}"


def _http_post(url: str, body: bytes, headers: dict, timeout: float) -> int:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


class Dispatcher:
    def __init__(self, settings: Settings, store: Store, inject: Injector, *, own_profile: str = "",
                 clock: Callable[[], float] = time.time, fallback: Fallback | None = None,
                 inject_home: HomeInjector | None = None, resolve_session: SessionResolver | None = None,
                 agent_info: AgentInfo | None = None, wake_state: WakeState | None = None,
                 session_id_for: Callable[[str], str] | None = None, place: Placer | None = None,
                 peer_live: Callable[[str], bool] | None = None, root: bool = True):
        self.settings = settings
        self.store = store
        self.inject = inject
        self.own_profile = own_profile
        self.clock = clock
        self.resolve_session = resolve_session
        self.agent_info = agent_info
        self.wake_state = wake_state or WakeState(None, clock=clock)
        self.session_id_for = session_id_for or _session_id_of_key
        # Several profiles: ``place`` decides the profile, ``peer_live(profile)`` says whether that
        # profile's bridge runs; the root (default) profile's bridge reports the events nobody takes.
        self.place = place
        self.peer_live = peer_live
        self.root = root
        self.fallback = fallback or Fallback(settings.fallback, inject, self._render, inject_home=inject_home)
        self._batches: dict[str, Batch] = {}
        self._sent: dict[str, deque] = {}
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None
        self._stopping = False
        self._last_prune = 0.0

    # ------------------------------------------------------------------ classification

    def classify(self, event: dict) -> "tuple[str, str, str | None]":
        """(status, target, reason) for one event."""
        s = self.settings
        kind = event.get("type")
        if kind in NEVER_DELIVERED or kind not in s.event_types:
            return SKIPPED, "", f"type {kind} not selected"
        if kind == "agent.turn_ended" and (event.get("outcome") or "finished") not in s.turn_outcomes:
            return SKIPPED, "", f"outcome {event.get('outcome')} not selected"
        if kind == "agent.closed" and not s.closed_after_turn and self._closed_after_turn(event):
            # Closed after its turn had ended (a clean-up archiving it, an idle agent reaped): its end was
            # reported then.
            return SKIPPED, "", "closed after its turn ended; nothing new"
        labels = event.get("labels") or {}
        agent_id = str(event.get("agentId") or "")
        route = self.store.route(agent_id) if agent_id else None
        if route is not None:
            # A Hermes session steered this agent (paseo_send_message): it waits for the answer.
            key, profile = route
        else:
            parent = self._parent_of(event)
            if parent and self._lacks_routing(labels):
                # Started by another agent without our labels (e.g. through Paseo's own create_agent):
                # it belongs where its nearest labelled ancestor belongs.
                labels = self._with_ancestry(labels, parent)
            for name, value in s.filter_labels.items():
                if labels.get(name) != value:
                    return SKIPPED, "", f"label {name}={labels.get(name)!r} does not match {value!r}"
            if parent and s.descendants == "parent_idle" and kind != "agent.permission_requested":
                status = self._parent_state(parent, event)
                if status in PARENT_BUSY:
                    return SKIPPED, "", f"parent agent {parent} is {status}; it handles this agent"
            key = labels.get(s.session_key_label)
            profile = labels.get(s.profile_label)
        if self.place is not None and route is None:
            profile, key, _note = self.place(labels, key or "", profile or "")
        if profile and self.own_profile and profile != self.own_profile:
            if self.peer_live is None:
                return PENDING, FALLBACK_TARGET, f"agent belongs to Hermes profile {profile}, this is {self.own_profile}"
            if self.peer_live(profile):
                return SKIPPED, "", f"profile {profile} takes it (its bridge is active)"
            if self.root:
                return PENDING, FALLBACK_TARGET, (f"agent belongs to Hermes profile {profile}, which has no active "
                                                  f"hermes-paseo-bridge (install it: hermes -p {profile} plugins install ...)")
            return SKIPPED, "", f"profile {profile} has no active bridge; the default profile's bridge logs it"
        if not key and route is None:
            sid = next((str(labels[n]) for n in s.session_id_labels if labels.get(n)), "")
            if sid and self.resolve_session is not None:
                return PENDING, SESSION_ID_PREFIX + sid, None
        if not key:
            return PENDING, FALLBACK_TARGET, f"agent has no {s.session_key_label} label"
        return PENDING, SESSION_PREFIX + key, None

    def _closed_after_turn(self, event: dict) -> bool:
        """Was the agent between turns when it closed? The bridge's own history says so best (the last
        event it saw of the agent: a turn end, not a turn start or a permission request); without one,
        paseo-mcp's attention reason (finished / error). A reader acknowledging the result clears that
        reason, so the history comes first."""
        last = self.store.last_event_type(str(event.get("agentId") or ""))
        if last is not None:
            return last in ("agent.turn_ended", "agent.closed")
        return event.get("attentionReason") in ("finished", "error")

    def _parent_of(self, event: dict) -> str:
        return self._parent_in(event.get("labels") or {}) or str(event.get("parentAgentId") or "")

    def _parent_in(self, labels: dict) -> str:
        parent = labels.get(self.settings.parent_label) if self.settings.parent_label else None
        return str(parent or labels.get(PASEO_PARENT_LABEL) or "")

    def _info(self, agent_id: str) -> dict | None:
        if self.agent_info is None:
            return None
        try:
            info = self.agent_info(agent_id)
        except Exception:
            log.debug("paseo-bridge: looking up agent %s failed", agent_id, exc_info=True)
            return None
        return info if isinstance(info, dict) else None

    def _routing_labels(self) -> set[str]:
        s = self.settings
        return {*s.filter_labels, s.session_key_label, s.profile_label, *s.session_id_labels}

    def _lacks_routing(self, labels: dict) -> bool:
        s = self.settings
        if any(labels.get(k) != v for k, v in s.filter_labels.items()):
            return True
        return not labels.get(s.session_key_label) and not any(labels.get(n) for n in s.session_id_labels)

    def _with_ancestry(self, labels: dict, parent: str) -> dict:
        """``labels`` plus the routing labels it lacks, from the nearest ancestors that have them."""
        out = dict(labels)
        wanted = self._routing_labels()
        seen: set[str] = set()
        current = parent
        for _ in range(MAX_ANCESTRY):
            if not current or current in seen:
                break
            seen.add(current)
            info = self._info(current)
            if info is None:
                break
            theirs = info.get("labels") or {}
            for name in wanted:
                if theirs.get(name) and not out.get(name):
                    out[name] = str(theirs[name])
            if not self._lacks_routing(out):
                break
            current = self._parent_in(theirs)
        return out

    def _parent_state(self, parent: str, event: dict) -> str | None:
        """The parent's status: from the event (paseo-mcp adds ``parent``), else asked, else unknown."""
        given = event.get("parent")
        if isinstance(given, dict) and given.get("status"):
            if given.get("id") in (None, "", parent) or str(parent).startswith(str(given.get("id"))):
                return str(given["status"])
        info = self._info(parent)
        return str(info.get("status") or "") or None if info else None

    # ------------------------------------------------------------------ intake

    def submit(self, delivery_id: str, body: dict) -> dict:
        """Store a verified delivery and schedule its events. Safe to call again with the same delivery."""
        events = body.get("events")
        if not isinstance(events, list):
            events = [body["event"]] if isinstance(body.get("event"), dict) else []
        rows, reasons = [], {}
        for i, e in enumerate(events):
            if not isinstance(e, dict):
                continue
            status, target, reason = self.classify(e)
            eid = event_key(e, delivery_id, i)
            rows.append((eid, str(e.get("agentId") or ""), target or "-", e, status, reason))
            reasons[eid] = (status, target, reason, str(e.get("agentId") or ""))
        duplicate, fresh = self.store.accept(delivery_id, rows, now=self.clock())
        if duplicate:
            log.info("paseo-bridge: delivery %s already received, ignored", delivery_id)
            return {"duplicate": True, "queued": 0}
        queued = 0
        for eid in fresh:
            status, target, reason, agent = reasons[eid]
            if status == PENDING:
                self._enqueue(eid, target, reason or "", agent=agent)
                queued += 1
            else:
                log.debug("paseo-bridge: skipped %s: %s", eid, reason)
        skipped_dupes = len(rows) - len(fresh)
        if skipped_dupes:
            log.info("paseo-bridge: delivery %s carried %d event(s) already received", delivery_id, skipped_dupes)
        return {"duplicate": False, "queued": queued, "skipped": len(fresh) - queued, "already_seen": skipped_dupes}

    def restore(self) -> int:
        """Re-schedule events a previous process stored but never handled."""
        items = self.store.pending()
        for item in items:
            reason = ""
            if item.target == FALLBACK_TARGET:
                reason = self.classify(item.event)[2] or "stored for fallback"
            self._enqueue(item.event_id, item.target, reason, at=self.clock(), agent=item.agent_id)
        if items:
            log.info("paseo-bridge: restored %d pending event(s)", len(items))
        return len(items)

    def _enqueue(self, event_id: str, target: str, reason: str, at: float | None = None, agent: str = "") -> None:
        now = self.clock() if at is None else at
        window = self.settings.coalesce_seconds
        with self._cond:
            batch = self._batches.get(target)
            if batch is None:
                batch = self._batches[target] = Batch(target=target, first_at=now, reason=reason)
            if event_id not in batch.event_ids:
                batch.event_ids.append(event_id)
            if agent:
                batch.agents.add(agent)
            batch.due_at = max(batch.due_at, min(now + window, batch.first_at + 4 * window))
            self._cond.notify_all()

    # ------------------------------------------------------------------ delivery

    def _render(self, events: list[dict], note: str = "", target: str = "") -> str:
        return messages.render(events, preview_chars=self.settings.preview_chars,
                               instructions=self.settings.instructions, note=note, target=target,
                               label_prefix=self.settings.label_prefix)

    def _rate_wait(self, key: str, now: float) -> float:
        sent = self._sent.setdefault(key, deque())
        while sent and now - sent[0] >= 60:
            sent.popleft()
        if len(sent) < self.settings.max_turns_per_minute:
            return 0.0
        return 60 - (now - sent[0])

    def process_due(self) -> float:
        """Handle every batch that is due; return seconds until the next one (or 60)."""
        now = self.clock()
        with self._cond:
            due = [b for b in self._batches.values() if b.due_at <= now]
            for b in due:
                del self._batches[b.target]
        for batch in due:
            self._deliver(batch)
        if now - self._last_prune > 3600:
            self._last_prune = now
            try:
                self.store.prune(self.settings.retention_hours * 3600, now=now)
            except Exception:
                log.warning("paseo-bridge: pruning the store failed", exc_info=True)
        self._publish_state()
        with self._cond:
            nxt = min((b.due_at for b in self._batches.values()), default=now + 60)
        return min(max(0.0, nxt - self.clock()), self.wake_state.due())

    def _publish_state(self) -> None:
        """Tell boards which sessions still wait: every session batch not yet handed to Hermes."""
        with self._cond:
            batches = [(b.target, len(b.event_ids), b.first_at, sorted(b.agents)) for b in self._batches.values()
                       if b.target != FALLBACK_TARGET]
        waiting = set()
        for target, n, since, agents in batches:
            waiting.add(target)
            if target.startswith(SESSION_ID_PREFIX):
                key, sid = "", target[len(SESSION_ID_PREFIX):]
            else:
                key = target[len(SESSION_PREFIX):]
                sid = self._session_id(key)
            self.wake_state.set_pending(target, session_key=key, session_id=sid, pending=n, since=since, agents=agents)
        for target in self.wake_state.targets() - waiting:
            self.wake_state.done(target)
        self.wake_state.write()

    def _requeue(self, batch: Batch, at: float) -> None:
        with self._cond:
            existing = self._batches.get(batch.target)
            if existing:
                existing.event_ids[:0] = [e for e in batch.event_ids if e not in existing.event_ids]
                existing.agents |= batch.agents
                existing.due_at = min(existing.due_at, at)
            else:
                batch.due_at = at
                self._batches[batch.target] = batch
            self._cond.notify_all()

    def _deliver(self, batch: Batch) -> None:
        items = [i for i in (self.store.get(e) for e in batch.event_ids) if i is not None]
        items = [i for i in items if (self.store.status_of(i.event_id) or ("",))[0] == PENDING]
        if not items:
            return
        now = self.clock()
        ids = [i.event_id for i in items]
        if batch.target == FALLBACK_TARGET:
            self._to_fallback(batch, items, batch.reason or "no session to continue")
            return
        if batch.target.startswith(SESSION_ID_PREFIX):
            sid = self.store.resolve(batch.target[len(SESSION_ID_PREFIX):])
            found, key = self._resolve(sid)
            if found is None:
                log.info("paseo-bridge: cannot look up session %s yet (%s); %d event(s) stay pending", sid, key, len(ids))
                self._requeue(batch, now + RETRY_LATER_SECONDS)
                return
            if not found:
                self._to_fallback(batch, items, f"session id {sid}: {key}")
                return
        else:
            key = self.store.resolve(batch.target[len(SESSION_PREFIX):])
        wait = self._rate_wait(key, now)
        if wait > 0:
            log.info("paseo-bridge: session %s is over %d turns/min, %d event(s) wait %.0fs",
                     key, self.settings.max_turns_per_minute, len(ids), wait)
            self._requeue(batch, now + wait)
            return
        try:
            ok, why = self.inject(key, self._render([i.event for i in items], target=key))
        except Exception as exc:
            ok, why = False, f"inject raised {exc!r}"
        if ok:
            self._sent[key].append(now)
            self.store.mark(ids, INJECTED, f"session {key}", now=now)
            sid = batch.target[len(SESSION_ID_PREFIX):] if batch.target.startswith(SESSION_ID_PREFIX) else ""
            # One entry per session, whichever way its events came (session key or session id label).
            self.wake_state.injected(SESSION_PREFIX + key, session_key=key, session_id=self._session_id(key) or sid,
                                     agents=[i.agent_id for i in items])
            if batch.target != SESSION_PREFIX + key:
                self.wake_state.done(batch.target)
            log.info("paseo-bridge: %d event(s) of agent(s) %s injected into session %s",
                     len(ids), ", ".join(sorted({i.agent_id for i in items})), key)
            return
        if ok is None:
            log.info("paseo-bridge: no Hermes host to inject into yet (%s); %d event(s) stay pending", why, len(ids))
            self._requeue(batch, now + RETRY_LATER_SECONDS)
            return
        self._to_fallback(batch, items, f"session {key}: {why}")

    def _to_fallback(self, batch: Batch, items: list[StoredEvent], reason: str) -> None:
        now = self.clock()
        if self.settings.fallback.mode == "session":
            wait = self._rate_wait(FALLBACK_TARGET, now)
            if wait > 0:
                self._requeue(batch, now + wait)
                return
        try:
            ok, detail = self.fallback.handle(items, reason)
        except Exception as exc:
            ok, detail = False, f"fallback raised {exc!r}"
        if ok is None:
            self._requeue(batch, now + RETRY_LATER_SECONDS)
            return
        if ok and self.settings.fallback.mode == "session":
            self._sent.setdefault(FALLBACK_TARGET, deque()).append(now)
        self.store.mark([i.event_id for i in items], FALLBACK, f"{reason} -> {detail}", now=now)
        self.wake_state.done(batch.target)

    def _resolve(self, session_id: str) -> "tuple[bool | None, str]":
        try:
            return self.resolve_session(session_id) if self.resolve_session else (False, "no session lookup")
        except Exception as exc:
            return False, f"session lookup raised {exc!r}"

    def _session_id(self, key: str) -> str:
        try:
            return self.session_id_for(key) or ""
        except Exception:
            return ""

    # ------------------------------------------------------------------ worker

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stopping = False
        self._thread = threading.Thread(target=self._run, name="paseo-bridge-dispatch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
        if self._thread:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while True:
            try:
                wait = self.process_due()
            except Exception:
                log.exception("paseo-bridge: dispatch loop error")
                wait = 5.0
            with self._cond:
                if self._stopping:
                    return
                self._cond.wait(timeout=max(0.05, min(wait, 60.0)))
                if self._stopping:
                    return

    def pending_targets(self) -> dict[str, int]:
        with self._cond:
            return {t: len(b.event_ids) for t, b in self._batches.items()}
