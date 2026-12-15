"""Install cocomem into Antigravity: an MCP server entry, the cocomem skill, and a section
in the global rules file.

Antigravity's app, IDE and CLI read one configuration, under the Gemini home: the MCP
servers in ``config/mcp_config.json``, skills in ``config/skills``, and ``GEMINI.md`` as a
rule that is always on. Gemini CLI reads that ``GEMINI.md`` too, so the section is the one
``cocomem install gemini-cli`` adds, there once for both; it goes when neither is installed.
"""

from __future__ import annotations

from pathlib import Path

from cocomem.integrations import _mcp_json
from cocomem.integrations._files import (
    install_md_section,
    read_text,
    uninstall_md_section,
    write_text,
)
from cocomem.integrations.claude_code import skill_text

SERVER_NAME = _mcp_json.SERVER_NAME
SERVER = _mcp_json.SERVER
_CONFIG = "config"
RULES_FILE = "GEMINI.md"


def folder_for_root(root: Path) -> Path:
    """An Antigravity source is a data folder of the Gemini home, such as
    ``~/.gemini/antigravity``; the configuration is under the Gemini home, its parent."""
    return root.parent


def _mcp_path(folder: Path) -> Path:
    return folder / _CONFIG / "mcp_config.json"


def _skill_path(folder: Path) -> Path:
    return folder / _CONFIG / "skills" / "cocomem" / "SKILL.md"


def _record_path(folder: Path) -> Path:
    """What install created in ``mcp_config.json``, so that uninstall removes only that."""
    return folder / _CONFIG / "skills" / "cocomem" / "install.json"


def install(folder: Path) -> list[str]:
    """Add the MCP server, the skill and the rules section. Safe to run twice. Returns
    what it did."""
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
    line = install_md_section(folder / RULES_FILE)
    if line is not None:
        done.append(line)
    _mcp_json.write_record(_record_path(folder), created)
    return done


def uninstall(folder: Path) -> list[str]:
    """Remove what install added: the server entry it made, the skill, and the section
    unless Gemini CLI still uses it."""
    from cocomem.integrations import gemini_cli  # it asks this module the same question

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
    rules = folder / RULES_FILE
    if not gemini_cli.is_installed(folder):
        removed = uninstall_md_section(rules)
        if removed:
            done.append(f"removed the section from {rules}")
        elif removed is None:
            done.append(f"the cocomem block in {rules} was edited; remove it by hand")
    return done


def is_installed(folder: Path) -> bool:
    return _mcp_json.has_server(_mcp_path(folder)) and _skill_path(folder).exists()
