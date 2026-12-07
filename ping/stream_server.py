#!/usr/bin/env python3
"""WebRTC streaming latency test.

Serves a page that receives a synthetic 640x360@30 video stream from this
machine over WebRTC, plus an echo DataChannel used to measure the real
peer-to-peer RTT (the same UDP path media would take).

Signaling is plain HTTP (/offer), so the page itself can be exposed through
OpenTunnel. The media path is WebRTC (UDP, with STUN hole-punching or an
optional TURN relay supplied by the browser).
"""
import asyncio
import collections
import json
import math
import os
import random
import subprocess
import threading
import time

import av
import numpy as np
from aiohttp import web
from PIL import Image, ImageDraw, ImageFont

from aiortc import (
    RTCConfiguration,
    RTCIceServer,
    RTCPeerConnection,
    RTCSessionDescription,
    VideoStreamTrack,
)
from aiortc.mediastreams import VIDEO_CLOCK_RATE, VIDEO_TIME_BASE

HERE = os.path.dirname(os.path.abspath(__file__))
W, H, FPS = 640, 360, 30
PORT = int(os.environ.get("STREAM_PORT", "8770"))
HOST = os.environ.get("STREAM_HOST", "127.0.0.1")

pcs = set()

# --- real-time tuning ------------------------------------------------------
# The browser is the receiver and feeds REMB back; aiortc clamps the encoder
# target to [MIN_BITRATE, MAX_BITRATE]. Left at the 1.5 Mbps default, a
# constrained link gets saturated and the jitter buffer grows (the 200 -> 2000
# ms spike). Cap it so congestion cannot balloon.
import aiortc.codecs.vpx as _vpx  # noqa: E402
import aiortc.codecs.h264 as _h264  # noqa: E402

_vpx.MAX_BITRATE = 900_000
_vpx.DEFAULT_BITRATE = 450_000
_h264.MAX_BITRATE = 900_000
_h264.DEFAULT_BITRATE = 450_000

QUALITY = {
    "smooth": {"size": (480, 270), "fps": 20, "bitrate": 350_000},
    "balanced": {"size": (640, 360), "fps": 24, "bitrate": 550_000},
    "sharp": {"size": (640, 360), "fps": 30, "bitrate": 900_000},
}
DEFAULT_QUALITY = "smooth"

AIM_SPEEDS = {
    "slow": 120.0,    # ~283 ms hit window
    "normal": 210.0,  # ~162 ms hit window
    "fast": 320.0,    # ~106 ms hit window
}

# --- real game (Chocolate Doom / Freedoom on a headless X display) ----------
DOOM_DISPLAY = os.environ.get("DOOM_DISPLAY", ":99")
DOOM_CAPTURE = (640, 480)
DOOM_CAPTURE_FPS = 30
DOOM_QUALITY = {
    "smooth": {"size": (480, 360), "fps": 20, "bitrate": 400_000},
    "balanced": {"size": (640, 480), "fps": 24, "bitrate": 650_000},
    "sharp": {"size": (640, 480), "fps": 30, "bitrate": 900_000},
}

# --- GZDoom (GL on llvmpipe, 854x480 display :97) ---------------------------
# Rendered at a true 16:9 internal resolution and downscaled for the wire.
# GL (llvmpipe) measured 47 fps at spawn here vs 24 fps for the software
# renderer, so the env script forces vid_rendermode 1. Encode cost stays
# bounded by the per-quality size/fps below (render is the expensive part
# and is already paid for by the smooth preset).
GZDOOM_DISPLAY = os.environ.get("GZDOOM_DISPLAY", ":97")
GZDOOM_CAPTURE = (854, 480)
GZDOOM_CAPTURE_FPS = 30
GZDOOM_QUALITY = {
    "smooth": {"size": (640, 360), "fps": 20, "bitrate": 400_000},
    "balanced": {"size": (854, 480), "fps": 24, "bitrate": 650_000},
    "sharp": {"size": (854, 480), "fps": 30, "bitrate": 900_000},
}

# Runner renders internally at 480x270 and is only offered at low wire
# resolutions: encode/render cost at 720p was exactly the input lag the
# FPS test complained about, and a 270p/30 stream keeps the loop tight.
RUNNER_QUALITY = {
    "smooth": {"size": (480, 270), "fps": 30, "bitrate": 350_000},
    "balanced": {"size": (640, 360), "fps": 30, "bitrate": 550_000},
    # Opt-in: renders natively at 720p. Encode cost on 2 vCPUs is real
    # (measured delivery/RTT logged in tests) — Smooth stays the default.
    "sharp": {"size": (1280, 720), "fps": 30, "bitrate": 1_600_000},
}


def load_font(size, bold=True):
    paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for p in paths:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                pass
    return ImageFont.load_default()


def make_background():
    img = Image.new("RGB", (W, H), (10, 13, 19))
    d = ImageDraw.Draw(img)
    for x in range(0, W, 32):
        d.line([(x, 0), (x, H)], fill=(18, 24, 34))
    for y in range(0, H, 32):
        d.line([(0, y), (W, y)], fill=(18, 24, 34))
    colors = [(94, 234, 212), (74, 222, 128), (250, 204, 21), (248, 113, 113), (129, 140, 248), (236, 72, 153)]
    bw = W // len(colors)
    for i, c in enumerate(colors):
        d.rectangle([i * bw, 0, (i + 1) * bw - 1, 6], fill=c)
    d.text((16, 22), "WEBRTC STREAM TEST", font=load_font(26), fill=(231, 237, 245))
    d.text((16, 56), f"{W}x{H} @ {FPS}fps  ·  software encode", font=load_font(15, False), fill=(134, 151, 171))
    return img


class PacedTrack(VideoStreamTrack):
    """VideoStreamTrack paced against the wall clock.

    aiortc's built-in ``next_timestamp`` advances a fixed 1/30 s per call no
    matter how long encoding took. After any stall it then emits a burst of
    frames to "catch up", which the browser queues in its jitter buffer -> the
    latency creep (200ms -> 2000ms). Here the PTS follows real elapsed time, so
    missed slots are dropped instead of replayed as a burst.
    """

    kind = "video"

    def __init__(self, fps=30, size=(W, H)):
        super().__init__()
        self.fps = max(1, int(fps))
        self._interval = 1.0 / self.fps
        self._size = size
        self._t0 = time.monotonic()
        self._last_pts = -1

    async def _next_pts(self):
        now = time.monotonic()
        slot = math.floor((now - self._t0) / self._interval) + 1
        wait = (self._t0 + slot * self._interval) - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        pts = int((time.monotonic() - self._t0) * VIDEO_CLOCK_RATE)
        if pts <= self._last_pts:
            pts = self._last_pts + 1
        self._last_pts = pts
        return pts

    def _pack(self, img, pts):
        if isinstance(img, np.ndarray):
            if (img.shape[1], img.shape[0]) != self._size:
                img = Image.fromarray(img).resize(self._size, Image.BILINEAR)
                arr = np.ascontiguousarray(np.asarray(img))
            else:
                arr = np.ascontiguousarray(img)
        else:
            if img.size != self._size:
                img = img.resize(self._size, Image.BILINEAR)
            arr = np.ascontiguousarray(np.asarray(img))
        frame = av.VideoFrame.from_ndarray(arr, format="rgb24")
        frame.pts = pts
        frame.time_base = VIDEO_TIME_BASE
        return frame


class TestPatternTrack(PacedTrack):
    kind = "video"

    def __init__(self, fps=30, size=(W, H)):
        super().__init__(fps=fps, size=size)
        self.start = time.time()
        self.n = 0
        self.bg = make_background()
        self.f_big = load_font(52)
        self.f_mono = load_font(28)
        self.f_small = load_font(14, False)

    async def recv(self):
        pts = await self._next_pts()
        t = time.time()
        el = t - self.start
        self.n += 1

        img = self.bg.copy()
        d = ImageDraw.Draw(img)

        # sweeping line (1 revolution / second) — useful for eyeballing latency
        sx = int((el % 1.0) * W)
        d.line([(sx, 72), (sx, H)], fill=(40, 90, 90), width=2)

        # bouncing box
        x = int(((el % 3.0) / 3.0) * (W + 90)) - 45
        y = int(H * 0.56 + 42 * math.sin(el * 2.2))
        d.rectangle([x, y, x + 72, y + 72], fill=(94, 234, 212))
        d.rectangle([x + 10, y + 10, x + 62, y + 62], outline=(10, 13, 19), width=3)

        # server clock
        ms = int((t % 1.0) * 1000)
        clock = time.strftime("%H:%M:%S", time.localtime(t)) + f".{ms:03d}"
        d.text((16, 150), clock, font=self.f_big, fill=(231, 237, 245))
        d.text((16, 212), f"frame {self.n}", font=self.f_mono, fill=(94, 234, 212))
        d.text((16, H - 30), f"server uptime {el:9.2f}s", font=self.f_small, fill=(134, 151, 171))

        # ticker
        for i in range(20):
            bx = int((el * 120 + i * W / 20) % W)
            d.rectangle([bx, H - 15, bx + 11, H - 10], fill=(129, 140, 248))

        return self._pack(img, pts)


