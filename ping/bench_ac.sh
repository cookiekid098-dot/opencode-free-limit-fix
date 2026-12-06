#!/usr/bin/env bash
# Benchmark AssaultCube on software GL.
set -u
export DISPLAY=:98
RES="${1:-1280x720}"
W="${RES%x*}"; H="${RES#*x}"
if ! xdpyinfo -display :98 >/dev/null 2>&1; then
  Xvfb :98 -screen 0 1280x720x24 -ac +extension GLX +render -noreset >/tmp/xvfb98.log 2>&1 &
  sleep 1.2
fi
rm -rf /tmp/ac_home; mkdir -p /tmp/ac_home
cd /usr/lib/games/assaultcube
LIBGL_ALWAYS_SOFTWARE=1 ./ac_client --home=/tmp/ac_home --init \
  -w"$W" -h"$H" -t -lac_desert >/tmp/ac.log 2>&1 &
AC_PID=$!
sleep 10

echo "--- windows ---"
for w in $(xdotool search --onlyvisible --name '' 2>/dev/null); do
  nm=$(xdotool getwindowname "$w" 2>/dev/null || true)
  [ -n "$nm" ] && echo "$w  $nm"
done | grep -viE 'openbox|^[0-9]+  ?$' | head

echo "--- capture static ---"
ffmpeg -hide_banner -loglevel error -y -f x11grab -draw_mouse 0 \
  -video_size "$RES" -i :98.0 -frames:v 1 /tmp/ac.png && echo captured
python3 - "$RES" <<'PY'
import sys
from PIL import Image
import numpy as np
a = np.asarray(Image.open('/tmp/ac.png').convert('RGB'))
print('size', Image.open('/tmp/ac.png').size,
      'mean', a.mean(axis=(0,1)).round(1),
      'std', round(a.std(),1),
      'colors', len(np.unique(a.reshape(-1,3), axis=0)),
      'nonblack', round((a.sum(2)>25).mean(),3))
PY

WID=$(xdotool search --onlyvisible --name -i 'assault' 2>/dev/null | head -1)
echo "wid=${WID:-none}"
if [ -n "${WID:-}" ]; then
  xdotool windowfocus --sync "$WID" 2>/dev/null || true
  xdotool windowactivate --sync "$WID" 2>/dev/null || true
fi
ffmpeg -hide_banner -loglevel error -y -f x11grab -draw_mouse 0 \
  -video_size "$RES" -framerate 60 -i :98.0 -t 2 -f rawvideo -pix_fmt rgb24 /tmp/ac_motion.raw &
FF=$!
sleep 0.3
xdotool keydown Right; sleep 1.5; xdotool keyup Right
wait $FF 2>/dev/null || true
python3 - "$RES" <<'PY'
import sys
from PIL import Image
import numpy as np
w,h = map(int, sys.argv[1].split('x'))
raw = np.fromfile('/tmp/ac_motion.raw', dtype=np.uint8)
n = raw.size // (w*h*3)
f = raw[:n*w*h*3].reshape(n,h,w,3).astype(np.int16)
print('captured frames:', n)
if n>1:
    diffs=[np.abs(f[i]-f[i-1]).mean() for i in range(1,n)]
    moving=sum(1 for d in diffs if d>0.5)
    print('changed frames:', moving, '/', len(diffs), '=> approx render fps:', round(moving/2.0,1))
PY
echo '--- ac log tail ---'; tail -5 /tmp/ac.log
echo '--- cpu ---'; ps -eo pid,pcpu,comm --sort=-pcpu | head -4
kill "$AC_PID" 2>/dev/null || true
