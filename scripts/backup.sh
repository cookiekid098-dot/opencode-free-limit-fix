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
# Every other file the session touched (screenshots, test scripts, logs under
# /tmp, files under /content outside ping/) is mirrored preserving its absolute
# path under files/ — except *.raw captures (100s of MB each, regenerable),
# credential/system paths, and files over MAX_FILE_MB (default 25MB).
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

  mkdir -p ping opencode-session files setup

  # The OpenCode setup itself (global config: default model, agent pins,
  # disabled models, catalog cost). No secrets in it (public endpoint key).
  if [ -f "$HOME/.config/opencode/opencode.json" ]; then
    cp -p "$HOME/.config/opencode/opencode.json" setup/opencode.json
  fi

  if [ -d "$SRC_DIR" ]; then
    rsync -a --delete --exclude '__pycache__' --exclude '*.pyc' "$SRC_DIR/" ping/ \
      || echo "[$ts] WARN rsync had errors (files may have been mid-write)"
  else
    echo "[$ts] WARN SRC_DIR $SRC_DIR not found, skipping file sync"
  fi

  local tmp candidates
  tmp="$(mktemp)"
  candidates="$(mktemp)"
  if opencode api get "/api/experimental/session/$SESSION_ID/export" > "$tmp" 2>/dev/null && [ -s "$tmp" ]; then
    python3 - "$tmp" "opencode-session/$SESSION_ID.json" "$REPO_DIR" "$candidates" <<'PY' \
      || echo "[$ts] WARN session export processing failed, keeping previous export"
import json, os, re, sys
raw = open(sys.argv[1]).read()
stripped = re.sub(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]+",
                  "data:image/png;base64,[stripped-screenshot]", raw)
d = json.loads(stripped)
x = d.get("data", d)
out = {"info": x.get("info", {}), "messages": x.get("messages", [])}
with open(sys.argv[2], "w") as f:
    json.dump(out, f, indent=1, ensure_ascii=False)
    f.write("\n")

# Discover every file this session touched outside ping/ (tool paths and
# absolute paths in shell commands; screenshots/tests/logs under /tmp etc).
# Excludes: this repo clone, ping/ (already mirrored), *.raw captures
# (hundreds of MB each, regenerable), credential/system paths, and files
# over MAX_FILE_MB (default 25MB).
repo_dir = sys.argv[3]
max_bytes = int(os.environ.get("MAX_FILE_MB", "25")) * 1024 * 1024
deny = ("/.local/", "/.config/", "opencode.db", "auth.json",
        "service.json", "hosts.yml", ".env")
paths = set()
def add(p):
    if p:
        paths.add(p.rstrip(".,;:)"))
for m in x.get("messages", []):
    info = m.get("info", m)
    content = info.get("content") if isinstance(info.get("content"), list) else []
    for part in content:
        if part.get("type") != "tool":
            continue
        inp = (part.get("state") or {}).get("input") or {}
        if not isinstance(inp, dict):
            continue
        if inp.get("path"):
            add(inp["path"])
        cmd = inp.get("command", "")
        if isinstance(cmd, str):
            for tok in re.findall(r'/(?:content|tmp)/[^\s\'"\\<>|;\)\]]+', cmd):
                add(tok)
            wd = inp.get("workdir")
            if wd:
                for tok in re.findall(r'[A-Za-z0-9_./-]+\.(?:png|jpe?g|log|py|js|html?|sh|cfg|txt|json)', cmd):
                    add(os.path.join(wd, tok))
kept = []
for p in sorted(paths):
    if not (p.startswith("/content/") or p.startswith("/tmp/")):
        continue
    if p.startswith(repo_dir + "/") or p.startswith("/content/ping/"):
        continue
    if p.endswith(".raw"):
        continue
    if any(s in p for s in deny):
        continue
    try:
        if os.path.isfile(p) and os.path.getsize(p) <= max_bytes:
            kept.append(p)
    except OSError:
        pass
with open(sys.argv[4], "w") as f:
    for p in kept:
        f.write(p + "\n")
print(f"discovered {len(kept)} touched files outside ping/", file=sys.stderr)
PY
    # Mirror each touched file preserving its absolute path: files/tmp/...,
    # files/content/...  (cumulative: never deleted from the backup)
    if [ -s "$candidates" ]; then
      while IFS= read -r f; do
        mkdir -p "files$(dirname "$f")"
        cp -p "$f" "files$f" 2>/dev/null || echo "[$ts] WARN could not copy $f"
      done < "$candidates"
    fi
  else
    echo "[$ts] WARN session export failed, keeping previous export"
  fi
  rm -f "$tmp" "$candidates"

  git add -A ping opencode-session files setup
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
