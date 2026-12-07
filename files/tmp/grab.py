#!/usr/bin/env python3
import asyncio, sys, time
from PIL import Image
import aiohttp
from aiortc import RTCPeerConnection, RTCSessionDescription

BASE = "http://127.0.0.1:8770"
MODE = sys.argv[1] if len(sys.argv) > 1 else "gzdoom"
OUT = sys.argv[2] if len(sys.argv) > 2 else "/tmp/grab.png"
latest, count = [], [0]

async def collect(track):
    while True:
        try:
            f = await track.recv()
        except Exception:
            return
        count[0] += 1
        latest.clear(); latest.append(f.to_ndarray(format="rgb24"))

async def main():
    pc = RTCPeerConnection()
    got = asyncio.Event()
    @pc.on("track")
    def on_track(t):
        asyncio.ensure_future(collect(t)); got.set()
    pc.createDataChannel("grab", ordered=True)
    pc.addTransceiver("video", direction="recvonly")
    await pc.setLocalDescription(await pc.createOffer())
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
        async with s.post(BASE + "/offer", json={
            "sdp": pc.localDescription.sdp, "type": pc.localDescription.type,
            "mode": MODE, "quality": (sys.argv[3] if len(sys.argv) > 3 else "balanced")}) as r:
            ans = await r.json(); print("offer", r.status, flush=True)
    await pc.setRemoteDescription(RTCSessionDescription(sdp=ans["sdp"], type=ans["type"]))
    await asyncio.wait_for(got.wait(), timeout=30)
    await asyncio.sleep(6)
    print("frames:", count[0], flush=True)
    if latest:
        Image.fromarray(latest[-1]).save(OUT); print("saved", OUT, latest[-1].shape, flush=True)
    await pc.close()

asyncio.run(main())
