# Session file formats

Reference for the adapters in [design.md](design.md), section 4. It records the structure of real session logs: field names and value types only, taken from samples written by Claude Code and Codex in late 2026, and by Gemini CLI, opencode, Cursor and Antigravity in 2026 (each section says what it was checked against). It contains no session content. None of these formats is documented by its vendor, so treat this as observed, not guaranteed. Adapters must ignore fields and record types they do not know.

## Claude Code

**Location.** `<profile>/projects/<cwd-slug>/<session-uuid>.jsonl`. Subagent transcripts: `<profile>/projects/<cwd-slug>/<session-uuid>/subagents/agent-<agent-id>.jsonl`, and `.../subagents/workflows/<wf-id>/agent-<agent-id>.jsonl`. Next to a subagent file there may be `agent-<agent-id>.meta.json` with `{agentType, description, name, toolUseId, spawnDepth, ...}`.

**Framing.** One JSON object per line. Files are appended to. Every file in the sample ends with a newline and every line parses.

**Record types.** The top-level `type` field. Only `user` and `assistant` records carry conversation content.

| Type | Use in cocomem |
|---|---|
| `user`, `assistant` | Events |
| `custom-title` `{customTitle, sessionId}` | Session title (wins over `ai-title`) |
| `ai-title` `{aiTitle, sessionId}` | Session title |
| `pr-link` `{prNumber: int, prUrl, prRepository, timestamp, sessionId}` | A `link` event and a link of kind `pr`. The same record repeats many times in one file; only the first one of each pull request gives an event |
| `agent-name` `{agentName, sessionId}` | `sessions.agent_name` |
| `system` (subtypes `compact_boundary`, `stop_hook_summary`, `informational`, `api_error`, `local_command`, `turn_duration`) | Not used |
| `attachment` (about 40 subtypes in `attachment.type`, such as `hook_success`, `total_tokens_reminder`, `skill_listing`, `instructions`) | Not used |
| `api-request`, `api-request-blob`, `api-request-shape` | **Must be skipped.** They repeat message content that is already in `user` and `assistant` records |
| `last-prompt`, `queue-operation`, `mode`, `permission-mode`, `atis-latch`, `bridge-session`, `session-owner`, `frame-link`, `tools-used`, `file-history-snapshot`, `file-history-delta`, `cost-state`, `data-flow-records`, `data-flow-incomplete`, `artifact-comment-monitor`, `artifact-autoreact-ledger`, `started`, `result`, `derived-from`, `summary`, and types that start with `reduce-` | Known, not used |

Any other type counts as unknown.

**Common fields of `user` and `assistant` records.** `uuid`, `parentUuid`, `timestamp` (ISO 8601, UTC), `sessionId`, `cwd`, `gitBranch`, `version`, `isSidechain` (true in subagent transcripts), `entrypoint`, `userType`, `message`. In a subagent transcript, `sessionId` is the parent's id and `agentId` is the agent's id.

**`assistant` record.** `message` is `{id, role, model, content: [block], stop_reason, usage, ...}`. Blocks:

- `{type: "text", text}`
- `{type: "thinking", thinking, signature}`. `thinking` is often empty; `signature` is opaque and long.
- `{type: "tool_use", id, name, input: {...}}`

**`user` record.** `message.content` is a string, or a list of blocks:

- `{type: "text", text}`
- `{type: "tool_result", tool_use_id, content: str | [{type: "text", text} | {type: "image", ...}], is_error?: bool}`. `is_error` is absent on about a quarter of results; treat absent as false.
- `{type: "image", source: {...}}`. Skip.

Flags on a `user` record that decide the event kind:

| Signal | Meaning |
|---|---|
| `isCompactSummary: true` | The summary written by context compaction |
| `isMeta: true` | Written by the harness |
| `origin: {kind}` | `human` for typed input. `peer` for a message from another agent. Other kinds seen: `task-notification`, `coordinator`. Older records have no `origin`, and neither has a message that came through the SDK |
| `promptSource` | `typed` for typed input, `system` for text the harness sent. It may be absent |

**Text of a `user` record.** When the fields above do not decide, the text does. The harness often puts its own text in front of what the user typed, in the same string. So only the start of the text is harness text:

- A closed block `<tag ...>...</tag>` at the start, when the tag is one the harness writes: `system-reminder`, `ide_opened_file`, `ide_selection`, `command-name`, `command-message`, `command-args`, `local-command-stdout`, `local-command-stderr`, `local-command-caveat`, `task-notification`, `side-sessions-event`, `ci-monitor-event`, `create-pr-command`. Several can follow one another.
- A paragraph at the start that begins with `[Referenced session:`. It ends at the first blank line. Several can follow one another.

What follows these is the user's text, with three exceptions:

| The rest of the text | Meaning |
|---|---|
| Empty | The record holds only harness text |
| Starts with `[Message from session:` | A message another session sent |
| Starts with `[Request interrupted by` | A note of the harness |

Any other tag, and any other text in brackets (`[Image: ...]`, for example), is text the user typed.

