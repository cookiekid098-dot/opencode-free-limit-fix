# Server Ping dashboard

A tiny, dependency-free site that measures the round-trip time (ping) from a
browser to the machine running it, exposed through a temporary
[OpenTunnel](https://github.com/anomalyco/opentunnel).

## What it does

- `GET /` — the dashboard (live ms readout, min/avg/max/jitter/loss, chart)
- `GET /ping` — `204 No Content`, the measuring endpoint
- `GET /info` — JSON with hostname / OS / arch / uptime
- `GET /health` — `ok`

Round-trip time is measured client-side with `fetch()` + `performance.now()`.
The first few probes are discarded to skip connection/TLS warm-up.

## Run locally

```bash
python3 server.py            # listens on 127.0.0.1:8765
# or
PING_PORT=9000 PING_HOST=0.0.0.0 python3 server.py
```

## Expose with OpenTunnel

```bash
npm install -g opentunnel            # if not installed
opentunnel route add 8765 --name ping
# -> https://ping.<tunnel-id>.opentunnel.xyz
```

Check / stop:

```bash
opentunnel status
opentunnel route remove ping
opentunnel down          # stop the tunnel service
```

The route is public but the tunnel id is random, so the URL is not guessable.
Anyone with the link can use it — treat it as temporary and stop it when done.

## Note on the numbers

OpenTunnel is a blind TLS tunnel: TLS terminates on this machine and traffic is
forwarded to `127.0.0.1:8765`. So the measured RTT includes the tunnel hop
(browser → OpenTunnel edge → this machine). It is not the same as raw ICMP ping.
