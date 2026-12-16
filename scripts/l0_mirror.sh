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
RUN_STAMP="$(date -u +%Y%m%dT%H%M%SZ)-$$"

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
SKIPPED=0

record_status() {
  local name="$1" state="$2" detail="$3"
  STATUS_LINES+=("${name}|${state}|${detail}")
  if [[ "$state" == "skipped" ]]; then
    SKIPPED=$((SKIPPED + 1))
  elif [[ "$state" == "failed" ]]; then
    FAILURES=$((FAILURES + 1))
  fi
  printf '[l0_mirror] %-24s %-8s %s\n' "$name" "$state" "$detail"
}

# Preserve any existing mirrored file before rsync would overwrite it non-append-only
# (truncation, same-size rewrite, or truncate-and-regrow). Normal append-only growth
# (existing mirrored bytes are a prefix of upstream bytes) creates zero duplicate copies.
# When move_vanished=1 (used for Codex active sessions/), files removed upstream are moved
# into _preserved/ so stale .jsonl copies cannot shadow newer archived .jsonl.zst files.
preserve_non_append_files() {
  local label="$1" src="$2" dst="$3" move_vanished="${4:-0}"
  [[ -d "$dst" ]] || return 0
  "$PYTHON_BIN" - "$src" "$dst" "${MIRROR_DIR}/_preserved/${RUN_STAMP}/${label}" "$move_vanished" <<'PY'
import os
import shutil
import sys

src_root, dst_root, preserve_root, move_vanished = (
    sys.argv[1],
    sys.argv[2],
    sys.argv[3],
    sys.argv[4] == "1",
)
CHUNK = 65536


def is_prefix(prefix_path: str, full_path: str) -> bool:
    dst_size = os.path.getsize(prefix_path)
    src_size = os.path.getsize(full_path)
    if src_size < dst_size:
        return False
    with open(prefix_path, "rb") as df, open(full_path, "rb") as sf:
        remaining = dst_size
        while remaining > 0:
            n = min(CHUNK, remaining)
            if df.read(n) != sf.read(n):
                return False
            remaining -= n
    return True


for dirpath, _dirnames, filenames in os.walk(dst_root):
    rel_dir = os.path.relpath(dirpath, dst_root)
    for fname in filenames:
        dst_file = os.path.join(dirpath, fname)
        if os.path.islink(dst_file):
            continue
        src_file = (
            os.path.join(src_root, fname)
            if rel_dir == "."
            else os.path.join(src_root, rel_dir, fname)
        )
        target = (
            os.path.join(preserve_root, fname)
            if rel_dir == "."
            else os.path.join(preserve_root, rel_dir, fname)
        )
        if not os.path.isfile(src_file):
            if move_vanished:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.move(dst_file, target)
            continue
        dst_st = os.stat(dst_file)
        src_st = os.stat(src_file)
        if dst_st.st_size == src_st.st_size and dst_st.st_mtime_ns == src_st.st_mtime_ns:
            continue
        if not is_prefix(dst_file, src_file):
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copy2(dst_file, target)
PY
}

mirror_rsync_filtered() {
  local name="$1" src="$2" dst="$3"
  shift 3
  if [[ ! -d "$src" ]]; then
    record_status "$name" "skipped" "missing source dir: $src"
    return 0
  fi
  if [[ "$DRY_RUN" -eq 0 ]]; then
    if ! mkdir -p "$dst"; then
      record_status "$name" "failed" "mkdir failed: $dst"
      return 0
    fi
    if ! preserve_non_append_files "$name" "$src" "$dst" 0; then
      record_status "$name" "failed" "non-append preserve failed: $dst"
      return 0
    fi
  fi
  if "${RSYNC_BASE[@]}" "$@" "${src%/}/" "${dst%/}/"; then
    record_status "$name" "ok" "$src -> $dst"
  else
    record_status "$name" "failed" "$src -> $dst"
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
      local move_vanished=0
      # Move vanished active sessions/ files into _preserved/ so stale .jsonl copies
      # never shadow newer compressed archived_sessions/*.jsonl.zst for the same UUID.
      if [[ "$sub" == "sessions" ]]; then
        move_vanished=1
      fi
      if [[ "$DRY_RUN" -eq 0 ]]; then
        if ! mkdir -p "$dst"; then
          sub_failed=$((sub_failed + 1))
          continue
        fi
        if ! preserve_non_append_files "codex/${sub}" "${src}/${sub}" "$dst" "$move_vanished"; then
          sub_failed=$((sub_failed + 1))
          continue
        fi
      fi
      if "${RSYNC_BASE[@]}" --include='*/' --include='*.jsonl' --include='*.jsonl.zst' --exclude='*' "${src}/${sub}/" "${dst}/"; then
        sub_ok=$((sub_ok + 1))
      else
        sub_failed=$((sub_failed + 1))
      fi
    fi
  done
  if [[ "$sub_failed" -gt 0 ]]; then
    record_status "codex" "failed" "${src} (${sub_failed} subdirs failed)"
  elif [[ "$sub_ok" -eq 0 ]]; then
    record_status "codex" "skipped" "no sessions or archived_sessions under $src"
  else
    record_status "codex" "ok" "${src} -> ${MIRROR_DIR}/codex"
  fi
}

