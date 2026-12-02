"""Session-id routing (origin_ref / hermes_session_id), the parent rule for descendants, the wake-state
file for boards, and the gateway-local session lookup and restore."""
import asyncio
import json
import os
import stat
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

import helpers
from helpers import Clock, FakeInjector, delivery, event

from paseo_bridge import plugin
from paseo_bridge.dispatcher import Dispatcher
from paseo_bridge.store import FALLBACK, INJECTED, PENDING, SKIPPED, Store
from paseo_bridge.wake_state import HEARTBEAT_SECONDS, WakeState

LOCAL_ID = "local-" + "a" * 64
LOCAL_KEY = f"agent:main:local:dm:{LOCAL_ID}"


def only(labels):
    return {"origin": "hermes", **labels}


class Base(unittest.TestCase):
    def make(self, resolve=None, parent=None, path=None, **kw):
        self.clock = Clock()
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.inject = FakeInjector()
        self.s = helpers.settings(**kw)
        self.wake = WakeState(path, profile="default", clock=self.clock)
        self.resolved = []

        def resolver(sid):
            self.resolved.append(sid)
            return resolve(sid) if resolve else (True, f"agent:main:local:dm:{sid}")

        self.d = Dispatcher(self.s, self.store, self.inject, own_profile="default", clock=self.clock,
                            resolve_session=resolver, wake_state=self.wake,
                            agent_info=(lambda a: None if (st := parent(a)) is None else {"status": st, "labels": {}})
                            if parent else (lambda a: self.infos.get(a)))
        self.infos = {}
        return self.d

    def run_until_idle(self, seconds=30):
        for _ in range(seconds):
            self.d.process_due()
            self.clock.advance(1)
        self.d.process_due()


class SessionIdRoutingTest(Base):
    def test_origin_ref_session_id_reaches_its_session(self):
        d = self.make(coalesce_seconds=2)
        d.submit("d1", delivery(event(1, labels=only({"origin_ref": LOCAL_ID}))))
        self.assertEqual(self.store.status_of("evt:ep1:1")[0], PENDING)
        self.run_until_idle()
        self.assertEqual([k for k, _ in self.inject.calls], [LOCAL_KEY])
        self.assertEqual(self.resolved, [LOCAL_ID])
        self.assertEqual(self.store.status_of("evt:ep1:1")[0], INJECTED)

    def test_hermes_session_id_wins_over_origin_ref(self):
        d = self.make(coalesce_seconds=0)
        d.submit("d1", delivery(event(1, labels=only({"origin_ref": "free text", "hermes_session_id": LOCAL_ID}))))
        self.run_until_idle(3)
        self.assertEqual(self.resolved, [LOCAL_ID])

    def test_session_key_label_wins_and_is_not_looked_up(self):
        d = self.make(coalesce_seconds=0)
        d.submit("d1", delivery(event(1, labels=only({"origin_ref": LOCAL_ID, "hermes_session_key": "agent:main:x"}))))
        self.run_until_idle(3)
        self.assertEqual(self.resolved, [])
        self.assertEqual(self.inject.calls[0][0], "agent:main:x")

    def test_unknown_session_id_goes_to_the_fallback(self):
        d = self.make(resolve=lambda sid: (False, "not a session of this Hermes profile"), coalesce_seconds=0)
        d.submit("d1", delivery(event(1, labels=only({"origin_ref": "ops-loop"}))))
        self.run_until_idle(3)
        self.assertEqual(self.inject.calls, [])
        status, reason = self.store.status_of("evt:ep1:1")
        self.assertEqual(status, FALLBACK)
        self.assertIn("session id ops-loop: not a session", reason)

    def test_lookup_retries_while_no_gateway(self):
        answers = [(None, "no live Hermes gateway")] * 2 + [(True, LOCAL_KEY)]
        d = self.make(resolve=lambda sid: answers.pop(0), coalesce_seconds=0)
        d.submit("d1", delivery(event(1, labels=only({"origin_ref": LOCAL_ID}))))
        self.run_until_idle(40)
        self.assertEqual([k for k, _ in self.inject.calls], [LOCAL_KEY])

    def test_events_of_one_session_id_coalesce_into_one_turn(self):
        d = self.make(coalesce_seconds=5)
        d.submit("d1", delivery(event(1, agent="a1", labels=only({"origin_ref": LOCAL_ID}))))
        self.clock.advance(2)
        d.submit("d2", delivery(event(2, agent="a2", labels=only({"origin_ref": LOCAL_ID}))))
        self.run_until_idle()
        self.assertEqual(len(self.inject.calls), 1)
        self.assertIn("a1", self.inject.calls[0][1])
        self.assertIn("a2", self.inject.calls[0][1])

    def test_restart_restores_session_id_targets(self):
        path = os.path.join(tempfile.mkdtemp(), "bridge.db")
        store = Store(path)
        Dispatcher(helpers.settings(), store, FakeInjector(), own_profile="default",
                   resolve_session=lambda sid: (True, LOCAL_KEY)).submit(
            "d1", delivery(event(1, labels=only({"origin_ref": LOCAL_ID}))))
        store.close()
        store = Store(path)
        self.addCleanup(store.close)
        inject = FakeInjector()
        d = Dispatcher(helpers.settings(coalesce_seconds=0), store, inject, own_profile="default",
                       resolve_session=lambda sid: (True, LOCAL_KEY))
        self.assertEqual(d.restore(), 1)
        d.process_due()
        self.assertEqual([k for k, _ in inject.calls], [LOCAL_KEY])

    def test_session_id_labels_off(self):
        d = self.make(session_id_labels=(), coalesce_seconds=0)
        d.submit("d1", delivery(event(1, labels=only({"origin_ref": LOCAL_ID}))))
        self.run_until_idle(3)
        self.assertEqual(self.resolved, [])
        self.assertEqual(self.store.status_of("evt:ep1:1")[0], FALLBACK)


