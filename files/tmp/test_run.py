#!/usr/bin/env python3
import asyncio, json, time
import numpy as np
from PIL import Image
import aiohttp
from aiortc import RTCPeerConnection, RTCSessionDescription

BASE = "http://127.0.0.1:8770"
latest, count = [], [0]
states = []


async def collect(track):
    while True:
        try:
            f = await track.recv()
        except Exception:
            return
        count[0] += 1
        latest.clear(); latest.append(f.to_ndarray(format="rgb24"))


async def save(name):
    if latest:
        Image.fromarray(latest[-1]).save(name); print("saved", name, flush=True)


async def main():
    t0 = time.monotonic()
    pc = RTCPeerConnection()
    got = asyncio.Event()

    @pc.on("track")
    def on_track(t):
        asyncio.ensure_future(collect(t)); got.set()

    @pc.on("connectionstatechange")
    async def on_state():
        print("pc:", pc.connectionState, flush=True)

    dc = pc.createDataChannel("run", ordered=True)

    @dc.on("message")
    def on_msg(m):
        try:
            d = json.loads(m)
        except Exception:
            return
        if d.get("type") == "ack" and "score" in d:
            states.append(d)

    @dc.on("open")
    def on_open():
        print("dc open", flush=True)

    pc.addTransceiver("video", direction="recvonly")
    await pc.setLocalDescription(await pc.createOffer())
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
        async with s.post(BASE + "/offer", json={
            "sdp": pc.localDescription.sdp, "type": pc.localDescription.type,
            "mode": "run", "quality": "smooth"}) as r:
            print("offer", r.status, f"{time.monotonic()-t0:.1f}s", flush=True)
            ans = await r.json()
    await pc.setRemoteDescription(RTCSessionDescription(sdp=ans["sdp"], type=ans["type"]))
    await asyncio.wait_for(got.wait(), timeout=30)

    def act(a=None):
        p = {"type": "input", "t": time.perf_counter() * 1000}
        if a:
            p["action"] = a
        dc.send(json.dumps(p))

    async def hold(seconds, actions=()):
        # actions: list of (at_sec, action)
        end = time.monotonic() + seconds
        fired = set()
        while time.monotonic() < end:
            el = seconds - (end - time.monotonic())
            for i, (at, a) in enumerate(actions):
                if el >= at and i not in fired:
                    act(a); fired.add(i); print("  ->", a, flush=True)
            act()
            await asyncio.sleep(0.3)

    await asyncio.sleep(3)
    n3 = count[0]
    print(f"frames in ~3s (incl connect): {n3}", flush=True)
    await save("/tmp/run_stream_1.png")
    base = latest[-1].copy() if latest else None

    await hold(1.2, [(0.1, "right")])
    await save("/tmp/run_after_right.png")
    await hold(1.2, [(0.1, "jump")])
    await save("/tmp/run_after_jump.png")
    await hold(1.2, [(0.1, "left"), (0.5, "slide")])
    await save("/tmp/run_after_slide.png")
    st = states[-1] if states else {}
    print("state after actions:", {k: st.get(k) for k in ("score", "coins", "speed", "over", "dist")}, flush=True)

    # idle until crash (no dodging) or timeout 40s
    print("idling to crash...", flush=True)
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        act()
        await asyncio.sleep(0.3)
        if states and states[-1].get("over"):
            break
    print("over seen:", bool(states and states[-1].get("over")), "last state:", states[-1] if states else None, flush=True)
    await save("/tmp/run_gameover.png")

    act("restart")
    await asyncio.sleep(1.5)
    act()
    await asyncio.sleep(0.6)
    print("after restart ack:", states[-1] if states else None, flush=True)
    await save("/tmp/run_restarted.png")
    print("total frames:", count[0], "state acks:", len(states), flush=True)
    await pc.close()

    def load(p):
        return np.asarray(Image.open(p).convert("RGB")).astype(np.int16)
    if base is not None:
        b = base.astype(np.int16)
        for suf in ("after_right", "after_jump", "after_slide"):
            a = load(f"/tmp/run_{suf}.png")
            if a.shape == b.shape:
                print(suf, "meandiff vs start:", round(float(np.abs(a - b).mean()), 2), flush=True)


asyncio.run(main())
