"""Install cocomem into Cursor: an MCP server entry in ``~/.cursor/mcp.json``, and the
cocomem skill in ``~/.cursor/skills``.

Cursor keeps its user rules in its settings, not in a file, so there is no file of always-on
instructions to add a section to. A user-level skill is the file-based place Cursor reads:
its description tells the agent when to use cocomem.
"""

from __future__ import annotations

from pathlib import Path

from cocomem.integrations import _mcp_json
from cocomem.integrations._files import read_text, write_text
from cocomem.integrations.claude_code import skill_text

SERVER_NAME = _mcp_json.SERVER_NAME
SERVER = _mcp_json.SERVER


def cursor_home() -> Path:
    return Path.home() / ".cursor"


def folder_for_root(root: Path) -> Path:
    """Cursor's chats are in its user folder; its MCP servers and skills in ``~/.cursor``,
    which the database path does not lead to."""
    return cursor_home()


def _mcp_path(folder: Path) -> Path:
    return folder / "mcp.json"


def _skill_path(folder: Path) -> Path:
    return folder / "skills" / "cocomem" / "SKILL.md"


def _record_path(folder: Path) -> Path:
    """What install created in ``mcp.json``, so that uninstall removes only that."""
    return folder / "skills" / "cocomem" / "install.json"


def install(folder: Path) -> list[str]:
    """Add the MCP server and write the skill. Safe to run twice. Returns what it did."""
    done: list[str] = []
    # Raises before anything is written.
    created, line = _mcp_json.add_server(
        _mcp_path(folder), _mcp_json.load_record(_record_path(folder))
    )
    if line is not None:
        done.append(line)
    skill = _skill_path(folder)
    if read_text(skill) != skill_text():
        write_text(skill, skill_text())
        done.append(f"wrote {skill}")
    _mcp_json.write_record(_record_path(folder), created)
    return done


def uninstall(folder: Path) -> list[str]:
    """Remove what install added: the server entry it made, and the skill."""
    done: list[str] = []
    line = _mcp_json.remove_server(_mcp_path(folder), _mcp_json.load_record(_record_path(folder)))
    if line is not None:
        done.append(line)
    skill = _skill_path(folder)
    if skill.exists():
        skill.unlink()
        done.append(f"removed {skill}")
    _record_path(folder).unlink(missing_ok=True)
    try:
        skill.parent.rmdir()
    except OSError:
        pass  # not empty, or not there
    return done


def is_installed(folder: Path) -> bool:
    return _mcp_json.has_server(_mcp_path(folder)) and _skill_path(folder).exists()
