"""Several Hermes profiles: discovery of paseo-mcp, placement of events, one-shot handoffs."""
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import helpers
from fake_paseo_mcp import FakePaseoMcp

from paseo_bridge import plugin
from paseo_bridge.config import receiver_port
from paseo_bridge.discovery import discovery_path, read_discovery
from paseo_bridge.dispatcher import Dispatcher
from paseo_bridge.profiles import Handoffs, Homes, hermes_runs, profile_of_key, resolve_prompt
from paseo_bridge.store import FALLBACK, INJECTED, SKIPPED, Store

TOKEN = "pmcp_" + "x" * 40


def make_db(home: Path, rows):
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("{}\n")
    con = sqlite3.connect(home / "state.db")
    con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, started_at REAL, ended_at REAL)")
    con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT)")
    for r in rows:
        con.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", r[:4])
        if len(r) > 4:
            con.execute("INSERT INTO messages (session_id, role, content) VALUES (?, 'user', ?)", (r[0], r[4]))
    con.commit()
    con.close()


def beat(homes: Homes, profile: str, age: float = 0.0):
    d = homes.data_dir(profile)
    d.mkdir(parents=True, exist_ok=True)
    (d / "wake-state.json").write_text(json.dumps({"version": 1, "updated_at": time.time() - age,
                                                   "heartbeat_seconds": 30, "sessions": []}))


class KeysTest(unittest.TestCase):
    def test_profile_of_key(self):
        self.assertEqual(profile_of_key("agent:main:local:dm:local-1"), "default")
        self.assertEqual(profile_of_key("agent:work:local:dm:local-1"), "work")
        self.assertEqual(profile_of_key("agent:research:slack:dm:T:D"), "research")
        self.assertEqual(profile_of_key("tui:abc"), "")

    def test_receiver_port_per_profile(self):
        self.assertEqual(receiver_port(-1, "default"), 8645)
        self.assertEqual(receiver_port(-1, ""), 8645)
        work, research = receiver_port(-1, "work"), receiver_port(-1, "research")
        self.assertTrue(8646 <= work <= 8745 and 8646 <= research <= 8745)
        self.assertEqual(work, receiver_port(-1, "work"))
        self.assertEqual(receiver_port(9000, "work"), 9000)
        self.assertEqual(receiver_port(0, "work"), 0)


class HermesRunsTest(unittest.TestCase):
    def test_finds_profile_and_prompt(self):
        self.assertEqual(hermes_runs("hermes -p work chat -q 'check the build'"),
                         [{"profile": "work", "prompt": "check the build"}])
        self.assertEqual(hermes_runs("cd /tmp && nohup hermes --profile=research chat --query \"hi there\" > out.log 2>&1 &"),
                         [{"profile": "research", "prompt": "hi there"}])
        self.assertEqual(hermes_runs("/usr/local/bin/hermes chat -q x"), [{"profile": "default", "prompt": "x"}])

    def test_ignores_other_commands(self):
        self.assertEqual(hermes_runs("hermes -p work gateway status"), [])
        self.assertEqual(hermes_runs("hermes -p work chat"), [])
        self.assertEqual(hermes_runs("echo hermes chat -q x"), [])
        self.assertEqual(hermes_runs("unbalanced 'quote"), [])

    def test_prompt_from_file(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "p.md").write_text("from a file")
            run = hermes_runs('hermes -p work chat -q "$(cat p.md)"')[0]
            self.assertEqual(resolve_prompt(run["prompt"], d), "from a file")
            run = hermes_runs(f"hermes -p work chat --query-file {d}/p.md")[0]
            self.assertEqual(resolve_prompt(run["prompt"]), "from a file")


class HandoffsTest(unittest.TestCase):
    def test_match_by_prompt_then_time(self):
        with tempfile.TemporaryDirectory() as d:
            clock = helpers.Clock(1000.0)
            h = Handoffs(Path(d) / "handoffs.json", clock=clock)
            h.record(child_profile="work", prompt="task A", parent_session_key="agent:main:local:dm:local-a",
                     parent_session_id="local-a", parent_profile="default")
            clock.advance(10)
            h.record(child_profile="work", prompt="task B", parent_session_key="agent:main:local:dm:local-b",
                     parent_session_id="local-b", parent_profile="default")
            self.assertEqual(oct(os.stat(Path(d) / "handoffs.json").st_mode & 0o777), "0o600")
            self.assertEqual(h.find(child_profile="work", started_at=1012, prompt="task  A")["parent_session_id"], "local-a")
            self.assertEqual(h.find(child_profile="work", started_at=1012, prompt="task B")["parent_session_id"], "local-b")
            # two in the window and no prompt match: ambiguous
            self.assertIsNone(h.find(child_profile="work", started_at=1012, prompt="other"))
            self.assertIsNone(h.find(child_profile="research", started_at=1012, prompt="task A"))
            self.assertIsNone(h.find(child_profile="work", started_at=1000 + 400, prompt="task A"))
            self.assertNotIn("task A", (Path(d) / "handoffs.json").read_text())


class HomesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "hermes"
        make_db(self.root, [("local-main", "gui", 1.0, None)])
        make_db(self.root / "profiles" / "work", [("local-shot", "oneshot", 2.0, 3.0, "do it"),
                                                  ("local-live", "oneshot", 2.0, None)])
        self.homes = Homes.detect(self.root / "profiles" / "work", None, "work")

    def tearDown(self):
        self.tmp.cleanup()

    def test_layout(self):
        self.assertEqual(self.homes.root, self.root)
        self.assertEqual(self.homes.profiles(), ["default", "work"])
        self.assertEqual(self.homes.home("work"), self.root / "profiles" / "work")
        self.assertEqual(self.homes.shared_dir(), self.root / "plugin-data" / "hermes-paseo-bridge")

    def test_session_state(self):
        st = self.homes.session_state("work", "local-shot")
        self.assertTrue(st.exists and st.ended)
        self.assertEqual(st.source, "oneshot")
        self.assertFalse(self.homes.session_state("work", "local-live").ended)
        self.assertFalse(self.homes.session_state("default", "local-shot").exists)
        self.assertEqual(self.homes.profile_of_session("local-shot"), "work")
        self.assertEqual(self.homes.profile_of_session("local-main"), "default")
        self.assertEqual(self.homes.profile_of_session("nope"), "")
        self.assertEqual(self.homes.first_prompt("work", "local-shot"), "do it")

    def test_detect_from_owner_home(self):
        # Hermes' plugin manager sets owner_home to the profile's home as named, home_path to the resolved one.
        elsewhere = Path(self.tmp.name) / "elsewhere" / "work"
        for own, owner in ((self.root / "profiles" / "work", self.root / "profiles" / "work"),
                           (elsewhere, self.root / "profiles" / "work"),
                           (self.root / "profiles" / "work", None)):
            homes = Homes.detect(own, owner, "work")
            self.assertEqual(homes.root, self.root)
            self.assertEqual(homes.shared_dir(), self.root / "plugin-data" / "hermes-paseo-bridge")
            self.assertEqual(homes.profiles(), ["default", "work"])
        self.assertEqual(Homes.detect(self.root, self.root, "default").root, self.root)

    def test_bridge_live(self):
        self.assertFalse(self.homes.bridge_live("work"))
        beat(self.homes, "work")
        self.assertTrue(self.homes.bridge_live("work"))
        beat(self.homes, "work", age=200)
        self.assertFalse(self.homes.bridge_live("work"))


class FakeManager:
    has_gateway_message_injector = True

    def __init__(self, home, owner):
        self.home_path = Path(home)
        self.owner_home = Path(owner)


class Ctx:
    def __init__(self, profile, home, owner):
        self.profile_name = profile
        self._manager = FakeManager(home, owner)
        self.injected = []

    def get_config(self, key, default=None):
        return default

    def inject_message(self, content, role="user", *, session_key=None, origin=None):
        self.injected.append((session_key, content))
        return True


