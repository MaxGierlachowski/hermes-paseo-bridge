"""The Hermes profiles on this machine, as far as the bridge needs them.

One gateway serves every profile (``gateway.multiplex_profiles``, Hermes' default), and the bridge runs
once per profile it is enabled in. Every instance sees every Paseo event, so each one has to decide the
same way which profile's instance takes an event. These helpers give all of them the same view:

- ``Homes``: the root Hermes home (the gateway's, profile ``default``) and ``profiles/<name>``.
- ``session_state``: from a profile's ``state.db`` (read-only), whether a session ended (a one-shot
  ``hermes -p <name> chat -q`` or a cron run that is over) and how it was started.
- ``bridge_live``: whether a profile's bridge runs in a session host, from the heartbeat of its
  ``wake-state.json``.
- ``Handoffs``: which session started a one-shot chat of another profile through the ``terminal`` tool,
  so an agent that chat starts can report to that session once the chat is over.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import shlex
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("hermes_paseo_bridge")

ROOT_PROFILE = "default"
ROOT_NAMESPACE = "main"  # session keys of the root profile: agent:main:...
PLUGIN_NAME = "hermes-paseo-bridge"
WAKE_FILE = "wake-state.json"
LIVE_HEARTBEATS = 3


def profile_of_key(key: str) -> str:
    """The profile a gateway session key belongs to (``agent:<namespace>:...``), or ""."""
    parts = key.split(":")
    if len(parts) < 3 or parts[0] != "agent" or not parts[1]:
        return ""
    return ROOT_PROFILE if parts[1] == ROOT_NAMESPACE else parts[1]


def session_id_of_key(key: str) -> str:
    head, sep, tail = key.rpartition(":local:dm:")
    return tail if sep and head.startswith("agent:") else ""


@dataclass(frozen=True)
class SessionState:
    exists: bool
    ended: bool = False
    source: str = ""
    started_at: float = 0.0


class Homes:
    """Where each profile lives: ``root`` is the home of the gateway (profile ``default``)."""

    def __init__(self, root: Path | str, own_home: Path | str | None = None, own_profile: str = ""):
        self.root = Path(root)
        self.own_home = Path(own_home) if own_home else None
        self.own_profile = own_profile or ROOT_PROFILE

    @classmethod
    def detect(cls, own_home: Path | str | None, owner_home: Path | str | None, own_profile: str) -> "Homes":
        """The root from the profile's home as Hermes names it (the plugin manager's ``owner_home``, which
        stays ``<root>/profiles/<name>`` when that directory is a link), else from the own home, else
        ``$HERMES_HOME`` / ``~/.hermes``. ``owner_home`` is the profile's own home, not the gateway's:
        for every profile but ``default`` the root is two levels up."""
        for home in (owner_home, own_home):
            if home and Path(home).parent.name == "profiles":
                return cls(Path(home).parent.parent, own_home or home, own_profile)
        if owner_home or own_home:
            return cls(owner_home or own_home, own_home or owner_home, own_profile)
        return cls(Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes"), None, own_profile)

    def home(self, profile: str) -> Path:
        if not profile or profile == ROOT_PROFILE:
            return self.root
        return self.root / "profiles" / profile

    def profiles(self) -> list[str]:
        out = [ROOT_PROFILE]
        with contextlib.suppress(OSError):
            out += sorted(p.name for p in (self.root / "profiles").iterdir() if (p / "config.yaml").exists())
        return out

    def data_dir(self, profile: str) -> Path:
        return self.home(profile) / "plugin-data" / PLUGIN_NAME

    def shared_dir(self) -> Path:
        """The root profile's data dir: files every instance reads and writes (handoffs)."""
        return self.data_dir(ROOT_PROFILE)

    # ------------------------------------------------------------------ sessions

    def session_state(self, profile: str, session_id: str) -> SessionState:
        """A session's row in the profile's state.db (read-only). Unknown or unreadable: not there."""
        db = self.home(profile) / "state.db"
        if not session_id or not db.exists():
            return SessionState(False)
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            try:
                row = con.execute("SELECT ended_at, source, started_at FROM sessions WHERE id = ?", (session_id,)).fetchone()
            finally:
                con.close()
        except sqlite3.Error:
            log.debug("paseo-bridge: reading %s failed", db, exc_info=True)
            return SessionState(False)
        if row is None:
            return SessionState(False)
        return SessionState(True, ended=row[0] is not None, source=str(row[1] or ""), started_at=float(row[2] or 0))

    def first_prompt(self, profile: str, session_id: str) -> str:
        db = self.home(profile) / "state.db"
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            try:
                row = con.execute("SELECT content FROM messages WHERE session_id = ? AND role = 'user' "
                                  "ORDER BY id LIMIT 1", (session_id,)).fetchone()
            finally:
                con.close()
        except sqlite3.Error:
            return ""
        return str(row[0] or "") if row else ""

    def profile_of_session(self, session_id: str, prefer: str = "") -> str:
        """Which profile's state.db holds this session id ("" when none does)."""
        order = [prefer] if prefer else []
        order += [p for p in self.profiles() if p != prefer]
        for profile in order:
            if self.session_state(profile, session_id).exists:
                return profile
        return ""

    # ------------------------------------------------------------------ bridges

    def bridge_live(self, profile: str, now: float | None = None) -> bool:
        """Does the bridge run in a session host for this profile? Its wake-state file is rewritten at
        least every heartbeat while it does."""
        path = self.data_dir(profile) / WAKE_FILE
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            beat = float(doc.get("heartbeat_seconds") or 30)
            return (now or time.time()) - float(doc.get("updated_at") or 0) <= LIVE_HEARTBEATS * beat
        except (OSError, ValueError, TypeError, AttributeError):
            return False