**Slash commands.** A command the user typed is stored as wrappers with no text after them: `<command-name>/name</command-name>`, `<command-message>name</command-message>` and, when the command has arguments, `<command-args>args</command-args>`. cocomem stores the command as the prompt `/name args`.

A `user` record with tool results also has `toolUseResult`, a structured copy of the result (for `Bash`: `{stdout, stderr, interrupted, isImage, noOutputExpected}`; for `Edit`: `{filePath, oldString, newString, originalFile, structuredPatch, ...}`). cocomem reads the `tool_result` block, not this copy, with one exception: for a `Bash` call that changed files, `toolUseResult` may have `bashEditDiff: {files: [{filePath, hunks: [...]}], moreFiles: int, changedFiles: [str]}`. The changed files are the union of `files[].filePath` and `changedFiles`. This is the only record of a file that a shell command edited.

**Who started a session.** A subagent transcript is started by an agent. For a main session, the first record that holds a prompt says that the user started it when it has `origin.kind == "human"` or `promptSource == "typed"`. Without either, the log does not say.

**Tool inputs used for extraction.**

| Tool | Input fields |
|---|---|
| `Bash` | `command`, `description`, `timeout?` |
| `Read` | `file_path`, `offset?`, `limit?` |
| `Edit` | `file_path`, `old_string`, `new_string`, `replace_all?` |
| `Write` | `file_path`, `content` |
| `NotebookEdit` | `notebook_path`, ... |
| MCP tools | Name is `mcp__<server>__<tool>` |

## Codex

**Location.** `<codex home>/sessions/YYYY/MM/DD/rollout-<YYYY-MM-DDTHH-MM-SS>-<uuid>.jsonl`. Older sessions are compressed in place to `.jsonl.zst`. `<codex home>/archived_sessions/` has the same layout. Files named `rollout-<date>-<uuid>.json` directly under `sessions/` are a 2025 format and are not indexed.

**Framing.** One JSON value per line. A few lines are bare numbers, not objects; skip them. Each object is `{timestamp, type, payload, ordinal?}`.

**Record types.** `type`, and `payload.type` where the payload has one.

| Type | Payload fields used |
|---|---|
| `session_meta` | `id`, `timestamp`, `cwd`, `git?: {branch, commit_hash, repository_url}`, `parent_thread_id?`, `forked_from_id?`, `agent_nickname?`, `thread_source?`, `originator`, `cli_version` |
| `turn_context` | `cwd`, `model` |
| `response_item` / `message` | `role` (`user`, `assistant`, `developer`), `content: [{type: "input_text" \| "output_text", text}]` |
| `response_item` / `reasoning` | `summary: [{type, text}]` (often empty); `encrypted_content` is opaque |
| `response_item` / `function_call` | `name`, `namespace?`, `arguments` (a JSON string), `call_id` |
| `response_item` / `function_call_output` | `call_id`, `output: str \| [{type, text}]` |
| `response_item` / `custom_tool_call` | `name` (for example `exec`), `input` (a string), `call_id` |
| `response_item` / `custom_tool_call_output` | `call_id`, `output: str \| [{type, text}]` |
| `response_item` / `agent_message` | `author: str`, `recipient: str`, `content: [{type: "input_text", text} \| {type: "encrypted_content", ...}]`. A message one agent sent to another. Only the `input_text` items are readable |
| `event_msg` / `item_completed` | `item`, with `item.type` one of `CommandExecution`, `FileChange`, `McpToolCall`, `UserMessage`, `AgentMessage`, `Reasoning`, `Extension`, `SubAgentActivity`, `WebSearch`, `ContextCompaction`. See below. Mid-2026 files have no `CommandExecution` items, so those sessions give no `commands` rows |
| `event_msg` / `task_started`, `task_complete`, `turn_aborted`, `token_count`, `thread_settings_applied` | Not used. `task_complete.last_agent_message` repeats the final assistant message |
| `compacted` | `message`: the summary that replaced earlier turns in the model's context. Also `replacement_history`, `window_number`. Seen in mid-2026 files |
| `token_usage_record`, `world_state`, `inter_agent_communication_metadata`, `response_item` / `additional_tools`, `response_item` / `configuration_update`, `response_item` / `tool_search_call`, `response_item` / `tool_search_output` | Known, not used |

**User messages.** A `message` with role `user` holds typed input, with harness text in front of it in some records. The rule is the one of Claude Code: closed blocks at the start with a tag the harness writes, and `[Referenced session:` paragraphs, are harness text, and the rest is the user's. The tags are `environment_context`, `recommended_plugins`, `skill`, `guardian_tool_descriptions`, `turn_aborted`, `subagent_notification`, `user_instructions`. A rest that starts with `[Message from session:` is a message another session sent. Role `developer` is harness text and is skipped.

**Who started a thread.** `session_meta.thread_source` is `user` for a thread the user started. A thread with `parent_thread_id`, or with `thread_source` `subagent` or `guardian_review`, was started by an agent. A header may have no `thread_source`; then the log does not say.

**Completion items.** `event_msg` / `item_completed` records repeat what happened in a structured form. cocomem uses two types:

