# Handoff brief — continue this work on any PC

For a fresh OpenCode agent (any machine) taking over from session
`ses_db266f87affeHSgzblPMjtv1Oo`. Restore files + session first — see
[RESUME.md](RESUME.md) — then continue from **"Exact stopping point"** below.
All times UTC, 2026-12-06.

## Who the user is / preferences (hard-won, don't violate)

- **Low input lag beats resolution.** User explicitly complained Sharp
  (854×480 encode+render) adds lag and hates it. Default to the lowest-lag
  preset; never make Sharp the default. The runner deliberately has **no**
  Sharp/high-res option.
- **Fullscreen, mobile-first controls** on every game page (tap Start →
  fullscreen on touch devices, manual ⛶ button, rotate hint in portrait).
- **Polished feel matters** ("that game is bad" about the bare FPS).
- Wants to *feel* latency: RTT chart, input-ack timing, game-state numbers
  streaming in acks are features, not clutter. Keep them.
- Box constraint: **2 vCPUs**, software GL (llvmpipe). One heavy game at a
  time (see env switching below).

## Session identity

- Session: `ses_db266f87affeHSgzblPMjtv1Oo`, title "Greeting" (misleading —
  title was never regenerated), agent `build`, model `tinsel-alpha-free`,
  directory `/content`, created 23:03:25, 178 messages at handoff (5 user).
- Backed up here as `opencode-session/ses_db266f87affeHSgzblPMjtv1Oo.json`
  (refreshed every 5 min by `scripts/backup.sh`; screenshots stripped from
  the export itself but present as files under `files/tmp/`).
- Import it with `python3 scripts/restore-session.py` (see RESUME.md), then
  continue it with `opencode run --session ses_db266f87affeHSgzblPMjtv1Oo "continue"`
  or by opening it in the UI/app.

## From the very beginning — Phase 0: the first agent (22:01–23:02)

The session above (`ses_db266f…`) was the **second** agent. The work started
earlier, with a first agent whose session
(`ses_db29fd576ffe6aVDqPpAN6KYwe`, title "What server is this", model
`big-pickle`, created 2026-12-06 22:01:18 UTC) was deleted from the server
earlier at the user's request, so its transcript is **not** in this repo.
Phase 0 is reconstructed from: (a) the second agent's investigation at
23:04–23:05, when it read the first agent's session and logs and quoted its
exact stopping point (verbatim below); (b) surviving file timestamps in
`ping/`; (c) preserved logs under `files/tmp/` (`oa.log`, `ac*.log`,
`opentunnel-*.log`, `stream-server.log`).

Timeline of the first agent:

- **~22:01 — "What server is this?"** The user opened a session asking what
  this server is. The agent probed the sandbox: **2 vCPUs**, software GL
  (llvmpipe), Python + aiortc available, Xvfb for headless displays,
  OpenTunnel for public URLs.
- **22:05 — Server Ping dashboard** (the original purpose): `server.py`
  (127.0.0.1:8765; `GET /` dashboard, `GET /ping` → 204, `GET /info` JSON,
  `GET /health`) + `index.html` (live RTT readout, min/avg/max/jitter/loss,
  chart — measured client-side with `fetch()` + `performance.now()`, first
  probes discarded) + `README.md` (OpenTunnel exposure instructions; notes
  the measured RTT includes the tunnel hop, not raw ICMP). This dashboard
  process is separate from the game server and was still listening on 8765
  at handoff time.
- **22:05–22:33 — Pivot from measuring ping to measuring game input lag:**
  `stream.html` (22:33) and the first `stream_server.py`: an aiortc WebRTC
  server that renders/captures a game on the server (ffmpeg x11grab from an
  Xvfb display), streams video to the browser, and takes keyboard/mouse/
  touch input back over the data channel, with quality presets
  (Smooth/Balanced/Sharp) and live RTT/fps stats.
