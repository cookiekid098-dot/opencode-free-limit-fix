#!/usr/bin/env python3
import asyncio, json, sys, time
import numpy as np
from PIL import Image
import aiohttp
from aiortc import RTCPeerConnection, RTCSessionDescription

BASE = "http://127.0.0.1:8770"
MODE = sys.argv[1] if len(sys.argv) > 1 else "gzdoom"
TAG = sys.argv[2] if len(sys.argv) > 2 else "gz"
QUALITY = sys.argv[3] if len(sys.argv) > 3 else "smooth"

frames = []
latest = []


async def collect(track):
    while True:
        try:
            frame = await track.recv()
        except Exception:
            return
        img = frame.to_ndarray(format="rgb24")
        frames.append(time.monotonic())
        latest.clear()
        latest.append(img)
        if len(frames) % 20 == 0:
            print(f"  frames={len(frames)}", flush=True)


async def save(name):
    if latest:
        Image.fromarray(latest[-1]).save(name)
        print(f"saved {name} shape={latest[-1].shape}", flush=True)
    else:
        print(f"NO FRAME for {name}", flush=True)


async def main():
    t0 = time.monotonic()
    pc = RTCPeerConnection()
    got_track = asyncio.Event()

    @pc.on("track")
    def on_track(track):
        print("track:", track.kind, flush=True)
        asyncio.ensure_future(collect(track))
        got_track.set()

    @pc.on("connectionstatechange")
    async def on_state():
        print("pc:", pc.connectionState, flush=True)

    dc = pc.createDataChannel("test", ordered=True)
    pong = asyncio.Event()
    rtt = []

    @dc.on("message")
    def on_msg(m):
        try:
            d = json.loads(m)
        except Exception:
            return
        if d.get("type") == "pong":
            rtt.append(time.perf_counter() * 1000 - d.get("t", 0))
            pong.set()
        elif d.get("type") == "ack":
            print("ack", d.get("k"), flush=True)

    @dc.on("open")
    def on_open():
        print("dc open", flush=True)

    pc.addTransceiver("video", direction="recvonly")
    offer = await pc.createOffer()
    await pc.setLocalDescription(offer)
    print("posting offer (mode=%s)..." % MODE, flush=True)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as s:
        async with s.post(BASE + "/offer", json={
            "sdp": pc.localDescription.sdp, "type": pc.localDescription.type,
            "mode": MODE, "quality": QUALITY,
        }) as r:
            print("offer http", r.status, f"after {time.monotonic()-t0:.1f}s", flush=True)
            ans = await r.json()
    await pc.setRemoteDescription(RTCSessionDescription(sdp=ans["sdp"], type=ans["type"]))

    try:
        await asyncio.wait_for(got_track.wait(), timeout=30)
    except asyncio.TimeoutError:
        print("TIMEOUT waiting for track", flush=True)
    await asyncio.sleep(6)
    await save(f"/tmp/{TAG}_stream_1.png")
    n_at_6 = len(frames)
    print(f"frames in first 6s after track: {n_at_6}", flush=True)

    # wait for dc
    for _ in range(50):
        if dc.readyState == "open":
            break
        await asyncio.sleep(0.2)
    print("dc state:", dc.readyState, flush=True)
    if dc.readyState == "open":
        dc.send(json.dumps({"type": "ping", "id": 1, "t": time.perf_counter() * 1000}))
        try:
            await asyncio.wait_for(pong.wait(), timeout=10)
            print("pong rtt ms:", [round(x, 1) for x in rtt], flush=True)
        except asyncio.TimeoutError:
            print("no pong", flush=True)

        await save(f"/tmp/{TAG}_before.png")
        if MODE == "gzdoom":
            dc.send(json.dumps({"type": "key", "key": "KeyW", "down": True, "t": time.perf_counter() * 1000}))
            await asyncio.sleep(1.8)
            dc.send(json.dumps({"type": "key", "key": "KeyW", "down": False, "t": time.perf_counter() * 1000}))
        else:
            dc.send(json.dumps({"type": "key", "key": "ArrowUp", "down": True, "t": time.perf_counter() * 1000}))
            await asyncio.sleep(1.8)
            dc.send(json.dumps({"type": "key", "key": "ArrowUp", "down": False, "t": time.perf_counter() * 1000}))
        await asyncio.sleep(0.7)
        await save(f"/tmp/{TAG}_after_key.png")

        if MODE == "gzdoom":
            dc.send(json.dumps({"type": "mouse", "dx": 300, "dy": 0}))
            await asyncio.sleep(1.0)
            await save(f"/tmp/{TAG}_after_mouse.png")
            dc.send(json.dumps({"type": "key", "key": "ControlLeft", "down": True, "t": time.perf_counter() * 1000}))
            await asyncio.sleep(0.6)
            dc.send(json.dumps({"type": "key", "key": "ControlLeft", "down": False, "t": time.perf_counter() * 1000}))
            await asyncio.sleep(0.5)
            await save(f"/tmp/{TAG}_after_fire.png")

    total = len(frames)
    print(f"total frames received: {total} over {time.monotonic()-t0:.1f}s", flush=True)
    await pc.close()

    def load(p):
        try:
            return np.asarray(Image.open(p).convert("RGB")).astype(np.int16)
        except Exception as e:
            print(p, e); return None
    base = load(f"/tmp/{TAG}_before.png")
    for suf in ["after_key", "after_mouse", "after_fire"]:
        a = load(f"/tmp/{TAG}_{suf}.png")
        if base is not None and a is not None and a.shape == base.shape:
            print(suf, "meandiff vs before:", round(float(np.abs(a - base).mean()), 2), flush=True)


asyncio.run(main())