- `CommandExecution`: `{id, process_id, command: [str], cwd, parsed_cmd: [...], source, status: "completed" | "failed", aggregated_output, exit_code: int, duration}`. In the sample, `command` is always three elements: a shell path, `-lc` (rarely `-c`), and the command text. `id` starts with `exec-`.
- `FileChange`: `{id, changes: {<absolute path>: {type, content?, ...}}, status, stdout, stderr}`. `type` is `add` for a new file, `update` for a changed one and `delete` for a removed one. `status` is `completed` when the change was applied; any other value means it was not.

**No link between tool calls and completion items.** In the sample, no `CommandExecution` id equals a `call_id` of a tool call. The `exec` tool's `input` is a multi-line script, not one command. So cocomem takes commands and file changes from the completion items, as events of kind `command` and `file_change`, and does not pair them with tool calls.

## Gemini CLI

Observed in session files written by Gemini CLI in 2026, and checked against its source (`packages/core/src/services/chatRecordingService.ts` and `chatRecordingTypes.ts`). Field names and value types only.

**Location.** `<Gemini home>/tmp/<project>/chats/`. The Gemini home is `~/.gemini`, or `$GEMINI_CLI_HOME/.gemini`. `<project>` is the project's short name, with a `.project_root` file that holds the project path, or, in older versions, the SHA-256 (hex) of the project path. `<Gemini home>/projects.json` is `{projects: {<path>: <short name>}}`. After the move to short names the same session files can be in both folders. `tmp/bin/` holds tools, not sessions.

| File | What it is |
|---|---|
| `chats/session-<YYYY-MM-DDTHH-MM>-<first 8 characters of the session id>.jsonl` | A main session. With a collision the name has `-<n>` before the short id |
| `chats/<parent session id>/<session id>.jsonl` | A subagent's session |
| `chats/session-<...>.json` | The older form: one JSON document. When such a session is resumed, Gemini CLI writes it again as `<name>.jsonl` next to it |
| `*.jsonl.unreadable-<ms>`, `*.jsonl.tmp-<pid>` | Kept or temporary copies; not sessions |

cocomem names a session by its file name without the extension, so both forms and both folders give one session, and prefers the `.jsonl` form in the named folder. The session id stored is the log's `sessionId`, when the file name holds its first characters.

**The header.** `{sessionId, projectHash, startTime, lastUpdated, kind?, summary?, directories?: [str], memoryScratchpad?}`. `projectHash` is the SHA-256 of the project path. `kind` is `main` or `subagent`; older files have none. `summary` is a short title Gemini CLI writes. `directories` (the workspace folders) is set for a subagent. The log does not hold the working directory; cocomem takes it from `.project_root`, from `projects.json` by the hash, or from `directories[0]`.

**The document form.** The header fields and `messages: [message]`. The whole file is written again on each change, so a read can see half a file.

**The log form.** One JSON object per line, appended to. The first line is the header. Then:

| Line | Meaning |
|---|---|
| A message (has `id` and `type`) | A new message, or a message again in full after it changed: it replaces the earlier one in its place |
| `{$set: {...}}` | Changes header fields. With `messages`, replaces every message |
| `{$patch: {id?, content?, toolCalls?: [{id, result}], updates?: [{id, content?, toolCalls?}], removeIds?: [str], orderIds?: [str]}}` | Changes the content or tool results of messages, removes messages, or moves the listed ones to the end in that order |
| `{$rewindTo: <message id>}` | Removes that message and every message after it (all of them when the id is unknown) |

`decode` replays the log as Gemini CLI does when it loads a session, and gives line 0 the header and each later line one message as it is at the end. `read --raw` shows these lines.

**Messages.** `{id, timestamp, type, content, displayContent?}`. `content` and `displayContent` are a string or a list of parts (`{text}`; other parts, such as `inlineData`, have no text).

| `type` | Use in cocomem |
|---|---|
| `user` | A prompt, or a task in a subagent's session. When `displayContent` is there, it is what the user typed (a slash command such as `/generate '...'`) and `content` is the prompt the CLI sent for it: an `injected` block |
| `gemini` | `content` is the answer. Also `thoughts: [{subject, description, timestamp}]` (each a `thinking` block), `toolCalls`, `tokens: {input, output, cached, thoughts?, tool?, total}`, `model` |
| `info`, `error`, `warning` | Notes the UI showed. Known, not used |

Any other `type` counts as unknown.

