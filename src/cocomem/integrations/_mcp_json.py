"""cocomem's MCP server entry in a JSON file of an agent's: ``mcp.json`` of Cursor,
``mcp_config.json`` of Antigravity.

The file is plain JSON with the servers under ``mcpServers``. Install records what it made
there (the file, the ``mcpServers`` key, the entry), so that uninstall takes away exactly
that and a file of the user's is again what it was.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from cocomem.integrations._files import IntegrationError, dump_json, read_text, write_text

SERVER_NAME = "cocomem"
SERVER = {"command": "cocomem", "args": ["mcp"]}
_RECORD_VERSION = 1
# What install can make: the file; JSON in a file that was there with none (Antigravity
# makes its file empty); the ``mcpServers`` key; the entry.
_CREATED = ("file", "blank", "servers_key", "server")


def load(path: Path) -> tuple[str | None, dict[str, Any]]:
    """The file's text (None when there is no file) and the object it holds."""
    text = read_text(path)
    if text is None or not text.strip():
        return text, {}
    try:
        data = json.loads(text)
    except ValueError as e:
        raise IntegrationError(f"{path} is not valid JSON ({e}); nothing was changed") from e
    if not isinstance(data, dict):
        raise IntegrationError(f"{path} does not hold a JSON object; nothing was changed")
    servers = data.get("mcpServers")
    if servers is not None and not isinstance(servers, dict):
        raise IntegrationError(f"{path}: mcpServers is not an object; nothing was changed")
    return text, data


def load_record(path: Path) -> dict[str, bool]:
    """What install made, from its record; nothing when there is no record."""
    try:
        created = json.loads(path.read_text(encoding="utf-8"))["created"]
        return {key: created.get(key) is True for key in _CREATED}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return dict.fromkeys(_CREATED, False)


def write_record(path: Path, created: dict[str, bool]) -> None:
    text = json.dumps({"version": _RECORD_VERSION, "created": created}, indent=2) + "\n"
    if read_text(path) != text:
        write_text(path, text)


def add_server(path: Path, created: dict[str, bool]) -> tuple[dict[str, bool], str | None]:
    """Add the entry, unless the file has one. ``created`` is the record of an earlier
    install. Returns the record to keep and what was done, if anything. Raises before
    anything is written when the file cannot be used."""
    text, data = load(path)
    servers = data.get("mcpServers")
    if isinstance(servers, dict) and SERVER_NAME in servers:
        if created["server"]:
            return created, None
        return created, f"{path} already has an mcpServers.{SERVER_NAME} entry; left as it is"
    created = {
        "file": text is None,
        "blank": text is not None and not text.strip(),
        "servers_key": servers is None,
        "server": True,
    }
    data.setdefault("mcpServers", {})[SERVER_NAME] = dict(SERVER)
    write_text(path, dump_json(data, text))
    return created, f"added the MCP server to {path}"


def remove_server(path: Path, created: dict[str, bool]) -> str | None:
    """Remove the entry install made, with the key and the file it made for it. An entry
    that was there before, or was edited since, stays."""
    text, data = load(path)
    servers = data.get("mcpServers")
    if not (created["server"] and isinstance(servers, dict) and SERVER_NAME in servers):
        return None
    if servers[SERVER_NAME] != SERVER:
        return f"the {SERVER_NAME} entry in {path} was edited; remove it by hand"
    del servers[SERVER_NAME]
    if not servers and created["servers_key"]:
        del data["mcpServers"]
    if not data and created["file"]:
        path.unlink()
    elif not data and created["blank"]:
        write_text(path, "")
    else:
        write_text(path, dump_json(data, text))
    return f"removed the MCP server from {path}"


def has_server(path: Path) -> bool:
    try:
        _text, data = load(path)
    except (IntegrationError, OSError):
        return False
    servers = data.get("mcpServers")
    return isinstance(servers, dict) and SERVER_NAME in servers
