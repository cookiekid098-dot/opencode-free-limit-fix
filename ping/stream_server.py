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
        if mode == "fps":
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