**Tool calls.** `{id, name, args: {...}, status, timestamp, result?, resultDisplay?, displayName?, description?, renderOutputAsMarkdown?, agentId?}`. `status` is `success`, `error` or `cancelled` once the call is done. `result` is a list of parts; the `functionResponse` part is `{id, name, response: {output?: str, error?: str}}`. `resultDisplay` is the text the UI showed, or an object (a subagent's progress: `{isSubagentProgress, agentName, recentActivity, state, result, terminateReason}`).

| Tool | Input fields | cocomem |
|---|---|---|
| `run_shell_command` | `command`, `description?`, `dir_path?`, `is_background?` | A command |
| `read_file` | `file_path` (older: `absolute_path`), `start_line?`, `end_line?` | A read |
| `write_file` | `file_path`, `content` | A write |
| `replace` | `file_path`, `old_string`, `new_string`, `instruction?`, `allow_multiple?` | An edit |
| `read_many_files` | `include: [path or glob]`, `exclude?` | A read of each entry that is not a glob |
| `list_directory`, `glob`, `grep_search`, `google_web_search`, `web_fetch`, `write_todos`, `activate_skill`, `ask_user`, `invoke_agent`, `get_internal_docs`, ... | | Tool calls only |
| MCP tools | Named `mcp_<server>_<tool>` | Tool calls; `mcp_cocomem_*` output is not stored |

A subagent can also be called as a tool named after it (`cli_help`, for example).

## opencode

**Location.** One SQLite database for all sessions: `opencode.db` in opencode's data folder, `$XDG_DATA_HOME/opencode`, by default `~/.local/share/opencode` on Linux and macOS alike (opencode uses the XDG folders on every platform). A release channel other than `latest` and `beta` writes `opencode-<channel>.db` next to it; `OPENCODE_DB` can name another file. A source root is one database file. Observed with opencode 1.3 (sessions written by 1.2.10 to 1.2.25 and migrated). Older versions kept JSON files under `storage/session`, `storage/message` and `storage/part`; opencode migrates them into the database, and the sample has no such folders left (only `storage/migration` and `storage/session_diff`).

**Framing.** The database is in WAL mode and opencode writes it while it runs. cocomem opens it read-only (not immutable, which would miss the write-ahead log) and never writes to it. It exports one session as JSON Lines, and `seq` counts those lines:

1. `{type: "session", session: {...}}`: the session row's columns `id`, `project_id`, `workspace_id`, `parent_id`, `slug`, `directory`, `title`, `version`, `share_url`, `time_created`, `time_updated`, `time_compacting`, `time_archived`, and the project's `worktree` and `vcs` as `project_worktree`, `project_vcs`. The diff summary, revert state and permission rules are left out.
2. Each message, ordered by `(time_created, id)`: `{type: "message", id, time_created, time_updated, data}`, followed by its parts ordered by `id` (the order opencode reads them in): `{type: "part", id, message_id, time_created, time_updated, data}`. `data` is the parsed JSON of the column, or the text when it is not JSON.

A session's version, for change detection, is the session's `time_updated` with the count and latest `time_updated` of its messages and of its parts: one grouped query per table.

**Tables.** Times are epoch milliseconds.

| Table | Columns used |
|---|---|
| `project` | `id`, `worktree` (the checkout), `vcs` (`git`) |
| `session` | `id` (`ses_…`), `project_id`, `parent_id` (set for a subagent session), `directory` (the working directory), `title`, `version` (opencode version), `time_created`, `time_updated` |
| `message` | `id` (`msg_…`), `session_id`, `time_created`, `time_updated`, `data` |
| `part` | `id` (`prt_…`, ascending in time), `message_id`, `session_id`, `time_created`, `time_updated`, `data` |

Also present, not used: `session_share`, `workspace`, `permission`, `todo`, `account`, `account_state`, `control_account`, `__drizzle_migrations`.

**Message `data`.** `role` is `user` or `assistant`.

- `user`: `{role, time: {created}, agent?, model?: {providerID, modelID}, summary?: {diffs}, ...}`. No field says who sent it.
- `assistant`: `{role, time: {created, completed?}, parentID, modelID, providerID, mode, agent, path: {cwd, root}, summary?: bool, cost, tokens: {...}, finish?, error?: {name, data}}`. `summary: true` marks the message that holds a compaction summary (its `agent` is `compaction`). `agent` is `build` or `plan` in a main session, and the subagent's name (`general`, `explore`, ...) in a subagent session.

**Part `data`.** `type` decides.

| Type | Fields | Use in cocomem |
|---|---|---|
| `text` | `text`, `synthetic?`, `ignored?`, `time?: {start, end?}`, `metadata?` | In a user message: a `prompt` (a `task` in a subagent session), or `injected` when `synthetic` or `ignored` is true (text opencode added). In an assistant message: an `answer`, or a `summary` in a message with `summary: true` |
| `reasoning` | `text`, `time`, `metadata?` (a provider signature) | `thinking`; often empty |
| `tool` | `callID`, `tool`, `state`, `metadata?` | A `tool_call` and, once it ran, a `tool_result`; see below |
| `patch` | `hash`, `files: [absolute path]` | Files of the worktree that changed during the step; see below |
| `subtask` | `prompt`, `description`, `agent`, `model?`, `command?` | `injected`: a command that runs a subagent |
| `step-start`, `step-finish` (`reason`, `cost`, `tokens`, `snapshot?`), `snapshot`, `file` (an attachment: `mime`, `url`, `filename?`, `source?`), `agent` (an `@agent` mention), `retry`, `compaction` (`auto`, `overflow?`; in the user message that asks for a compaction) | | Known, not used |

Any other type counts as unknown.

**Tool parts.** One part holds the call and its result. `state.status` is `pending`, `running`, `completed` or `error`; `state.input` is the call's input; a completed call has `output` (text), `title`, `metadata`, `time: {start, end}`; a failed one has `error` (text). Tool names and their input fields:

| Tool | Input fields | Use |
|---|---|---|
| `bash` | `command`, `description`, `timeout?`, `workdir?` | The shell command |
| `read` | `filePath`, `offset?`, `limit?` | A file read |
| `edit` | `filePath`, `oldString`, `newString`, `replaceAll?` | A file edit |
| `multiedit` | `filePath`, `edits: [{filePath, oldString, newString, replaceAll?}]` | A file edit |
| `write` | `filePath`, `content` | A file write |
| `apply_patch` (older: `patch`) | `patchText` | The files in `state.metadata.files: [{filePath, type: add \| update \| delete \| move, movePath?}]`, or else in the patch's `*** Add/Update/Delete File:` and `*** Move to:` headers |
| `task` | `description`, `prompt`, `subagent_type`, `command?` | Starts a subagent session whose `parent_id` is this session |
| `glob`, `grep`, `list`, `webfetch`, `websearch`, `codesearch`, `todowrite`, `skill`, `lsp`, `question`, `batch` | | Other tools |
| MCP tools | Named `<server>_<tool>`, for example `cocomem_search` | |

Paths are usually absolute; a relative one is relative to the session's directory.

**Patch parts.** opencode takes a snapshot of the whole worktree at each step, and a `patch` part lists every file that changed during the step: the step's own edits, but also changes the user or another program made meanwhile. In the sample, steps that only read files have patch parts too. So cocomem takes a patch part's files as changes only in a step that ran a `bash` command, and only those the step's file tools did not name (paths compared after resolving them against the session's directory). They become files that command changed, on the result of the step's last `bash` call, as Claude Code's `bashEditDiff` does: so files a `git checkout` brought in are marked `via = 'git'` and are not counted as edits.

