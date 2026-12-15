"""Install cocomem into Gemini CLI: an MCP server entry and a section in the context file.

The MCP server goes in ``settings.json`` of the Gemini home, under ``mcpServers``. Gemini
CLI reads that file as JSON with comments, so it is edited as text: the entry is put in,
or taken out, where it belongs, and the rest of the file stays as the user wrote it. The
result is parsed before it is written. The instructions go in the global context file,
``GEMINI.md`` unless ``context.fileName`` names another. Antigravity reads ``GEMINI.md`` of
the same home as a rule, so its integration shares the section (see ``antigravity.py``).

Gemini CLI passes its environment on to an MCP server, without the variables whose names
look like secrets (``*TOKEN*``, ``*KEY*``, ...). CocoIndex's usage-event variables are not
among them, so the server needs no ``env`` of its own.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from cocomem.adapters.gemini_cli import gemini_home
from cocomem.integrations._files import (
    IntegrationError,
    install_md_section,
    read_text,
    uninstall_md_section,
    write_text,
)

SERVER_NAME = "cocomem"
SERVER: dict[str, Any] = {"command": "cocomem", "args": ["mcp"]}
_SETTINGS = "settings.json"
_CONTEXT_FILE = "GEMINI.md"
_INDENT = "  "


def folder_for_root(root: Path) -> Path:
    """A Gemini CLI source is ``<Gemini home>/tmp``; the Gemini home is its parent."""
    return root.parent


def default_folder() -> Path:
    return gemini_home()


# --- JSON with comments, edited as text ------------------------------------------------------


def _blank_comments(text: str) -> str:
    """The text with each comment replaced by spaces (newlines kept): the same offsets, and
    plain JSON when the file is JSON with comments."""
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            i += 1
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                out[i] = " "
                i += 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            end = n if end < 0 else end + 2
            for j in range(i, end):
                if out[j] != "\n":
                    out[j] = " "
            i = end
        else:
            i += 1
    return "".join(out)


def _parse(path: Path, text: str) -> dict[str, Any]:
    try:
        data = json.loads(_blank_comments(text)) if text.strip() else {}
    except ValueError as e:
        raise IntegrationError(f"{path} is not valid JSON ({e}); nothing was changed") from e
    if not isinstance(data, dict):
        raise IntegrationError(f"{path} does not hold a JSON object; nothing was changed")
    return data


def _skip_space(blank: str, i: int) -> int:
    while i < len(blank) and blank[i].isspace():
        i += 1
    return i


def _string_end(blank: str, i: int) -> int:
    """The offset just after the JSON string that starts at ``i``."""
    i += 1
    while i < len(blank) and blank[i] != '"':
        i += 2 if blank[i] == "\\" else 1
    return i + 1


def _end_of_value(blank: str, i: int) -> int:
    """The offset just after the JSON value that starts at ``i``."""
    n = len(blank)
    if i < n and blank[i] == '"':
        return _string_end(blank, i)
    if i < n and blank[i] in "{[":
        depth = 0
        while i < n:
            c = blank[i]
            if c == '"':
                i = _string_end(blank, i)
                continue
            if c in "{[":
                depth += 1
            elif c in "}]":
                depth -= 1
                if depth == 0:
                    return i + 1
            i += 1
        return n
    while i < n and blank[i] not in ",}]" and not blank[i].isspace():
        i += 1
    return i


def _members(blank: str, open_brace: int) -> list[tuple[str, int, int]]:
    """The members of the object whose ``{`` is at ``open_brace``: (key, key offset, offset
    just after the value)."""
    members: list[tuple[str, int, int]] = []
    i = _skip_space(blank, open_brace + 1)
    while i < len(blank) and blank[i] == '"':
        key_end = _end_of_value(blank, i)
        key = json.loads(blank[i:key_end])
        value_start = _skip_space(blank, _skip_space(blank, key_end) + 1)  # after the colon
        value_end = _end_of_value(blank, value_start)
        members.append((key, i, value_end))
        i = _skip_space(blank, value_end)
        if i < len(blank) and blank[i] == ",":
            i = _skip_space(blank, i + 1)
    return members


def _value_start(blank: str, key_offset: int) -> int:
    return _skip_space(blank, _skip_space(blank, _end_of_value(blank, key_offset)) + 1)


def _unit(text: str) -> str:
    """The indentation of one level in the file: that of the first line that starts with a
    key, else two spaces."""
    match = re.search(r'^([ \t]+)"', text, re.MULTILINE)
    return match.group(1) if match else _INDENT


def _indented(value: Any, level: int, unit: str) -> str:
    """A JSON value as it is written ``level`` indents deep: its lines after the first get
    the indentation."""
    lines = json.dumps(value, indent=unit, ensure_ascii=False).split("\n")
    return "\n".join([lines[0], *(unit * level + line for line in lines[1:])])


def _member_text(key: str, value: Any, level: int, unit: str = _INDENT) -> str:
    return f"{unit * level}{json.dumps(key)}: {_indented(value, level, unit)}"


_NEW_FILE = "{\n" + _member_text("mcpServers", {SERVER_NAME: SERVER}, 1) + "\n}\n"


def _insert_member(text: str, open_brace: int, member: str) -> str:
    """The text with a member put first in the object at ``open_brace``."""
    blank = _blank_comments(text)
    after = _skip_space(blank, open_brace + 1)
    if blank[after] == "}":  # an empty object
        closing_indent = text[:open_brace].rsplit("\n", 1)[-1]
        closing_indent = closing_indent[: len(closing_indent) - len(closing_indent.lstrip())]
        return text[: open_brace + 1] + "\n" + member + "\n" + closing_indent + text[after:]
    return text[: open_brace + 1] + "\n" + member + "," + text[open_brace + 1 :]


def _remove_member(text: str, open_brace: int, key: str) -> str:
    """The text without the member ``key`` of the object at ``open_brace``.

    A member that install put in goes with the newline before it and a comma, so that the
    file is again what it was before.
    """
    blank = _blank_comments(text)
    members = _members(blank, open_brace)
    index = next(i for i, m in enumerate(members) if m[0] == key)
    end = members[index][2]
    after = _skip_space(blank, end)
    # Where the cut starts: after the brace, or after the comma of the member before.
    cut_from = open_brace + 1 if index == 0 else _skip_space(blank, members[index - 1][2]) + 1
    if blank[after] == ",":
        return text[:cut_from] + text[after + 1 :]
    if index == 0:  # the only member
        return text[:cut_from] + text[after:]
    # The last member: the comma before it goes with it.
    return text[: cut_from - 1] + text[end:]


def _servers_brace(blank: str) -> int | None:
    """The offset of the ``{`` of ``mcpServers``, when the file has such an object."""
    top = _skip_space(blank, 0)
    for key, offset, _end in _members(blank, top):
        if key == "mcpServers":
            start = _value_start(blank, offset)
            return start if blank[start] == "{" else None
    return None


# --- install -------------------------------------------------------------------------------


def _install_settings(path: Path) -> str | None:
    text = read_text(path)
    if text is None or not text.strip():
        write_text(path, _NEW_FILE)
        return f"added the MCP server to {path}"
    data = _parse(path, text)
    servers = data.get("mcpServers")
    if isinstance(servers, dict) and SERVER_NAME in servers:
        if servers[SERVER_NAME] == SERVER:
            return None
        return f"{path} already has an mcpServers.{SERVER_NAME} entry; left as it is"
    blank = _blank_comments(text)
    top = _skip_space(blank, 0)
    unit = _unit(text)
    if servers is None:
        new = _insert_member(text, top, _member_text("mcpServers", {SERVER_NAME: SERVER}, 1, unit))
    elif isinstance(servers, dict):
        brace = _servers_brace(blank)
        if brace is None:
            raise IntegrationError(f"cannot find mcpServers in {path}; nothing was changed")
        new = _insert_member(text, brace, _member_text(SERVER_NAME, SERVER, 2, unit))
    else:
        raise IntegrationError(f"mcpServers in {path} is not an object; nothing was changed")
    expected = {**data, "mcpServers": {SERVER_NAME: SERVER, **(servers or {})}}
    if _parse(path, new) != expected:
        raise IntegrationError(
            f"cocomem cannot add its MCP server to {path} without breaking the file; "
            "nothing was changed. Add this under mcpServers by hand:\n"
            + json.dumps({SERVER_NAME: SERVER}, indent=2)
        )
    write_text(path, new)
    return f"added the MCP server to {path}"


def _uninstall_settings(path: Path) -> str | None:
    text = read_text(path)
    if text is None:
        return None
    data = _parse(path, text)
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or SERVER_NAME not in servers:
        return None
    if servers[SERVER_NAME] != SERVER:
        return f"the mcpServers.{SERVER_NAME} entry in {path} was changed; remove it by hand"
    if text == _NEW_FILE:
        path.unlink()  # install made the file
        return f"removed the MCP server from {path}"
    blank = _blank_comments(text)
    top = _skip_space(blank, 0)
    rest = {k: v for k, v in servers.items() if k != SERVER_NAME}
    created = _member_text("mcpServers", {SERVER_NAME: SERVER}, 1, _unit(text))
    first_key, first_start, first_end = _members(blank, top)[0]
    if not rest and first_key == "mcpServers" and text[first_start:first_end] == created.lstrip():
        # Install added mcpServers, first in the file, with the entry in it: both go.
        new = _remove_member(text, top, "mcpServers")
        expected = {k: v for k, v in data.items() if k != "mcpServers"}
    else:
        brace = _servers_brace(blank)
        if brace is None:
            raise IntegrationError(f"cannot find mcpServers in {path}; nothing was changed")
        new = _remove_member(text, brace, SERVER_NAME)
        expected = {**data, "mcpServers": rest}
    if _parse(path, new) != expected:
        raise IntegrationError(
            f"cocomem cannot remove its MCP server from {path} without breaking the file; "
            f"nothing was changed. Remove mcpServers.{SERVER_NAME} by hand."
        )
    write_text(path, new)
    return f"removed the MCP server from {path}"


def _context_files(home: Path) -> list[Path]:
    """The global context files, the one install writes first: ``context.fileName`` of the
    user's settings, else ``GEMINI.md``."""
    data = _parse(home / _SETTINGS, read_text(home / _SETTINGS) or "")
    context = data.get("context")
    names = context.get("fileName") if isinstance(context, dict) else None
    if isinstance(names, str):
        names = [names]
    names = [n for n in names if isinstance(n, str) and n] if isinstance(names, list) else []
    if not names:
        return [home / _CONTEXT_FILE]
    first = _CONTEXT_FILE if _CONTEXT_FILE in names else names[0]
    return [home / first, *(home / n for n in names if n != first)]


def install(folder: Path | None = None) -> list[str]:
    """Add the MCP server and the context section. Safe to run twice. Returns what it did."""
    home = folder or default_folder()
    done = [_install_settings(home / _SETTINGS), install_md_section(_context_files(home)[0])]
    return [line for line in done if line is not None]


def uninstall(folder: Path | None = None) -> list[str]:
    """Remove the MCP server entry and the section that install added. Antigravity reads
    ``GEMINI.md`` of the same home, so the section stays there while it is installed."""
    from cocomem.integrations import antigravity  # it asks this module the same question

    home = folder or default_folder()
    done: list[str] = []
    line = _uninstall_settings(home / _SETTINGS)
    if line is not None:
        done.append(line)
    shared = home / antigravity.RULES_FILE if antigravity.is_installed(home) else None
    for path in dict.fromkeys([*_context_files(home), home / _CONTEXT_FILE]):
        if path == shared:
            continue
        removed = uninstall_md_section(path)
        if removed:
            done.append(f"removed the section from {path}")
        elif removed is None:
            done.append(f"the cocomem block in {path} was edited; remove it by hand")
    return done


def is_installed(folder: Path | None = None) -> bool:
    home = folder or default_folder()
    try:
        data = _parse(home / _SETTINGS, read_text(home / _SETTINGS) or "")
    except (IntegrationError, OSError):
        return False
    servers = data.get("mcpServers")
    return isinstance(servers, dict) and SERVER_NAME in servers
