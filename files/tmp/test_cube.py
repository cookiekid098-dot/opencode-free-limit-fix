#!/usr/bin/env python3
import asyncio, json, sys, time
import numpy as np
from PIL import Image
import aiohttp
from aiortc import RTCPeerConnection, RTCSessionDescription

BASE = "http://127.0.0.1:8770"
QUALITY = sys.argv[1] if len(sys.argv) > 1 else "smooth"
latest, count = [], [0]
states = []
rtts = []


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
        Image.fromarray(latest[-1]).save(name); print("saved", name, latest[-1].shape, flush=True)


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

    dc = pc.createDataChannel("cube", ordered=True)

    @dc.on("message")
    def on_msg(m):
        try:
            d = json.loads(m)
        except Exception:
            return
        if d.get("type") == "ack":
            if "t" in d:
                rtts.append(time.perf_counter() * 1000 - d["t"])
            if "moves" in d:
                states.append(d)

    @dc.on("open")
    def on_open():
        print("dc open", flush=True)

    pc.addTransceiver("video", direction="recvonly")
    await pc.setLocalDescription(await pc.createOffer())
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
        async with s.post(BASE + "/offer", json={
            "sdp": pc.localDescription.sdp, "type": pc.localDescription.type,
            "mode": "cube", "quality": QUALITY}) as r:
            print("offer", r.status, f"{time.monotonic()-t0:.1f}s quality={QUALITY}", flush=True)
            ans = await r.json()
    await pc.setRemoteDescription(RTCSessionDescription(sdp=ans["sdp"], type=ans["type"]))
    await asyncio.wait_for(got.wait(), timeout=30)

    def act(a=None):
        p = {"type": "input", "t": time.perf_counter() * 1000}
        if a:
            p["action"] = a
        dc.send(json.dumps(p))

    await asyncio.sleep(4)
    n4 = count[0]
    print(f"frames in ~4s: {n4} (~{n4/4:.0f} fps)", flush=True)
    await save("/tmp/cube_stream_1.png")
    base = latest[-1].copy() if latest else None

    act("scramble")
    await asyncio.sleep(1.2); act()
    await asyncio.sleep(0.5)
    await save("/tmp/cube_after_scramble.png")
    st = states[-1] if states else {}
    print("after scramble:", {k: st.get(k) for k in ("moves", "solved", "scrambles", "size")}, flush=True)

    dc.send(json.dumps({"type": "look", "dx": 180, "dy": -60}))
    await asyncio.sleep(1.0)
    await save("/tmp/cube_after_orbit.png")

    act("move:R")
    await asyncio.sleep(1.2); act()
    await asyncio.sleep(0.5)
    await save("/tmp/cube_after_R.png")
    st = states[-1] if states else {}
    print("after R:", {k: st.get(k) for k in ("moves", "solved", "scrambles")}, flush=True)

    act("reset")
    await asyncio.sleep(1.0); act()
    await asyncio.sleep(0.5)
    await save("/tmp/cube_after_reset.png")
    st = states[-1] if states else {}
    print("after reset:", {k: st.get(k) for k in ("moves", "solved", "scrambles")}, flush=True)
    if rtts:
        print(f"ack rtt ms: avg={sum(rtts)/len(rtts):.1f} max={max(rtts):.1f} n={len(rtts)}", flush=True)
    await pc.close()

    def load(p):
        return np.asarray(Image.open(p).convert("RGB")).astype(np.int16)
    if base is not None:
        b = base.astype(np.int16)
        for suf in ("after_scramble", "after_orbit", "after_R", "after_reset"):
            a = load(f"/tmp/cube_{suf}.png")
            if a.shape == b.shape:
                print(suf, "meandiff vs start:", round(float(np.abs(a - b).mean()), 2), flush=True)


asyncio.run(main())