# ---------------------------------------------------------------------- one-shot handoffs

GLOBAL_WITH_VALUE = {"-p", "--profile", "--home", "--config"}
PREFIX_WORDS = {"exec", "nohup", "env", "command", "time", "(", "{", "then", "do", "else"}
SEPARATORS = {";", "&&", "||", "|", "&"}
CAT_FILE = re.compile(r"""^\$\(\s*cat\s+(?:--\s+)?['"]?([^'"()\s]+)['"]?\s*\)$""")
MAX_PROMPT = 4000
HANDOFF_HOURS = 24.0
MATCH_WINDOW = 180.0


def _tokens(cmd: str) -> list[str]:
    lexer = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return []


def hermes_runs(cmd: str) -> list[dict]:
    """``hermes [-p <profile>] chat -q <prompt>`` runs in a shell command: [{profile, prompt}]. Only runs
    with a query (they write a session); the root profile counts as ``default``."""
    tok = _tokens(cmd)
    runs = []
    for i, t in enumerate(tok):
        if t.rsplit("/", 1)[-1] != "hermes":
            continue
        k = i - 1
        while k >= 0 and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok[k]) or tok[k] in PREFIX_WORDS):
            k -= 1
        if k >= 0 and tok[k] not in SEPARATORS:
            continue
        profile, j = "", i + 1
        while j < len(tok) and tok[j] not in SEPARATORS and tok[j] != "chat":
            w = tok[j]
            m = re.match(r"^(--profile|-p)=(.*)$", w)
            if m:
                profile = m.group(2)
            elif w in GLOBAL_WITH_VALUE:
                if w in ("-p", "--profile") and j + 1 < len(tok):
                    profile = tok[j + 1]
                j += 1
            elif not w.startswith("-"):
                j = len(tok)
                break
            j += 1
        if j >= len(tok) or tok[j] != "chat":
            continue
        prompt = None
        m_ = j + 1
        while m_ < len(tok) and tok[m_] not in SEPARATORS:
            w = tok[m_]
            m = re.match(r"^(--query|--query-file|-q)=(.*)$", w, re.S)
            flag, val = (m.group(1), m.group(2)) if m else (w, tok[m_ + 1] if m_ + 1 < len(tok) else None)
            if flag in ("-q", "--query", "--query-file"):
                if not m:
                    m_ += 1
                if flag == "--query-file" and val:
                    val = "$(cat " + val + ")"
                prompt = val
            m_ += 1
        if prompt is None:
            continue
        runs.append({"profile": profile or ROOT_PROFILE, "prompt": prompt})
    return runs


def resolve_prompt(prompt: str, cwd: str = "") -> str:
    """The prompt text; ``$(cat file)`` is read from the file (as the shell will)."""
    m = CAT_FILE.match(prompt.strip())
    if not m:
        return prompt[:MAX_PROMPT]
    path = Path(os.path.expanduser(m.group(1)))
    if not path.is_absolute() and cwd:
        path = Path(cwd) / path
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            return f.read(MAX_PROMPT)
    except OSError:
        return ""


def _norm(text: str) -> str:
    return " ".join(text.split())[:MAX_PROMPT]


def _digest(text: str) -> str:
    return hashlib.sha256(_norm(text).encode("utf-8")).hexdigest()[:32]


class Handoffs:
    """A small shared file: which session started which one-shot chat of which profile, and when.

    Written by the instance of the starting session's profile, read by the instance of the chat's
    profile. Entries live a day. Prompts are kept only as a hash."""

    def __init__(self, path: Path, clock=time.time):
        self.path = Path(path)
        self.clock = clock

    @contextlib.contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_suffix(".lock")
        fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _read(self) -> list[dict]:
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
            return [e for e in doc.get("handoffs") or [] if isinstance(e, dict)]
        except (OSError, ValueError, AttributeError):
            return []

    def _write(self, entries: list[dict]) -> None:
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "handoffs": entries}, f)
        os.replace(tmp, self.path)

    def record(self, *, child_profile: str, prompt: str, parent_session_key: str, parent_session_id: str,
               parent_profile: str) -> None:
        now = self.clock()
        entry = {"at": now, "child_profile": child_profile, "prompt_sha": _digest(prompt) if prompt else "",
                 "parent_session_key": parent_session_key, "parent_session_id": parent_session_id,
                 "parent_profile": parent_profile}
        try:
            with self._locked():
                keep = [e for e in self._read() if now - float(e.get("at") or 0) < HANDOFF_HOURS * 3600]
                self._write([*keep, entry][-500:])
        except OSError:
            log.debug("paseo-bridge: recording a handoff failed", exc_info=True)

    def find(self, *, child_profile: str, started_at: float, prompt: str) -> dict | None:
        """The handoff that started a one-shot chat of ``child_profile`` at ``started_at``: the one with
        the same prompt within the window, else the only one in the window."""
        pool = [e for e in self._read()
                if e.get("child_profile") == child_profile
                and -5.0 <= started_at - float(e.get("at") or 0) <= MATCH_WINDOW]
        if not pool:
            return None
        if prompt:
            sha = _digest(prompt)
            same = [e for e in pool if e.get("prompt_sha") == sha]
            if same:
                return max(same, key=lambda e: float(e.get("at") or 0))
        return pool[0] if len(pool) == 1 else None
