#!/usr/bin/env bash
# Benchmark OpenArena on software GL at 1280x720.
set -u
export DISPLAY=:98
if ! xdpyinfo -display :98 >/dev/null 2>&1; then
  Xvfb :98 -screen 0 1280x720x24 -ac +extension GLX +render -noreset >/tmp/xvfb98.log 2>&1 &
  sleep 1.2
  openbox >/tmp/openbox98.log 2>&1 &
  sleep 0.6
fi

cd /tmp
/usr/games/openarena \
  +set s_initsound 0 +set s_useOpenAL 0 \
  +set r_mode -1 +set r_customwidth 1280 +set r_customheight 720 \
  +set r_fullscreen 0 +set r_swapInterval 0 +set r_displayRefresh 0 \
  +set com_maxfps 0 +set in_mouse 0 \
  +map oa_dm1 >/tmp/oa.log 2>&1 &
OA_PID=$!
sleep 12

echo "--- windows ---"
xdotool search --onlyvisible --name -i 'openarena|quake' 2>/dev/null | head

echo "--- capture static ---"
ffmpeg -hide_banner -loglevel error -y -f x11grab -draw_mouse 0 \
  -video_size 1280x720 -i :98.0 -frames:v 1 /tmp/oa.png && echo captured
python3 - <<'PY'
from PIL import Image
import numpy as np
a = np.asarray(Image.open('/tmp/oa.png').convert('RGB'))
print('size', Image.open('/tmp/oa.png').size,
      'mean', a.mean(axis=(0,1)).round(1),
      'std', round(a.std(),1),
      'colors', len(np.unique(a.reshape(-1,3), axis=0)),
      'nonblack', round((a.sum(2)>25).mean(),3))
PY

# motion benchmark: hold 'turn right' and count changing frames
WID=$(xdotool search --onlyvisible --name -i 'openarena|quake' 2>/dev/null | head -1)
if [ -n "${WID:-}" ]; then
  xdotool windowfocus --sync "$WID" 2>/dev/null || true
  xdotool windowactivate --sync "$WID" 2>/dev/null || true
fi
ffmpeg -hide_banner -loglevel error -y -f x11grab -draw_mouse 0 \
  -video_size 1280x720 -framerate 60 -i :98.0 -t 2 -f rawvideo -pix_fmt rgb24 /tmp/oa_motion.raw &
FF=$!
sleep 0.3
xdotool keydown Right
sleep 1.6
xdotool keyup Right
wait $FF 2>/dev/null || true

python3 - <<'PY'
import numpy as np
from PIL import Image
raw = np.fromfile('/tmp/oa_motion.raw', dtype=np.uint8)
n = raw.size // (1280*720*3)
f = raw[:n*1280*720*3].reshape(n,720,1280,3).astype(np.int16)
print('captured frames:', n)
if n > 1:
    diffs = [np.abs(f[i]-f[i-1]).mean() for i in range(1,n)]
    moving = sum(1 for d in diffs if d > 0.5)
    print('frames changed:', moving, '/', len(diffs),
          '=> approx render fps:', round(moving/2.0,1))
PY
echo '--- oa log tail ---'
tail -15 /tmp/oa.log
echo '--- cpu ---'
ps -eo pid,pcpu,comm --sort=-pcpu | head -6

kill "$OA_PID" 2>/dev/null || true