class ClosedAfterTurnTest(Base):
    def test_close_of_an_agent_that_had_finished_is_skipped(self):
        d = self.make(coalesce_seconds=0)
        for i, reason in enumerate(("finished", "error"), start=1):
            d.submit(f"d{i}", delivery(event(i, type_="agent.closed", labels=only({"origin_ref": LOCAL_ID}),
                                             attentionReason=reason)))
            status, why = self.store.status_of(f"evt:ep1:{i}")
            self.assertEqual(status, SKIPPED)
            self.assertIn("closed after its turn ended", why)

    def test_close_during_a_turn_or_a_permission_wakes(self):
        d = self.make(coalesce_seconds=0)
        d.submit("d1", delivery(event(1, type_="agent.closed", labels=only({"origin_ref": LOCAL_ID}), attentionReason=None)))
        d.submit("d2", delivery(event(2, agent="a2", type_="agent.closed", labels=only({"origin_ref": LOCAL_ID}),
                                      attentionReason="permission")))
        self.assertEqual(self.store.status_of("evt:ep1:1")[0], PENDING)
        self.assertEqual(self.store.status_of("evt:ep1:2")[0], PENDING)

    def test_history_decides_over_a_cleared_attention_reason(self):
        """Reading an agent clears attentionReason; the stored turn end still says it had finished."""
        d = self.make(coalesce_seconds=0)
        lab = only({"origin_ref": LOCAL_ID})
        d.submit("d1", delivery(event(1, labels=lab)))
        self.run_until_idle(2)
        d.submit("d2", delivery(event(2, type_="agent.closed", labels=lab, attentionReason=None, requiresAttention=False)))
        self.assertEqual(self.store.status_of("evt:ep1:2")[0], SKIPPED)

    def test_close_after_a_turn_start_wakes(self):
        d = self.make(coalesce_seconds=0, event_types=("agent.turn_ended", "agent.permission_requested", "agent.closed"))
        lab = only({"origin_ref": LOCAL_ID})
        d.submit("d1", delivery(event(1, labels=lab), event(2, type_="agent.turn_started", labels=lab)))
        d.submit("d2", delivery(event(3, type_="agent.closed", labels=lab, attentionReason="finished")))
        self.assertEqual(self.store.status_of("evt:ep1:2")[0], SKIPPED)  # turn_started is never delivered
        self.assertEqual(self.store.status_of("evt:ep1:3")[0], PENDING)

    def test_closed_after_turn_on(self):
        d = self.make(closed_after_turn=True, coalesce_seconds=0)
        d.submit("d1", delivery(event(1, type_="agent.closed", labels=only({"origin_ref": LOCAL_ID}),
                                      attentionReason="finished")))
        self.assertEqual(self.store.status_of("evt:ep1:1")[0], PENDING)


