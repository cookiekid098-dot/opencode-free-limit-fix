#!/usr/bin/env bash
# Headless X + GZDoom (Freedoom) for the WebRTC stream test.
# 854x480 (16:9) display, GL renderer on llvmpipe (47 fps at spawn vs 24 for
# the software renderer), straight into E1M1. Only one game env runs at a
# time on this 2-vCPU box; stream_server stops the other game on switch.
set -u
export DISPLAY=:97
export XDG_RUNTIME_DIR=/tmp/runtime-root
mkdir -p "$XDG_RUNTIME_DIR"; chmod 700 "$XDG_RUNTIME_DIR"

pkill -x gzdoom 2>/dev/null
pkill -x openbox 2>/dev/null
pkill -x Xvfb 2>/dev/null
# The x11grab capture ffmpeg holds a connection to the old Xvfb; kill it so
# the capture thread respawns it against the new display (else it blocks
# forever and the stream replays its last cached frame).
pkill -x ffmpeg 2>/dev/null
sleep 0.6

Xvfb :97 -screen 0 854x480x24 -ac +extension GLX +render -noreset \
  >/tmp/xvfb97.log 2>&1 &
sleep 1

openbox >/tmp/openbox97.log 2>&1 &
sleep 0.5

LIBGL_ALWAYS_SOFTWARE=1 /usr/games/gzdoom \
  -iwad /usr/share/games/doom/freedoom1.wad \
  -nosound -nomusic -nosfx \
  +set vid_rendermode 1 +set vid_fps 0 +set vid_fullscreen true \
  +warp 1 \
  >/tmp/gzdoom.log 2>&1 &
sleep 4

WID=$(xdotool search --onlyvisible --name 'Freedoom' 2>/dev/null | head -1)
if [ -z "${WID:-}" ]; then
  WID=$(xdotool search --onlyvisible --name 'Outer' 2>/dev/null | head -1)
fi
if [ -n "${WID:-}" ]; then
  xdotool windowfocus --sync "$WID" 2>/dev/null || true
  xdotool windowactivate --sync "$WID" 2>/dev/null || true
  echo "window=$WID"
else
  echo "window=NOT FOUND"
fi