mirror_opencode_sqlite() {
  local src="$OPENCODE_DB"
  local dst_dir="${MIRROR_DIR}/opencode"
  local snap_dir="${dst_dir}/snapshots"
  local snap_name="opencode-${RUN_STAMP}.db"
  local snap_path="${snap_dir}/${snap_name}"
  local legacy_path="${snap_dir}/opencode-legacy-${RUN_STAMP}.db"
  local latest_link="${dst_dir}/opencode.db"

  if [[ ! -f "$src" ]]; then
    record_status "opencode" "skipped" "missing source db: $src"
    return 0
  fi
  if [[ "$DRY_RUN" -eq 1 ]]; then
    record_status "opencode" "dry-run" "sqlite online snapshot $src -> $snap_path"
    return 0
  fi
  if ! mkdir -p "$snap_dir"; then
    record_status "opencode" "failed" "mkdir failed: $snap_dir"
    return 0
  fi
  local tmp="${snap_path}.tmp"
  if "$PYTHON_BIN" - "$src" "$tmp" "$snap_path" "$latest_link" "snapshots/${snap_name}" "$legacy_path" <<'PY'
import os
import sqlite3
import sys
import urllib.parse

src_path, tmp_path, snap_path, latest_link, rel_target, legacy_path = sys.argv[1:7]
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
os.replace(tmp_path, snap_path)
# Upgrade path: if latest_link is a legacy regular file (not a symlink), preserve it as
# an immutable snapshot before switching latest_link to a symlink.
if os.path.exists(latest_link) and not os.path.islink(latest_link):
    os.replace(latest_link, legacy_path)
tmp_link = latest_link + f".tmp.{os.getpid()}"
try:
    os.unlink(tmp_link)
except FileNotFoundError:
    pass
os.symlink(rel_target, tmp_link)
os.replace(tmp_link, latest_link)
PY
  then
    record_status "opencode" "ok" "$src -> $snap_path (latest: $latest_link)"
  else
    rm -f "$tmp"
    record_status "opencode" "failed" "$src -> $snap_path"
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
  # Preserve the `brain/` parent directory required by AntigravityAdapter.
  mirror_rsync_filtered "standalone_antigravity" "$STANDALONE_AGY_DIR" "${MIRROR_DIR}/standalone_antigravity/brain" \
    --include='*/' --include='transcript*.jsonl' --exclude='*'
fi

if has_source "opencode"; then
  mirror_opencode_sqlite
fi

if [[ "$DRY_RUN" -eq 0 ]]; then
  if mkdir -p "$MIRROR_DIR" 2>/dev/null; then
    "$PYTHON_BIN" - "${MIRROR_DIR}/mirror-status.json" "$FAILURES" "$SKIPPED" "${STATUS_LINES[@]}" <<'PY'
import datetime
import json
import os
import sys

out_path = sys.argv[1]
failures = int(sys.argv[2])
skipped = int(sys.argv[3])
entries = []
for line in sys.argv[4:]:
    name, state, detail = line.split("|", 2)
    entries.append({"source": name, "state": state, "detail": detail})

payload = {
    "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "ok": failures == 0,
    "complete": failures == 0 and skipped == 0,
    "failures": failures,
    "skipped": skipped,
    "sources": entries,
}
tmp = out_path + f".tmp.{os.getpid()}"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, indent=2)
    fh.write("\n")
os.replace(tmp, out_path)
PY
  else
    FAILURES=$((FAILURES + 1))
  fi
fi

if [[ "$FAILURES" -gt 0 ]]; then
  exit 1
fi