**Who started a session.** A session with a `parent_id` was started by an agent (the `task` tool). Any other session counts as started by the user once it has a typed text part.

**Titles.** Until opencode generates a title, a session has `New session - <ISO time>` (`Child session - <ISO time>` for a subagent session). cocomem leaves such a title out.

## Cursor

Observed in one Cursor install on macOS in late 2026: 667 chat records, of which 364 have messages, and about 14,700 message records. Field names and types only.

**Location.** All chats of the editor's agent are in one SQLite database: `<user folder>/globalStorage/state.vscdb`, where the user folder is `~/Library/Application Support/Cursor/User` on macOS and `~/.config/Cursor/User` on Linux. Cursor writes this database all the time, for UI state as well as chats, and keeps it in WAL mode. cocomem opens it read-only (not immutable, so it sees the WAL).

**Tables.** `cursorDiskKV (key TEXT UNIQUE, value BLOB)` holds the chats. `ItemTable` has the same shape and holds editor state. `composerHeaders (composerId PRIMARY KEY, workspaceId, createdAt, lastUpdatedAt, isArchived, isSubagent, recency, checkpointAt, value)` exists but was empty in the sample; cocomem reads only its `workspaceId`, when there is one. Values are JSON text. About 160 values are SQL NULL; a few are not valid JSON.

| Key | Value |
|---|---|
| `composerData:<composer id>` | One chat ("composer") |
| `bubbleId:<composer id>:<bubble id>` | One message ("bubble") of a chat. Both ids are UUIDs, so the key has a fixed length |
| `checkpointId:...`, `codeBlockDiff:...`, `agentKv:...`, `composerVirtualRowHeights:...`, others | Not used |

**Chat record.** Common fields: `composerId`, `_v` (int; absent on the oldest chats), `name` (title; absent on unnamed chats), `createdAt` and `lastUpdatedAt` (epoch ms), `status`, `modelConfig: {modelName, maxMode}`, `subagentInfo: {parentComposerId, ...}` (a chat another chat started), `gitWorktree: {worktreePath, commitHash, branchName}`, `createdOnBranch`, `committedToBranch`, `latestConversationSummary: {summary: {summary, truncationLastBubbleIdInclusive, clientShouldStartSendingFromInclusiveBubbleId, previousConversationSummaryBubbleId, includesToolResults}, lastBubbleId}`, and many fields of editor state (`codeBlockData`, `originalFileStates`, `context`, `capabilities`, `conversationState`, ...).

Two layouts:

- **Inline** (no `_v`, or `_v` 1): the messages are in `conversation: [bubble]`.
- **Separate** (`_v` 3 and later): `fullConversationHeadersOnly: [{bubbleId, type, serverBubbleId?}]` gives the order, and each message is under its own `bubbleId:` key. A header may name a bubble that has no key.

A chat with no message in either place is a draft or an empty chat.

**Message record.** `bubbleId`, `type` (1 user, 2 assistant), `text`, `_v`, and many context fields (`attachedCodeChunks`, `relevantFiles`, `cursorRules`, `lints`, `images`, ...). Used:

