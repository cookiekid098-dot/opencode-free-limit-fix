
(() => {
  const $ = (id) => document.getElementById(id);
  const video = $('video'), stage = $('stage');
  const dot = $('dot'), badge = $('badge'), badgeText = $('badgeText');
  const placeholder = $('placeholder'), spin = $('spin'), phTitle = $('phTitle'), phText = $('phText');
  const connectBtn = $('connect'), stopBtn = $('stop');

  const S = {
    pc: null, dc: null, rtts: [], sent: 0, lost: 0, pending: new Map(),
    pingTimer: null, lossTimer: null, statsTimer: null,
    prevBytes: null, prevTs: null, closedByUser: false,
  };
  const pressed = new Set();

  const fmt = (n, d = 0) => Number.isFinite(n) ? n.toFixed(d) : '—';
  const clamp = (n, a, b) => Math.max(a, Math.min(b, n));

  function setPlaceholder(title, text, spinning) {
    placeholder.style.display = 'flex';
    phTitle.textContent = title; phText.textContent = text;
    spin.style.display = spinning ? 'block' : 'none';
  }
  function hidePlaceholder() { placeholder.style.display = 'none'; }
  function setBadge(kind, text) {
    badge.className = 'badge' + (kind === 'live' ? ' live' : '');
    badgeText.textContent = text;
    dot.className = 'dot' + (kind === 'live' ? ' live' : (kind === 'bad' ? ' bad' : ''));
  }
  function error(msg) { $('err').textContent = msg || ''; }

  function iceServers() {
    const servers = [{ urls: ['stun:stun.l.google.com:19302', 'stun:stun1.l.google.com:19302'] }];
    const url = $('turnUrl').value.trim();
    if (url) {
      servers.push({
        urls: url.split(',').map((s) => s.trim()).filter(Boolean),
        username: $('turnUser').value.trim(),
        credential: $('turnPass').value,
      });
    }
    return servers;
  }

  function waitIce(pc) {
    return new Promise((resolve) => {
      if (pc.iceGatheringState === 'complete') return resolve();
      let done = false;
      const finish = () => { if (!done) { done = true; resolve(); } };
      const to = setTimeout(finish, 9000);
      pc.addEventListener('icegatheringstatechange', () => {
        if (pc.iceGatheringState === 'complete') { clearTimeout(to); finish(); }
      });
    });
  }

  function resetMetrics() {
    S.rtts = []; S.sent = 0; S.lost = 0; S.pending.clear();
    S.prevBytes = null; S.prevTs = null;
    pressed.clear();
    ['min', 'avg', 'max', 'jit'].forEach((id) => ($(id).textContent = '—'));
    $('rtt').innerHTML = '— <small>ms</small>'; $('rtt').style.color = '';
    $('fps').textContent = '—'; $('res').textContent = '—'; $('bitrate').textContent = '—';
    $('jb').textContent = '—'; $('dropped').textContent = '—';
    drawChart();
  }

  function cleanup() {
    if (S.pingTimer) clearInterval(S.pingTimer);
    if (S.lossTimer) clearInterval(S.lossTimer);
    if (S.statsTimer) clearInterval(S.statsTimer);
    S.pingTimer = S.lossTimer = S.statsTimer = null;
    for (const c of pressed) sendKey(c, false);
    pressed.clear();
    if (S.dc) { try { S.dc.close(); } catch (e) {} }
    if (S.pc) { try { S.pc.close(); } catch (e) {} }
    S.dc = null; S.pc = null;
    video.srcObject = null;
  }

  async function connect() {
    cleanup();
    S.closedByUser = false;
    resetMetrics();
    error('');
    connectBtn.disabled = true; stopBtn.disabled = false;
    setBadge('', 'CONNECTING');
    setPlaceholder('Connecting…', 'Starting the server-side game and negotiating WebRTC.', true);
    $('tState').textContent = 'connecting';
    $('tPath').textContent = '—';
    $('tVerdict').className = 'pill neutral'; $('tVerdict').textContent = '…';

    const servers = iceServers();
    const pc = new RTCPeerConnection({ iceServers: servers, iceTransportPolicy: 'all' });
    S.pc = pc;

    pc.ontrack = (ev) => {
      try { ev.receiver.jitterBufferTarget = 60; } catch (err) {}
      try { ev.receiver.playoutDelayHint = 0.06; } catch (err) {}
      hidePlaceholder();
      video.srcObject = ev.streams[0] || new MediaStream([ev.track]);
      video.play().catch(() => {});
      setBadge('live', 'LIVE');
      stage.focus();
    };
    pc.onconnectionstatechange = () => {
      $('tState').textContent = pc.connectionState;
      if (pc.connectionState === 'connected') { setBadge('live', 'LIVE'); error(''); }
      if (pc.connectionState === 'failed') {
        setBadge('bad', 'FAILED');
        error('ICE could not establish a path. Your NAT may block UDP. Add a TURN relay and retry.');
        setPlaceholder('Connection failed', 'No usable UDP path. Add a TURN relay and retry.', false);
        connectBtn.disabled = false; stopBtn.disabled = true;
        cleanup();
      }
      if (pc.connectionState === 'disconnected') setBadge('', 'RECONNECTING');
    };
    pc.onicecandidateerror = (e) => {
      if (e.errorCode >= 300 && e.errorCode <= 699) {
        error(`STUN/TURN error ${e.errorCode}${e.url ? ' @ ' + e.url : ''}${e.errorText ? ': ' + e.errorText : ''}`);
      }
    };

    const dc = pc.createDataChannel('gzdoom', { ordered: true });
    S.dc = dc;
    dc.onopen = () => { error(''); startPing(); startStats(); sendPing(); };
    dc.onclose = () => { stopPing(); };
    dc.onmessage = (e) => {
      let m;
      try { m = JSON.parse(e.data); } catch (err) { return; }
      if (m && m.type === 'pong' && typeof m.t === 'number') {
        const rtt = performance.now() - m.t;
        S.rtts.push(rtt);
        if (S.rtts.length > 240) S.rtts.shift();
        renderRtt(rtt);
      }
    };

    pc.addTransceiver('video', { direction: 'recvonly' });

    try {
      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      await waitIce(pc);
      const res = await fetch('/offer', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          sdp: pc.localDescription.sdp, type: pc.localDescription.type,
          iceServers: servers, mode: 'gzdoom', quality: $('quality').value,
        }),
      });
      if (!res.ok) throw new Error('signaling failed: HTTP ' + res.status);
      const answer = await res.json();
      await pc.setRemoteDescription(answer);
      connectBtn.disabled = false;
    } catch (e) {
      error('Signaling error: ' + e.message);
      setBadge('bad', 'ERROR');
      setPlaceholder('Could not connect', e.message, false);
      connectBtn.disabled = false; stopBtn.disabled = true;
      cleanup();
    }
  }

  function stop() {
    S.closedByUser = true;
    cleanup();
    setBadge('', 'OFFLINE');
    $('tState').textContent = 'idle';
    $('tVerdict').className = 'pill neutral'; $('tVerdict').textContent = '—';
    setPlaceholder('Stopped', 'Press “Start game” to play again.', false);
    connectBtn.disabled = false; stopBtn.disabled = true;
  }

  // ---- input -------------------------------------------------------------
  function sendKey(code, down) {
    if (!S.dc || S.dc.readyState !== 'open') return false;
    try {
      S.dc.send(JSON.stringify({ type: 'key', key: code, down, t: performance.now() }));
    } catch (err) { return false; }
    return true;
  }

  const CODES = new Set([
    'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight',
    'Space', 'ControlLeft', 'ControlRight', 'ShiftLeft', 'ShiftRight',
    'KeyW', 'KeyA', 'KeyS', 'KeyD', 'KeyE', 'KeyF', 'KeyY', 'KeyN',
    'Enter', 'NumpadEnter', 'Escape', 'Tab',
    'Digit1', 'Digit2', 'Digit3', 'Digit4', 'Digit5', 'Digit6', 'Digit7',
  ]);

  window.addEventListener('keydown', (e) => {
    if (!CODES.has(e.code)) return;
    if (e.repeat) { e.preventDefault(); return; }
    if (sendKey(e.code, true)) { e.preventDefault(); pressed.add(e.code); }
  });
  window.addEventListener('keyup', (e) => {
    if (!CODES.has(e.code)) return;
    if (sendKey(e.code, false)) { e.preventDefault(); pressed.delete(e.code); }
  });
  window.addEventListener('blur', () => {
    for (const c of pressed) sendKey(c, false);
    pressed.clear();
    drag = null;
  });

  // on-screen pad
  document.querySelectorAll('[data-code]').forEach((btn) => {
    const code = btn.dataset.code;
    const down = (e) => {
      e.preventDefault();
      if (sendKey(code, true)) { pressed.add(code); btn.classList.add('active'); }
    };
    const up = (e) => {
      e.preventDefault();
      if (sendKey(code, false)) { pressed.delete(code); btn.classList.remove('active'); }
    };
    btn.addEventListener('pointerdown', down);
    btn.addEventListener('pointerup', up);
    btn.addEventListener('pointercancel', up);
    btn.addEventListener('pointerleave', up);
    btn.addEventListener('contextmenu', (e) => e.preventDefault());
  });

  // mouse look + fire on the stage: hold the button to fire, drag to look
  let drag = null;
  function sendMouse(dx, dy) {
    if (!S.dc || S.dc.readyState !== 'open') return;
    try { S.dc.send(JSON.stringify({ type: 'mouse', dx: Math.round(dx), dy: Math.round(dy) })); } catch (err) {}
  }
  stage.addEventListener('pointerdown', (e) => {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    drag = { x: e.clientX, y: e.clientY, dx: 0, dy: 0, lastSent: 0 };
    try { stage.setPointerCapture(e.pointerId); } catch (err) {}
    if (sendKey('ControlLeft', true)) pressed.add('ControlLeft');
  });
  stage.addEventListener('pointermove', (e) => {
    if (!drag) return;
    drag.dx += e.clientX - drag.x;
    drag.dy += e.clientY - drag.y;
    drag.x = e.clientX; drag.y = e.clientY;
    const now = performance.now();
    if (now - drag.lastSent >= 33) {
      sendMouse(drag.dx, drag.dy);
      drag.dx = 0; drag.dy = 0; drag.lastSent = now;
    }
  });
  function endDrag() {
    if (!drag) return;
    if (drag.dx || drag.dy) sendMouse(drag.dx, drag.dy);
    drag = null;
    if (sendKey('ControlLeft', false)) pressed.delete('ControlLeft');
  }
  stage.addEventListener('pointerup', endDrag);
  stage.addEventListener('pointercancel', endDrag);

  // pointer-lock look (desktop): click the video to lock the mouse, move to
  // look around, click to fire. Esc releases. Drag-look above remains the
  // fallback for touch / browsers without pointer lock.
  let lockAcc = { dx: 0, dy: 0, t: 0 };
  stage.addEventListener('click', () => {
    if ((!S.dc || S.dc.readyState !== 'open') && document.pointerLockElement !== stage) return;
    if (document.pointerLockElement === stage) return;
    try {
      const p = stage.requestPointerLock && stage.requestPointerLock();
      if (p && p.catch) p.catch(() => {});
    } catch (err) {}
  });
  document.addEventListener('mousemove', (e) => {
    if (document.pointerLockElement !== stage) return;
    lockAcc.dx += e.movementX || 0;
    lockAcc.dy += e.movementY || 0;
    const now = performance.now();
    if (now - lockAcc.t >= 33) {
      sendMouse(lockAcc.dx, lockAcc.dy);
      lockAcc.dx = 0; lockAcc.dy = 0; lockAcc.t = now;
    }
  });
  document.addEventListener('mousedown', (e) => {
    if (document.pointerLockElement !== stage || e.button !== 0) return;
    if (sendKey('ControlLeft', true)) pressed.add('ControlLeft');
  });
  document.addEventListener('mouseup', (e) => {
    if (e.button !== 0) return;
    if (pressed.has('ControlLeft') && document.pointerLockElement === stage) {
      if (sendKey('ControlLeft', false)) pressed.delete('ControlLeft');
    }
  });
  document.addEventListener('pointerlockchange', () => {
    if (document.pointerLockElement === stage) return;
    if (lockAcc.dx || lockAcc.dy) { sendMouse(lockAcc.dx, lockAcc.dy); lockAcc.dx = 0; lockAcc.dy = 0; }
    if (pressed.has('ControlLeft')) {
      if (sendKey('ControlLeft', false)) pressed.delete('ControlLeft');
    }
  });

  // ---- ping / stats ------------------------------------------------------
  function sendPing() {
    if (!S.dc || S.dc.readyState !== 'open') return;
    if (S.dc.bufferedAmount > 64 * 1024) return;
    const id = ++S.sent;
    const t = performance.now();
    S.pending.set(id, t);
    try { S.dc.send(JSON.stringify({ type: 'ping', id, t })); } catch (e) {}
  }
  function startPing() {
    stopPing();
    S.pingTimer = setInterval(sendPing, 250);
    S.lossTimer = setInterval(() => {
      const now = performance.now();
      for (const [id, t] of S.pending) {
        if (now - t > 3000) { S.pending.delete(id); S.lost++; }
      }
    }, 500);
  }
  function stopPing() {
    if (S.pingTimer) clearInterval(S.pingTimer);
    if (S.lossTimer) clearInterval(S.lossTimer);
    S.pingTimer = S.lossTimer = null;
  }

  function renderRtt(rtt) {
    const good = S.rtts.filter(Number.isFinite);
    if (!good.length) return;
    const min = Math.min(...good), max = Math.max(...good);
    const avg = good.reduce((a, b) => a + b, 0) / good.length;
    let j = 0;
    for (let i = 1; i < good.length; i++) j += Math.abs(good[i] - good[i - 1]);
    const jitter = good.length > 1 ? j / (good.length - 1) : 0;

    const v = $('rtt');
    v.innerHTML = fmt(rtt, rtt >= 100 ? 0 : 1) + ' <small>ms</small>';
    v.style.color = rtt < 60 ? 'var(--green)' : rtt < 120 ? 'var(--amber)' : 'var(--red)';
    $('min').textContent = fmt(min, 1) + ' ms';
    $('avg').textContent = fmt(avg, 1) + ' ms';
    $('max').textContent = fmt(max, 1) + ' ms';
    $('jit').textContent = fmt(jitter, 1) + ' ms';
    drawChart();
  }

  function drawChart() {
    const c = $('chart');
    const dpr = window.devicePixelRatio || 1;
    const w = c.clientWidth, h = c.clientHeight;
    if (c.width !== Math.round(w * dpr) || c.height !== Math.round(h * dpr)) {
      c.width = Math.round(w * dpr); c.height = Math.round(h * dpr);
    }
    const ctx = c.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    const vals = S.rtts;
    const good = vals.filter(Number.isFinite);
    let top = good.length ? Math.max(...good) : 100;
    top = Math.max(top * 1.3, 20);
    const pad = 6, cw = w - pad * 2, ch = h - pad * 2;

    ctx.strokeStyle = 'rgba(255,255,255,.06)';
    for (let i = 0; i <= 3; i++) {
      const y = pad + (ch * i) / 3;
      ctx.beginPath(); ctx.moveTo(pad, y); ctx.lineTo(pad + cw, y); ctx.stroke();
    }
    if (vals.length < 2) return;
    const n = vals.length;
    const xFor = (i) => pad + (cw * i) / Math.max(n - 1, 1);
    const yFor = (v) => pad + ch - clamp(v / top, 0, 1) * ch;

    let seg = []; const segs = [];
    for (let i = 0; i < n; i++) {
      if (Number.isFinite(vals[i])) seg.push([i, vals[i]]);
      else { if (seg.length) segs.push(seg); seg = []; }
    }
    if (seg.length) segs.push(seg);

    const grad = ctx.createLinearGradient(0, pad, 0, pad + ch);
    grad.addColorStop(0, 'rgba(94,234,212,.30)');
    grad.addColorStop(1, 'rgba(94,234,212,0)');

    for (const s of segs) {
      if (s.length < 2) continue;
      ctx.beginPath();
      ctx.moveTo(xFor(s[0][0]), pad + ch);
      for (const [i, v] of s) ctx.lineTo(xFor(i), yFor(v));
      ctx.lineTo(xFor(s[s.length - 1][0]), pad + ch);
      ctx.closePath(); ctx.fillStyle = grad; ctx.fill();

      ctx.beginPath();
      for (let k = 0; k < s.length; k++) {
        const [i, v] = s[k];
        if (k === 0) ctx.moveTo(xFor(i), yFor(v)); else ctx.lineTo(xFor(i), yFor(v));
      }
      ctx.strokeStyle = '#5eead4'; ctx.lineWidth = 1.8; ctx.lineJoin = 'round';
      ctx.shadowColor = 'rgba(94,234,212,.5)'; ctx.shadowBlur = 6;
      ctx.stroke(); ctx.shadowBlur = 0;
    }
  }

  function startStats() {
    if (S.statsTimer) clearInterval(S.statsTimer);
    S.statsTimer = setInterval(sampleStats, 1000);
    sampleStats();
  }

  async function sampleStats() {
    if (!S.pc || S.pc.connectionState === 'closed') return;
    let stats;
    try { stats = await S.pc.getStats(); } catch (e) { return; }

    let transport = null, pair = null, inbound = null;
    stats.forEach((r) => {
      if (r.type === 'transport') transport = r;
      if (r.type === 'inbound-rtp' && r.kind === 'video') inbound = r;
    });
    if (transport && transport.selectedCandidatePairId) pair = stats.get(transport.selectedCandidatePairId);
    if (!pair) {
      stats.forEach((r) => {
        if (r.type === 'candidate-pair' && r.state === 'succeeded' && (r.nominated || r.selected)) pair = r;
      });
    }

    if (pair) {
      const l = stats.get(pair.localCandidateId);
      const rr = stats.get(pair.remoteCandidateId);
      const proto = (l && l.protocol) || (rr && rr.protocol) || '?';
      const lType = (l && l.candidateType) || '?';
      const rType = (rr && rr.candidateType) || '?';
      const relayed = lType === 'relay' || rType === 'relay';
      $('tPath').innerHTML = `<span class="pill ${relayed ? 'warn' : 'good'}">${proto.toUpperCase()}</span> ${lType} ↔ ${rType}`;
      const verdict = $('tVerdict');
      if (proto === 'udp' && !relayed) { verdict.className = 'pill good'; verdict.textContent = 'DIRECT UDP'; }
      else if (proto === 'udp' && relayed) { verdict.className = 'pill warn'; verdict.textContent = 'UDP via relay'; }
      else { verdict.className = 'pill bad'; verdict.textContent = 'TCP fallback'; }
    }

    if (inbound) {
      $('fps').textContent = fmt(inbound.framesPerSecond, 0) + ' fps';
      if (inbound.frameWidth) $('res').textContent = `${inbound.frameWidth}×${inbound.frameHeight}`;
      if (inbound.framesDropped != null) $('dropped').textContent = inbound.framesDropped;
      if (inbound.jitterBufferDelay != null && inbound.jitterBufferEmittedCount) {
        const jb = (inbound.jitterBufferDelay / inbound.jitterBufferEmittedCount) * 1000;
        $('jb').textContent = fmt(jb, 0) + ' ms';
      }
      const bytes = inbound.bytesReceived, ts = inbound.timestamp;
      if (S.prevBytes != null && S.prevTs != null && ts > S.prevTs) {
        const kbps = ((bytes - S.prevBytes) * 8) / ((ts - S.prevTs) / 1000) / 1000;
        $('bitrate').textContent = fmt(kbps, 0) + ' kbps';
      }
      S.prevBytes = bytes; S.prevTs = ts;
    }
  }

  connectBtn.addEventListener('click', connect);
  stopBtn.addEventListener('click', stop);
  $('quality').addEventListener('change', () => {
    if (S.pc && S.pc.connectionState === 'connected') connect();
  });
  window.addEventListener('resize', drawChart);
  drawChart();
})();
