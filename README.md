# ocweb

**One command to put your OpenCode session in a browser — anywhere.**

`ocweb` starts the local OpenCode server if needed, opens an OpenTunnel remote
address (end-to-end encrypted), and prints a password plus a one-time login
link. Open the link and you're in the same live-streaming web UI, from any
device.

```bash
ocweb
# ...
# LINK=https://<tunnel>.opentunnel.xyz/auth/connect/...
# PASSWORD=xxxxxxxxxxxxxxxxxxxxxxxx
```

The link is one-time and expires in 5 minutes. Rerun `ocweb` for a fresh one.
The password is reused across runs by default.

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/cvic67722-cpu/ocweb/main/install.sh | bash
```

Or clone and run:

```bash
git clone https://github.com/cvic67722-cpu/ocweb.git
cd ocweb && ./install.sh
```

No install needed if you just want to run it once:

```bash
curl -fsSL https://raw.githubusercontent.com/cvic67722-cpu/ocweb/main/ocweb -o /tmp/ocweb
bash /tmp/ocweb
```

## Usage

```bash
ocweb                      # reuse stored password, print link
ocweb --random             # fresh random password this run
ocweb --password 'secret'  # set a specific password
ocweb --open               # also open the link in a local browser
ocweb --detach             # background run, results in /tmp/ocweb.out
```

### AI agents use `--detach`

Starting the server restarts the background service, which kills the shell tool
call that started it. So agents must detach and read the result from a file:

```bash
ocweb --detach
sleep 60 && cat /tmp/ocweb.out
```

The file ends with parseable lines:

```
PASSWORD=...
LINK=https://.../auth/connect/...
REMOTE=https://...
```

## Options

| Flag | Meaning |
| --- | --- |
| `-d`, `--detach` | Run in the background, write to `--out`, exit immediately. |
| `--random` | Generate and set a fresh random password. |
| `-p`, `--password PASS` | Use/set `PASS` as the server password. |
| `--open` | Open the link with `xdg-open` / `open`. |
| `--install` | Install OpenCode if it's missing. |
| `-o`, `--out FILE` | Write output to `FILE` (detach default: `/tmp/ocweb.out`). |
| `--json` | Also print one machine-readable JSON line. |
| `-h`, `--help` | Show help. |

Environment: `OPENCODE_PASSWORD`, `OCWEB_OUT`, `OCWEB_BIN` (installer),
`OCWEB_RAW` (installer source).

## Security

- The OpenCode server stays bound to localhost; only the encrypted OpenTunnel
  address is public.
- Access requires the password. Pin your own with:
  ```bash
  export OPENCODE_PASSWORD='a-long-secret'
  ocweb
  ```
- The login link is bearer-style — anyone who opens it before it expires is in.
  Don't post it publicly.
- Turn remote access off:
  ```bash
  opencode service set remote false && opencode service start
  ```

## Colab / remote VMs

No inbound ports needed. On a fresh runtime, rerun `ocweb --install` the first
time. Mount Drive if you want sessions/config to persist.

## Note on speed

The web UI is a client of the same background server as the TUI, so it doesn't
make generation faster — it's the identical token stream. It just lets you watch
and drive the session from any browser.

## License

MIT — see [LICENSE](LICENSE).
