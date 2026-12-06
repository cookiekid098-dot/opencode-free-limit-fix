#!/usr/bin/env bash
# Headless X + Chocolate Doom (Freedoom) for the WebRTC stream test.
# Starts on a 640x480 (4:3) display, fullscreen, straight into E1M1.
set -u
export DISPLAY=:99
export XDG_RUNTIME_DIR=/tmp/runtime-root
mkdir -p "$XDG_RUNTIME_DIR"; chmod 700 "$XDG_RUNTIME_DIR"

pkill -x chocolate-doom 2>/dev/null
pkill -x openbox 2>/dev/null
pkill -x Xvfb 2>/dev/null
# Kill x11grab capture ffmpeg too (it would otherwise hang on the dead Xvfb
# connection and the stream would replay its last cached frame).
pkill -x ffmpeg 2>/dev/null
sleep 0.6

Xvfb :99 -screen 0 640x480x24 -ac +extension GLX +render -noreset \
  >/tmp/xvfb.log 2>&1 &
sleep 1

openbox >/tmp/openbox.log 2>&1 &
sleep 0.5

/usr/games/chocolate-doom \
  -iwad /usr/share/games/doom/freedoom1.wad \
  -nosound -nomusic -nosfx \
  -fullscreen -warp 1 1 -skill 3 \
  >/tmp/doom.log 2>&1 &
sleep 4

WID=$(xdotool search --onlyvisible --name 'DOOM' 2>/dev/null | head -1)
if [ -n "${WID:-}" ]; then
  xdotool windowfocus --sync "$WID" 2>/dev/null || true
  xdotool windowactivate --sync "$WID" 2>/dev/null || true
  echo "window=$WID"
else
  echo "window=NOT FOUND"
fi
