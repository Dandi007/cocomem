# cocomem for Claude

This plugin adds the **cocomem** skill to Claude. The skill teaches Claude to search and read the history of past coding-agent sessions on this machine (Claude Code, Codex, Gemini CLI, opencode, Cursor and Antigravity) with the `cocomem` command: what you asked and decided earlier, why a file was changed, how something was fixed before, which commands work in a project, and where unfinished work stopped.

## What it runs

The skill runs the `cocomem` command line tool, which must already be set up on this machine; the cocomem project page explains how to get it and how `cocomem init` chooses which session logs to index. The tool reads the session logs that coding agents already write to disk and keeps a SQLite full-text index beside them. Your logs and the index stay on the machine: nothing of them is uploaded, and no model or embedding service is called. The CocoIndex engine underneath sends a few anonymous usage events when the tool's background process starts; the cocomem project page points to what they contain and how to turn them off.

This plugin holds only the skill: no hooks, no servers, no scripts. The cocomem project also offers a fuller Claude Code plugin with two hooks, a brief of recent work when a session begins and a pointer after a context compaction. Use one or the other, not both.