class ParentRuleTest(Base):
    def child(self, seq, type_="agent.turn_ended", **extra):
        return event(seq, agent="child", type_=type_,
                     labels=only({"origin_ref": LOCAL_ID, "parent_agent": "parent-1"}), **extra)

    def test_descendant_waits_for_a_running_parent(self):
        d = self.make(parent=lambda a: "running", coalesce_seconds=0)
        d.submit("d1", delivery(self.child(1)))
        status, reason = self.store.status_of("evt:ep1:1")
        self.assertEqual(status, SKIPPED)
        self.assertIn("parent agent parent-1 is running", reason)

    def test_descendant_wakes_when_the_parent_no_longer_runs(self):
        for state in ("idle", "closed", "error", None):
            with self.subTest(state=state):
                d = self.make(parent=lambda a, s=state: s, coalesce_seconds=0)
                d.submit("d1", delivery(self.child(1)))
                self.run_until_idle(3)
                self.assertEqual([k for k, _ in self.inject.calls], [LOCAL_KEY])

    def test_blocked_descendant_always_wakes(self):
        d = self.make(parent=lambda a: "running", coalesce_seconds=0)
        d.submit("d1", delivery(self.child(1, type_="agent.permission_requested",
                                           permission={"requestId": "r1", "title": "Bash"})))
        self.run_until_idle(3)
        self.assertEqual(len(self.inject.calls), 1)

    def test_parent_state_from_the_event_wins_over_a_lookup(self):
        asked = []
        d = self.make(parent=lambda a: asked.append(a) or "idle", coalesce_seconds=0)
        d.submit("d1", delivery(self.child(1, parent={"id": "parent-1", "status": "running"})))
        self.assertEqual(self.store.status_of("evt:ep1:1")[0], SKIPPED)
        self.assertEqual(asked, [])

    def test_paseo_native_parent_label(self):
        d = self.make(parent=lambda a: "running", coalesce_seconds=0)
        d.submit("d1", delivery(event(1, agent="c", labels=only({"origin_ref": LOCAL_ID,
                                                                  "paseo.parent-agent-id": "p"}))))
        self.assertEqual(self.store.status_of("evt:ep1:1")[0], SKIPPED)

    def test_unlabelled_descendant_routes_by_its_ancestors_labels(self):
        """Started through Paseo's own create_agent: only paseo.parent-agent-id, no origin, no session."""
        d = self.make(coalesce_seconds=0)
        self.infos = {
            "mid": {"status": "idle", "labels": {"paseo.parent-agent-id": "top"}},
            "top": {"status": "idle", "labels": {"origin": "hermes", "origin_ref": LOCAL_ID}},
        }
        d.submit("d1", delivery(event(1, agent="leaf", labels={"paseo.parent-agent-id": "mid"})))
        self.run_until_idle(3)
        self.assertEqual([k for k, _ in self.inject.calls], [LOCAL_KEY])

    def test_unlabelled_descendant_of_a_running_parent_is_left_to_it(self):
        d = self.make(coalesce_seconds=0)
        self.infos = {"top": {"status": "running", "labels": {"origin": "hermes", "origin_ref": LOCAL_ID}}}
        d.submit("d1", delivery(event(1, agent="leaf", labels={"paseo.parent-agent-id": "top"})))
        self.assertEqual(self.store.status_of("evt:ep1:1")[0], SKIPPED)

    def test_unlabelled_agent_of_a_foreign_ancestor_is_skipped(self):
        d = self.make(coalesce_seconds=0)
        self.infos = {"top": {"status": "idle", "labels": {"origin": "someone-else"}}}
        d.submit("d1", delivery(event(1, agent="leaf", labels={"paseo.parent-agent-id": "top"})))
        status, reason = self.store.status_of("evt:ep1:1")
        self.assertEqual(status, SKIPPED)
        self.assertIn("label origin", reason)

    def test_descendants_always(self):
        d = self.make(parent=lambda a: "running", descendants="always", coalesce_seconds=0)
        d.submit("d1", delivery(self.child(1)))
        self.assertEqual(self.store.status_of("evt:ep1:1")[0], PENDING)

    def test_a_steered_descendant_reports_to_the_steering_session(self):
        d = self.make(parent=lambda a: "running", coalesce_seconds=0)
        self.store.set_route("child", "agent:main:x", "default")
        d.submit("d1", delivery(self.child(1)))
        self.run_until_idle(3)
        self.assertEqual([k for k, _ in self.inject.calls], ["agent:main:x"])


