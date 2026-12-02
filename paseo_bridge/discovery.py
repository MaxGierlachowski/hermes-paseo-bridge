"""Finding paseo-mcp without configuration: its local discovery file.

paseo-mcp 0.8+ (plugin mode, ``discovery.enabled``, on by default) writes
``$PASEO_HOME/paseo-mcp.local.json`` (default ``~/.paseo/paseo-mcp.local.json``, mode 600) with the URL of
its loopback HTTP endpoint and a generated token of scope ``read``. The bridge reads it whenever it has no
URL and token of its own, and again when the endpoint refuses the token (rotation) or moves (another
port), so an install needs no ``.env`` entry and no token to copy.

Only ``http(s)`` URLs on a loopback host are used: the file says where the bridge sends its token.
"""
from __future__ import annotations

import json
import os
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

from .config import is_loopback

FILE_NAME = "paseo-mcp.local.json"
PATH_ENV = "PASEO_MCP_DISCOVERY"


@dataclass(frozen=True)
class Endpoint:
    url: str
    token: str
    source: str  # "settings" or the discovery file's path


def discovery_path(setting: str = "auto", environ: "os._Environ[str] | dict[str, str] | None" = None) -> Path | None:
    """Where to look: an explicit path, else ``$PASEO_MCP_DISCOVERY``, ``$PASEO_HOME``, ``~/.paseo``.
    ``off`` (or empty): nowhere."""
    env = os.environ if environ is None else environ
    value = (setting or "").strip()
    if value.lower() in ("", "off", "false", "no", "none"):
        return None
    if value.lower() != "auto":
        return Path(os.path.expanduser(value))
    if env.get(PATH_ENV, "").strip():
        return Path(os.path.expanduser(env[PATH_ENV].strip()))
    home = env.get("PASEO_HOME", "").strip() or "~/.paseo"
    return Path(os.path.expanduser(home)) / FILE_NAME


def _loopback_url(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname) and is_loopback(parts.hostname or "")


def read_discovery(path: Path | None) -> "tuple[Endpoint | None, str]":
    """(endpoint, "") from the file, or (None, why not)."""
    if path is None:
        return None, "discovery off"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, f"no {path} (paseo-mcp 0.8+ with local discovery writes it)"
    except (OSError, ValueError) as exc:
        return None, f"cannot read {path}: {type(exc).__name__}"
    if not isinstance(raw, dict):
        return None, f"{path} is not a JSON object"
    url, token = raw.get("url"), raw.get("token")
    if not isinstance(token, str) or len(token) < 24:
        return None, f"{path} has no token"
    if not isinstance(url, str) or not url:
        why = raw.get("error") if isinstance(raw.get("error"), str) else ""
        return None, f"paseo-mcp is not listening ({why or 'no url in ' + str(path)})"
    if not _loopback_url(url):
        return None, f"{path} names a non-loopback URL; ignored"
    return Endpoint(url=url, token=token, source=str(path)), ""