class PlacementTest(unittest.TestCase):
    """Every profile's bridge sees every event; exactly one of them takes it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "hermes"
        make_db(self.root, [("local-parent", "gui", 1.0, None), ("local-gone", "gui", 1.0, 5.0)])
        make_db(self.root / "profiles" / "work", [("local-shot", "oneshot", 2.0, 3.0), ("local-live", "oneshot", 2.0, None)])
        self.bridges = {}
        for profile, home in (("default", self.root), ("work", self.root / "profiles" / "work")):
            ctx = Ctx(profile, home, home)  # Hermes: owner_home is the profile's own home, not the gateway's
            self.bridges[profile] = plugin.Bridge(ctx, helpers.settings(coalesce_seconds=0), Store(":memory:"))
        self.homes = self.bridges["default"].homes

    def tearDown(self):
        self.tmp.cleanup()

    def classify(self, labels):
        ev = helpers.event(labels={"origin": "hermes", **labels})
        return {p: b.dispatcher.classify(ev) for p, b in self.bridges.items()}

    def test_own_profile_takes_its_sessions(self):
        beat(self.homes, "default")
        beat(self.homes, "work")
        r = self.classify({"hermes_session_key": "agent:work:local:dm:local-live", "hermes_profile": "work"})
        self.assertEqual(r["work"][:2], ("pending", "session:agent:work:local:dm:local-live"))
        self.assertEqual(r["default"][0], SKIPPED)
        self.assertIn("profile work takes it", r["default"][2])

    def test_ended_one_shot_goes_to_the_parent(self):
        beat(self.homes, "default")
        beat(self.homes, "work")
        labels = {"hermes_session_key": "agent:work:local:dm:local-shot", "hermes_profile": "work",
                  "hermes_session_id": "local-shot", "hermes_parent_session_key": "agent:main:local:dm:local-parent",
                  "hermes_parent_session_id": "local-parent", "hermes_parent_profile": "default"}
        r = self.classify(labels)
        self.assertEqual(r["default"][:2], ("pending", "session:agent:main:local:dm:local-parent"))
        self.assertEqual(r["work"][0], SKIPPED)
        # the one-shot still runs: it takes its agent itself
        r = self.classify({**labels, "hermes_session_key": "agent:work:local:dm:local-live", "hermes_session_id": "local-live"})
        self.assertEqual(r["work"][:2], ("pending", "session:agent:work:local:dm:local-live"))
        self.assertEqual(r["default"][0], SKIPPED)
        # the parent is over too: the one-shot session itself (brought back by the gateway)
        r = self.classify({**labels, "hermes_parent_session_key": "agent:main:local:dm:local-gone",
                           "hermes_parent_session_id": "local-gone"})
        self.assertEqual(r["work"][:2], ("pending", "session:agent:work:local:dm:local-shot"))
        self.assertEqual(r["default"][0], SKIPPED)

    def test_profile_without_bridge_is_reported_once(self):
        beat(self.homes, "default")
        r = self.classify({"hermes_session_key": "agent:research:local:dm:local-x", "hermes_profile": "research"})
        self.assertEqual(r["default"][:2], ("pending", "fallback"))
        self.assertIn("no active hermes-paseo-bridge", r["default"][2])
        self.assertEqual(r["work"][0], SKIPPED)

    def test_session_id_only_goes_to_the_profile_that_has_it(self):
        beat(self.homes, "default")
        beat(self.homes, "work")
        r = self.classify({"origin_ref": "local-live"})
        self.assertEqual(r["work"][:2], ("pending", "session-id:local-live"))
        self.assertEqual(r["default"][0], SKIPPED)
        r = self.classify({"origin_ref": "ops-loop"})  # free text: the default profile's fallback path
        self.assertEqual(r["default"][:2], ("pending", "session-id:ops-loop"))
        self.assertEqual(r["work"][0], SKIPPED)

    def test_ports_differ_per_profile(self):
        self.assertEqual(self.bridges["default"].receiver.port, 8645)
        self.assertNotEqual(self.bridges["work"].receiver.port, 8645)

    def test_handoff_labels_agents_of_the_one_shot(self):
        parent, child = self.bridges["default"], self.bridges["work"]
        env = {"HERMES_SESSION_KEY": "agent:main:local:dm:local-parent", "HERMES_SESSION_ID": "local-parent"}
        with mock.patch.object(plugin, "_session_env", lambda n: env.get(n, "")):
            out = parent.on_pre_tool_call("terminal", {"command": "hermes -p work chat -q 'start an agent'",
                                                        "background": True})
        self.assertIsNone(out)
        # the one-shot session of profile work started right after, with that prompt
        con = sqlite3.connect(self.root / "profiles" / "work" / "state.db")
        con.execute("INSERT INTO sessions VALUES ('local-new', 'oneshot', ?, NULL)", (time.time() + 1,))
        con.execute("INSERT INTO messages (session_id, role, content) VALUES ('local-new', 'user', 'start an agent')")
        con.commit()
        con.close()
        env2 = {"HERMES_SESSION_KEY": "agent:work:local:dm:local-new", "HERMES_SESSION_ID": "local-new"}
        with mock.patch.object(plugin, "_session_env", lambda n: env2.get(n, "")):
            out = child.on_pre_tool_call("mcp__paseo__paseo_create_agent", {"labels": {"todo": "1"}})
        labels = out["args"]["labels"]
        self.assertEqual(labels["hermes_session_key"], "agent:work:local:dm:local-new")
        self.assertEqual(labels["hermes_profile"], "work")
        self.assertEqual(labels["hermes_parent_session_key"], "agent:main:local:dm:local-parent")
        self.assertEqual(labels["hermes_parent_profile"], "default")
        self.assertEqual(labels["todo"], "1")
        # a gateway chat of the profile itself has no parent
        env3 = {"HERMES_SESSION_KEY": "agent:work:local:dm:local-live", "HERMES_SESSION_ID": "local-live"}
        with mock.patch.object(plugin, "_session_env", lambda n: env3.get(n, "")):
            labels = child.on_pre_tool_call("mcp__paseo__paseo_create_agent", {})["args"]["labels"]
        self.assertNotIn("hermes_parent_session_key", labels)

    def test_message_names_the_one_shot(self):
        d = self.bridges["default"].dispatcher
        ev = helpers.event(labels={"origin": "hermes", "hermes_profile": "work", "hermes_session_id": "local-shot",
                                   "hermes_parent_session_key": "agent:main:local:dm:local-parent"})
        text = d._render([ev], target="agent:main:local:dm:local-parent")
        self.assertIn("one-shot chat of profile work", text)
        self.assertNotIn("one-shot", d._render([ev], target="agent:work:local:dm:local-shot"))


class DispatchAcrossProfilesTest(unittest.TestCase):
    def test_skipped_events_are_not_delivered(self):
        inj = helpers.FakeInjector()
        d = Dispatcher(helpers.settings(coalesce_seconds=0), Store(":memory:"), inj, own_profile="default",
                       place=lambda labels, key, profile: ("work", key, ""), peer_live=lambda p: True, root=True)
        d.submit("dlv-1", helpers.delivery(helpers.event(labels={"origin": "hermes", "hermes_session_key": "agent:work:x"})))
        d.process_due()
        self.assertEqual(inj.calls, [])
        self.assertEqual(d.store.counts()["events"], {SKIPPED: 1})
        d2 = Dispatcher(helpers.settings(coalesce_seconds=0), Store(":memory:"), inj, own_profile="default",
                        place=lambda labels, key, profile: ("work", key, ""), peer_live=lambda p: False, root=True)
        d2.submit("dlv-1", helpers.delivery(helpers.event(labels={"origin": "hermes", "hermes_session_key": "agent:work:x"})))
        d2.process_due()
        self.assertEqual(d2.store.counts()["events"], {FALLBACK: 1})
        self.assertNotIn(INJECTED, d2.store.counts()["events"])


class DiscoveryTest(unittest.TestCase):
    def test_path_resolution(self):
        self.assertIsNone(discovery_path("off"))
        self.assertEqual(discovery_path("/x/y.json"), Path("/x/y.json"))
        self.assertEqual(discovery_path("auto", {"PASEO_HOME": "/srv/paseo"}), Path("/srv/paseo/paseo-mcp.local.json"))
        self.assertEqual(discovery_path("auto", {"PASEO_MCP_DISCOVERY": "/d.json", "PASEO_HOME": "/p"}), Path("/d.json"))
        self.assertEqual(discovery_path("auto", {}), Path(os.path.expanduser("~/.paseo/paseo-mcp.local.json")))

    def test_read(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "local.json"
            self.assertIsNone(read_discovery(p)[0])
            p.write_text(json.dumps({"url": "http://127.0.0.1:6790/mcp", "token": TOKEN}))
            ep, why = read_discovery(p)
            self.assertEqual((ep.url, ep.token, why), ("http://127.0.0.1:6790/mcp", TOKEN, ""))
            p.write_text(json.dumps({"url": "http://10.0.0.5:6790/mcp", "token": TOKEN}))
            self.assertIn("non-loopback", read_discovery(p)[1])
            p.write_text(json.dumps({"url": None, "token": TOKEN, "error": "port 6790 is taken"}))
            self.assertIn("port 6790 is taken", read_discovery(p)[1])
            p.write_text(json.dumps({"url": "http://127.0.0.1:1/mcp", "token": "short"}))
            self.assertIn("no token", read_discovery(p)[1])

    def test_bridge_polls_through_the_discovery_file_and_follows_rotation(self):
        fake = FakePaseoMcp(token=TOKEN)
        try:
            with tempfile.TemporaryDirectory() as d:
                path = Path(d) / "paseo-mcp.local.json"
                ctx = Ctx("default", d, d)
                b = plugin.Bridge(ctx, helpers.settings(paseo_mcp_discovery=str(path), coalesce_seconds=0,
                                                        poll_timeout_seconds=1), Store(":memory:"))
                b.start()
                try:
                    time.sleep(0.3)
                    self.assertIn("waiting for paseo-mcp", b.poller.state)
                    path.write_text(json.dumps({"url": fake.url, "token": TOKEN}))
                    self.assertTrue(wait(lambda: b.poller.state.startswith("polling")), b.poller.state)
                    self.assertIn("discovery file", b.status_text())
                    # rotation: paseo-mcp takes a new token, the file says so
                    new = "pmcp_" + "y" * 40
                    fake.token = new
                    path.write_text(json.dumps({"url": fake.url, "token": new}))
                    fake.sessions.clear()
                    self.assertTrue(wait(lambda: b.poller.client.token == new and b.poller.state.startswith("polling")),
                                    b.poller.state)
                finally:
                    b.stop()
        finally:
            fake.close()


def wait(cond, seconds=15.0):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


if __name__ == "__main__":
    unittest.main()
