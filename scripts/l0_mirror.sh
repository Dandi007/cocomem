#!/usr/bin/env bash
# Lossless daily L0 raw-session mirror (append-only, never --delete, never mutates sources).
# Mirrors the 5 native agent runtime roots into ${L0_MIRROR_DIR:-/data/agent-l0/mirror}.
set -euo pipefail

MIRROR_DIR="${L0_MIRROR_DIR:-/data/agent-l0/mirror}"
CLAUDE_DIR="${L0_CLAUDE_DIR:-${HOME}/.claude/projects}"
CODEX_DIR="${L0_CODEX_DIR:-/data/codex/.codex}"
T3_AGY_DIR="${L0_T3_AGY_DIR:-${HOME}/.t3/userdata/providers/antigravity}"
STANDALONE_AGY_DIR="${L0_STANDALONE_AGY_DIR:-${HOME}/.gemini/antigravity-cli/brain}"
OPENCODE_DB="${L0_OPENCODE_DB:-/data/opencode/share/opencode.db}"
PYTHON_BIN="${L0_PYTHON_BIN:-python3}"

DRY_RUN=0
SELECTED_SOURCES="claude,codex,t3_antigravity,standalone_antigravity,opencode"

usage() {
  cat <<'EOF'
Usage: l0_mirror.sh [--dry-run] [--mirror-dir DIR] [--sources LIST]

Options:
  --dry-run          Report actions without writing to MIRROR_DIR.
  --mirror-dir DIR   Override destination directory (default: /data/agent-l0/mirror).
  --sources LIST     Comma-separated subset of:
                     claude,codex,t3_antigravity,standalone_antigravity,opencode
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --mirror-dir)
      MIRROR_DIR="$2"
      shift 2
      ;;
    --sources)
      SELECTED_SOURCES="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

has_source() {
  local needle="$1"
  [[ ",${SELECTED_SOURCES}," == *",${needle},"* ]]
}

RSYNC_BASE=(rsync -a --prune-empty-dirs)
if [[ "$DRY_RUN" -eq 1 ]]; then
  RSYNC_BASE+=(--dry-run --itemize-changes)
fi

STATUS_LINES=()
FAILURES=0

record_status() {
  local name="$1" state="$2" detail="$3"
  STATUS_LINES+=("${name}|${state}|${detail}")
  printf '[l0_mirror] %-24s %-8s %s\n' "$name" "$state" "$detail"
}

mirror_rsync_filtered() {
  local name="$1" src="$2" dst="$3"
  shift 3
  if [[ ! -d "$src" ]]; then
    record_status "$name" "skipped" "missing source dir: $src"
    return 0
  fi
  if [[ "$DRY_RUN" -eq 0 ]]; then
    mkdir -p "$dst"
  fi
  if "${RSYNC_BASE[@]}" "$@" "${src%/}/" "${dst%/}/"; then
    record_status "$name" "ok" "$src -> $dst"
  else
    record_status "$name" "failed" "$src -> $dst"
    FAILURES=$((FAILURES + 1))
  fi
}

mirror_codex() {
  local src="$CODEX_DIR"
  if [[ ! -d "$src" ]]; then
    record_status "codex" "skipped" "missing source dir: $src"
    return 0
  fi
  local sub_ok=0
  local sub_failed=0
  for sub in sessions archived_sessions; do
    if [[ -d "${src}/${sub}" ]]; then
      local dst="${MIRROR_DIR}/codex/${sub}"
      if [[ "$DRY_RUN" -eq 0 ]]; then
        mkdir -p "$dst"
      fi
      if "${RSYNC_BASE[@]}" --include='*/' --include='*.jsonl' --exclude='*' "${src}/${sub}/" "${dst}/"; then
        sub_ok=$((sub_ok + 1))
      else
        sub_failed=$((sub_failed + 1))
      fi
    fi
  done
  if [[ "$sub_failed" -gt 0 ]]; then
    record_status "codex" "failed" "${src} (${sub_failed} subdirs failed)"
    FAILURES=$((FAILURES + 1))
  elif [[ "$sub_ok" -eq 0 ]]; then
    record_status "codex" "skipped" "no sessions or archived_sessions under $src"
  else
    record_status "codex" "ok" "${src} -> ${MIRROR_DIR}/codex"
  fi
}

mirror_opencode_sqlite() {
  local src="$OPENCODE_DB"
  local dst_dir="${MIRROR_DIR}/opencode"
  local dst="${dst_dir}/opencode.db"
  if [[ ! -f "$src" ]]; then
    record_status "opencode" "skipped" "missing source db: $src"
    return 0
  fi
  if [[ "$DRY_RUN" -eq 1 ]]; then
    record_status "opencode" "dry-run" "sqlite online backup $src -> $dst"
    return 0
  fi
  mkdir -p "$dst_dir"
  local tmp="${dst}.tmp.$$"
  if "$PYTHON_BIN" - "$src" "$tmp" "$dst" <<'PY'
import os
import sqlite3
import sys
import urllib.parse

src_path, tmp_path, dst_path = sys.argv[1], sys.argv[2], sys.argv[3]
src_uri = "file:" + urllib.parse.quote(os.path.abspath(src_path)) + "?mode=ro"
src_conn = sqlite3.connect(src_uri, uri=True, timeout=15.0)
try:
    dst_conn = sqlite3.connect(tmp_path)
    try:
        src_conn.backup(dst_conn, pages=2000, sleep=0.01)
    finally:
        dst_conn.close()
finally:
    src_conn.close()
os.replace(tmp_path, dst_path)
PY
  then
    record_status "opencode" "ok" "$src -> $dst"
  else
    rm -f "$tmp"
    record_status "opencode" "failed" "$src -> $dst"
    FAILURES=$((FAILURES + 1))
  fi
}

if has_source "claude"; then
  mirror_rsync_filtered "claude" "$CLAUDE_DIR" "${MIRROR_DIR}/claude/projects" \
    --include='*/' --include='*.jsonl' --exclude='*'
fi

if has_source "codex"; then
  mirror_codex
fi

if has_source "t3_antigravity"; then
  mirror_rsync_filtered "t3_antigravity" "$T3_AGY_DIR" "${MIRROR_DIR}/t3_antigravity" \
    --include='*/' --include='transcript*.jsonl' --exclude='*'
fi

if has_source "standalone_antigravity"; then
  mirror_rsync_filtered "standalone_antigravity" "$STANDALONE_AGY_DIR" "${MIRROR_DIR}/standalone_antigravity" \
    --include='*/' --include='transcript*.jsonl' --exclude='*'
fi

if has_source "opencode"; then
  mirror_opencode_sqlite
fi

if [[ "$DRY_RUN" -eq 0 ]]; then
  mkdir -p "$MIRROR_DIR"
  "$PYTHON_BIN" - "${MIRROR_DIR}/mirror-status.json" "$FAILURES" "${STATUS_LINES[@]}" <<'PY'
import datetime
import json
import os
import sys

out_path = sys.argv[1]
failures = int(sys.argv[2])
entries = []
for line in sys.argv[3:]:
    name, state, detail = line.split("|", 2)
    entries.append({"source": name, "state": state, "detail": detail})

payload = {
    "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "ok": failures == 0,
    "failures": failures,
    "sources": entries,
}
tmp = out_path + f".tmp.{os.getpid()}"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, indent=2)
    fh.write("\n")
os.replace(tmp, out_path)
PY
fi

if [[ "$FAILURES" -gt 0 ]]; then
  exit 1
fi
