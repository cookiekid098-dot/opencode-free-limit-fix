# Agent prompt — paste this to any agent

```text
Put my OpenCode session in my browser using `ocweb`.

Do NOT run `opencode pair`, `opencode serve`, or `opencode service start` in
your foreground shell — they restart the server and kill your own tool call.
Use `ocweb --detach` and read the result file instead.

1. Install the tool (skip if `ocweb` already exists):
     curl -fsSL https://raw.githubusercontent.com/cvic67722-cpu/ocweb/main/install.sh | bash
   Then use `ocweb` or `~/.local/bin/ocweb`.

2. Run it detached, pinned to OpenCode 2.0.29:
     ~/.local/bin/ocweb --install --detach
   It prints `OUT=/tmp/ocweb.out`.

3. Wait ~60s, then read:
     cat /tmp/ocweb.out
   If there's no `LINK=` yet, wait another 30-60s and read again.

4. Reply with:
   - the `LINK=...` value as a clickable link
   - the `PASSWORD=...` value
   - a note that the link is one-time and expires in 5 minutes

Do not invent or edit the link. Don't change unrelated config.
```

## One-liner (no install step)

```bash
curl -fsSL https://raw.githubusercontent.com/cvic67722-cpu/ocweb/main/ocweb -o /tmp/ocweb
bash /tmp/ocweb --install --detach
sleep 60 && cat /tmp/ocweb.out
```

## Version pin

`--install` installs or switches to **OpenCode 2.0.29** by default. To use a
different exact version:

```bash
ocweb --opencode-version 2.4.4 --detach
```

If the installed version already matches, it skips the download.

## Password behavior

- Default: reuse the stored password (generated once if there isn't one).
- Fresh random password this run: `ocweb --random`
- Pick one yourself: `ocweb --password 'my-secret'`

## Why `--detach`

`ocweb` calls `opencode service start`, which restarts the shared background
server. Inside an agent's shell tool that aborts the tool call before it can
print the link. `--detach` re-launches the work in its own session and writes
results to `/tmp/ocweb.out`, so the agent just reads the file afterward.

A human in a normal terminal doesn't need `--detach`.
