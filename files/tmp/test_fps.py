#!/usr/bin/env python3
import asyncio, json, time
import numpy as np
from PIL import Image
import aiohttp
from aiortc import RTCPeerConnection, RTCSessionDescription

BASE = "http://127.0.0.1:8770"
latest, count = [], [0]
acks = []
last_state = {}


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
        Image.fromarray(latest[-1]).save(name)
        print("saved", name, latest[-1].shape, flush=True)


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

    dc = pc.createDataChannel("fps", ordered=True)

    @dc.on("message")
    def on_msg(m):
        try:
            d = json.loads(m)
        except Exception:
            return
        if d.get("type") == "ack" and "hp" in d:
            acks.append(d)
            last_state.update(d)

    @dc.on("open")
    def on_open():
        print("dc open", flush=True)

    pc.addTransceiver("video", direction="recvonly")
    await pc.setLocalDescription(await pc.createOffer())
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
        async with s.post(BASE + "/offer", json={
            "sdp": pc.localDescription.sdp, "type": pc.localDescription.type,
            "mode": "fps", "quality": "smooth"}) as r:
            print("offer", r.status, f"{time.monotonic()-t0:.1f}s", flush=True)
            ans = await r.json()
    await pc.setRemoteDescription(RTCSessionDescription(sdp=ans["sdp"], type=ans["type"]))
    await asyncio.wait_for(got.wait(), timeout=30)
    await asyncio.sleep(4)
    await save("/tmp/fps_stream_1.png")
    n1 = count[0]
    print("frames first 4s:", n1, flush=True)

    def send_input(**kw):
        payload = {"type": "input", "fwd": 0, "str": 0, "turn": 0,
                   "fire": False, "run": False,
                   "t": time.perf_counter() * 1000}
        payload.update(kw)
        dc.send(json.dumps(payload))

    async def hold(seconds, **kw):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            send_input(**kw)
            await asyncio.sleep(0.1)
        send_input()

    await save("/tmp/fps_before.png")
    await hold(2.0, fwd=1)
    await save("/tmp/fps_after_fwd.png")
    print("state after fwd:", {k: last_state.get(k) for k in ("hp", "ammo", "kills", "wave", "foes")}, flush=True)

    dc.send(json.dumps({"type": "look", "dx": 350, "dy": 0}))
    await asyncio.sleep(0.8)
    await save("/tmp/fps_after_look.png")

    ammo0 = last_state.get("ammo", 50)
    await hold(2.5, fire=True, turn=0.25)
    await save("/tmp/fps_after_fire.png")
    print(f"ammo {ammo0} -> {last_state.get('ammo')}  kills={last_state.get('kills')} hp={last_state.get('hp')}", flush=True)
    print("acks with state:", len(acks), " total frames:", count[0], flush=True)
    await pc.close()

    def load(p):
        return np.asarray(Image.open(p).convert("RGB")).astype(np.int16)
    b = load("/tmp/fps_before.png")
    for suf in ("after_fwd", "after_look", "after_fire"):
        a = load(f"/tmp/fps_{suf}.png")
        if a.shape == b.shape:
            print(suf, "meandiff vs before:", round(float(np.abs(a - b).mean()), 2), flush=True)


asyncio.run(main())