class WakeStateTest(Base):
    def read(self):
        with open(self.path) as fh:
            return json.load(fh)

    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "wake-state.json")

    def test_pending_then_injected_then_expired(self):
        d = self.make(path=self.path, coalesce_seconds=5)
        d.submit("d1", delivery(event(1, agent="a1", labels=only({"origin_ref": LOCAL_ID}))))
        d.process_due()
        data = self.read()
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["heartbeat_seconds"], HEARTBEAT_SECONDS)
        [entry] = data["sessions"]
        self.assertEqual((entry["session_id"], entry["pending"], entry["agents"]), (LOCAL_ID, 1, ["a1"]))
        self.assertIsNone(entry["injected_at"])
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

        self.clock.advance(6)
        d.process_due()
        [entry] = self.read()["sessions"]
        self.assertEqual((entry["session_key"], entry["pending"]), (LOCAL_KEY, 0))
        self.assertEqual(entry["injected_at"], self.clock())

        self.clock.advance(601)
        d.process_due()
        self.assertEqual(self.read()["sessions"], [])

    def test_one_entry_per_session_whichever_label_routed_it(self):
        d = self.make(path=self.path, coalesce_seconds=0)
        d.submit("d1", delivery(event(1, labels=only({"hermes_session_key": LOCAL_KEY}))))
        self.run_until_idle(2)
        d.submit("d2", delivery(event(2, labels=only({"origin_ref": LOCAL_ID}))))
        self.run_until_idle(2)
        [entry] = self.read()["sessions"]
        self.assertEqual((entry["session_key"], entry["session_id"], entry["pending"]), (LOCAL_KEY, LOCAL_ID, 0))

    def test_fallback_clears_the_entry(self):
        d = self.make(path=self.path, resolve=lambda sid: (False, "unknown"), coalesce_seconds=1)
        d.submit("d1", delivery(event(1, labels=only({"origin_ref": "ops"}))))
        d.process_due()
        self.assertEqual(self.read()["sessions"][0]["pending"], 1)
        self.clock.advance(2)
        d.process_due()
        self.assertEqual(self.read()["sessions"], [])

    def test_session_key_targets_carry_the_local_session_id(self):
        d = self.make(path=self.path, coalesce_seconds=5)
        d.submit("d1", delivery(event(1, labels=only({"hermes_session_key": LOCAL_KEY}))))
        d.process_due()
        [entry] = self.read()["sessions"]
        self.assertEqual((entry["session_key"], entry["session_id"]), (LOCAL_KEY, LOCAL_ID))

    def test_heartbeat_rewrites_the_file(self):
        d = self.make(path=self.path)
        d.process_due()
        first = self.read()["updated_at"]
        self.clock.advance(HEARTBEAT_SECONDS / 2)
        self.assertGreater(d.process_due(), 0)
        self.assertEqual(self.read()["updated_at"], first)
        self.clock.advance(HEARTBEAT_SECONDS)
        d.process_due()
        self.assertGreater(self.read()["updated_at"], first)

    def test_clear_on_unload(self):
        d = self.make(path=self.path, coalesce_seconds=5)
        d.submit("d1", delivery(event(1, labels=only({"origin_ref": LOCAL_ID}))))
        d.process_due()
        self.wake.clear()
        self.assertEqual(self.read()["sessions"], [])

    def test_only_a_session_host_writes_and_clears(self):
        with open(self.path, "w") as fh:
            fh.write('{"owner": "gateway"}')
        ws = WakeState(self.path, clock=Clock(), active=lambda: False)
        ws.set_pending("session:k", session_key="k", session_id="s", pending=1, since=1.0, agents=[])
        self.assertFalse(ws.write(force=True))
        ws.clear()
        with open(self.path) as fh:
            self.assertEqual(json.load(fh), {"owner": "gateway"})

    def test_hosts_sessions(self):
        mgr = types.SimpleNamespace(has_gateway_message_injector=False, has_tui_message_injector=False)
        b = plugin.Bridge(types.SimpleNamespace(profile_name="default", _manager=mgr), helpers.settings(), Store(":memory:"))
        self.addCleanup(b.store.close)
        self.assertFalse(b.hosts_sessions())
        mgr.has_tui_message_injector = True
        self.assertTrue(b.hosts_sessions())
        self.assertFalse(plugin.Bridge(types.SimpleNamespace(profile_name="d", _manager=None), helpers.settings(),
                                       Store(":memory:")).hosts_sessions())

    def test_off_without_a_path(self):
        d = self.make(path=None, coalesce_seconds=0)
        d.submit("d1", delivery(event(1, labels=only({"origin_ref": LOCAL_ID}))))
        self.run_until_idle(3)
        self.assertFalse(self.wake.write(force=True))


