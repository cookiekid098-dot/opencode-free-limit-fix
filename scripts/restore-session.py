#!/usr/bin/env python3
"""Restore an OpenCode session from a backup export made by scripts/backup.sh.

Usage:
  python3 scripts/restore-session.py [export.json] [--new-id ses_xxx] [--directory /content]

Defaults:
  export.json  opencode-session/ses_db266f87affeHSgzblPMjtv1Oo.json (relative to repo root)
  --directory  /content (location the restored session is created in)

The import talks to the running OpenCode service directly (the CLI's --data
cannot carry a multi-MB body). Connection info is read from
~/.local/state/opencode/service.json (override with OPENCODE_SERVICE_FILE).

On a fresh server/DB, importing as-is recreates the session with its original
ID. If that ID already exists (HTTP 409), pass --new-id <unique ses_...>; the
script then also remaps message IDs so the copy can coexist with the original.
"""
import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_SESSION = "ses_db266f87affeHSgzblPMjtv1Oo"


def main():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("export", nargs="?",
                    default=os.path.join(repo_root, "opencode-session", DEFAULT_SESSION + ".json"),
                    help="session export JSON (import-ready or raw API export)")
    ap.add_argument("--new-id", default=None,
                    help="import under a new session ID (remaps message IDs too)")
    ap.add_argument("--directory", default="/content",
                    help="location directory for the restored session")
    ap.add_argument("--service-file",
                    default=os.environ.get(
                        "OPENCODE_SERVICE_FILE",
                        os.path.expanduser("~/.local/state/opencode/service.json")),
                    help="OpenCode service registration file")
    args = ap.parse_args()

    with open(args.export) as f:
        x = json.load(f)
    x = x.get("data", x)
    info, messages = x.get("info", {}), x.get("messages", [])
    if not info or not messages:
        sys.exit(f"export {args.export} has no info/messages")

    if args.new_id:
        info = dict(info, id=args.new_id)
        new_messages = []
        for i, m in enumerate(messages):
            m = json.loads(json.dumps(m))  # deep copy
            minfo = m.get("info", m)
            old = minfo.get("id", "")
            if len(old) > 2:
                minfo["id"] = old[:-2] + f"{i:02d}"
            new_messages.append(m)
        messages = new_messages

    with open(args.service_file) as f:
        svc = json.load(f)
    url = svc["url"].rstrip("/") + "/api/experimental/session/import"
    token = base64.b64encode(f"opencode:{svc.get('password','')}".encode()).decode()

    body = json.dumps({"info": info, "messages": messages,
                       "location": {"directory": args.directory}}).encode()
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Authorization": f"Basic {token}"})
    try:
        with urllib.request.urlopen(req) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        print(f"import failed: HTTP {e.code} {e.read().decode(errors='replace')[:500]}", file=sys.stderr)
        if e.code == 409:
            print("hint: session/message IDs already exist on this server; "
                  "retry with --new-id ses_<unique>", file=sys.stderr)
        sys.exit(1)

    s = data.get("data", data)
    print(f"restored session {s.get('id')} title={s.get('title')!r} "
          f"model={(s.get('model') or {}).get('id')} messages={len(messages)}")
    print("continue with: opencode run --session "
          f"{s.get('id')} \"continue\"  (or select it in the UI)")


if __name__ == "__main__":
    main()
