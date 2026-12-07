# Backup & resume

This repo is a backup so work can continue after the server shuts down or
usage runs out. It contains:

| Path | What |
|---|---|
| `ping/` | Mirror of the project files from `/content/ping` (the WebRTC FPS/Pong game; `__pycache__` excluded) |
| `files/` | Every other file the session touched, mirrored preserving its absolute path (`files/tmp/…`, `files/content/…`): screenshots, test/check scripts, logs, configs. Excluded: `*.raw` motion captures (hundreds of MB each, regenerable by re-running the game), credential/system paths (OpenCode DB, config, tokens), and files over 25 MB. |
| `opencode-session/ses_db266f87affeHSgzblPMjtv1Oo.json` | Export of the running OpenCode session `ses_db266f87affeHSgzblPMjtv1Oo` (the FPS-building session). Embedded base64 screenshots are stripped (the screenshot files themselves are in `files/tmp/`); all text, tool calls and message history are preserved. |
| `setup/opencode.json` | The OpenCode setup itself (`~/.config/opencode/opencode.json`): default model, agent pins, disabled models, catalog cost bypass. No secrets (public endpoint). The service password/DB are deliberately not backed up. |
| `docs/free-limit-fix.md` | How the free-limit / composer-lockout issue was fixed |
| `scripts/backup.sh` | Backup script (see below) |
| `scripts/restore-session.py` | Restore the exported session into a running OpenCode server |

## Auto-backup (every 5 minutes)

```sh
# run in the background; commits + pushes only when files/session changed
nohup bash scripts/backup.sh --loop >> /tmp/opencode-backup.log 2>&1 &

# one-off backup now
bash scripts/backup.sh
```

Overrides: `SRC_DIR` (default `/content/ping`), `SESSION_ID`
(default `ses_db266f87affeHSgzblPMjtv1Oo`), `INTERVAL` seconds (default `300`).
The last successful backup is always the newest commit on `main` here, so
at most ~5 minutes of work (less, if the loop last ran right before shutdown)
can be lost — and only work after that last commit.

## Restore on a new server (resume exactly where it stopped)

1. Clone this repo and configure git (needed for future backup commits):

   ```sh
   git clone https://github.com/cookiekid098-dot/opencode-free-limit-fix.git
   cd opencode-free-limit-fix
   git config user.name "cookiekid098-dot"
   git config user.email "254962686+cookiekid098-dot@users.noreply.github.com"
   ```

2. Restore the project files and every other touched file:

   ```sh
   mkdir -p /content/ping
   cp -r ping/. /content/ping/
   cp -r files/content/. /content/ 2>/dev/null || true
   cp -r files/tmp/. /tmp/ 2>/dev/null || true
   ```

3. Restore the OpenCode setup itself, then import the session:

   ```sh
   mkdir -p ~/.config/opencode
   cp setup/opencode.json ~/.config/opencode/opencode.json
   ```

4. Import the session into the running OpenCode server:

   ```sh
   python3 scripts/restore-session.py
   ```

   On a fresh server this recreates session
   `ses_db266f87affeHSgzblPMjtv1Oo` with its full history.
   If it reports HTTP 409 (IDs already exist on that server), import a copy
   under a new ID instead:

   ```sh
   python3 scripts/restore-session.py --new-id ses_db266f87affeHSgzblPMjtv1Oa
   ```

5. Continue the session:

   ```sh
   opencode run --session ses_db266f87affeHSgzblPMjtv1Oo "continue"
   ```

   …or just open that session in the UI/app and send the next message.

6. Restart the 5-minute auto-backup loop (step above).
