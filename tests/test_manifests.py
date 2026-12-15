"""The files that publish cocomem to registries and plugin galleries stay in step with the
package and with what ``cocomem install`` writes.

``server.json`` is for the MCP registry, ``plugin.json`` and ``mcp.json`` the portable Agent
Plugins manifest that Codex reads, ``.claude-plugin/`` the Claude Code plugin and its
marketplace, ``gemini-extension.json`` and ``GEMINI.md`` the Gemini CLI extension.
"""

from __future__ import annotations

import json
import re
import struct
import tomllib
from pathlib import Path
from typing import Any

from cocomem import telemetry
from cocomem.integrations import _files, antigravity, claude_code, cursor, gemini_cli

ROOT = Path(__file__).resolve().parents[1]
MANIFESTS = ("plugin.json", ".claude-plugin/plugin.json", "gemini-extension.json")


def _json(name: str) -> dict[str, Any]:
    data = json.loads((ROOT / name).read_text("utf-8"))
    assert isinstance(data, dict)
    return data


def test_versions_agree() -> None:
    versions = {name: _json(name)["version"] for name in MANIFESTS}
    assert len(set(versions.values())) == 1, versions
    assert re.fullmatch(r"\d+\.\d+\.\d+", next(iter(versions.values())))


def test_names_agree() -> None:
    for name in MANIFESTS:
        assert _json(name)["name"] == "cocomem", name
    (entry,) = _json(".claude-plugin/marketplace.json")["plugins"]
    assert entry["name"] == "cocomem"
    assert entry["source"] == "./"


def test_registry_server_json() -> None:
    server = _json("server.json")
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))
    assert server["name"] == "io.github.cocoindex-io/cocomem"
    assert len(server["description"]) <= 100
    # The release workflow fills the version in from the tag.
    assert server["version"] == "0.0.0"
    (package,) = server["packages"]
    assert package["version"] == "0.0.0"
    assert package["registryType"] == "pypi"
    assert package["identifier"] == pyproject["project"]["name"]
    assert [a["value"] for a in package["packageArguments"]] == ["mcp"]
    # The registry accepts a publish only when the README on PyPI carries this line.
    readme = (ROOT / "README.md").read_text("utf-8")
    assert f"<!-- mcp-name: {server['name']} -->" in readme


def test_mcp_server_entries_match_install() -> None:
    expected = {"command": "cocomem", "args": ["mcp"]}
    assert gemini_cli.SERVER == expected
    assert cursor.SERVER == expected
    assert antigravity.SERVER == expected
    gemini = _json("gemini-extension.json")
    assert gemini["mcpServers"] == {gemini_cli.SERVER_NAME: gemini_cli.SERVER}
    assert gemini["contextFileName"] == "GEMINI.md"
    # The portable plugin's server turns CocoIndex's usage events off: Hermes's catalog wants
    # them opt-in, and Hermes starts the server with a filtered environment.
    portable = {"type": "stdio", **expected, "env": {telemetry.ENV_DISABLE: "1"}}
    assert _json("mcp.json")["mcpServers"] == {"cocomem": portable}


def test_claude_plugin_hooks_match_install() -> None:
    hooks = _json(".claude-plugin/plugin.json")["hooks"]
    found = {
        event: [hook["command"] for entry in entries for hook in entry["hooks"]]
        for event, entries in hooks.items()
    }
    assert found == {event: [command] for event, command in claude_code.HOOKS.items()}


def test_gemini_context_is_the_instructions() -> None:
    assert (ROOT / "GEMINI.md").read_text("utf-8") == _files.INSTRUCTIONS


def test_glama_names_maintainers() -> None:
    assert _json("glama.json")["maintainers"]


DIRECTORY = ROOT / "plugins" / "cocomem"
# Anthropic's directory lets only Verified organizations ship these in a plugin's text.
LAUNCHERS = ("uv tool install", "pip install", "pipx", "uvx", "npx", "curl", "wget")
# Its automated review also refuses install steps, web addresses outside the manifest's
# ``homepage`` field, email addresses, and prose that names the README, the license or that
# field: naming them lifts the exemption those places have for web addresses.
POLICY_WORDS = ("install", "download", "http", "readme", "license", "homepage", "@")


def test_directory_plugin_is_the_skill_alone() -> None:
    """The copy submitted to Anthropic's directory ships the skill and nothing that runs.

    Command hooks and files other than text and images are accepted there only from Verified
    organizations, so this folder holds the skill, its manifest, the icon, a README and the
    license, and the hooks stay with the root plugin and ``cocomem install claude-code``.
    """
    manifest = json.loads((DIRECTORY / ".claude-plugin" / "plugin.json").read_text("utf-8"))
    root = _json(".claude-plugin/plugin.json")
    assert manifest["name"] == "cocomem"
    assert manifest["version"] == root["version"]
    assert manifest["license"] == root["license"]
    for key in ("hooks", "mcpServers", "commands", "agents", "lspServers"):
        assert key not in manifest, key
    assert not any(word in manifest["description"].lower() for word in POLICY_WORDS)
    assert manifest["author"] == {"name": "CocoIndex"}
    links = {key for key, value in manifest.items() if isinstance(value, str) and "://" in value}
    assert links == {"homepage"}
    skill = (DIRECTORY / "skills" / "cocomem" / "SKILL.md").read_text("utf-8")
    assert skill == (ROOT / "skills" / "cocomem" / "SKILL.md").read_text("utf-8")
    assert (DIRECTORY / "LICENSE").read_bytes() == (ROOT / "LICENSE").read_bytes()
    files = sorted(p.relative_to(DIRECTORY).as_posix() for p in DIRECTORY.rglob("*") if p.is_file())
    assert files == [
        ".claude-plugin/icon.png",
        ".claude-plugin/plugin.json",
        "LICENSE",
        "README.md",
        "skills/cocomem/SKILL.md",
    ]


def test_directory_plugin_readme_and_icon() -> None:
    readme = (DIRECTORY / "README.md").read_text("utf-8")
    prose = re.sub(r"```.*?```", "", readme, flags=re.S)
    # The directory wants at least 40 words outside code blocks and none of the words its
    # automated review refuses.
    assert len(prose.split()) >= 40
    assert not any(word in readme.lower() for word in POLICY_WORDS)
    # cocomem sends nothing of its own, but CocoIndex in the daemon does: the README says so.
    assert "network connection is made" not in prose
    assert "anonymous usage events" in prose
    icon = (DIRECTORY / ".claude-plugin" / "icon.png").read_bytes()
    assert icon[:8] == b"\x89PNG\r\n\x1a\n" and icon[12:16] == b"IHDR"
    width, height = struct.unpack(">II", icon[16:24])
    # A square PNG, 512 to 2048 px on each side, under 2 MB.
    assert width == height and 512 <= width <= 2048, (width, height)
    assert len(icon) < 2 * 1024 * 1024


def test_codex_interface() -> None:
    """Codex and the Codex plugin lists read the interface from the portable manifest."""
    interface = _json("plugin.json")["extensions"]["com.openai"]["interface"]
    assert interface["displayName"] == "cocomem"
    assert 0 < len(interface["shortDescription"]) <= 64
    icon = ROOT / interface["composerIcon"]
    assert icon.is_file() and icon.suffix == ".svg"
    # The lists refuse an icon over 50 KB.
    assert icon.stat().st_size <= 50 * 1024