# ---------------------------------------------------------------------------- gateway lookups


class FakeLive:
    def __init__(self, route):
        self.route = route


class FakeAuthority:
    def __init__(self):
        self.sessions = {}
        self.retired_routes = {}
        self.retired_local = set()


class FakeStore:
    def __init__(self, entries=None):
        self.entries = entries or {}

    def lookup_by_session_id(self, sid):
        key = self.entries.get(sid)
        return types.SimpleNamespace(session_key=key) if key else None

    def lookup_by_session_key(self, key):
        return types.SimpleNamespace(session_key=key) if key in self.entries.values() or ":local:" in key else None

    def peek_session_id(self, key):
        return next((s for s, k in self.entries.items() if k == key), None)


class GatewayLookupTest(unittest.TestCase):
    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.addCleanup(lambda: (self.loop.call_soon_threadsafe(self.loop.stop), self.thread.join(2), self.loop.close()))
        self.authority = FakeAuthority()
        self.runner = types.SimpleNamespace(_gateway_loop=self.loop, session_store=FakeStore({"20261202_101010_abcd": "agent:main:telegram:dm:42"}))
        manager = types.SimpleNamespace(has_gateway_message_injector=True, has_tui_message_injector=False,
                                        _gateway_message_injector=(self.runner, None), home_path="/tmp/hermes-home")
        self.ctx = types.SimpleNamespace(profile_name="default", _manager=manager, injected=[],
                                         inject_message=lambda text, role="user", session_key=None, origin=None:
                                         self.ctx.injected.append(session_key) or True)
        restored = []
        self.restored = restored
        authority = self.authority

        def restore_retired(a, sid):
            if sid in a.retired_local:
                a.sessions[sid] = FakeLive(a.retired_routes[sid])
                a.retired_local.discard(sid)
                restored.append(("retired", sid))

        def restore_local_session(a, sid):
            if sid == "local-unloaded":
                a.sessions[sid] = FakeLive(f"agent:main:local:dm:{sid}")
                restored.append(("receipt", sid))

        def owned_receipt(a, sid):
            if sid == "local-unloaded":
                return None, None, f"agent:main:local:dm:{sid}", None
            raise LookupError("no receipt")

        fake_modules = {
            "gateway": types.ModuleType("gateway"),
            "gateway.session_authorities": types.SimpleNamespace(authority_for_home=lambda r, h: authority,
                                                                 active_authority=lambda r: authority),
            "gateway.session_retirement": types.SimpleNamespace(restore_retired=restore_retired,
                                                                touch_restored=lambda a, s: None),
            "gateway.session_local_recovery": types.SimpleNamespace(restore_local_session=restore_local_session,
                                                                    owned_receipt=owned_receipt),
        }
        patcher = mock.patch.dict(sys.modules, fake_modules)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bridge = plugin.Bridge(self.ctx, helpers.settings(), Store(":memory:"))
        self.addCleanup(self.bridge.store.close)

    def test_live_retired_store_and_receipt_lookups(self):
        self.authority.sessions[LOCAL_ID] = FakeLive(LOCAL_KEY)
        self.authority.retired_routes["local-retired"] = "agent:main:local:dm:local-retired"
        self.assertEqual(self.bridge.resolve_session(LOCAL_ID), (True, LOCAL_KEY))
        self.assertEqual(self.bridge.resolve_session("local-retired"), (True, "agent:main:local:dm:local-retired"))
        self.assertEqual(self.bridge.resolve_session("20261202_101010_abcd"), (True, "agent:main:telegram:dm:42"))
        self.assertEqual(self.bridge.resolve_session("local-unloaded"), (True, "agent:main:local:dm:local-unloaded"))
        ok, why = self.bridge.resolve_session("ops-loop")
        self.assertFalse(ok)
        self.assertIn("not a session of this Hermes profile", why)

    def test_no_gateway_means_try_later(self):
        self.ctx._manager.has_gateway_message_injector = False
        self.assertEqual(self.bridge.resolve_session(LOCAL_ID)[0], None)

    def test_inject_brings_a_retired_local_session_back_first(self):
        self.authority.retired_local.add(LOCAL_ID)
        self.authority.retired_routes[LOCAL_ID] = LOCAL_KEY
        self.assertEqual(self.bridge.inject(LOCAL_KEY, "hello"), (True, ""))
        self.assertEqual(self.restored, [("retired", LOCAL_ID)])
        self.assertIn(LOCAL_ID, self.authority.sessions)
        self.assertEqual(self.ctx.injected, [LOCAL_KEY])
        self.assertEqual(self.bridge.restored, 1)

    def test_inject_loads_a_session_a_restart_left_unloaded(self):
        key = "agent:main:local:dm:local-unloaded"
        self.assertEqual(self.bridge.inject(key, "hello"), (True, ""))
        self.assertEqual(self.restored, [("receipt", "local-unloaded")])

    def test_live_sessions_and_messaging_keys_are_left_alone(self):
        self.authority.sessions[LOCAL_ID] = FakeLive(LOCAL_KEY)
        self.bridge.inject(LOCAL_KEY, "x")
        self.bridge.inject("agent:main:telegram:dm:42", "y")
        self.assertEqual(self.restored, [])
        self.assertEqual(self.ctx.injected, [LOCAL_KEY, "agent:main:telegram:dm:42"])

    def test_restore_off(self):
        self.bridge.settings = helpers.settings(restore_sessions=False)
        self.authority.retired_local.add(LOCAL_ID)
        self.authority.retired_routes[LOCAL_ID] = LOCAL_KEY
        self.bridge.inject(LOCAL_KEY, "x")
        self.assertEqual(self.restored, [])

    def test_session_id_for(self):
        self.assertEqual(self.bridge.session_id_for(LOCAL_KEY), LOCAL_ID)
        self.assertEqual(self.bridge.session_id_for("agent:main:telegram:dm:42"), "20261202_101010_abcd")


