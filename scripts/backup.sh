#!/usr/bin/env bash
# Backup project files + OpenCode session export to this GitHub repo.
#
#   scripts/backup.sh           one backup now (commit + push only if changed)
#   scripts/backup.sh --loop    repeat every 5 minutes (INTERVAL seconds)
#
# Env overrides:
#   SRC_DIR     project files to mirror into ping/   (default: /content/ping)
#   SESSION_ID  OpenCode session to export           (default: ses_db266f87affeHSgzblPMjtv1Oo)
#   INTERVAL    seconds between loop backups         (default: 300)
#
# The session export is stored pretty-printed (small git diffs) with embedded
# base64 screenshot data stripped (regenerable in /tmp; all text/tool history
# and message structure are preserved for resume via scripts/restore-session.py).
set -uo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SRC_DIR="${SRC_DIR:-/content/ping}"
SESSION_ID="${SESSION_ID:-ses_db266f87affeHSgzblPMjtv1Oo}"
INTERVAL="${INTERVAL:-300}"

cd "$REPO_DIR" || exit 1

# Push remote = the remote pointing at cookiekid098-dot/opencode-free-limit-fix,
# else "origin".
REMOTE_NAME=""
for r in $(git remote); do
  url="$(git remote get-url "$r" 2>/dev/null || true)"
  case "$url" in
    *cookiekid098-dot/opencode-free-limit-fix*) REMOTE_NAME="$r" ;;
  esac
done
[ -z "$REMOTE_NAME" ] && REMOTE_NAME="origin"

backup_once() {
  local ts
  ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "[$ts] backup start src=$SRC_DIR session=$SESSION_ID remote=$REMOTE_NAME"

  mkdir -p ping opencode-session

  if [ -d "$SRC_DIR" ]; then
    rsync -a --delete --exclude '__pycache__' --exclude '*.pyc' "$SRC_DIR/" ping/ \
      || echo "[$ts] WARN rsync had errors (files may have been mid-write)"
  else
    echo "[$ts] WARN SRC_DIR $SRC_DIR not found, skipping file sync"
  fi

  local tmp
  tmp="$(mktemp)"
  if opencode api get "/api/experimental/session/$SESSION_ID/export" > "$tmp" 2>/dev/null && [ -s "$tmp" ]; then
    python3 - "$tmp" "opencode-session/$SESSION_ID.json" <<'PY' \
      || echo "[$ts] WARN session export processing failed, keeping previous export"
import json, re, sys
raw = open(sys.argv[1]).read()
raw = re.sub(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]+",
             "data:image/png;base64,[stripped-screenshot]", raw)
d = json.loads(raw)
x = d.get("data", d)
out = {"info": x.get("info", {}), "messages": x.get("messages", [])}
with open(sys.argv[2], "w") as f:
    json.dump(out, f, indent=1, ensure_ascii=False)
    f.write("\n")
PY
  else
    echo "[$ts] WARN session export failed, keeping previous export"
  fi
  rm -f "$tmp"

  git add -A ping opencode-session
  if git diff --cached --quiet; then
    echo "[$ts] no changes"
  else
    git commit -q -m "backup $ts: project files + session $SESSION_ID" \
      && echo "[$ts] committed" \
      || echo "[$ts] WARN commit failed"
  fi

  # Push every run so a previously failed push is retried next time.
  if git push -q "$REMOTE_NAME" HEAD:main 2>/dev/null; then
    echo "[$ts] pushed"
  else
    echo "[$ts] WARN push failed (will retry next backup)"
  fi
}

case "${1:-}" in
  --loop)
    echo "backup loop started: every ${INTERVAL}s, repo=$REPO_DIR src=$SRC_DIR session=$SESSION_ID remote=$REMOTE_NAME"
    while true; do
      backup_once || true
      sleep "$INTERVAL"
    done
    ;;
  *)
    backup_once
    ;;
esac