| Field | Use |
|---|---|
| `text` | Type 1: what the user typed; no harness text was seen in it. Type 2: the answer |
| `thinking: {text, signature}` | Visible reasoning. Bubbles with `capabilityType` 30 hold only this |
| `toolFormerData` | One tool call and its result; see below. Bubbles with `capabilityType` 15 hold one |
| `createdAt` | ISO 8601 UTC with ms, on about two thirds of the bubbles |
| `timingInfo: {clientStartTime, clientRpcSendTime, clientSettleTime, clientEndTime}` | Epoch ms; the time of a bubble with no `createdAt` |
| `workspaceUris: [file URI]` | The workspace folders of the editor; the chat's working directory |
| `lastTerminalCwd` | Last directory of the terminal tool |
| `modelInfo: {modelName}` | Model of an assistant bubble |
| `cachedConversationSummary: {summary, ...}` (sometimes a string), `conversationSummary` (string) | A compaction summary |

**Tool calls.** `toolFormerData` is `{tool: int, toolCallId, status, name, rawArgs, params, result, error?, userDecision?, toolIndex, modelCallId, additionalData}`. `rawArgs` (the model's arguments), `params` (Cursor's own form) and `result` are JSON inside JSON strings. `status` is `completed`, `error`, `cancelled` or `loading`. About a fifth of the `toolFormerData` values have only `additionalData` and no name; they are not tool calls.

| `name` | Arguments used | Meaning |
|---|---|---|
| `run_terminal_cmd` | `rawArgs.command` | Shell; `result: {output, exitCodeV2, ...}` |
| `run_terminal_command_v2` | `params.command`, `params.cwd` | Shell; `result: {output, exitCode, rejected?}` |
| `read_file`, `read_file_v2` | `target_file`, `path`, `targetFile`, `relativeWorkspacePath`, `effectiveUri` | Read; `result.contents` |
| `search_replace`, `edit_file`, `edit_file_v2`, `apply_patch`, `MultiEdit`, `edit_file_v2_apply_patch` | `file_path`, `target_file`, `relativeWorkspacePath` | Edit; `result.rejected` when the user refused it |
| `write` | `file_path`, `relativeWorkspacePath` | Write |
| `delete_file` | `target_file` | Delete |
| `grep`, `rg`, `ripgrep_raw_search`, `grep_search`, `codebase_search`, `semantic_search_full`, `glob_file_search`, `file_search`, `list_dir`, `list_dir_v2`, `read_lints`, `todo_write`, `web_search`, `create_diagram` | | Other tools |

Paths may be relative to the workspace. No MCP tool call was in the sample; cocomem assumes the form `mcp_<server>_<tool>`.

**Working directory.** Not on the chat record. In order: `gitWorktree.worktreePath`; the first `file://` URI of a bubble's `workspaceUris`; the workspace of the chat in `composerHeaders.workspaceId`; the workspace whose own database lists the chat; `lastTerminalCwd`. Per-workspace databases are `<user folder>/workspaceStorage/<hash>/state.vscdb`, with `ItemTable` key `composer.composerData` = `{allComposers: [{composerId, name, createdAt, lastUpdatedAt, ...}], selectedComposerId, composerDataVersion}`, and `workspace.json` next to it: `{folder: file URI}` or, for a multi-root workspace, `{workspace: file URI of a .code-workspace file}`. One of these databases in the sample could not be opened.

**Export.** cocomem writes a chat as JSON Lines: line 0 is the chat record without its bulky fields, with the folder found in workspaceStorage as `cocomemWorkspace`; then one line per bubble in the order of the conversation, a bubble with no key as `{bubbleId, type, missing: true}`. `read --raw` shows these lines.

**Changes.** A chat's version is the length and `lastUpdatedAt` of its record and the number of its bubble keys, counted from the key index without reading the bubbles. Listing the sample took about 60 ms.

**Other stores.** The Cursor CLI (`~/.cursor/chats/*/*/store.db`) and `~/.cursor/projects/*/agent-transcripts/` were absent or empty in the sample and are not read.

## Antigravity