class ParentLookupTest(unittest.TestCase):
    def test_agent_info_from_paseo_mcp(self):
        from fake_paseo_mcp import FakePaseoMcp
        fake = FakePaseoMcp("tok-1234567890")
        self.addCleanup(fake.close)
        fake.agents = {"parent-1": {"id": "parent-1", "status": "running"}}
        ctx = types.SimpleNamespace(profile_name="default", _manager=None)
        settings = helpers.settings(paseo_mcp_url=fake.url)
        with mock.patch.dict("os.environ", {"HERMES_PASEO_BRIDGE_PASEO_MCP_TOKEN": "tok-1234567890"}):
            b = plugin.Bridge(ctx, settings, Store(":memory:"))
            self.addCleanup(b.store.close)
            self.assertEqual(b.agent_info("parent-1"), {"status": "running", "labels": {}})
            fake.agents["parent-1"]["status"] = "idle"
            self.assertEqual(b.agent_info("parent-1")["status"], "running")  # cached a few seconds
            b._agent_cache.clear()
            self.assertEqual(b.agent_info("parent-1")["status"], "idle")
            self.assertEqual(b.agent_info("gone")["status"], "closed")

    def test_no_endpoint_means_unknown(self):
        b = plugin.Bridge(types.SimpleNamespace(profile_name="default", _manager=None), helpers.settings(),
                          Store(":memory:"))
        self.addCleanup(b.store.close)
        self.assertIsNone(b.agent_info("p"))


if __name__ == "__main__":
    unittest.main()