class PongGame:
    """Server-side Pong. Player paddle follows the last input instantly."""

    PW, PH, BALL_R = 12, 74, 8
    PLAYER_X, AI_X = 20, W - 20 - 12

    def __init__(self):
        self.last_t = time.time()
        self.font_score = load_font(52)
        self.font_hud = load_font(13, False)
        self.target_y = H / 2
        self.keys = set()
        self.reset()

    def reset(self):
        self.player_y = H / 2
        self.ai_y = H / 2
        self.ball = [W / 2, H / 2]
        self.vel = [230.0, random.uniform(-150, 150)]
        self.pscore = 0
        self.ascore = 0
        self.target_y = H / 2
        self.keys.clear()

    def handle(self, msg):
        kind = msg.get("type")
        if kind == "input":
            try:
                y = float(msg.get("y", 0.5))
            except (TypeError, ValueError):
                return
            self.target_y = max(0.0, min(1.0, y)) * H
        elif kind == "key":
            key = msg.get("key")
            if key not in ("up", "down"):
                return
            if msg.get("down"):
                self.keys.add(key)
            else:
                self.keys.discard(key)

    def _serve(self, direction):
        self.ball = [W / 2, H / 2]
        self.vel = [230.0 * direction, random.uniform(-150, 150)]

    def step(self):
        now = time.time()
        dt = min(0.05, max(0.0, now - self.last_t))
        self.last_t = now
        if dt <= 0:
            return

        # keyboard control (mouse input sets target_y directly)
        speed = 560.0
        if "up" in self.keys:
            self.target_y -= speed * dt
        if "down" in self.keys:
            self.target_y += speed * dt
        self.target_y = max(self.PH / 2, min(H - self.PH / 2, self.target_y))
        self.player_y = self.target_y

        x, y = self.ball
        vx, vy = self.vel
        x += vx * dt
        y += vy * dt

        if y < self.BALL_R:
            y = self.BALL_R
            vy = abs(vy)
        elif y > H - self.BALL_R:
            y = H - self.BALL_R
            vy = -abs(vy)

        # player paddle (left)
        if vx < 0 and self.PLAYER_X <= x - self.BALL_R <= self.PLAYER_X + self.PW:
            if abs(y - self.player_y) <= self.PH / 2 + self.BALL_R:
                x = self.PLAYER_X + self.PW + self.BALL_R
                vx = abs(vx) * 1.02
                vy += ((y - self.player_y) / (self.PH / 2)) * 110

        # ai paddle (right)
        if vx > 0 and self.AI_X <= x + self.BALL_R <= self.AI_X + self.PW:
            if abs(y - self.ai_y) <= self.PH / 2 + self.BALL_R:
                x = self.AI_X - self.BALL_R
                vx = -abs(vx) * 1.02
                vy += ((y - self.ai_y) / (self.PH / 2)) * 90

        # keep the ball from getting silly
        vx = max(-520.0, min(520.0, vx))
        vy = max(-420.0, min(420.0, vy))

        # scoring
        if x < -30:
            self.ascore += 1
            self._serve(1)
            x, y, vx, vy = *self.ball, *self.vel
        elif x > W + 30:
            self.pscore += 1
            self._serve(-1)
            x, y, vx, vy = *self.ball, *self.vel

        # ai follows the ball with a capped speed so it is beatable
        diff = y - self.ai_y
        if abs(diff) > 4:
            step = min(330.0 * dt, abs(diff))
            self.ai_y += step if diff > 0 else -step
        self.ai_y = max(self.PH / 2, min(H - self.PH / 2, self.ai_y))

        self.ball = [x, y]
        self.vel = [vx, vy]

    def render(self, size=(W, H)):
        img = Image.new("RGB", (W, H), (8, 11, 16))
        d = ImageDraw.Draw(img)

        for gx in range(0, W, 40):
            d.line([(gx, 0), (gx, H)], fill=(13, 18, 27))
        for gy in range(0, H, 40):
            d.line([(0, gy), (W, gy)], fill=(13, 18, 27))

        d.rectangle([8, 8, W - 9, H - 9], outline=(30, 40, 56), width=2)
        for gy in range(22, H - 22, 26):
            d.line([(W // 2, gy), (W // 2, gy + 13)], fill=(30, 40, 56), width=2)

        d.text((W // 2 - 46, 16), str(self.pscore), font=self.font_score, fill=(94, 234, 212))
        d.text((W // 2 + 22, 16), str(self.ascore), font=self.font_score, fill=(129, 140, 248))

        # player paddle + glow
        py = self.player_y
        d.rounded_rectangle([self.PLAYER_X - 3, py - self.PH / 2 - 3, self.PLAYER_X + self.PW + 3, py + self.PH / 2 + 3],
                            radius=8, fill=(20, 50, 48))
        d.rounded_rectangle([self.PLAYER_X, py - self.PH / 2, self.PLAYER_X + self.PW, py + self.PH / 2],
                            radius=6, fill=(94, 234, 212))
        # ai paddle
        ay = self.ai_y
        d.rounded_rectangle([self.AI_X, ay - self.PH / 2, self.AI_X + self.PW, ay + self.PH / 2],
                            radius=6, fill=(129, 140, 248))

        # ball
        bx, by = self.ball
        r = self.BALL_R
        d.ellipse([bx - r - 4, by - r - 4, bx + r + 4, by + r + 4], outline=(60, 120, 112), width=1)
        d.ellipse([bx - r, by - r, bx + r, by + r], fill=(240, 250, 255))

        d.text((18, H - 24), "MOVE MOUSE / ↑ ↓", font=self.font_hud, fill=(110, 128, 149))
        d.text((W - 18, H - 24), "WEBRTC PONG", font=self.font_hud, fill=(110, 128, 149), anchor="ra")
        if size != (W, H):
            img = img.resize(size, Image.BILINEAR)
        return img


class GameTrack(PacedTrack):
    kind = "video"

    def __init__(self, game, fps=30, size=(W, H)):
        super().__init__(fps=fps, size=size)
        self.game = game

    async def recv(self):
        pts = await self._next_pts()
        self.game.step()
        return self._pack(self.game.render(self._size), pts)


class AimGame:
    """Moving-orb latency test.

    The orb is rendered server-side and streamed to you. When you click where
    you *see* it, the click travels back over the data channel and is compared
    with where the orb actually was at the moment you clicked. That gap, in
    pixels, divided by the orb's speed = your video + input latency in ms.
    """

    R = 34
    SPEED = 210.0
    MARGIN = 44

    def __init__(self, speed=210.0):
        self.last_t = time.monotonic()
        self.SPEED = float(speed)
        self.history = collections.deque(maxlen=400)
        self.hits = 0
        self.misses = 0
        self.streak = 0
        self.best_streak = 0
        self.dist_sum = 0.0
        self.dist_n = 0
        self.last = None
        self.font_hud = load_font(13, False)
        self.font_score = load_font(30)
        self._place()

    def _place(self):
        a = random.uniform(-math.pi, math.pi)
        self.x = random.uniform(self.MARGIN + self.R, W - self.MARGIN - self.R)
        self.y = random.uniform(self.MARGIN + self.R + 26, H - self.MARGIN - self.R)
        self.vx = math.cos(a) * self.SPEED
        self.vy = math.sin(a) * self.SPEED
        if abs(self.vx) < 70:
            self.vx = 70 if self.vx >= 0 else -70
        if abs(self.vy) < 70:
            self.vy = 70 if self.vy >= 0 else -70
        self.history.clear()
        self.history.append((time.monotonic(), self.x, self.y))

    def step(self):
        now = time.monotonic()
        dt = min(0.06, max(0.0, now - self.last_t))
        self.last_t = now
        if dt <= 0:
            return

        self.x += self.vx * dt
        self.y += self.vy * dt
        lo_x, hi_x = self.MARGIN + self.R, W - self.MARGIN - self.R
        lo_y, hi_y = self.MARGIN + self.R + 26, H - self.MARGIN - self.R
        if self.x < lo_x:
            self.x, self.vx = lo_x, abs(self.vx)
        elif self.x > hi_x:
            self.x, self.vx = hi_x, -abs(self.vx)
        if self.y < lo_y:
            self.y, self.vy = lo_y, abs(self.vy)
        elif self.y > hi_y:
            self.y, self.vy = hi_y, -abs(self.vy)

        self.history.append((now, self.x, self.y))

    def _pos_at(self, t):
        if not self.history:
            return self.x, self.y
        best = self.history[0]
        for sample in self.history:
            if abs(sample[0] - t) < abs(best[0] - t):
                best = sample
            if sample[0] > t:
                break
        return best[1], best[2]

    def click(self, nx, ny, rtt_ms):
        now = time.monotonic()
        cx = max(0.0, min(1.0, float(nx))) * W
        cy = max(0.0, min(1.0, float(ny))) * H
        try:
            rtt = max(0.0, min(1500.0, float(rtt_ms)))
        except (TypeError, ValueError):
            rtt = 0.0
        t_made = now - (rtt / 2000.0)
        tx, ty = self._pos_at(t_made)
        dist = math.hypot(cx - tx, cy - ty)
        hit = dist <= self.R

        self.dist_sum += dist
        self.dist_n += 1
        if hit:
            self.hits += 1
            self.streak += 1
            self.best_streak = max(self.best_streak, self.streak)
            self._place()
        else:
            self.misses += 1
            self.streak = 0

        lag = dist / self.SPEED * 1000.0
        self.last = {
            "hit": hit, "cx": cx, "cy": cy, "tx": tx, "ty": ty,
            "time": time.monotonic(),
        }
        return {
            "type": "result",
            "hit": hit,
            "dist": round(dist, 1),
            "lag": round(lag, 1),
            "hits": self.hits,
            "misses": self.misses,
            "streak": self.streak,
            "best": self.best_streak,
            "avg_dist": round(self.dist_sum / self.dist_n, 1),
            "avg_lag": round(self.dist_sum / self.dist_n / self.SPEED * 1000.0, 1),
            "cx": round(cx, 1), "cy": round(cy, 1),
            "tx": round(tx, 1), "ty": round(ty, 1),
        }

    def render(self, size=(W, H)):
        img = Image.new("RGB", (W, H), (8, 11, 16))
        d = ImageDraw.Draw(img)
        for gx in range(0, W, 40):
            d.line([(gx, 0), (gx, H)], fill=(12, 17, 25))
        for gy in range(0, H, 40):
            d.line([(0, gy), (W, gy)], fill=(12, 17, 25))
        d.rectangle([8, 8, W - 9, H - 9], outline=(30, 40, 56), width=2)

        # feedback: a line from where you clicked to where the orb really was
        if self.last is not None and (time.monotonic() - self.last["time"]) < 0.9:
            lr = self.last
            col = (74, 222, 128) if lr["hit"] else (248, 113, 113)
            d.line([(lr["cx"], lr["cy"]), (lr["tx"], lr["ty"])], fill=col, width=2)
            d.ellipse([lr["cx"] - 6, lr["cy"] - 6, lr["cx"] + 6, lr["cy"] + 6],
                      outline=col, width=2)
            d.ellipse([lr["tx"] - self.R, lr["ty"] - self.R,
                       lr["tx"] + self.R, lr["ty"] + self.R], outline=col, width=1)

        # orb
        r = self.R
        d.ellipse([self.x - r - 7, self.y - r - 7, self.x + r + 7, self.y + r + 7],
                  outline=(60, 40, 60), width=1)
        d.ellipse([self.x - r, self.y - r, self.x + r, self.y + r], fill=(236, 72, 153))
        d.ellipse([self.x - 15, self.y - 15, self.x + 15, self.y + 15], fill=(255, 214, 234))
        d.line([(self.x - 10, self.y), (self.x + 10, self.y)], fill=(255, 255, 255), width=2)
        d.line([(self.x, self.y - 10), (self.x, self.y + 10)], fill=(255, 255, 255), width=2)

        total = self.hits + self.misses
        rate = (self.hits / total * 100.0) if total else 0.0
        d.text((18, 14), f"HIT {self.hits}/{total}  ({rate:.0f}%)",
               font=self.font_score, fill=(231, 237, 245))
        d.text((18, 50), f"streak {self.streak}  ·  best {self.best_streak}",
               font=self.font_hud, fill=(134, 151, 171))
        d.text((W - 18, 16), "CLICK THE ORB", font=self.font_hud,
               fill=(110, 128, 149), anchor="ra")
        d.text((W - 18, 34), "gap = lag", font=self.font_hud,
               fill=(94, 234, 212), anchor="ra")
        if self.dist_n:
            avg_ms = self.dist_sum / self.dist_n / self.SPEED * 1000.0
            d.text((W - 18, 54), f"avg miss {self.dist_sum / self.dist_n:4.1f}px ≈ {avg_ms:4.0f}ms",
                   font=self.font_hud, fill=(134, 151, 171), anchor="ra")

        if size != (W, H):
            img = img.resize(size, Image.BILINEAR)
        return img


class AimTrack(PacedTrack):
    kind = "video"

    def __init__(self, game, fps=30, size=(W, H)):
        super().__init__(fps=fps, size=size)
        self.game = game

    async def recv(self):
        pts = await self._next_pts()
        self.game.step()
        return self._pack(self.game.render(self._size), pts)


class FpsGame:
    """Lightweight server-side raycaster FPS (flat-shaded walls, billboard
    enemies). Rendered here at 640x360 so the whole loop — touch/keyboard
    over the data channel, game step, VP8 encode, back to the browser — is
    the latency being tested. Input arrives as a continuous state
    ({type:'input', fwd, str, turn, fire, run}) plus look deltas
    ({type:'look', dx, dy}) for drag / pointer-lock aiming.
    """

    FOV = 1.15  # ~66 degrees
    WALL_COLORS = {
        1: (104, 116, 134),  # stone
        2: (156, 74, 52),    # brick
        3: (86, 130, 112),   # metal
        4: (176, 116, 54),   # rust
    }
    MAP = [
        "####################",
        "#S...#.............#",
        "#....#..BB..#..E...#",
        "#....#..BB..#......#",
        "#..##....#..#####..#",
        "#..##.E..#..#...#..#",
        "#......##...#.#.#..#",
        "####.#####..#.#.#..#",
        "#....#...E..#...#..#",
        "#.E..#..#.##..#.#..#",
        "#....#..#..G..#.#..#",
        "#..###..#..G..#.#..#",
        "#..#.....##...#...#",
        "#..#.#########.#.E.#",
        "#..#.#.......#.#...#",
        "#..#.#.#.###.#.###.#",
        "#....#.#...#.#.....#",
        "#.####.#.#.#.#####.#",
        "#......#...#.....#E#",
        "####################",
    ]
    TYPE_OF = {"#": 1, "B": 2, "G": 3, "O": 4}

    def __init__(self):
        self.last_t = time.monotonic()
        self.font_hud = load_font(15, False)
        self.font_score = load_font(30)
        self.font_banner = load_font(44)
        rows = [r.ljust(max(len(r) for r in self.MAP), "#") for r in self.MAP]
        self.map_h = len(rows)
        self.map_w = len(rows[0])
        self.grid = []
        self.spawn_points = []
        self.player_spawn = (2.5, 2.5)
        for y, row in enumerate(rows):
            grow = []
            for x, ch in enumerate(row):
                if ch == "S":
                    self.player_spawn = (x + 0.5, y + 0.5)
                    grow.append(0)
                elif ch == "E":
                    self.spawn_points.append((x + 0.5, y + 0.5))
                    grow.append(0)
                else:
                    grow.append(self.TYPE_OF.get(ch, 1) if ch != "." else 0)
            self.grid.append(grow)
        self.grid_np = np.array(self.grid, dtype=np.int32)
        if not self.spawn_points:
            self.spawn_points = [(self.map_w - 2.5, self.map_h - 2.5)]
        # tall background (extra 120px top/bottom) cropped per-frame for pitch
        self.bg_tall = self._make_bg(height=H + 240, horizon=H // 2 + 120)
        # input state (latest wins; look deltas accumulate until consumed)
        self.in_fwd = 0.0
        self.in_str = 0.0
        self.in_turn = 0.0
        self.in_fire = False
        self.in_run = False
        self.look_dx = 0.0
        self.look_dy = 0.0
        self.reset_player()
        self.wave = 0
        self.kills = 0
        self.deaths = 0
        self.enemies = []
        self.banner_t = 0.0
        self._next_wave()

    # -- setup -------------------------------------------------------------
    def _make_bg(self, height=H, horizon=None):
        if horizon is None:
            horizon = height // 2
        img = Image.new("RGB", (W, height), (8, 10, 16))
        d = ImageDraw.Draw(img)
        for y in range(horizon):
            t = y / max(1, horizon)
            c = tuple(int(a + (b - a) * t) for a, b in zip((8, 10, 16), (34, 44, 62)))
            d.line([(0, y), (W, y)], fill=c)
        for y in range(horizon, height):
            t = (y - horizon) / max(1, height - horizon)
            c = tuple(int(a + (b - a) * t) for a, b in zip((52, 44, 36), (22, 17, 13)))
            d.line([(0, y), (W, y)], fill=c)
        return img

    def reset_player(self):
        self.px, self.py = self.player_spawn
        self.yaw = 0.0  # facing +x (east, into the map)
        self.pitch = 0.0
        self.hp = 100
        self.ammo = 50
        self.alive = True
        self.dead_t = 0.0
        self.reloading = False
        self.reload_t = 0.0
        self.fire_cd = 0.0
        self.muzzle_t = 0.0
        self.recoil = 0.0
        self.hurt_t = 0.0
        self.bob_phase = 0.0
        self.moving = False

    def _next_wave(self):
        self.wave += 1
        self.wave_total = 4 + self.wave * 2
        self.wave_spawned = 0
        self.wave_kills = 0
        self.spawn_t = 0.2
        self.banner_t = 2.2

    def state(self):
        return {
            "hp": max(0, int(self.hp)),
            "ammo": 0 if self.reloading else int(self.ammo),
            "kills": int(self.kills),
            "wave": int(self.wave),
            "foes": len(self.enemies),
            "deaths": int(self.deaths),
        }

    # -- input -------------------------------------------------------------
    def handle(self, msg):
        kind = msg.get("type")
        if kind == "input":
            def clamp1(v):
                try:
                    return max(-1.0, min(1.0, float(v)))
                except (TypeError, ValueError):
                    return 0.0
            self.in_fwd = clamp1(msg.get("fwd", 0))
            self.in_str = clamp1(msg.get("str", 0))
            self.in_turn = clamp1(msg.get("turn", 0))
            self.in_fire = bool(msg.get("fire"))
            self.in_run = bool(msg.get("run"))
            if "look_dx" in msg or "look_dy" in msg:
                try:
                    self.look_dx += float(msg.get("look_dx", 0))
                    self.look_dy += float(msg.get("look_dy", 0))
                except (TypeError, ValueError):
                    pass
        elif kind == "look":
            try:
                self.look_dx += float(msg.get("dx", 0))
                self.look_dy += float(msg.get("dy", 0))
            except (TypeError, ValueError):
                pass

    # -- world helpers -----------------------------------------------------
    def _cell(self, ix, iy):
        if ix < 0 or iy < 0 or ix >= self.map_w or iy >= self.map_h:
            return 1
        return self.grid[iy][ix]

    def _solid(self, x, y):
        return self._cell(int(x), int(y)) > 0

    def _move(self, x, y, dx, dy, r):
        # axis-separated movement with a circle-ish (box) collision check
        nx = x + dx
        if not (self._solid(nx - r, y - r) or self._solid(nx + r, y - r)
                or self._solid(nx - r, y + r) or self._solid(nx + r, y + r)):
            x = nx
        ny = y + dy
        if not (self._solid(x - r, ny - r) or self._solid(x + r, ny - r)
                or self._solid(x - r, ny + r) or self._solid(x + r, ny + r)):
            y = ny
        return x, y

    def _cast(self, angles):
        """Vectorised DDA. Returns (perp_dist, side, wall_type) per angle."""
        n = len(angles)
        dirx = np.cos(angles)
        diry = np.sin(angles)
        mapx = np.full(n, int(self.px), dtype=np.int32)
        mapy = np.full(n, int(self.py), dtype=np.int32)
        inf = 1e30
        ddx = np.where(dirx == 0, inf, np.abs(1.0 / np.where(dirx == 0, 1, dirx)))
        ddy = np.where(diry == 0, inf, np.abs(1.0 / np.where(diry == 0, 1, diry)))
        sdx = np.where(dirx < 0, (self.px - mapx) * ddx, (mapx + 1 - self.px) * ddx)
        sdy = np.where(diry < 0, (self.py - mapy) * ddy, (mapy + 1 - self.py) * ddy)
        hit = np.zeros(n, dtype=bool)
        side = np.zeros(n, dtype=np.int32)
        dist = np.full(n, 40.0)
        for _ in range(72):
            active = ~hit
            if not active.any():
                break
            go_x = active & (sdx < sdy)
            go_y = active & ~go_x
            mapx = np.where(go_x, mapx + np.where(dirx < 0, -1, 1), mapx)
            mapy = np.where(go_y, mapy + np.where(diry < 0, -1, 1), mapy)
            sdx = np.where(go_x, sdx + ddx, sdx)
            sdy = np.where(go_y, sdy + ddy, sdy)
            side = np.where(go_y, 1, side)
            cx = np.clip(mapx, 0, self.map_w - 1)
            cy = np.clip(mapy, 0, self.map_h - 1)
            cells = self.grid_np[cy, cx]
            newly = active & (cells > 0)
            if newly.any():
                dist = np.where(newly, np.where(side == 0, sdx - ddx, sdy - ddy), dist)
                hit |= newly
        cx = np.clip(mapx, 0, self.map_w - 1)
        cy = np.clip(mapy, 0, self.map_h - 1)
        parity = ((cx + cy) & 1).astype(np.int32)
        return dist, side, self.grid_np[cy, cx], parity

    def _los_dist(self, tx, ty):
        ang = math.atan2(ty - self.py, tx - self.px)
        d = self._cast(np.array([ang]))[0]
        return float(d[0]), float(math.hypot(tx - self.px, ty - self.py))

    def _spawn_enemy(self):
        pts = [p for p in self.spawn_points
               if math.hypot(p[0] - self.px, p[1] - self.py) > 4.0]
        if not pts:
            pts = self.spawn_points
        x, y = random.choice(pts)
        speed = min(2.2, 1.15 + 0.12 * (self.wave - 1) + random.uniform(0, 0.3))
        self.enemies.append({
            "x": x, "y": y, "hp": 100.0, "maxhp": 100.0, "speed": speed,
            "phase": random.uniform(0, 6.28), "attack_t": 0.0,
            "flash_t": 0.0, "wander_t": 0.0, "wx": 1.0, "wy": 0.0,
            "shirt": random.choice([(166, 52, 44), (52, 96, 140), (72, 140, 74), (150, 100, 40)]),
        })
        self.wave_spawned += 1

    # -- simulation --------------------------------------------------------
    def step(self):
        now = time.monotonic()
        dt = min(0.05, max(0.0, now - self.last_t))
        self.last_t = now
        if dt <= 0:
            return
        # timers
        self.fire_cd = max(0.0, self.fire_cd - dt)
        self.muzzle_t = max(0.0, self.muzzle_t - dt)
        self.hurt_t = max(0.0, self.hurt_t - dt)
        self.recoil = max(0.0, self.recoil - dt * 6.0)
        self.banner_t = max(0.0, self.banner_t - dt)
        if self.spawn_t > 0:
            self.spawn_t -= dt
        if self.reloading:
            self.reload_t -= dt
            if self.reload_t <= 0:
                self.reloading = False
                self.ammo = 50

        if not self.alive:
            self.dead_t -= dt
            if self.dead_t <= 0:
                self.reset_player()
            return

        # look (drag/pointer-lock deltas + keyboard turn)
        self.yaw += self.look_dx * 0.0026 + self.in_turn * 2.6 * dt
        self.pitch = max(-110.0, min(110.0, self.pitch - self.look_dy * 0.55))
        self.look_dx = 0.0
        self.look_dy = 0.0

        # move
        speed = 5.2 if self.in_run else 3.4
        fx, fy = math.cos(self.yaw), math.sin(self.yaw)
        rx, ry = -fy, fx
        mx = (fx * self.in_fwd + rx * self.in_str) * speed * dt
        my = (fy * self.in_fwd + ry * self.in_str) * speed * dt
        self.moving = (mx != 0.0 or my != 0.0)
        if self.moving:
            self.px, self.py = self._move(self.px, self.py, mx, my, 0.22)
            self.bob_phase += dt * (9.0 if self.in_run else 6.5)

        # fire (hitscan from screen centre)
        if self.in_fire and self.fire_cd <= 0 and not self.reloading:
            if self.ammo <= 0:
                self.reloading = True
                self.reload_t = 1.1
            else:
                self.ammo -= 1
                self.fire_cd = 0.18
                self.muzzle_t = 0.06
                self.recoil = 1.0
                self._shoot()

        # spawns / wave clear
        if (len(self.enemies) < 4 and self.wave_spawned < self.wave_total
                and self.spawn_t <= 0):
            self._spawn_enemy()
            self.spawn_t = 0.8
        if self.wave_kills >= self.wave_total and not self.enemies:
            self._next_wave()
            self.hp = min(100.0, self.hp + 30)
            self.ammo = 50
            self.reloading = False

        # enemies
        for e in self.enemies:
            e["flash_t"] = max(0.0, e["flash_t"] - dt)
            e["attack_t"] = max(0.0, e["attack_t"] - dt)
            dx = self.px - e["x"]
            dy = self.py - e["y"]
            dist = math.hypot(dx, dy)
            if dist < 1.05:
                if e["attack_t"] <= 0:
                    e["attack_t"] = 0.9
                    self.hp -= 9
                    self.hurt_t = 0.4
                    if self.hp <= 0:
                        self.hp = 0
                        self.alive = False
                        self.dead_t = 3.0
                        self.deaths += 1
                        break
                continue
            walld, _ = self._los_dist(e["x"], e["y"])
            if walld >= dist - 0.1:
                vx, vy = dx / max(dist, 1e-6), dy / max(dist, 1e-6)
            else:
                e["wander_t"] -= dt
                if e["wander_t"] <= 0:
                    e["wander_t"] = random.uniform(0.8, 2.0)
                    a = random.uniform(-math.pi, math.pi)
                    e["wx"], e["wy"] = math.cos(a), math.sin(a)
                vx, vy = e["wx"], e["wy"]
            step = e["speed"] * dt
            e["x"], e["y"] = self._move(e["x"], e["y"], vx * step, vy * step, 0.28)
            e["phase"] += dt * e["speed"] * 3.2
            # separation
            for o in self.enemies:
                if o is e:
                    continue
                sx, sy = e["x"] - o["x"], e["y"] - o["y"]
                sd = math.hypot(sx, sy)
                if 0 < sd < 0.55:
                    e["x"] += sx / sd * 0.02
                    e["y"] += sy / sd * 0.02

    def _shoot(self):
        walld = self._cast(np.array([self.yaw]))[0]
        walld = float(walld[0])
        best, best_ang = None, 1e9
        for e in self.enemies:
            dx, dy = e["x"] - self.px, e["y"] - self.py
            dist = math.hypot(dx, dy)
            if dist > walld + 0.3 or dist < 1e-6:
                continue
            diff = abs((math.atan2(dy, dx) - self.yaw + math.pi) % (2 * math.pi) - math.pi)
            tol = math.atan2(0.38, dist) + 0.02
            if diff < tol and diff < best_ang:
                best, best_ang = e, diff
        if best is not None:
            best["hp"] -= 34
            best["flash_t"] = 0.12
            if best["hp"] <= 0:
                self.enemies.remove(best)
                self.kills += 1
                self.wave_kills += 1

    # -- render ------------------------------------------------------------
    def render(self, size=(W, H)):
        crop_top = int(120 - self.pitch)
        img = self.bg_tall.crop((0, crop_top, W, crop_top + H))
        d = ImageDraw.Draw(img)
        horizon = int(H // 2 + self.pitch)
        angles = self.yaw + np.linspace(-self.FOV / 2, self.FOV / 2, W, endpoint=False)
        dists, sides, types, parity = self._cast(angles)
        wall_colors = [(104, 116, 134), (156, 74, 52), (86, 130, 112), (176, 116, 54)]
        for x in range(W):
            dist = float(dists[x])
            wh = int(H / max(dist, 0.05))
            top = horizon - wh // 2
            bot = top + wh
            base = wall_colors[int(types[x]) - 1] if 1 <= int(types[x]) <= 4 else wall_colors[0]
            shade = max(0.22, 1.0 - dist / 24.0) * (0.72 if sides[x] else 1.0)
            if parity[x]:
                shade *= 0.88
            # panel seam every ~1 world unit along the wall
            if dist - int(dist) < 0.05:
                shade *= 0.6
            fog = min(0.55, dist / 26.0 * 0.55)
            col = tuple(int(min(255, c * shade * (1 - fog) + 30 * fog)) for c in base)
            y0, y1 = max(0, top), min(H, bot)
            if y1 > y0:
                d.line([(x, y0), (x, y1 - 1)], fill=col)
                dark = tuple(int(c * 0.55) for c in col)
                light = tuple(min(255, int(c * 1.3)) for c in col)
                if bot - 2 > y0:
                    d.line([(x, bot - 3), (x, bot - 1)], fill=dark)  # baseboard
                if top + 2 < y1:
                    d.line([(x, y0), (x, min(y1 - 1, top + 2))], fill=light)  # top trim
                midy = top + wh // 2
                if y0 < midy < y1:
                    d.line([(x, midy), (x, midy)], fill=dark)  # panel seam

        # enemies, far to near
        for e in sorted(self.enemies, key=lambda z: -(z["x"] - self.px) ** 2 - (z["y"] - self.py) ** 2):
            dx, dy = e["x"] - self.px, e["y"] - self.py
            dist = math.hypot(dx, dy)
            ang = math.atan2(dy, dx)
            diff = (ang - self.yaw + math.pi) % (2 * math.pi) - math.pi
            if abs(diff) > self.FOV * 0.62:
                continue
            perp = max(0.25, dist * math.cos(diff))
            sx = int(W / 2 + (math.tan(diff) / math.tan(self.FOV / 2)) * (W / 2))
            if sx < -80 or sx > W + 80:
                continue
            wall_at = float(dists[max(0, min(W - 1, sx))])
            if perp > wall_at * 1.08:
                continue
            sh = int(H * 0.92 / perp)
            sw = max(8, int(sh * 0.42))
            feet = horizon + int((H * 0.5) / perp)
            top = feet - sh
            flash = e["flash_t"] > 0
            shirt = (240, 240, 240) if flash else e["shirt"]
            skin = (255, 220, 180) if not flash else (255, 240, 240)
            # shadow
            d.ellipse([sx - sw * 0.55, feet - sw * 0.12, sx + sw * 0.55, feet + sw * 0.12], fill=(10, 10, 10))
            # legs (walk swing)
            swing = int(math.sin(e["phase"]) * sw * 0.22)
            leg_h = sh * 0.34
            d.rectangle([sx - sw * 0.28, feet - leg_h, sx - sw * 0.06 + swing, feet], fill=(38, 38, 46))
            d.rectangle([sx + sw * 0.06 - swing, feet - leg_h, sx + sw * 0.28, feet], fill=(38, 38, 46))
            # torso + head + gun
            d.rounded_rectangle([sx - sw * 0.5, top + sh * 0.22, sx + sw * 0.5, feet - leg_h * 0.7],
                                radius=max(2, sw // 6), fill=shirt)
            hr = max(4, sw * 0.26)
            d.ellipse([sx - hr, top, sx + hr, top + hr * 2], fill=skin)
            d.rectangle([sx - 2, top + hr * 0.9, sx + sw * 0.55, top + hr * 1.25], fill=(24, 24, 28))
            if e["hp"] < e["maxhp"]:
                bw = sw
                frac = max(0.0, e["hp"] / e["maxhp"])
                d.rectangle([sx - bw // 2, top - 10, sx + bw // 2, top - 4], fill=(60, 10, 10))
                d.rectangle([sx - bw // 2, top - 10, sx - bw // 2 + int(bw * frac), top - 4], fill=(220, 60, 50))

        # gun viewmodel (bobs while moving, kicks on fire)
        if self.alive:
            bobx = int(math.sin(self.bob_phase) * 7) if self.moving else 0
            boboy = int(abs(math.cos(self.bob_phase)) * 5) if self.moving else 0
            kick = int(self.recoil * 10)
            gx, gy = W // 2 + bobx, H - 96 + boboy + kick
            d.rounded_rectangle([gx - 15, gy + 26, gx + 15, gy + 96], radius=8, fill=(58, 40, 26))
            d.rectangle([gx - 11, gy, gx + 11, gy + 34], fill=(32, 32, 38))
            d.rectangle([gx - 6, gy - 18, gx + 6, gy + 2], fill=(20, 20, 24))
            if self.muzzle_t > 0:
                d.polygon([(gx - 16, gy - 18), (gx + 16, gy - 18), (gx + 7, gy - 38),
                           (gx + 22, gy - 30), (gx, gy - 52), (gx - 22, gy - 30),
                           (gx - 7, gy - 38)], fill=(250, 200, 60))

        # HUD
        hp_frac = max(0.0, self.hp / 100.0)
        d.rectangle([16, H - 34, 216, H - 18], fill=(40, 10, 10))
        d.rectangle([16, H - 34, 16 + int(200 * hp_frac), H - 18],
                    fill=(220, 60, 50) if hp_frac < 0.3 else (74, 200, 110))
        d.text((18, H - 58), f"HP {int(self.hp)}", font=self.font_hud, fill=(231, 237, 245))
        ammo_txt = "RELOAD…" if self.reloading else f"{int(self.ammo)}"
        d.text((W - 18, H - 58), ammo_txt, font=self.font_score, fill=(231, 237, 245), anchor="ra")
        d.text((16, 14), f"WAVE {self.wave}   KILLS {self.kills}   FOES {len(self.enemies)}",
               font=self.font_hud, fill=(231, 237, 245))
        if self.deaths:
            d.text((W - 18, 14), f"DEATHS {self.deaths}", font=self.font_hud, fill=(248, 113, 113), anchor="ra")
        if self.banner_t > 0:
            d.text((W // 2, 90), f"WAVE {self.wave}", font=self.font_banner,
                   fill=(94, 234, 212), anchor="mm")
        if self.hurt_t > 0:
            wdt = max(2, int(22 * self.hurt_t / 0.4))
            for i in range(wdt):
                d.rectangle([i, i, W - 1 - i, H - 1 - i], outline=(220, 40, 40))
        if not self.alive:
            d.rectangle([0, 0, W - 1, H - 1], fill=(30, 4, 4))
            d.text((W // 2, H // 2 - 20), "YOU DIED", font=self.font_banner, fill=(248, 113, 113), anchor="mm")
            d.text((W // 2, H // 2 + 24), "respawning…", font=self.font_score, fill=(231, 237, 245), anchor="mm")
        if size != (W, H):
            img = img.resize(size, Image.BILINEAR)
        return img


class FpsTrack(PacedTrack):
    kind = "video"

    def __init__(self, game, fps=30, size=(W, H)):
        super().__init__(fps=fps, size=size)
        self.game = game

    async def recv(self):
        pts = await self._next_pts()
        self.game.step()
        return self._pack(self.game.render(self._size), pts)


class _ScaledDraw:
    """ImageDraw proxy that maps virtual 480x270 coordinates onto the real
    frame. Lets _draw_player be authored once at 480x270 and rendered at
    any wire resolution without an expensive resize/paste overlay."""

    def __init__(self, base, sx, sy=None, ox=0.0, oy=0.0):
        self._d = base
        self._sx = sx
        self._sy = sx if sy is None else sy
        self._ox = ox
        self._oy = oy

    def _box(self, b):
        return [b[0] * self._sx + self._ox, b[1] * self._sy + self._oy,
                b[2] * self._sx + self._ox, b[3] * self._sy + self._oy]

    def _pts(self, pts):
        return [(p[0] * self._sx + self._ox, p[1] * self._sy + self._oy) for p in pts]

    def ellipse(self, xy, **kw):
        self._d.ellipse(self._box(xy), **kw)

    def rectangle(self, xy, **kw):
        self._d.rectangle(self._box(xy), **kw)

    def rounded_rectangle(self, xy, radius=0, **kw):
        self._d.rounded_rectangle(self._box(xy), radius=max(1, int(radius * self._sx)), **kw)

    def line(self, xy, width=1, **kw):
        self._d.line(self._pts(xy), width=max(1, int(width * self._sx)), **kw)

    def polygon(self, xy, **kw):
        self._d.polygon(self._pts(xy), **kw)

    def pieslice(self, xy, start, end, **kw):
        self._d.pieslice(self._box(xy), start, end, **kw)


class RunnerGame:
    """Subway-Surfers-style endless runner, rendered server-side at 480x270.

    Three lanes, jump/slide/lane-switch actions arrive as discrete
    {type:'input', action, t} messages (acked with game state). Obstacles
    are placed on a repeating track; trains occupy a lane segment,
    barriers must be jumped, overhead signs must be slid under. Speed
    ramps with distance. Everything is drawn procedurally with PIL:
    sunset sky + parallax skyline, sleepers/rails, passing buildings and
    lamps, coins, trains, and a back-view runner character.
    """

    RW, RH = 480, 270
    HORIZON = 150
    CX = 240
    LANE_PX0 = 92  # px per lane-width at the player plane

    def __init__(self, rw=480, rh=270):
        # Internal render resolution follows the wire quality (480x270
        # smooth, 640x360 balanced, 1280x720 sharp). All drawing is
        # resolution-independent via CX/HORIZON/LANE_PX0 derived here.
        self.RW = int(rw)
        self.RH = int(rh)
        self._s = self.RW / 480.0
        self.CX = self.RW // 2
        self.HORIZON = int(self.RH * 150 / 270)
        self.LANE_PX0 = 92 * self._s
        self.last_t = time.monotonic()
        f = self.RH / 270.0
        self.font_hud = load_font(max(11, int(15 * f)), False)
        self.font_score = load_font(max(16, int(26 * f)))
        self.font_big = load_font(max(24, int(38 * f)))
        self.sky = self._make_sky()
        self.skyline = self._make_skyline()
        self.best = 0
        self._reset()

    # -- assets ------------------------------------------------------------
    def _make_sky(self):
        img = Image.new("RGB", (self.RW, self.RH), (43, 35, 80))
        d = ImageDraw.Draw(img)
        _fs = self.RH / 270.0
        stops = [(0, (43, 35, 80)), (int(70 * _fs), (122, 63, 105)),
                 (int(115 * _fs), (214, 105, 84)), (self.HORIZON, (242, 166, 90))]
        for i in range(len(stops) - 1):
            y0, c0 = stops[i]
            y1, c1 = stops[i + 1]
            for y in range(y0, y1):
                t = (y - y0) / max(1, y1 - y0)
                d.line([(0, y), (self.RW, y)], fill=tuple(int(a + (b - a) * t) for a, b in zip(c0, c1)))
        # sun, low over the horizon
        sx, sy = int(368 * self._s), int(128 * self.RH / 270)
        for r0, c in [(34, (247, 178, 103)), (26, (255, 201, 107)), (19, (255, 220, 140))]:
            r = max(3, int(r0 * self._s))
            d.ellipse([sx - r, sy - r, sx + r, sy + r], fill=c)
        # ground base (track/sleepers are drawn over this per-frame)
        for y in range(self.HORIZON, self.RH):
            t = (y - self.HORIZON) / max(1, self.RH - self.HORIZON)
            c = tuple(int(a + (b - a) * t) for a, b in zip((122, 98, 76), (74, 60, 48)))
            d.line([(0, y), (self.RW, y)], fill=c)
        return img

    def _make_skyline(self):
        # RGB strip with the (purely vertical) sky gradient baked in per
        # row, so render() can paste it unmasked at memory-copy speed.
        s = self._s
        total_w = int(960 * s)
        strip_h = max(24, int(120 * s))
        sky_y = self.HORIZON - int(strip_h * 0.87)
        img = Image.new("RGB", (total_w, strip_h))
        d = ImageDraw.Draw(img)
        fs = self.RH / 270.0
        stops = [
            (0, (43, 35, 80)), (int(70 * fs), (122, 63, 105)),
            (int(115 * fs), (214, 105, 84)), (self.HORIZON, (242, 166, 90)),
            (self.RH, (122, 98, 76)), (self.RH + strip_h, (74, 60, 48)),
        ]
        for row in range(strip_h):
            fy = sky_y + row
            col = stops[0][1] if fy < 0 else stops[-1][1]
            for i in range(len(stops) - 1):
                y0, c0 = stops[i]
                y1, c1 = stops[i + 1]
                if y0 <= fy <= y1:
                    t = (fy - y0) / max(1, y1 - y0)
                    col = tuple(int(a + (b - a) * t) for a, b in zip(c0, c1))
                    break
            d.line([(0, row), (total_w, row)], fill=col)
        rng = random.Random(7)
        x = 0
        while x < total_w:
            bw = max(4, int(rng.randint(28, 66) * s))
            bh = max(4, int(rng.randint(38, 108) * s))
            col = rng.choice([(36, 31, 56), (44, 36, 64), (30, 27, 48)])
            d.rectangle([x, strip_h - bh, x + bw, strip_h], fill=col)
            step_y = max(3, int(10 * s))
            step_x = max(3, int(9 * s))
            win_w = max(1, int(3 * s))
            win_h = max(1, int(4 * s))
            for wy in range(strip_h - bh + max(2, int(6 * s)), strip_h - max(2, int(8 * s)), step_y):
                for wx in range(x + max(1, int(5 * s)), x + bw - max(1, int(5 * s)), step_x):
                    if rng.random() < 0.45:
                        d.rectangle([wx, wy, wx + win_w, wy + win_h], fill=(255, 210, 122))
            x += bw + rng.randint(1, max(2, int(10 * s)))
        return img

    # -- state -------------------------------------------------------------
    def _reset(self):
        self.distance = 0.0
        self.elapsed = 0.0
        self.speed = 8.0
        self.coins = 0
        self.score = 0
        self.lane = 0.0        # smoothed lane position (-1, 0, 1)
        self.target_lane = 0
        self.jump_y = 0.0
        self.jump_v = 0.0
        self.slide_t = 0.0
        self.run_phase = 0.0
        self.over = False
        self.crash_t = 0.0
        self.obstacles = []
        self.coin_list = []
        self.scenery = []
        self.popups = []
        self.next_spawn_z = 48.0
        self.next_scenery_z = 18.0
        self.scenery_side = 1

    def state(self):
        return {
            "score": int(self.score),
            "coins": int(self.coins),
            "speed": round(self.speed / 8.0, 1),
            "best": int(self.best),
            "over": bool(self.over),
            "dist": int(self.distance),
        }

    def handle(self, msg):
        a = msg.get("action")
        if a in ("left", "right", "jump", "slide", "restart"):
            self._action(a)
            return
        key = msg.get("key")
        if key and msg.get("down"):
            mapping = {
                "ArrowLeft": "left", "KeyA": "left",
                "ArrowRight": "right", "KeyD": "right",
                "ArrowUp": "jump", "KeyW": "jump", "Space": "jump",
                "ArrowDown": "slide", "KeyS": "slide",
                "KeyR": "restart",
            }
            if key in mapping:
                self._action(mapping[key])

    def _action(self, a):
        if self.over:
            if a in ("restart", "jump"):
                self._reset()
            return
        if a == "restart":
            self._reset()
        elif a == "left":
            self.target_lane = max(-1, self.target_lane - 1)
        elif a == "right":
            self.target_lane = min(1, self.target_lane + 1)
        elif a == "jump":
            if self.jump_y <= 0:
                self.jump_v = 7.6
                self.jump_y = 0.02
                self.slide_t = 0.0
        elif a == "slide":
            self.slide_t = 0.75
            if self.jump_y > 0:
                self.jump_v = -19.0

    # -- spawning ----------------------------------------------------------
    def _spawn_pattern(self, z):
        kind = random.choice(
            ["train1", "train1", "train2", "barriers", "overhead", "mixed", "coins", "zigzag"])
        lanes = [-1, 0, 1]

        def coin_line(lane, z0, n, h=0.6, step=1.3):
            for i in range(n):
                self.coin_list.append({"lane": lane, "z": z0 + i * step, "h": h, "taken": False})

        def coin_arc(lane, zc):
            for off, hh in [(-2.4, 0.6), (-1.2, 1.3), (0, 1.8), (1.2, 1.3), (2.4, 0.6)]:
                self.coin_list.append({"lane": lane, "z": zc + off, "h": hh, "taken": False})

        if kind == "train1":
            lane = random.choice(lanes)
            self.obstacles.append({"kind": "train", "lane": lane, "z": z, "len": random.uniform(10, 16),
                                   "vz": 0.0, "checked": False, "oncoming": False})
            others = [l for l in lanes if l != lane]
            coin_line(random.choice(others), z - 6, 5)
        elif kind == "train2":
            free = random.choice(lanes)
            for lane in lanes:
                if lane == free:
                    continue
                self.obstacles.append({"kind": "train", "lane": lane, "z": z + random.choice([0, 5]),
                                       "len": random.uniform(10, 15), "vz": 0.0,
                                       "checked": False, "oncoming": False})
            coin_line(free, z - 4, 6)
        elif kind == "barriers":
            chosen = random.sample(lanes, random.choice([1, 2, 2, 3]))
            for lane in chosen:
                self.obstacles.append({"kind": "barrier", "lane": lane, "z": z, "len": 0,
                                       "vz": 0.0, "checked": False, "oncoming": False})
            coin_arc(random.choice(chosen), z)
        elif kind == "overhead":
            chosen = random.sample(lanes, random.choice([1, 2, 2, 3]))
            for lane in chosen:
                self.obstacles.append({"kind": "overhead", "lane": lane, "z": z, "len": 0,
                                       "vz": 0.0, "checked": False, "oncoming": False})
            coin_line(random.choice(chosen), z - 3, 5)
        elif kind == "mixed":
            a, b, c = random.sample(lanes, 3)
            self.obstacles.append({"kind": "train", "lane": a, "z": z, "len": random.uniform(9, 13),
                                   "vz": 0.0, "checked": False, "oncoming": False})
            self.obstacles.append({"kind": "barrier", "lane": b, "z": z + 3, "len": 0,
                                   "vz": 0.0, "checked": False, "oncoming": False})
            coin_line(c, z - 4, 6)
        elif kind == "coins":
            coin_line(random.choice(lanes), z, 7)
        elif kind == "zigzag":
            seq = [0, -1, 0, 1, 0]
            if random.random() < 0.5:
                seq = [-s for s in seq]
            for i, lane in enumerate(seq):
                self.coin_list.append({"lane": lane, "z": z + i * 3.0, "h": 0.6, "taken": False})

    def _spawn_scenery(self, z, side):
        self.scenery.append({
            "side": side, "z": z,
            "kind": random.choice(["building", "building", "lamp"]),
            "h": random.uniform(2.6, 4.6),
            "col": random.choice([(52, 58, 82), (66, 54, 74), (44, 62, 78), (78, 60, 66)]),
            "seed": random.randint(0, 99999),
        })

    # -- simulation --------------------------------------------------------
    def step(self):
        now = time.monotonic()
        dt = min(0.05, max(0.0, now - self.last_t))
        self.last_t = now
        if dt <= 0:
            return
        self.elapsed += dt
        if self.over:
            self.crash_t += dt
            self.speed = max(0.0, self.speed - 26 * dt)
            self.best = max(self.best, self.score)
        else:
            self.speed = min(23.0, 8.0 + self.elapsed * 0.14)
        prev_dist = self.distance
        self.distance += self.speed * dt
        self.score = int(self.distance * 2 + self.coins * 10)
        self.run_phase += dt * self.speed * 1.15

        # lane easing + jump/slide physics
        self.lane += (self.target_lane - self.lane) * min(1.0, dt * 11)
        if self.jump_y > 0 or self.jump_v != 0:
            self.jump_y += self.jump_v * dt
            self.jump_v -= 22.0 * dt
            if self.jump_y <= 0:
                self.jump_y = 0.0
                self.jump_v = 0.0
        self.slide_t = max(0.0, self.slide_t - dt)
        sliding = self.slide_t > 0 and self.jump_y <= 0

        # spawn ahead
        while self.next_spawn_z < self.distance + 85:
            self._spawn_pattern(self.next_spawn_z)
            self.next_spawn_z += random.uniform(17, 25)
        while self.next_scenery_z < self.distance + 75:
            self.scenery_side *= -1
            self._spawn_scenery(self.next_scenery_z, self.scenery_side)
            self.next_scenery_z += random.uniform(9, 14)

        # prune behind
        self.obstacles = [o for o in self.obstacles if o["z"] + o["len"] - self.distance > -6]
        self.coin_list = [c for c in self.coin_list if c["z"] - self.distance > -4 and not c["taken"]]
        self.scenery = [s for s in self.scenery if s["z"] - self.distance > -6]

        if self.over:
            self._decay_popups(dt)
            return

        # oncoming objects close faster (none spawned by patterns currently,
        # but keep the mechanics so train vz is honoured if patterns add it)
        for o in self.obstacles:
            if o["vz"]:
                o["z"] -= o["vz"] * dt

        def overlap(lane):
            return abs(self.lane - lane) < 0.58

        crashed = False
        for o in self.obstacles:
            rel = o["z"] - self.distance
            if o["kind"] == "train":
                if overlap(o["lane"]) and -o["len"] < rel < 0.7:
                    crashed = True
                    break
            elif not o["checked"] and prev_dist - o["z"] <= 0.7 <= rel + (self.distance - prev_dist) + 0.7:
                # crossing the player plane this step (rel just passed 0.7)
                if rel <= 0.7 and (o["z"] - prev_dist) > 0.7:
                    o["checked"] = True
                    if overlap(o["lane"]):
                        if o["kind"] == "barrier" and self.jump_y < 0.5:
                            crashed = True
                            break
                        if o["kind"] == "overhead" and not sliding:
                            crashed = True
                            break
        if crashed:
            self.over = True
            self.crash_t = 0.0
            self.best = max(self.best, self.score)
            self._decay_popups(dt)
            return

        # coins
        for c in self.coin_list:
            rel = c["z"] - self.distance
            if abs(rel) < 0.85 and abs(self.lane - c["lane"]) < 0.62:
                if c["h"] < 1.0 or self.jump_y > 0.45:
                    c["taken"] = True
                    self.coins += 1
                    sx, sy, _ = self._proj(c["lane"], max(0.8, rel))
                    self.popups.append({"x": sx, "y": sy - 26, "ttl": 0.8, "text": "+10"})
        self._decay_popups(dt)

    def _decay_popups(self, dt):
        for p in self.popups:
            p["ttl"] -= dt
            p["y"] -= 22 * dt
        self.popups = [p for p in self.popups if p["ttl"] > 0]

    # -- projection --------------------------------------------------------
    def _proj(self, lane_x, d):
        persp = 1.0 / (1.0 + max(d, 0.0) * 0.20)
        sx = self.CX + lane_x * self.LANE_PX0 * persp
        sy = self.HORIZON + (self.RH - self.HORIZON) * persp
        return sx, sy, persp

    # -- render ------------------------------------------------------------
    def render(self, size=(RW, RH)):
        img = self.sky.copy()
        d = ImageDraw.Draw(img)
        # clouds (slow parallax)
        for i, (cy0, cw0) in enumerate([(26, 54), (48, 38), (16, 44)]):
            cy = int(cy0 * self._s)
            cw = int(cw0 * self._s)
            cx = int((i * 190 * self._s + 40 * self._s - self.distance * 1.5 * self._s
                      - self.elapsed * 2 * self._s) % (self.RW + 140 * self._s)) - int(70 * self._s)
            ch = max(2, int(12 * self._s))
            d.ellipse([cx, cy, cx + cw, cy + ch], fill=(255, 214, 196))
            d.ellipse([cx + cw * 0.3, cy - ch * 0.6, cx + cw * 0.75, cy + ch * 0.7], fill=(255, 214, 196))
        # skyline: strip is 2x screen width, one paste covers the screen
        off = int(self.distance * 3 * self._s) % self.RW
        sky_y = self.HORIZON - int(self.skyline.height * 0.87)
        img.paste(self.skyline, (-off, sky_y))
        d = ImageDraw.Draw(img)

        # track trapezoid
        near_l, _, _ = self._proj(-1.55, 0)
        near_r, _, _ = self._proj(1.55, 0)
        far_l, far_y, _ = self._proj(-1.55, 70)
        far_r, _, _ = self._proj(1.55, 70)
        d.polygon([(near_l, self.RH), (near_r, self.RH), (far_r, far_y), (far_l, far_y)],
                  fill=(86, 72, 60))
        # sleepers marching toward the camera
        spacing = 1.4
        first = 0.5 + (spacing - (self.distance % spacing))
        sd = first
        n = 0
        while sd < 38:
            y0 = self._proj(0, sd)[1]
            y1 = self._proj(0, sd + 0.62)[1]
            xl0, _, _ = self._proj(-1.55, sd)
            xr0, _, _ = self._proj(1.55, sd)
            xl1, _, _ = self._proj(-1.55, sd + 0.62)
            xr1, _, _ = self._proj(1.55, sd + 0.62)
            col = (64, 50, 38) if n % 2 == 0 else (58, 45, 34)
            d.polygon([(xl0, y0), (xr0, y0), (xr1, y1), (xl1, y1)], fill=col)
            sd += spacing
            n += 1
        # rails (segmented so width tapers with perspective)
        for bx in (-1.5, -0.5, 0.5, 1.5):
            dd = 0.0
            while dd < 42:
                x0, y0, p0 = self._proj(bx, dd)
                x1, y1, p1 = self._proj(bx, dd + 6)
                wdt = max(1, int(3.2 * p0))
                d.line([(x0, y0), (x1, y1)], fill=(168, 176, 188), width=wdt)
                dd += 6

        # concrete trench walls along both track edges; segment joints
        # march with the sleepers so the corridor reads as true depth
        def _ph(lane_x, dd, hh):
            gx, gy, gp = self._proj(lane_x, dd)
            return gx, gy - hh * self.LANE_PX0 * gp

        for side in (-1, 1):
            inner_lane = side * 1.55
            outer_lane = side * 1.72
            wh_world = 0.45
            in0 = _ph(inner_lane, 0, wh_world)
            out0 = _ph(outer_lane, 0, wh_world)
            in0b = self._proj(inner_lane, 0)[:2]
            out0b = self._proj(outer_lane, 0)[:2]
            in1 = _ph(inner_lane, 65, wh_world)
            out1 = _ph(outer_lane, 65, wh_world)
            in1b = self._proj(inner_lane, 65)[:2]
            out1b = self._proj(outer_lane, 65)[:2]
            face = (122, 126, 142) if side < 0 else (104, 108, 124)
            d.polygon([out0b, in0b, in1b, out1b], fill=(94, 88, 78))
            d.polygon([in0b, in0, in1, in1b], fill=face)
            d.polygon([in0, out0, out1, in1], fill=(168, 172, 188))
            jd = 0.5 + (spacing - (self.distance % spacing))
            while jd < 38:
                jt0 = _ph(inner_lane, jd, wh_world)
                jb0 = self._proj(inner_lane, jd)[:2]
                d.line([jb0, jt0], fill=(84, 88, 104), width=max(1, int(2 * self._s)))
                jd += spacing

        # scenery (far to near), then obstacles+coins far to near
        for s in sorted(self.scenery, key=lambda z: -(z["z"] - self.distance)):
            rel = s["z"] - self.distance
            if rel < 0.4 or rel > 62:
                continue
            self._draw_scenery(d, s, rel)
        drawables = []
        for o in self.obstacles:
            drawables.append((-(o["z"] - self.distance), o))
        for c in self.coin_list:
            drawables.append((-(c["z"] - self.distance), {**c, "kind": "coin"}))
        for _, it in sorted(drawables, key=lambda z: z[0]):
            rel = it["z"] - self.distance
            if rel < 0.3 or rel > 62:
                continue
            if it["kind"] == "coin":
                self._draw_coin(d, it, rel)
            elif it["kind"] == "train":
                self._draw_train(d, it, rel)
            elif it["kind"] == "barrier":
                self._draw_barrier(d, it, rel)
            else:
                self._draw_overhead(d, it, rel)

        # player authored at virtual 480x270, drawn scaled directly onto
        # the frame at 80% (centre-lane obstacles stay readable), anchored
        # at the virtual ground point (240, 256) -> frame ground line.
        _a = 0.8 * self.RW / 480.0
        _sd = _ScaledDraw(d, _a, 0.8 * self.RH / 270.0,
                          ox=self.RW / 2 - 240 * _a,
                          oy=self.RH * 256 / 270.0 - 256 * (0.8 * self.RH / 270.0))
        self._draw_player(_sd)
        d = ImageDraw.Draw(img)

        # coin popups
        for p in self.popups:
            d.text((p["x"], p["y"]), p["text"], font=self.font_hud, fill=(251, 191, 36), anchor="mm")

        # HUD
        s = self._s
        d.text((int(14 * s), int(10 * s)), f"SCORE {self.score}", font=self.font_score, fill=(255, 255, 255))
        _cx0 = self.RW - int(92 * s)
        d.ellipse([_cx0, int(12 * s), _cx0 + int(14 * s), int(26 * s)], fill=(251, 191, 36), outline=(180, 83, 9))
        d.text((self.RW - int(72 * s), int(10 * s)), f"{self.coins}", font=self.font_score, fill=(255, 255, 255))
        d.text((int(14 * s), self.RH - int(28 * s)), f"{int(self.distance)}m", font=self.font_hud, fill=(255, 255, 255))
        d.text((self.RW - int(14 * s), self.RH - int(28 * s)), f"x{(self.speed / 8.0):.1f}", font=self.font_hud,
               fill=(255, 255, 255), anchor="ra")
        if self.over and self.crash_t > 0.55:
            overlay = Image.new("RGBA", (self.RW, self.RH), (8, 6, 14, 150))
            img_rgba = img.convert("RGBA")
            img_rgba.alpha_composite(overlay)
            img = img_rgba.convert("RGB")
            d = ImageDraw.Draw(img)
            d.rounded_rectangle([int(70 * s), int(62 * s), self.RW - int(70 * s), int(196 * s)],
                                radius=max(3, int(14 * s)), fill=(20, 16, 34))
            d.text((self.CX, int(96 * s)), "GAME OVER", font=self.font_big, fill=(248, 113, 113), anchor="mm")
            d.text((self.CX, int(128 * s)), f"Score {self.score}   Coins {self.coins}", font=self.font_score,
                   fill=(255, 255, 255), anchor="mm")
            d.text((self.CX, int(154 * s)), f"Best {self.best}   {int(self.distance)}m", font=self.font_hud,
                   fill=(203, 213, 225), anchor="mm")
            d.text((self.CX, int(178 * s)), "Tap / Space to run again", font=self.font_hud,
                   fill=(94, 234, 212), anchor="mm")
        if size != (self.RW, self.RH):
            img = img.resize(size, Image.BILINEAR)
        return img

    def _draw_scenery(self, d, s, rel):
        lane_x = s["side"] * 2.95
        sx, sy, persp = self._proj(lane_x, rel)
        unit = self.LANE_PX0 * persp
        if s["kind"] == "lamp":
            top = sy - 2.6 * unit
            d.line([(sx, sy), (sx, top)], fill=(30, 30, 38), width=max(1, int(3 * persp)))
            arm = -s["side"] * 0.5 * unit
            d.line([(sx, top), (sx + arm, top)], fill=(30, 30, 38), width=max(1, int(3 * persp)))
            r = max(2, int(0.16 * unit))
            lx, ly = sx + arm, top
            d.ellipse([lx - r * 2, ly - r, lx + r * 2, ly + r], fill=(255, 214, 120))
            d.ellipse([lx - r, ly - r // 2, lx + r, ly + r // 2], fill=(255, 240, 190))
            return
        bw = 1.7 * unit
        bh = s["h"] * unit
        x0, x1 = sx - bw / 2, sx + bw / 2
        top_b = sy - bh
        # extruded box: roof + track-facing side toward the vanishing point
        dxv = (self.CX - sx) * 0.22
        dyv = -bh * 0.14
        d.polygon([(x0, top_b), (x1, top_b), (x1 + dxv, top_b + dyv), (x0 + dxv, top_b + dyv)],
                  fill=tuple(min(255, int(c * 1.3)) for c in s["col"]))
        side_col = tuple(int(c * 0.62) for c in s["col"])
        if s["side"] < 0:
            d.polygon([(x1, top_b), (x1 + dxv, top_b + dyv), (x1 + dxv, sy + dyv), (x1, sy)], fill=side_col)
        else:
            d.polygon([(x0, top_b), (x0 + dxv, top_b + dyv), (x0 + dxv, sy + dyv), (x0, sy)], fill=side_col)
        d.rectangle([x0, top_b, x1, sy], fill=s["col"])
        if unit < 14:
            return
        rng = random.Random(s["seed"])
        cols = 3
        rows = max(2, int(s["h"]))
        for r in range(rows):
            for c in range(cols):
                if rng.random() < 0.5:
                    wx = x0 + bw * (0.15 + 0.28 * c)
                    wy = sy - bh + bh * (0.12 + 0.8 * r / max(1, rows))
                    d.rectangle([wx, wy, wx + max(2, bw * 0.12), wy + max(2, bh * 0.09)],
                                fill=(255, 214, 122))

    def _draw_coin(self, d, c, rel):
        sx, sy, persp = self._proj(c["lane"], rel)
        unit = self.LANE_PX0 * persp
        cy = sy - c["h"] * unit
        spin = abs(math.cos(self.elapsed * 5 + c["z"]))
        rx = max(1.5, 0.30 * unit * (0.35 + 0.65 * spin))
        ry = 0.30 * unit
        d.ellipse([sx - rx, cy - ry, sx + rx, cy + ry], fill=(251, 191, 36), outline=(180, 83, 9), width=2)
        d.ellipse([sx - rx * 0.5, cy - ry * 0.5, sx + rx * 0.5, cy + ry * 0.5], fill=(253, 224, 130))

    def _draw_barrier(self, d, o, rel):
        sx, sy, persp = self._proj(o["lane"], rel)
        unit = self.LANE_PX0 * persp
        bw = 0.94 * unit
        top = sy - 0.95 * unit
        bot = sy - 0.42 * unit
        _sh = max(2, int(0.10 * unit))
        d.ellipse([sx - bw * 0.55, sy - _sh, sx + bw * 0.55, sy + _sh], fill=(42, 34, 28))
        for lx in (sx - bw / 2 + 3, sx + bw / 2 - 3):
            d.rectangle([lx - 2, bot, lx + 2, sy], fill=(70, 70, 78))
        d.rounded_rectangle([sx - bw / 2, top, sx + bw / 2, bot], radius=3, fill=(234, 88, 12))
        stripe_w = bw / 6
        for i in range(3):
            x = sx - bw / 2 + i * 2 * stripe_w
            d.rectangle([x, top, x + stripe_w, bot], fill=(255, 255, 255))

    def _draw_overhead(self, d, o, rel):
        sx, sy, persp = self._proj(o["lane"], rel)
        unit = self.LANE_PX0 * persp
        bw = 1.04 * unit
        top = sy - 2.05 * unit
        bot = sy - 1.12 * unit
        _sh = max(2, int(0.10 * unit))
        d.ellipse([sx - bw * 0.55, sy - _sh, sx + bw * 0.55, sy + _sh], fill=(42, 34, 28))
        for px in (sx - bw / 2, sx + bw / 2):
            d.rectangle([px - 2, top, px + 2, sy], fill=(52, 52, 62))
        d.rounded_rectangle([sx - bw / 2, top, sx + bw / 2, bot], radius=3, fill=(30, 30, 40))
        # chevrons
        step = bw / 5
        for i in range(5):
            x = sx - bw / 2 + i * step
            d.polygon([(x + 2, bot - 4), (x + step / 2, top + 4), (x + step - 2, bot - 4)],
                      fill=(250, 204, 21))
        for i in range(3):
            lx = sx - bw / 3 + i * bw / 3
            d.ellipse([lx - 3, bot + 2, lx + 3, bot + 8], fill=(248, 113, 113))

    def _draw_train(self, d, o, rel):
        sx, sy, persp = self._proj(o["lane"], rel)
        unit = self.LANE_PX0 * persp
        bw = 0.92 * unit
        bh = 2.25 * unit
        x0, x1 = sx - bw / 2, sx + bw / 2
        top = sy - bh
        # ground shadow
        _sh = max(2, int(0.14 * unit))
        d.ellipse([x0 - bw * 0.05, sy - _sh, x1 + bw * 0.22, sy + _sh], fill=(42, 34, 28))
        # roof + side extending away (draw before front face)
        if o["len"] > 1:
            bx, by, bp = self._proj(o["lane"], rel + o["len"])
            bu = self.LANE_PX0 * bp
            bbw = 0.92 * bu
            bx0, bx1 = bx - bbw / 2, bx + bbw / 2
            btop = by - 2.25 * bu
            d.polygon([(x0, top), (x1, top), (bx1, btop), (bx0, btop)], fill=(186, 70, 64))
            if o["lane"] <= 0:
                d.polygon([(x1, top), (bx1, btop), (bx1, by), (x1, sy)], fill=(96, 104, 122))
                for tt in (0.3, 0.55, 0.8):
                    d.line([(x1 + (bx1 - x1) * tt, top + (btop - top) * tt),
                            (x1 + (bx1 - x1) * tt, sy + (by - sy) * tt)],
                           fill=(70, 76, 92), width=max(1, int(2 * self._s)))
            else:
                d.polygon([(x0, top), (bx0, btop), (bx0, by), (x0, sy)], fill=(96, 104, 122))
                for tt in (0.3, 0.55, 0.8):
                    d.line([(x0 + (bx0 - x0) * tt, top + (btop - top) * tt),
                            (x0 + (bx0 - x0) * tt, sy + (by - sy) * tt)],
                           fill=(70, 76, 92), width=max(1, int(2 * self._s)))
        d.rounded_rectangle([x0, top, x1, sy], radius=max(2, int(0.12 * unit)), fill=(148, 52, 54))
        # windshield
        d.rounded_rectangle([x0 + bw * 0.12, top + bh * 0.08, x1 - bw * 0.12, top + bh * 0.38],
                            radius=3, fill=(38, 52, 74))
        d.rectangle([x0 + bw * 0.47, top + bh * 0.08, x1 - bw * 0.47, top + bh * 0.38], fill=(148, 52, 54))
        # stripe + bumper + headlights
        d.rectangle([x0, top + bh * 0.52, x1, top + bh * 0.63], fill=(245, 158, 11))
        d.rectangle([x0, sy - bh * 0.14, x1, sy], fill=(28, 28, 36))
        hr = max(2, int(0.10 * unit))
        for hx in (x0 + bw * 0.2, x1 - bw * 0.2):
            hy = top + bh * 0.74
            d.ellipse([hx - hr * 2, hy - hr * 2, hx + hr * 2, hy + hr * 2], fill=(255, 214, 120))
            d.ellipse([hx - hr, hy - hr, hx + hr, hy + hr], fill=(255, 244, 200))

    def _draw_player(self, d):
        ground_y = 270 - 14  # virtual 480x270 canvas (see render overlay)
        px = 240 + self.lane * 92 * 0.82
        jump_px = self.jump_y * 46.0
        feet_y = ground_y - jump_px
        sliding = self.slide_t > 0 and self.jump_y <= 0
        # shadow (shrinks/fades with jump height)
        sh_w = 26 * (1.0 - min(0.5, self.jump_y * 0.25))
        d.ellipse([px - sh_w, ground_y - 5, px + sh_w, ground_y + 5], fill=(30, 24, 18))

        if self.over:
            # fallen: body horizontal at ground + stars
            gy = ground_y - 8
            d.rounded_rectangle([px - 34, gy - 12, px + 14, gy + 4], radius=6, fill=(20, 184, 166))
            d.ellipse([px - 48, gy - 16, px - 24, gy + 4], fill=(242, 199, 155))
            d.rectangle([px - 48, gy - 18, px - 24, gy - 10], fill=(239, 68, 68))  # cap
            d.line([(px + 12, gy - 2), (px + 36, gy - 10)], fill=(38, 50, 77), width=6)
            d.line([(px + 12, gy + 2), (px + 34, gy + 8)], fill=(38, 50, 77), width=6)
            for i, a in enumerate((0.5, 2.4, 4.2)):
                stx = px - 36 + int(math.cos(a + self.crash_t * 3) * 16)
                sty = gy - 22 + int(math.sin(a + self.crash_t * 3) * 5)
                d.ellipse([stx - 3, sty - 3, stx + 3, sty + 3], fill=(250, 204, 21))
            return

        run = math.sin(self.run_phase * 2.1) if self.jump_y <= 0 and not sliding else 0.0
        if sliding:
            hip_y = feet_y - 26
            # legs extended forward (away from camera, foreshortened up-frame)
            d.line([(px - 8, hip_y), (px - 12, hip_y - 22)], fill=(38, 50, 77), width=7)
            d.line([(px + 8, hip_y), (px + 12, hip_y - 22)], fill=(38, 50, 77), width=7)
            d.ellipse([px - 17, hip_y - 28, px - 7, hip_y - 20], fill=(239, 68, 68))
            d.ellipse([px + 7, hip_y - 28, px + 17, hip_y - 20], fill=(239, 68, 68))
            # torso low + lean, backpack, head
            d.rounded_rectangle([px - 15, hip_y - 26, px + 15, hip_y + 4], radius=8, fill=(20, 184, 166))
            d.rounded_rectangle([px - 10, hip_y - 24, px + 10, hip_y - 6], radius=4, fill=(234, 88, 12))
            d.ellipse([px - 11, hip_y - 44, px + 11, hip_y - 22], fill=(242, 199, 155))
            d.pieslice([px - 12, hip_y - 48, px + 12, hip_y - 28], 180, 360, fill=(239, 68, 68))
            return

        hip_y = feet_y - 52
        # legs with run swing (tucked when airborne)
        if self.jump_y > 0:
            d.line([(px - 7, hip_y), (px - 13, feet_y - 14)], fill=(38, 50, 77), width=7)
            d.line([(px + 7, hip_y), (px + 15, feet_y - 20)], fill=(38, 50, 77), width=7)
            d.ellipse([px - 19, feet_y - 20, px - 9, feet_y - 12], fill=(239, 68, 68))
            d.ellipse([px + 9, feet_y - 26, px + 19, feet_y - 18], fill=(239, 68, 68))
        else:
            f1 = int(run * 13)
            f2 = int(-run * 13)
            d.line([(px - 7, hip_y), (px - 8 + f1, feet_y - abs(f1) * 0.4)], fill=(38, 50, 77), width=7)
            d.line([(px + 7, hip_y), (px + 8 + f2, feet_y - abs(f2) * 0.4)], fill=(38, 50, 77), width=7)
            d.ellipse([px - 14 + f1, feet_y - 8 - abs(f1) * 0.4, px - 4 + f1, feet_y - abs(f1) * 0.4], fill=(239, 68, 68))
            d.ellipse([px + 4 + f2, feet_y - 8 - abs(f2) * 0.4, px + 14 + f2, feet_y - abs(f2) * 0.4], fill=(239, 68, 68))
        # torso (back view), backpack, arms swinging opposite the legs
        lean = int((self.target_lane - self.lane) * -14)
        d.rounded_rectangle([px - 16 + lean // 3, hip_y - 36, px + 16 + lean // 3, hip_y + 4],
                            radius=9, fill=(20, 184, 166))
        d.rounded_rectangle([px - 11 + lean // 3, hip_y - 32, px + 11 + lean // 3, hip_y - 8],
                            radius=5, fill=(234, 88, 12))
        arm1 = int(-run * 10)
        arm2 = int(run * 10)
        d.line([(px - 15, hip_y - 30), (px - 20 + arm1, hip_y - 6)], fill=(20, 184, 166), width=6)
        d.line([(px + 15, hip_y - 30), (px + 20 + arm2, hip_y - 6)], fill=(20, 184, 166), width=6)
        # head + cap (from behind)
        hy0 = hip_y - 58
        d.ellipse([px - 12 + lean // 2, hy0, px + 12 + lean // 2, hy0 + 24], fill=(242, 199, 155))
        d.pieslice([px - 13 + lean // 2, hy0 - 4, px + 13 + lean // 2, hy0 + 18], 180, 360, fill=(239, 68, 68))


class RunnerTrack(PacedTrack):
    kind = "video"

    def __init__(self, game, fps=30, size=(480, 270)):
        super().__init__(fps=fps, size=size)
        self.game = game

    async def recv(self):
        pts = await self._next_pts()
        self.game.step()
        return self._pack(self.game.render(self._size), pts)


def _m_rot(axis, rad):
    c, s = math.cos(rad), math.sin(rad)
    if axis == 0:
        return (1, 0, 0, 0, c, -s, 0, s, c)
    if axis == 1:
        return (c, 0, s, 0, 1, 0, -s, 0, c)
    return (c, -s, 0, s, c, 0, 0, 0, 1)


def _m_mul(a, b):
    return tuple(
        a[r * 3] * b[c] + a[r * 3 + 1] * b[3 + c] + a[r * 3 + 2] * b[6 + c]
        for r in range(3) for c in range(3)
    )


def _m_vec(m, v):
    return (
        m[0] * v[0] + m[1] * v[1] + m[2] * v[2],
        m[3] * v[0] + m[4] * v[1] + m[5] * v[2],
        m[6] * v[0] + m[7] * v[1] + m[8] * v[2],
    )


def _m_round(m):
    return tuple(int(round(x)) for x in m)


class CubeGame:
    """A real 3D Rubik's Cube rendered with plain math on the CPU.

    26 cubies, each a position + integer rotation matrix + local stickers.
    Face turns animate a fractional rotation in step(); the view orbits
    from drag deltas. Rendering is perspective projection with the
    painter's algorithm and per-face directional shading — ~100 polygons
    a frame, so it holds 30fps at 270p and renders cheaply even at 720p
    (the wire encode is then the only 720p cost, as measured on /run).
    """

    COLORS = {
        (0, 1, 0): (245, 245, 245),    # up: white
        (0, -1, 0): (250, 204, 21),    # down: yellow
        (0, 0, 1): (22, 163, 74),      # front: green
        (0, 0, -1): (37, 99, 235),     # back: blue
        (1, 0, 0): (220, 38, 38),      # right: red
        (-1, 0, 0): (234, 88, 12),     # left: orange
    }
    # face -> (axis, layer, right-hand angle for a clockwise turn as seen
    # looking at that face)
    FACE_MOVES = {
        "U": (1, 1, -90), "D": (1, -1, 90),
        "R": (0, 1, -90), "L": (0, -1, 90),
        "F": (2, 1, -90), "B": (2, -1, 90),
    }
    DIRS = [(1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)]
    LIGHT = (-0.35, 0.75, 0.55)

    def __init__(self, rw=480, rh=270):
        self.RW = int(rw)
        self.RH = int(rh)
        self._s = self.RW / 480.0
        self.CX = self.RW // 2
        self.CY = int(self.RH * 0.46)
        self.last_t = time.monotonic()
        f = self.RH / 270.0
        self.font_hud = load_font(max(11, int(15 * f)), False)
        self.font_score = load_font(max(16, int(26 * f)))
        self.bg = self._make_bg()
        self.yaw = 0.65
        self.pitch = 0.42
        self.look_dx = 0.0
        self.look_dy = 0.0
        self.last_look_t = 0.0
        self.moves = 0
        self.scrambles = 0
        self.anim = None
        self.queue = []
        self._fresh_cube()
        self.solved = True

    # -- state -------------------------------------------------------------
    def _fresh_cube(self):
        ident = (1, 0, 0, 0, 1, 0, 0, 0, 1)
        self.cubies = []
        for x in (-1, 0, 1):
            for y in (-1, 0, 1):
                for z in (-1, 0, 1):
                    if x == 0 and y == 0 and z == 0:
                        continue
                    stickers = {}
                    for d in self.DIRS:
                        axis = 0 if d[0] else 1 if d[1] else 2
                        if (x, y, z)[axis] == d[axis]:
                            stickers[d] = d
                    self.cubies.append({"pos": (x, y, z), "rot": ident, "stickers": stickers})

    def _make_bg(self):
        img = Image.new("RGB", (self.RW, self.RH), (16, 19, 29))
        d = ImageDraw.Draw(img)
        stops = [(0, (30, 36, 54)), (int(self.RH * 0.55), (17, 20, 30)), (self.RH, (8, 10, 16))]
        for i in range(len(stops) - 1):
            y0, c0 = stops[i]
            y1, c1 = stops[i + 1]
            for y in range(y0, y1):
                t = (y - y0) / max(1, y1 - y0)
                d.line([(0, y), (self.RW, y)],
                       fill=tuple(int(a + (b - a) * t) for a, b in zip(c0, c1)))
        # soft studio glow behind the cube
        for scale, col in [(1.0, (26, 32, 48)), (0.78, (34, 42, 62)), (0.55, (44, 54, 78))]:
            rx = int(self.RW * 0.34 * scale)
            ry = int(self.RH * 0.34 * scale)
            d.ellipse([self.CX - rx, self.CY - ry, self.CX + rx, self.CY + ry], fill=col)
        return img

    def _compute_solved(self):
        groups = {}
        for c in self.cubies:
            for local_dir, col in c["stickers"].items():
                wd = _m_vec(c["rot"], local_dir)
                groups.setdefault(wd, set()).add(col)
        return all(len(v) == 1 for v in groups.values()) and len(groups) == 6

    def state(self):
        return {
            "moves": int(self.moves),
            "solved": bool(self.solved),
            "scrambles": int(self.scrambles),
            "size": f"{self.RW}x{self.RH}",
        }

    # -- moves -------------------------------------------------------------
    def _commit(self, axis, layer, angle_deg, counted=True):
        """Apply an integer quarter-turn immediately."""
        rad = math.radians(angle_deg)
        rm = _m_round(_m_rot(axis, rad))
        for c in self.cubies:
            if c["pos"][axis] != layer:
                continue
            p = _m_vec(rm, c["pos"])
            c["pos"] = tuple(int(round(v)) for v in p)
            c["rot"] = _m_mul(rm, c["rot"])
        if counted:
            self.moves += 1
        self.solved = self._compute_solved()

    def _start_anim(self, axis, layer, angle_deg):
        self.anim = {"axis": axis, "layer": layer, "angle": angle_deg, "t": 0.0, "dur": 0.22}

    def queue_move(self, face, prime=False):
        if face not in self.FACE_MOVES:
            return
        axis, layer, ang = self.FACE_MOVES[face]
        if prime:
            ang = -ang
        if self.anim is None:
            self._start_anim(axis, layer, ang)
        elif len(self.queue) < 8:
            self.queue.append((axis, layer, ang))

    def scramble(self):
        self.anim = None
        self.queue.clear()
        faces = list(self.FACE_MOVES.items())
        prev_axis = -1
        for _ in range(20):
            choices = [(f, v) for f, v in faces if v[0] != prev_axis]
            face, (axis, layer, ang) = random.choice(choices)
            prev_axis = axis
            self._commit(axis, layer, ang if random.random() < 0.5 else -ang, counted=False)
        self.moves = 0
        self.scrambles += 1
        self.solved = self._compute_solved()

    def reset(self):
        self.anim = None
        self.queue.clear()
        self._fresh_cube()
        self.moves = 0
        self.solved = True

    def handle(self, msg):
        a = msg.get("action")
        if a:
            self._action(a)
            return
        key = msg.get("key")
        if key and msg.get("down"):
            km = {"KeyU": "U", "KeyD": "D", "KeyL": "L", "KeyR": "R", "KeyF": "F", "KeyB": "B"}
            if key in km:
                self.queue_move(km[key], prime=bool(msg.get("shift")))
            elif key == "Space":
                self.scramble()
            elif key == "Backspace":
                self.reset()
        if msg.get("type") == "look":
            self.look_dx += float(msg.get("dx", 0) or 0)
            self.look_dy += float(msg.get("dy", 0) or 0)
            self.last_look_t = time.monotonic()

    def _action(self, a):
        if a == "scramble":
            self.scramble()
        elif a == "reset":
            self.reset()
        elif a.startswith("move:"):
            body = a[5:]
            prime = body.endswith("'")
            face = body[0]
            self.queue_move(face, prime=prime)

    # -- simulation --------------------------------------------------------
    def step(self):
        now = time.monotonic()
        dt = min(0.05, max(0.0, now - self.last_t))
        self.last_t = now
        if dt <= 0:
            return
        # orbit (drag deltas; slow auto-rotate after 3.5s idle)
        self.yaw += self.look_dx * 0.005
        self.pitch = max(-1.2, min(1.2, self.pitch - self.look_dy * 0.005))
        self.look_dx = 0.0
        self.look_dy = 0.0
        if now - self.last_look_t > 3.5:
            self.yaw += dt * 0.35
        # face-turn animation
        if self.anim is not None:
            self.anim["t"] += dt / self.anim["dur"]
            if self.anim["t"] >= 1.0:
                a = self.anim
                self.anim = None
                self._commit(a["axis"], a["layer"], a["angle"], counted=True)
                if self.queue:
                    axis, layer, ang = self.queue.pop(0)
                    self._start_anim(axis, layer, ang)

    # -- render ------------------------------------------------------------
    def _view_mat(self):
        return _m_mul(_m_rot(0, self.pitch), _m_rot(1, self.yaw))

    def _anim_state(self):
        """(axis, layer, float rotation matrix) if animating, else None."""
        if self.anim is None:
            return None
        t = min(1.0, self.anim["t"])
        ease = t * t * (3 - 2 * t)  # smoothstep
        return self.anim["axis"], self.anim["layer"], _m_rot(
            self.anim["axis"], math.radians(self.anim["angle"] * ease))

    def render(self, size=(480, 270)):
        img = self.bg.copy()
        d = ImageDraw.Draw(img)
        # ground shadow
        sh_w = int(self.RW * 0.20)
        gy = int(self.RH * 0.88)
        d.ellipse([self.CX - sh_w, gy - int(self.RH * 0.03), self.CX + sh_w, gy + int(self.RH * 0.03)],
                  fill=(5, 7, 11))

        view = self._view_mat()
        anim = self._anim_state()
        dist_cam = 7.5
        focal = min(self.RW, self.RH) * 2.3
        fit = [1.0, 0.0, 0.0]  # uniform fit-to-frame (filled in below)

        def project(p):
            v = _m_vec(view, p)
            s = focal / max(1.0, dist_cam - v[2])
            return ((self.CX + v[0] * s) * fit[0] + fit[1],
                    (self.CY - v[1] * s) * fit[0] + fit[2]), v[2]

        light = self.LIGHT
        items = []
        for c in self.cubies:
            pos = [float(v) for v in c["pos"]]
            rotm = c["rot"]
            if anim is not None and c["pos"][anim[0]] == anim[1]:
                pos = list(_m_vec(anim[2], pos))
                rotm = _m_mul(anim[2], rotm)
            vpos = _m_vec(view, pos)
            items.append((vpos[2], c, pos, rotm))
        items.sort(key=lambda z: z[0])  # painter: far first (+z is near)

        # fit the projected bounding box into the frame (no clipping at
        # any orbit angle; uniform scale preserves the perspective)
        _xs, _ys = [], []
        for _, _c, _pos, _rotm in items:
            for _a in (-0.48, 0.48):
                for _b in (-0.48, 0.48):
                    for _d in (-0.48, 0.48):
                        _wp = _m_vec(_rotm, (_a, _b, _d))
                        (_px, _py), _ = project((_pos[0] + _wp[0], _pos[1] + _wp[1], _pos[2] + _wp[2]))
                        _xs.append(_px)
                        _ys.append(_py)
        _bw = max(_xs) - min(_xs)
        _bh = max(_ys) - min(_ys)
        fit[0] = min(self.RW * 0.74 / max(_bw, 1.0), self.RH * 0.86 / max(_bh, 1.0))
        fit[1] = self.CX - (min(_xs) + max(_xs)) / 2 * fit[0]
        fit[2] = self.CY - (min(_ys) + max(_ys)) / 2 * fit[0]

        for _, c, pos, rotm in items:
            for local_dir in self.DIRS:
                world_n = _m_vec(rotm, local_dir)
                view_n = _m_vec(view, world_n)
                if view_n[2] <= 0.02:
                    continue
                axis = 0 if local_dir[0] else 1 if local_dir[1] else 2
                others = [i for i in range(3) if i != axis]
                light_amt = max(0.0, world_n[0] * light[0] + world_n[1] * light[1] + world_n[2] * light[2])
                shade = 0.55 + 0.5 * light_amt
                # cubie body face
                corners = []
                for a, b in ((-0.48, -0.48), (0.48, -0.48), (0.48, 0.48), (-0.48, 0.48)):
                    lp = [0.0, 0.0, 0.0]
                    lp[axis] = local_dir[axis] * 0.48
                    lp[others[0]] = a
                    lp[others[1]] = b
                    wp = _m_vec(rotm, lp)
                    corners.append(project((pos[0] + wp[0], pos[1] + wp[1], pos[2] + wp[2]))[0])
                body_col = tuple(max(8, int(v * shade)) for v in (30, 30, 36))
                d.polygon(corners, fill=body_col)
                # sticker
                if local_dir in c["stickers"]:
                    base = self.COLORS[c["stickers"][local_dir]]
                    scol = tuple(min(255, int(v * shade * 1.08)) for v in base)
                    sc = []
                    for a, b in ((-0.37, -0.37), (0.37, -0.37), (0.37, 0.37), (-0.37, 0.37)):
                        lp = [0.0, 0.0, 0.0]
                        lp[axis] = local_dir[axis] * 0.49
                        lp[others[0]] = a
                        lp[others[1]] = b
                        wp = _m_vec(rotm, lp)
                        sc.append(project((pos[0] + wp[0], pos[1] + wp[1], pos[2] + wp[2]))[0])
                    d.polygon(sc, fill=scol)

        # HUD
        s = self._s
        d.text((int(14 * s), int(10 * s)), f"MOVES {self.moves}", font=self.font_score, fill=(255, 255, 255))
        status = "SOLVED!" if self.solved else "SCRAMBLED"
        col = (94, 234, 212) if self.solved else (251, 191, 36)
        d.text((self.CX, int(16 * s)), status, font=self.font_hud, fill=col, anchor="mm")
        d.text((self.RW - int(14 * s), int(10 * s)), f"{self.RW}x{self.RH}", font=self.font_hud,
               fill=(203, 213, 225), anchor="ra")
        d.text((int(14 * s), self.RH - int(24 * s)), "drag to orbit · U D L R F B to turn",
               font=self.font_hud, fill=(148, 163, 184))
        if size != (self.RW, self.RH):
            img = img.resize(size, Image.BILINEAR)
        return img


class CubeTrack(PacedTrack):
    kind = "video"

    def __init__(self, game, fps=30, size=(480, 270)):
        super().__init__(fps=fps, size=size)
        self.game = game

    async def recv(self):
        pts = await self._next_pts()
        self.game.step()
        return self._pack(self.game.render(self._size), pts)


class X11Capture:
    """Continuously capture the headless X display into a latest-frame slot."""

    def __init__(self, display=DOOM_DISPLAY, size=DOOM_CAPTURE, fps=DOOM_CAPTURE_FPS):
        self.display = display
        self.size = size
        self.fps = fps
        self.frame_bytes = size[0] * size[1] * 3
        self.latest = None
        self.lock = threading.Lock()
        self.proc = None
        self._stop = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def _spawn(self):
        env = dict(os.environ, DISPLAY=self.display)
        w, h = self.size
        return subprocess.Popen(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "x11grab", "-draw_mouse", "0",
                "-framerate", str(self.fps),
                "-video_size", f"{w}x{h}", "-i", f"{self.display}.0",
                "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
        )

    def _run(self):
        w, h = self.size
        failures = 0
        while not self._stop.is_set():
            try:
                self.proc = self._spawn()
                while not self._stop.is_set():
                    buf = self.proc.stdout.read(self.frame_bytes)
                    if len(buf) < self.frame_bytes:
                        break
                    failures = 0
                    arr = np.frombuffer(buf, dtype=np.uint8).reshape((h, w, 3)).copy()
                    with self.lock:
                        self.latest = arr
            except Exception:
                pass
            finally:
                try:
                    if self.proc:
                        self.proc.kill()
                except Exception:
                    pass
                self.proc = None
            if not self._stop.is_set():
                # Back off when the display is gone (other game env active)
                # instead of respawning ffmpeg twice a second forever.
                failures += 1
                time.sleep(min(5.0, 0.5 * failures))

    def get_latest(self):
        with self.lock:
            return self.latest

    def stop(self):
        self._stop.set()
        try:
            if self.proc:
                self.proc.kill()
        except Exception:
            pass


class DoomTrack(PacedTrack):
    kind = "video"

    def __init__(self, source, fps=20, size=(480, 360), capture_size=DOOM_CAPTURE):
        super().__init__(fps=fps, size=size)
        self.source = source
        self.capture_size = capture_size

    async def recv(self):
        pts = await self._next_pts()
        img = self.source.get_latest()
        if img is None:
            img = np.zeros((self.capture_size[1], self.capture_size[0], 3), dtype=np.uint8)
        return self._pack(img, pts)


DOOM_KEYS = {
    "ArrowUp": "Up", "ArrowDown": "Down", "ArrowLeft": "Left", "ArrowRight": "Right",
    "KeyW": "Up", "KeyS": "Down", "KeyA": "Left", "KeyD": "Right",
    "Space": "space", "ControlLeft": "ctrl", "ControlRight": "ctrl",
    "KeyF": "ctrl", "ShiftLeft": "shift", "ShiftRight": "shift",
    "Enter": "Return", "NumpadEnter": "Return", "Escape": "Escape",
    "Digit1": "1", "Digit2": "2", "Digit3": "3", "Digit4": "4",
    "Digit5": "5", "Digit6": "6", "Digit7": "7",
    "Tab": "Tab", "KeyY": "y", "KeyN": "n",
}


def _focus_doom():
    env = dict(os.environ, DISPLAY=DOOM_DISPLAY)
    try:
        out = subprocess.run(
            ["xdotool", "search", "--onlyvisible", "--name", "DOOM"],
            capture_output=True, text=True, env=env, timeout=2,
        )
        for wid in out.stdout.split():
            subprocess.run(
                ["xdotool", "windowfocus", "--sync", wid],
                env=env, timeout=2,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
    except Exception:
        pass


class DoomController:
    """Maps browser key events to xdotool key events on the Doom display."""

    def __init__(self):
        self.pressed = set()
        self._focused = False
        self.env = dict(os.environ, DISPLAY=DOOM_DISPLAY)

    def _xdo(self, *args):
        try:
            subprocess.Popen(
                ["xdotool", *args], env=self.env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass

    def handle(self, msg):
        if msg.get("type") != "key":
            return
        xkey = DOOM_KEYS.get(msg.get("key"))
        if not xkey:
            return
        if not self._focused:
            _focus_doom()
            self._focused = True
        if msg.get("down"):
            if xkey in self.pressed:
                return
            self.pressed.add(xkey)
            self._xdo("keydown", xkey)
        else:
            self.pressed.discard(xkey)
            self._xdo("keyup", xkey)

    def release_all(self):
        for xkey in list(self.pressed):
            self._xdo("keyup", xkey)
        self.pressed.clear()


# GZDoom binds WASD (not arrows) to move, Space to jump, E to use doors, and
# has no keyboard attack at all (Mouse1). So FIRE is synthesised as an X11
# mouse button press, and mouse-look arrives as relative-motion messages
# from drags on the browser video.
GZDOOM_KEYS = {
    "ArrowUp": "w", "ArrowDown": "s", "ArrowLeft": "a", "ArrowRight": "d",
    "KeyW": "w", "KeyS": "s", "KeyA": "a", "KeyD": "d",
    "Space": "space", "KeyE": "e",
    "ShiftLeft": "shift", "ShiftRight": "shift",
    "ControlLeft": "FIRE", "ControlRight": "FIRE", "KeyF": "FIRE",
    "Enter": "Return", "NumpadEnter": "Return", "Escape": "Escape",
    "Digit1": "1", "Digit2": "2", "Digit3": "3", "Digit4": "4",
    "Digit5": "5", "Digit6": "6", "Digit7": "7",
    "Tab": "Tab", "KeyY": "y", "KeyN": "n",
}


def _focus_largest(display):
    """Focus the largest visible window on a display (the game window)."""
    env = dict(os.environ, DISPLAY=display)
    try:
        out = subprocess.run(
            ["xdotool", "search", "--onlyvisible", "--name", ""],
            capture_output=True, text=True, env=env, timeout=2,
        )
        best, best_area = None, -1
        for wid in out.stdout.split():
            geo = subprocess.run(
                ["xdotool", "getwindowgeometry", wid],
                capture_output=True, text=True, env=env, timeout=2,
            ).stdout
            area = 0
            for line in geo.splitlines():
                line = line.strip()
                if line.startswith("Geometry:"):
                    dims = line.split(":", 1)[1].strip()
                    if "x" in dims:
                        w_s, h_s = dims.split("x", 1)
                        try:
                            area = int(w_s) * int(h_s)
                        except ValueError:
                            pass
            if area > best_area:
                best, best_area = wid, area
        if best:
            subprocess.run(
                ["xdotool", "windowfocus", "--sync", best],
                env=env, timeout=2,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            subprocess.run(
                ["xdotool", "windowactivate", "--sync", best],
                env=env, timeout=2,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
    except Exception:
        pass


class GZDoomController:
    """Maps browser keys + drag-look to xdotool events on the GZDoom display."""

    def __init__(self):
        self.pressed = set()
        self._focused = False
        self.env = dict(os.environ, DISPLAY=GZDOOM_DISPLAY)

    def _xdo(self, *args):
        try:
            subprocess.Popen(
                ["xdotool", *args], env=self.env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass

    def _ensure_focus(self):
        if not self._focused:
            _focus_largest(GZDOOM_DISPLAY)
            self._focused = True

    def handle(self, msg):
        if msg.get("type") != "key":
            return
        xkey = GZDOOM_KEYS.get(msg.get("key"))
        if not xkey:
            return
        self._ensure_focus()
        if msg.get("down"):
            if xkey in self.pressed:
                return
            self.pressed.add(xkey)
            if xkey == "FIRE":
                self._xdo("mousedown", "1")
            else:
                self._xdo("keydown", xkey)
        else:
            self.pressed.discard(xkey)
            if xkey == "FIRE":
                self._xdo("mouseup", "1")
            else:
                self._xdo("keyup", xkey)

    def handle_mouse(self, msg):
        try:
            dx = int(round(float(msg.get("dx", 0))))
            dy = int(round(float(msg.get("dy", 0))))
        except (TypeError, ValueError):
            return
        dx = max(-400, min(400, dx))
        dy = max(-400, min(400, dy))
        if dx == 0 and dy == 0:
            return
        self._ensure_focus()
        self._xdo("mousemove_relative", "--", str(dx), str(dy))

    def release_all(self):
        for xkey in list(self.pressed):
            if xkey == "FIRE":
                self._xdo("mouseup", "1")
            else:
                self._xdo("keyup", xkey)
        self.pressed.clear()


_capture = None
_gz_capture = None
_active_env = "doom"  # __main__ boots the Chocolate Doom env by default


def get_capture():
    global _capture
    if _capture is None:
        _capture = X11Capture()
    return _capture


def get_gz_capture():
    global _gz_capture
    if _gz_capture is None:
        _gz_capture = X11Capture(
            display=GZDOOM_DISPLAY, size=GZDOOM_CAPTURE, fps=GZDOOM_CAPTURE_FPS
        )
    return _gz_capture


def ensure_env(mode):
    """Make sure the game behind `mode` is the one running.

    Only one real game can run at a time on this 2-vCPU box (each game
    renders continuously even with nobody watching). Switching kills the
    other game process but leaves its Xvfb display up, so its capture
    thread just sees a black root window instead of respawn-spamming
    ffmpeg; the env script recreates everything on switch-back.
    """
    global _active_env
    want = "gzdoom" if mode == "gzdoom" else "doom" if mode == "doom" else "none"
    if want == _active_env:
        return
    if want == "none":
        # Server-rendered modes (pattern/pong/aim/fps) need the CPU that an
        # idle real-game env would otherwise burn rendering to nobody.
        try:
            subprocess.run(["pkill", "-x", "chocolate-doom"], timeout=5)
            subprocess.run(["pkill", "-x", "gzdoom"], timeout=5)
        except Exception as e:
            print(f"could not stop real-game envs: {e}", flush=True)
        _active_env = "none"
        print("env -> none", flush=True)
        return
    try:
        if want == "gzdoom":
            subprocess.run(["pkill", "-x", "chocolate-doom"], timeout=5)
            subprocess.Popen(
                [os.path.join(HERE, "gzdoom_env.sh")],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        else:
            subprocess.run(["pkill", "-x", "gzdoom"], timeout=5)
            subprocess.Popen(
                [os.path.join(HERE, "doom_env.sh")],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    except Exception as e:
        print(f"could not switch env to {want}: {e}", flush=True)
        return
    _active_env = want
    print(f"env -> {want}", flush=True)
    # Wait (briefly) for the game window so the first streamed frames are
    # the game, not a bare desktop. The env script backgrounds the game
    # and exits after its sleeps/focus attempt.
    disp, pat = (GZDOOM_DISPLAY, "Freedoom") if want == "gzdoom" else (DOOM_DISPLAY, "DOOM")
    env = dict(os.environ, DISPLAY=disp)
    for _ in range(60):
        try:
            out = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--name", pat],
                capture_output=True, text=True, env=env, timeout=2,
            )
            if out.stdout.strip():
                break
        except Exception:
            pass
        time.sleep(0.25)


async def index(request):
    return web.FileResponse(os.path.join(HERE, "stream.html"))


async def game_page(request):
    return web.FileResponse(os.path.join(HERE, "game.html"))


async def aim_page(request):
    return web.FileResponse(os.path.join(HERE, "aim.html"))


async def doom_page(request):
    return web.FileResponse(os.path.join(HERE, "doom.html"))


async def gzdoom_page(request):
    return web.FileResponse(os.path.join(HERE, "gzdoom.html"))


async def fps_page(request):
    return web.FileResponse(os.path.join(HERE, "fps.html"))


async def run_page(request):
    return web.FileResponse(os.path.join(HERE, "run.html"))


async def cube_page(request):
    return web.FileResponse(os.path.join(HERE, "cube.html"))


async def health(request):
    return web.Response(text="ok")


async def offer(request):
    params = await request.json()
    ice_servers = []
    for s in params.get("iceServers") or []:
        urls = s.get("urls")
        if not urls:
            continue
        ice_servers.append(
            RTCIceServer(
                urls=urls,
                username=s.get("username") or None,
                credential=s.get("credential") or None,
            )
        )

    mode = params.get("mode", "pattern")
    qname = params.get("quality")
    await asyncio.to_thread(ensure_env, mode)
    if mode == "gzdoom":
        q = GZDOOM_QUALITY.get(qname, GZDOOM_QUALITY["smooth"])
        game = GZDoomController()
        _focus_largest(GZDOOM_DISPLAY)
    elif mode == "doom":
        q = DOOM_QUALITY.get(qname, DOOM_QUALITY["smooth"])
        game = DoomController()
        _focus_doom()
    else:
        if qname not in QUALITY:
            qname = DEFAULT_QUALITY
        q = QUALITY[qname]
        if mode == "run":
            q = RUNNER_QUALITY.get(qname, RUNNER_QUALITY["smooth"])
            game = RunnerGame(rw=q["size"][0], rh=q["size"][1])
        elif mode == "cube":
            q = RUNNER_QUALITY.get(qname, RUNNER_QUALITY["smooth"])
            game = CubeGame(rw=q["size"][0], rh=q["size"][1])
        elif mode == "fps":
            game = FpsGame()
        elif mode == "game":
            game = PongGame()
        elif mode == "aim":
            speed = AIM_SPEEDS.get(params.get("speed"), AIM_SPEEDS["normal"])
            game = AimGame(speed=speed)
        else:
            game = None

    pc = RTCPeerConnection(RTCConfiguration(iceServers=ice_servers))
    pcs.add(pc)

    @pc.on("connectionstatechange")
    async def on_connectionstatechange():
        print(f"pc state -> {pc.connectionState} ({mode})", flush=True)
        if pc.connectionState in ("failed", "closed"):
            if isinstance(game, (DoomController, GZDoomController)):
                game.release_all()
            await pc.close()
            pcs.discard(pc)

    @pc.on("datachannel")
    def on_datachannel(channel):
        print(f"datachannel opened: {channel.label} ({mode})", flush=True)

        @channel.on("message")
        def on_message(message):
            msg = None
            if isinstance(message, str):
                try:
                    msg = json.loads(message)
                except ValueError:
                    msg = None

            if isinstance(msg, dict):
                kind = msg.get("type")
                if kind == "ping":
                    try:
                        channel.send(json.dumps({"type": "pong", "t": msg.get("t")}))
                    except Exception:
                        pass
                    return
                if game is not None and kind == "mouse" and hasattr(game, "handle_mouse"):
                    game.handle_mouse(msg)
                    return
                if game is not None and kind in ("input", "key", "look") and hasattr(game, "handle"):
                    game.handle(msg)
                    if "t" in msg:
                        try:
                            payload = {"type": "ack", "k": kind, "t": msg.get("t")}
                            if hasattr(game, "state"):
                                payload.update(game.state())
                            channel.send(json.dumps(payload))
                        except Exception:
                            pass
                    return
                if game is not None and kind == "click" and hasattr(game, "click"):
                    try:
                        result = game.click(msg.get("x", 0.5), msg.get("y", 0.5), msg.get("rtt", 0))
                        channel.send(json.dumps(result))
                    except Exception:
                        pass
                    return

            # pattern-mode echo (and anything unexpected)
            try:
                channel.send(message)
            except Exception:
                pass

    if mode == "gzdoom":
        track = DoomTrack(
            get_gz_capture(), fps=q["fps"], size=q["size"],
            capture_size=GZDOOM_CAPTURE,
        )
    elif mode == "doom":
        track = DoomTrack(get_capture(), fps=q["fps"], size=q["size"])
    elif isinstance(game, CubeGame):
        track = CubeTrack(game, fps=q["fps"], size=q["size"])
    elif isinstance(game, RunnerGame):
        track = RunnerTrack(game, fps=q["fps"], size=q["size"])
    elif isinstance(game, FpsGame):
        track = FpsTrack(game, fps=q["fps"], size=q["size"])
    elif isinstance(game, AimGame):
        track = AimTrack(game, fps=q["fps"], size=q["size"])
    elif game is not None:
        track = GameTrack(game, fps=q["fps"], size=q["size"])
    else:
        track = TestPatternTrack(fps=q["fps"], size=q["size"])
    pc.addTrack(track)

    await pc.setRemoteDescription(RTCSessionDescription(sdp=params["sdp"], type=params["type"]))
    answer = await pc.createAnswer()
    await pc.setLocalDescription(answer)

    deadline = time.time() + 12
    while pc.iceGatheringState != "complete" and time.time() < deadline:
        await asyncio.sleep(0.05)

    return web.json_response({
        "sdp": pc.localDescription.sdp,
        "type": pc.localDescription.type,
    })


async def on_shutdown(app):
    for pc in list(pcs):
        await pc.close()
    pcs.clear()
    if _capture is not None:
        _capture.stop()
    if _gz_capture is not None:
        _gz_capture.stop()


def make_app():
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/game", game_page)
    app.router.add_get("/aim", aim_page)
    app.router.add_get("/doom", doom_page)
    app.router.add_get("/gzdoom", gzdoom_page)
    app.router.add_get("/fps", fps_page)
    app.router.add_get("/run", run_page)
    app.router.add_get("/cube", cube_page)
    app.router.add_get("/health", health)
    app.router.add_get("/favicon.ico", lambda r: web.Response(status=204))
    app.router.add_post("/offer", offer)
    app.on_shutdown.append(on_shutdown)
    return app


if __name__ == "__main__":
    try:
        subprocess.Popen(
            [os.path.join(HERE, "doom_env.sh")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as e:
        print(f"could not start doom env: {e}", flush=True)
    print(f"webrtc stream test on http://{HOST}:{PORT}", flush=True)
    web.run_app(make_app(), host=HOST, port=PORT, print=None)