Observed in one install of the Antigravity app, version 2.41.0, on macOS in December 2026: two conversations, of 30 and of 6 steps, the second a subagent of the first. The tools called were `read_file`, `write_file`, `edit_file`, `run_command`, `invoke_subagent`, `send_message`, `list_plugin_accounts` and `call_mcp_tool`. That is a small sample. What it does not show is taken from three places in the same install, and marked below: the tool declarations sent to the model (in the conversation's database), the documents Antigravity ships for its own agents (`builtin/skills`), and a script in its language server that reads transcripts. Field names and types only.

**Location.** Antigravity keeps its data under `~/.gemini`, next to Gemini CLI's. The app's data folder is `~/.gemini/antigravity`. Other tools report `~/.gemini/antigravity-cli` for the `agy` CLI and `~/.gemini/antigravity-ide` for the IDE, with the same layout; neither was in the sample, and cocomem reads each when it has a `brain` folder. A data folder is one source root.

| Path under the data folder | What it is |
|---|---|
| `brain/<conversation id>/.system_generated/logs/transcript_full.jsonl` | The transcript, every text whole. cocomem reads this |
| `brain/<conversation id>/.system_generated/logs/transcript.jsonl` | The same lines, compact: long texts cut, and the arguments of tool calls as JSON texts. Read when the whole one is not there |
| `brain/<conversation id>/.system_generated/logs/chunks/transcript{,_full}/00000000.jsonl` | Copies in numbered pieces. In the sample, one piece equal to the transcript. Not read |
| `brain/<conversation id>/.system_generated/steps/<step index>/output.txt` | The output of a step by itself (a command's output; what a write said). The transcript has the same text. Not read |
| `brain/<conversation id>/.system_generated/messages/<message id>.json` | A message another conversation sent to this one: `{id, sender, recipient, priority, timestamp, content, renderDetails, sourceMetadata}`. The transcript has it as a step. Not read |
| `brain/<conversation id>/.system_generated/subagents/<conversation id>.json` | A subagent this conversation started: `{conversationId, subagentDescriptor, state, spawnStepIndex, workspaceUris}`. Not read |
| `brain/<conversation id>/scratch/`, `brain/<conversation id>/.user_uploaded/` | Files the agent or the user put there. Not read |
| `conversations/<conversation id>.db` | The conversation as SQLite: tables `steps` (`idx`, `step_type`, `status`, `metadata`, `step_payload`, ...), `trajectory_meta`, `trajectory_metadata_blob`, `gen_metadata`, `executor_metadata`, `parent_references`, `battle_mode_infos`; `user_version` 1. The blobs are protobuf with no published schema. Not read |
| `conversation_summaries.db` | Antigravity's list of conversations; see below |
| `annotations/<conversation id>.pbtxt` | `title`, `last_user_view_time`. Not read |
| `mcp/<server>/<tool>.json`, `mcp/<server>/instructions.md` | What each MCP server declares. The agent reads a tool's file with `read_file` before it calls the tool |
| `presence/`, `daemon/`, `builtin/`, `cache/`, `plugin_data/`, `sidecar_data/` | Not sessions |

The conversation id is a UUID. Other tools report that older versions kept a conversation only as `conversations/<id>.pb`, an encrypted protobuf, with no transcript; none was in the sample, and cocomem does not read them.

**Framing.** One JSON object per line, one line per step, appended to. Both transcripts have the same lines in the same order, so a `seq` means the same step in either. In the compact transcript a step with a cut text has `truncated_fields: [str]`, which names the fields: `content`, or `tool_calls` when an argument was cut (the `Content` of a `write_file`). Antigravity's own documents say: read the compact transcript, and where a step has `truncated_fields`, the same line of the whole one.

**Steps.** `{step_index: int, type, source, status, created_at, content, ...}`. `created_at` is ISO 8601 UTC with seconds (`2026-12-15T06:45:54Z`). `type`, `source` and `status` are the names of protobuf enums without their prefixes (`CORTEX_STEP_TYPE_`, `CORTEX_STEP_SOURCE_`, `CORTEX_STEP_STATUS_`); cocomem accepts them with the prefix too.

| `type` | Fields | Use in cocomem |
|---|---|---|
| `USER_INPUT` | `content`; `source` is `USER_EXPLICIT` for what the user typed | See below |
| `PLANNER_RESPONSE` | `content` (the answer, often empty in a step that calls tools), `thinking?`, `tool_calls?: [{name, args: {...}}]`, `model`, `input_tokens`, `output_tokens`, `cache_read_tokens`; `source` is `MODEL` | `thinking`, `answer` and one `tool_call` per call. The first `model` is the session's |
| `GENERIC` | `content` (the tool's output, after the lines `Created At:` and `Completed At:`; a command's after `Command output:`), `exit_code?: int` on the result of a shell command, `error?: str` on a step with status `ERROR`; `source` is `MODEL` | A `tool_result`; see below |
| `SYSTEM_MESSAGE` | `content`; `source` is `SYSTEM` | A message from another conversation, or `injected`; see below |

Any other type counts as unknown. The binary names more than a hundred step types (`RUN_COMMAND`, `CODE_ACTION`, `VIEW_FILE`, `MCP_TOOL`, `CHECKPOINT`, ...); the script treats every tool result as `GENERIC`, as the sample has it.

`status` is `DONE` or `ERROR` in the sample. The binary also names `RUNNING` (a tool sent to the background), `INVALID`, `CANCELED`, `INTERRUPTED`, `HALTED`, `PENDING`, `QUEUED`, `WAITING`, `GENERATING`, `CLEARED`. cocomem takes `ERROR`, `INVALID`, `CANCELED`, `INTERRUPTED` and `HALTED` as a failed result, and so an `exit_code` that is not 0: a command that ended with 1 has the status `DONE`. A `read_file` of a file that is not there has the status `ERROR` and `error`, and so has an MCP tool that failed.

**User steps.** `content` is `<USER_REQUEST>`, the typed text, `</USER_REQUEST>`, then blocks Antigravity adds: `<ADDITIONAL_METADATA>` (the local time) and `<USER_SETTINGS_CHANGE>` (a changed setting, such as the model) in the sample. The typed text is a `prompt`; the rest of the step is one `injected` block. A user step whose `source` is not `USER_EXPLICIT` (the binary names `USER_IMPLICIT`, `SYSTEM`, `SYSTEM_SDK`) is all `injected`; none was in the sample.

**System steps and messages between conversations.** `content` is one sentence (`The following is a <SYSTEM_MESSAGE> not actually sent by the user. ...`), then `<SYSTEM_MESSAGE>` on a line of its own, the text, and `</SYSTEM_MESSAGE>`. A message one conversation sent to another has the text `[Message] timestamp=<ISO time> sender=<conversation id> priority=<MESSAGE_PRIORITY_HIGH> content=<the message>`. Two were in the sample: the brief of a subagent (the `Prompt` of the parent's `invoke_subagent`), which is the first step of the subagent's conversation, and what the subagent sent back with `send_message`, a step of the parent's. A subagent's conversation has no `USER_INPUT` step. cocomem takes a message from the conversation's parent as a `task`, and one from any other conversation as an `agent_message` with a first line `from <sender>`. A system step with no such message (the script reads these for the end of a background task; none was in the sample) is `injected`.

**Tool calls and results.** A call has a name and arguments but no id, and a result names neither its call nor its tool. Antigravity logs the results of a model step after it, in the order of its calls, so the result at `step_index` *i* answers call *i − p − 1* of the model step at *p*; a call that is not valid is logged ahead of the others, which is why the index decides. This is the rule of Antigravity's own script, which falls back to the order where a step has no index. In the sample a model step made up to five calls, two of which failed, and the results came in the order of the calls. cocomem gives a call the id `<seq>:<place in the step>`. A result with no such call is kept with no tool. A call of a tool that takes no arguments has no `args`.

In the whole transcript an argument has its JSON type. In the compact one every argument is a JSON text: `"\"/src/a.py\""`, `"40"`. A text that is not valid JSON (one that was cut may not be) is kept as it is.

| Tool | Arguments | cocomem |
|---|---|---|
| `read_file` | `Path`, `StartLine?`, `EndLine?`, `ByteOffset?` | A read |
| `run_command` | `CommandLine`, `IsDaemon?`, `WaitMsBeforeAsync?`, `BypassSandbox?`, `NotificationTimeoutSeconds?`, `toolSummary?` | A command |
| `write_file` | `Path`, `Content`, `Append?`, `Overwrite?`, `ArtifactMetadata?` | A write |
| `edit_file` | `Path`, `Target`, `Replacement`, `Edits?`, `ArtifactMetadata?` | An edit. The result says how many replacements and lines |
| `invoke_subagent` (`Prompt`, `Role`, `TypeName`, `Model?`, `Workspace?`; the result holds `{conversationId, logAbsoluteUri, workspaceUris}` of the new conversation), `send_message` (`Recipient`: a conversation id, `Message`), `define_subagent`, `manage_subagents`, `manage_task`, `schedule`, `run_workflow`, `search_web`, `ask_question`, `update_focus`, `update_steps`, `swarm`, `search_marketplace`, `list_plugin_accounts` | | Tool calls only |
| `call_mcp_tool` | `ServerName`, `ToolName`, `Arguments: {...}` | Stored as a call of `mcp_<server>_<tool>` with `Arguments` as its input, the name Antigravity's documentation gives an MCP tool that is declared to the model. `mcp_cocomem_*` output is not stored |

The tools named at the start of this section were called in the sample, each with its result paired as above; the MCP server was cocomem's own, set up by `cocomem install antigravity`. The names and arguments of the other tools are from the tool declarations. `view_file` with `AbsolutePath`, the name of an older version, is read as a read too. A path may be relative to the workspace.

**The list of conversations.** `conversation_summaries.db` has a table `conversation_summaries`: `conversation_id`, `title`, `preview`, `step_count`, `last_modified_time`, `workspace_uris` (a JSON list of `file://` URIs), `status` (`CASCADE_RUN_STATUS_IDLE`), `source`, `project_id`, `agent_name`, `parent_conversation_id`, `nesting_depth`, `last_user_input_time`, `app_data_dir`, `raw_summary` (protobuf), and others. A subagent's row has its parent in `parent_conversation_id`, the `TypeName` it was started with in `agent_name`, `nesting_depth` 1 and no title. The database also has a full-text index of Antigravity's own (`conversations_fts`) and `conversation_parents (conversation_id, parent_id)`, empty in the sample.

The transcript does not hold the working directory or the title. cocomem takes them from this table: the first folder of `workspace_uris`, `title`, and also `agent_name` and `parent_conversation_id` (a conversation with one was started by an agent). It is a side file: a session is parsed again only when its transcript changes, and in the sample Antigravity wrote the table some minutes after the last step, so a title can be missing until the next step of the conversation. The database is in WAL mode while Antigravity runs. cocomem opens it read-only, and where that fails (a folder that cannot be written, such as a read-only mount) reads the file as it is.

**Who started a conversation.** A conversation with a `parent_conversation_id`, or one whose first step is a message from another conversation, was started by an agent; the sender of that message is its parent when the table names none. Any other counts as started by the user once it has a step with `source` `USER_EXPLICIT`.

**Configuration.** Not session data, but what `cocomem install antigravity` writes to, from Antigravity's documents: MCP servers in `~/.gemini/config/mcp_config.json` (`{mcpServers: {<name>: {command, args?, env?}}}`, plain JSON; the app makes the file empty), skills in `~/.gemini/config/skills/<name>/SKILL.md` (front matter `name`, `description`), and `~/.gemini/GEMINI.md` and `AGENTS.md` as rules that are always on.