- **Done & working by 23:02:** `/doom` — real Chocolate Doom (320×200
  internal, upscaled 640×480) streamed over WebRTC with keys over the data
  channel, plus `game.html` (Pong lag lab: local instant teal marker vs
  server paddle makes delay visible) and `aim.html` (aim trainer),
  `doom_env.sh` (Xvfb env boot/capture pipeline later reused for GZDoom).
  Verbatim stopping point found by the second agent at 23:05:40:
  *"Done & working: `/doom` — real Chocolate Doom streamed over WebRTC, keys
  back over data channel… Your last ask: another game, better graphics +
  better resolution, latency still low (your ping's stable). Stuck on:
  benchmarking OpenArena & AssaultCube at 720p on llvmpipe (software GL) —
  both looked suspiciously slow (~2-3 fps, AC seemed frozen), and it was
  about to measure raw llvmpipe throughput at different resolutions when it
  died. ⚠️ One likely culprit: those benches ran while Doom + its ffmpeg
  capture were still hogging ~1 core on this 2-vCPU box."*
- **22:58–22:59:** `bench_oa.sh` / `bench_ac.sh` written; OpenArena and
  AssaultCube benchmarked at 720p on llvmpipe (the `oa_*` / `ac_*` logs and
  screenshots in `files/tmp/` are from this period and the resumed re-tests).
- **23:02:17 — the first agent died:** server log shows its session failing
  with `Free usage limit reached` (`AI.Error.QuotaExceeded`) — the same
  big-pickle quota wall documented in `docs/free-limit-fix.md`. A second
  small "Greeting" session on big-pickle failed the same minute.
- **State inherited at 23:03:** `ping/` contained `aim.html`, `bench_ac.sh`,
  `bench_oa.sh`, `doom_env.sh`, `doom.html`, `game.html`, `index.html`,
  `README.md`, `server.py`, `stream_server.py`, `stream.html`
  (+ `__pycache__`), with the Doom stack still running and consuming ~1 core.
  The second agent (Phases 2–6 below) resumed the throughput test with the
  Doom stack paused for clean numbers, found OpenArena unviable (~4 fps),
  spent Phase 2 debugging AssaultCube's menu flow before abandoning it,
  and pivoted to GZDoom.

## What the user asked (verbatim, in order)

1. 23:03:26 — "Yo"
2. 23:04:31 — "so i was working on a game streaming stuff with another
   opencode agent it was stuck somewheee pls continue"
3. 23:24:11 — "Continue"
4. 23:33:28 — "Ahh can we build our own lightweight fps game with mobile
   controls fullscreen so i can fullyntest this"
5. 23:47:00 — "Yo i hate resolution if is sharp to input lag more plus that
   game is bad maje more polished lets say subway surfers gane stil fullscreen"
6. 23:56:56 — "Why is it flat not 3d and why not 720p"

## What was done, phase by phase

### Phase 2 (23:04–23:22, 91 assistant steps) — rescue + GZDoom HD
- Found the previous agent had **hit its free usage limit**, not crashed,
  while benchmarking OpenArena/AssaultCube. Pulled its stopping point from
  its session and continued.
- Dead ends (do not revisit): OpenArena ~4 fps at 854×480 on llvmpipe;
  AssaultCube froze behind first-run welcome/apply dialogs, 0 changed
  frames, bot-match console commands landing in TDM/spectator
  (`bench_oa.sh` / `bench_ac.sh` are the historical benchmark scripts).
- Built **GZDoom HD mode** instead: GZDoom 4.14.2, GL renderer on llvmpipe
  (**47 fps at 854×480** vs 24 fps software renderer) at `/gzdoom`;
  `gzdoom_env.sh` boots Xvfb display `:97` + capture; **one-game-at-a-time**
  env switching (opening GZDoom stops Chocolate Doom and vice versa, ~7 s
  boot, spinner covers it); capture-loop backoff so idle ffmpeg doesn't
  churn ~6% CPU respawning against a dead display.
- Controls: WASD/arrows, drag mouse to look, hold mouse/Ctrl to fire,
  `E` use, `Space` jump, `Shift` run, touch pad.
- Verified with a headless WebRTC client: 109 frames/6 s on Smooth
  (~18 fps delivered), localhost data-channel pong ~4.6 ms, move/look/fire
  frame diffs confirmed, streamed frames visually inspected, tunnel 200s.

### Phase 3 (23:24–23:27, 18 steps) — polish + stale-frame bug fix
- **Pointer-lock mouse-look** for desktop (click video → lock, click fire,
  Esc releases); drag-look remains the touch fallback. Cross-links to
  GZDoom added on Pong/Aim pages.
- Sharp preset benchmarked honestly: 854×480@30 delivered ~27 fps
  (163 frames/6 s) even with the test client competing for the same 2 vCPUs.
- **Bug fixed:** stream replayed a stale cached frame after env restart —
  env scripts recreated Xvfb but the old ffmpeg x11grab capture blocked
  forever on the dead display. Both `gzdoom_env.sh` and `doom_env.sh` now
  kill the capture ffmpeg so it respawns on the new display. **Do not revert.**
- Left GZDoom at a fresh spawn (50 ammo, 100% HP, E1M1).

### Phase 4 (23:33–23:46, 31 steps) — custom raycaster FPS at `/fps`
- `FpsGame` in `stream_server.py`: Wolfenstein-style raycaster (numpy DDA +
  PIL), 20×20 maze (3 sealed pockets opened; all 216 cells reachable),
  billboard enemies with line-of-sight pathing that hurt up close, hitscan
  gun with muzzle flash/recoil/bob, health/ammo/reload, scaling waves,
  death/respawn. Perf fix: precomputed tall background cropped per frame
  instead of regenerating gradient (~17 ms render+step at 640×360).
- `fps.html` (cloned from proven `game.html` transport/stats code): floating
  left joystick, right-thumb drag look (+pitch), hold-FIRE button,
  fullscreen button and auto-fullscreen on Start for touch (iPhone Safari
  fixed-position fallback, rotate hint), desktop WASD/arrows/drag/Space/Shift.
- Latency instrumentation: RTT chart, input-ack ms, game-state panel
  (HP/ammo/kills/wave) at 10 Hz inside acks; local crosshair flashes red on
  kill via ack (delay measurable).
- Verified: unit (3-hit kills, movement/look math, reachability) + E2E
  headless client (~19 fps delivered on Smooth, ammo 50→38 while holding
  fire, 46 state acks), Doom↔FPS env-switching regression, pages 200.

### Phase 5 (23:47–23:54, in progress → finished) — Subway-Surfers runner at `/run`
- User rejected Sharp lag + bare FPS. Built `RunnerGame` in
  `stream_server.py` and `run.html` (cloned from `fps.html`, swipe/tap
  controls): swipe ←/→ lanes, swipe up/tap jump, swipe down slide
  (chained mid-stroke swipes work), on-screen ◀⬆⬇▶ + keyboard;
  trains (dodge), striped barriers (jump), chevron signs (slide), coin
  lines/arcs +10, speed ramps x1.0+, crash → game-over panel (score/best),
  tap/Run Again to restart. Procedural polished look: sunset sky/sun/clouds,
  two-layer parallax skyline with lit windows, buildings/lamps, rails,
  trains with headlights, animated runner (run cycle/jump tuck/slide/crash stars).
- **Low-lag by design (the user's main complaint):** internal render
  480×270 in ~2 ms/frame; wire presets only Smooth 270p·30 (default) and
  Balanced 360p·30 — **no Sharp option**. Delivered ~29 fps Smooth /
  ~28 fps Balanced in E2E tests. Score/coins/speed in acks (3×/s heartbeat +
  every action) so swipe→ack latency is visible next to RTT.
- Bug fixed during visual check: `best` score froze at crash instant while
  score crept during decel (94 vs 97) — fixed in `stream_server.py`, server
  restarted to pick it up, final screenshot verified (`grab_run_final.png`).
- Final verification at 23:54:21: `/run /fps /gzdoom /doom /aim /game` all
  200 via tunnel. Agent reported done at 23:54:34 with the runner live.

### Phase 6 (23:56–now, IN PROGRESS) — "Why is it flat not 3d and why not 720p?"
- The agent explained the runner is *pseudo-3D*: objects live in 3D space
  (lane/distance/height) projected to screen, drawn as flat-shaded PIL
  polygons, not textured 3D meshes — then started **depth upgrades**:
  trench walls with marching joints, scaled sky/clouds/HUD for 720p,
  extruded buildings, train roofs/sides, contact shadows (edits to
  `stream_server.py`, plus `run.html`).
- **720p honesty check:** 720p render alone measured **42 ms/frame** —
  over the 33 ms frame budget before encoding starts. Cheap optimizations
  applied (single skyline paste instead of two overlapping tiles — one
  paste was entirely off-screen and removed; sleepers/rails/joints capped
  to the visible range) brought it to **~39 ms/frame, still over budget**.
- **Stopping point at last update (2026-12-07 ~00:01 UTC):** session
  **running**, last completed step 00:00:05 reading `/tmp/run_720_scene.png`
  and `/tmp/run_270pb.png` to judge the depth upgrades visually before
  deciding whether 720p stays as a slower opt-in preset or gets optimized
  further / dropped. `py_compile` passed at 23:59:14; the depth-upgrade
  edits had **not** yet been restarted into the live server or E2E-tested
  at that point — that restart + test is the immediate next step.

## Exact stopping point (read this first when continuing)

- **State at last update (2026-12-07 ~00:01 UTC): the session is RUNNING,
  mid-task on user prompt #6** ("Why is it flat not 3d and why not 720p",
  23:56:56 — see Phase 6 above). Last completed step 00:00:05: reading
  `/tmp/run_720_scene.png` and `/tmp/run_270pb.png` to judge the depth
  upgrades, **before** deciding whether 720p stays as a slower opt-in or
  gets optimized further. `py_compile` passed 23:59:14; the depth edits
  were **not yet restarted into the live server or E2E-tested**.
  (The runner itself was reported done at 23:54:34 — *"Done — ditched the
  clunky FPS … /run … Smooth 270p·30 (default) … ~29fps on Smooth,
  ~28fps on Balanced … The old FPS is still at /fps"* — Phase 6 is the
  user's follow-up question about looks/720p, not unfinished Phase 5 work.)
- Immediate next steps for whoever continues: (1) look at
  `files/tmp/run_720_scene.png` / `run_270pb.png` (or re-render), decide
  720p's fate with the measured numbers (42 ms → ~39 ms/frame render-only,
  still >33 ms budget before encoding); (2) restart `stream_server.py`;
  (3) run `/tmp/test_run.py` E2E + page curl checks; (4) report to the user
  with the honest 720p answer. The 5-minute backup loop keeps capturing
  progress — check `opencode-session/` export timestamps for the freshest
  stopping point if this file lags the session.
- Runtime at snapshot (PIDs/port bindings are per-machine; recreate, don't
  expect them): `stream_server.py` running (restarted 23:53:55 with the
  `best`-score fix; **not** yet restarted with Phase 6 edits) listening on
  **127.0.0.1:8770**, log `/tmp/stream-server.log`; pages
  `/run /fps /gzdoom /doom /aim /game` all HTTP 200 at 23:54:21 check.
  The ping dashboard (`server.py`) separately listens on **127.0.0.1:8765**.
  The tunnel hostname from that sandbox
  (`stream.ubeqvarkqoak.opentunnel.xyz`) will differ on another PC — use
  `http://127.0.0.1:8770/<page>` locally or re-expose the port.
- Restart command used throughout:
  `cd /content/ping && setsid nohup python3 stream_server.py >/tmp/stream-server.log 2>&1 </dev/null &`
  then `ss -tlnp | grep 8770` and curl the pages above.

## File map (in this repo)

- `ping/stream_server.py` — the server (aiortc WebRTC, port 8770). Modes:
  Pong/game, Aim, Chocolate Doom env, GZDoom env, `FpsGame`, `RunnerGame`;
  env switching, ffmpeg capture threads, quality presets per mode.
- `ping/run.html` — **current main event**: Subway runner page (swipes/buttons,
  fullscreen, stats). `ping/fps.html` — raycaster FPS page (still available).
- `ping/gzdoom.html` + `ping/gzdoom_env.sh` — GZDoom HD (Xvfb `:97`, GL
  renderer, pointer-lock look). `ping/doom.html` + `ping/doom_env.sh` —
  Chocolate Doom. `ping/game.html` — original Pong lag-test page (transport
  code the later pages were cloned from). `ping/aim.html`, `ping/stream.html`,
  `ping/index.html`, `ping/server.py` — earlier pages/server.
  `ping/bench_oa.sh`, `ping/bench_ac.sh` — dead-end OpenArena/AssaultCube benchmarks.
- `files/tmp/` — session working artifacts: E2E/visual test scripts
  (`test_run.py`, `test_fps.py`, `test_gz.py`, `grab.py <mode> <out.png>`,
  `fps_check.js`, `gzdoom_check.js`), screenshots (`fps_unit*.png`,
  `run_unit_*.png`, `grab_*.png`, `gz*.png`, `ac*.png`, `oa*.png`, `doom*.png`),
  logs (`stream-server.log`, `*.log`), `ac_home/` game config.
  NOT backed up: `*.raw` motion captures (11 files, 295–497 MB each —
  regenerate by re-running a capture), OpenCode DB/config/credentials.
- `opencode-session/ses_db266f87affeHSgzblPMjtv1Oo.json` — session export
  (import-ready; screenshots stripped inside the export, originals in `files/tmp/`).
- `docs/free-limit-fix.md` — the earlier fix (model pinning + composer-lockout bypass).

## Starter prompt for the new agent (paste this verbatim)

```text
Read HANDOFF.md and RESUME.md in this repo from the very beginning, in order.
Restore the files and session per RESUME.md, restart ping/stream_server.py
(port 8770) and verify the pages. Then tell me back, in your own words:
(1) what the FIRST agent (Phase 0) built from scratch and where exactly it
died, (2) what the second agent did in Phases 2-6, and (3) the exact current
stopping point and what you will do next. Do not rebuild anything marked
done. Continue from the stopping point.
```

## Continue-exact checklist for the new agent

1. Restore files + session per [RESUME.md](RESUME.md).
2. Restart the stream server (command above); curl all six pages → expect 200.
3. Reopen imported session `ses_db266f87affeHSgzblPMjtv1Oo` (or start fresh
   with the starter prompt above). First reply should recap the whole story
   **from Phase 0** (first agent: ping dashboard → WebRTC Doom streaming →
   died at the free limit while benchmarking OpenArena/AssaultCube), then
   Phases 2–6 — **do not rebuild anything marked done**.
4. Immediate task is the Phase 6 stopping point: judge the depth upgrades
   from `files/tmp/run_720_scene.png` / `run_270pb.png`, decide 720p
   (opt-in vs optimize vs drop, with the 42→39 ms measurements), restart
   the server, run `/tmp/test_run.py` + page curls, and report. After that,
   whatever the user asks next (expect playtest feedback on `/run`:
   lag/difficulty/polish). Use `/tmp/test_run.py` and
   `/tmp/grab.py run <out.png>` for E2E/visual checks; keep the runner's
   default at Smooth 270p (user: low lag beats sharpness).
5. Restart the 5-minute backup loop (`scripts/backup.sh --loop`) so the new
   machine keeps backing up to this repo.
