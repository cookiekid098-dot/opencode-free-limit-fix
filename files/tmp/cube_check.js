
(() => {
  const $ = (id) => document.getElementById(id);
  const video = $('video'), stage = $('stage');
  const dot = $('dot'), badge = $('badge'), badgeText = $('badgeText');
  const placeholder = $('placeholder'), spin = $('spin'), phTitle = $('phTitle'), phText = $('phText');
  const connectBtn = $('connect'), stopBtn = $('stop');

  const S = {
    pc: null, dc: null, rtts: [], sent: 0, recv: 0, lost: 0,
    pending: new Map(), pingTimer: null, lossTimer: null, statsTimer: null,
    stateTimer: null,
    prevBytes: null, prevTs: null, closedByUser: false,
    lastAckAt: null, lastKills: 0,
  };

  const fmt = (n, d = 0) => Number.isFinite(n) ? n.toFixed(d) : '—';
  const clamp = (n, a, b) => Math.max(a, Math.min(b, n));

  function setPlaceholder(title, text, spinning) {
    placeholder.style.display = 'flex';
    phTitle.textContent = title;
    phText.textContent = text;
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
    S.rtts = []; S.sent = 0; S.recv = 0; S.lost = 0; S.pending.clear();
    S.prevBytes = null; S.prevTs = null; S.lastAckAt = null;
    ['min', 'avg', 'max', 'jit'].forEach((id) => ($(id).textContent = '—'));
    $('loss').textContent = '0%'; $('ack').textContent = '—';
    $('rtt').innerHTML = '— <small>ms</small>'; $('rtt').style.color = '';
    $('fps').textContent = '—'; $('res').textContent = '—'; $('bitrate').textContent = '—';
    $('jb').textContent = '—'; $('dropped').textContent = '—';
    S.lastKills = 0;
    $('gMoves').textContent = '—'; $('gStatus').textContent = '—';
    $('gScrambles').textContent = '—'; $('gSize').textContent = '—';
    drawChart();
  }

  function cleanup() {
    if (S.pingTimer) clearInterval(S.pingTimer);
    if (S.lossTimer) clearInterval(S.lossTimer);
    if (S.statsTimer) clearInterval(S.statsTimer);
    if (S.stateTimer) clearInterval(S.stateTimer);
    S.pingTimer = S.lossTimer = S.statsTimer = S.stateTimer = null;
    if (S.dc) { try { S.dc.close(); } catch (e) {} }
    if (S.pc) { try { S.pc.close(); } catch (e) {} }
    S.dc = null; S.pc = null;
    video.srcObject = null;
  }

  async function connect() {
    if (window.matchMedia && matchMedia('(pointer: coarse)').matches) toggleFs();
    cleanup();
    S.closedByUser = false;
    resetMetrics();
    error('');
    connectBtn.disabled = true;
    stopBtn.disabled = false;
    setBadge('', 'CONNECTING');
    setPlaceholder('Connecting…', 'Negotiating WebRTC and starting the server-side game.', true);
    $('tState').textContent = 'connecting';
    $('tPath').textContent = '—';
    $('tLocal').textContent = '—';
    $('tRemote').textContent = '—';
    $('tVerdict').className = 'pill neutral';
    $('tVerdict').textContent = '…';

    const servers = iceServers();
    const pc = new RTCPeerConnection({ iceServers: servers, iceTransportPolicy: 'all' });
    S.pc = pc;

    pc.ontrack = (ev) => {
      // Cap the receiver's playout buffer. Chrome will otherwise grow its
      // jitter buffer under loss/congestion, which is where the multi-second
      // delay comes from. Keep it small so late frames are dropped, not queued.
      try { ev.receiver.jitterBufferTarget = 60; } catch (err) {}
      try { ev.receiver.playoutDelayHint = 0.06; } catch (err) {}
      hidePlaceholder();
      video.srcObject = ev.streams[0] || new MediaStream([ev.track]);
      video.play().catch(() => {});
      setBadge('live', 'LIVE');
    };
    pc.onconnectionstatechange = () => {
      $('tState').textContent = pc.connectionState;
      if (pc.connectionState === 'connected') { setBadge('live', 'LIVE'); error(''); }
      if (pc.connectionState === 'failed') {
        setBadge('bad', 'FAILED');
        error('ICE could not establish a path. Your NAT may be symmetric/blocking UDP. Try a TURN relay under “Use a TURN relay”.');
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

    const dc = pc.createDataChannel('cube', { ordered: true });
    S.dc = dc;
    dc.onopen = () => {
      error(''); startPing(); startStats(); sendPing();
      if (S.stateTimer) clearInterval(S.stateTimer);
      S.stateTimer = setInterval(sendHeartbeat, 300);
      sendHeartbeat();
    };
    dc.onclose = () => { stopPing(); };
    dc.onmessage = (e) => {
      let m;
      try { m = JSON.parse(e.data); } catch (err) { return; }
      if (!m) return;
      if (m.type === 'pong' && typeof m.t === 'number') {
        const rtt = performance.now() - m.t;
        S.recv++;
        S.rtts.push(rtt);
        if (S.rtts.length > 240) S.rtts.shift();
        renderRtt(rtt);
      } else if (m.type === 'ack' && typeof m.t === 'number') {
        const ms = performance.now() - m.t;
        S.lastAckAt = ms;
        $('ack').textContent = fmt(ms, 1) + ' ms';
        $('ack').style.color = ms < 80 ? 'var(--green)' : ms < 160 ? 'var(--amber)' : 'var(--red)';
        if (typeof m.moves === 'number') {
          $('gMoves').textContent = m.moves;
          $('gStatus').textContent = m.solved ? 'SOLVED!' : 'SCRAMBLED';
          $('gStatus').style.color = m.solved ? 'var(--teal)' : 'var(--amber)';
          $('gScrambles').textContent = m.scrambles;
          $('gSize').textContent = m.size;
        }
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
        body: JSON.stringify({ sdp: pc.localDescription.sdp, type: pc.localDescription.type, iceServers: servers, mode: 'cube', quality: $('quality').value }),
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
  function sendAction(a) {
    if (!S.dc || S.dc.readyState !== 'open') return;
    try { S.dc.send(JSON.stringify({ type: 'input', action: a, t: performance.now() })); } catch (e) {}
  }
  function sendHeartbeat() {
    if (!S.dc || S.dc.readyState !== 'open') return;
    try { S.dc.send(JSON.stringify({ type: 'input', t: performance.now() })); } catch (e) {}
  }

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
    S.pingTimer = null; S.lossTimer = null;
  }

  // ---- orbit controls ----------------------------------------------------
  // Drag anywhere (mouse or touch) to orbit the cube in 3D. Deltas are
  // accumulated and flushed throttled, like the FPS/runner look channels.
  let drag = null, dragDX = 0, dragDY = 0, dragT = 0;
  function sendLook(force) {
    if (!dragDX && !dragDY) return;
    const now = performance.now();
    if (!force && now - dragT < 33) return;
    dragT = now;
    const dx = Math.round(dragDX), dy = Math.round(dragDY);
    dragDX = 0; dragDY = 0;
    if (!S.dc || S.dc.readyState !== 'open') return;
    try { S.dc.send(JSON.stringify({ type: 'look', dx, dy })); } catch (e) {}
  }
  stage.addEventListener('pointerdown', (e) => {
    if (e.target && e.target.closest && e.target.closest('.cube-btns')) return;
    try { stage.setPointerCapture(e.pointerId); } catch (err) {}
    drag = { id: e.pointerId, x: e.clientX, y: e.clientY };
    e.preventDefault();
  });
  stage.addEventListener('pointermove', (e) => {
    if (!drag || e.pointerId !== drag.id) return;
    dragDX += e.clientX - drag.x;
    dragDY += e.clientY - drag.y;
    drag.x = e.clientX; drag.y = e.clientY;
    sendLook(false);
  });
  function endDrag(e) {
    if (!drag || e.pointerId !== drag.id) return;
    drag = null;
    sendLook(true);
  }
  stage.addEventListener('pointerup', endDrag);
  stage.addEventListener('pointercancel', endDrag);
  stage.addEventListener('contextmenu', (e) => e.preventDefault());

  // ---- keyboard ----------------------------------------------------------
  function isTyping(e) {
    const t = e.target;
    return t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable);
  }
  window.addEventListener('keydown', (e) => {
    if (isTyping(e)) return;
    if (e.repeat) {
      if (e.code === 'Space' || e.code.startsWith('Arrow')) e.preventDefault();
      return;
    }
    const letter = (e.key || '').toUpperCase();
    if (e.key.length === 1 && 'UDLRFB'.includes(letter)) {
      sendAction('move:' + letter + (e.shiftKey ? "'" : ''));
      e.preventDefault();
    } else if (e.code === 'Space') {
      sendAction('scramble');
      e.preventDefault();
    } else if (e.code === 'Backspace') {
      sendAction('reset');
      e.preventDefault();
    } else if (e.code === 'ArrowLeft') { dragDX -= 70; sendLook(true); e.preventDefault(); }
    else if (e.code === 'ArrowRight') { dragDX += 70; sendLook(true); e.preventDefault(); }
    else if (e.code === 'ArrowUp') { dragDY -= 45; sendLook(true); e.preventDefault(); }
    else if (e.code === 'ArrowDown') { dragDY += 45; sendLook(true); e.preventDefault(); }
  });
  window.addEventListener('blur', () => { drag = null; });

  // face-turn buttons (+ prime toggle) and scramble/reset
  let primeNext = false;
  const primeBtn = $('primeBtn');
  function setPrime(v) {
    primeNext = v;
    primeBtn.classList.toggle('on', v);
    primeBtn.textContent = v ? "Prime ′: On" : "Prime ′: Off";
  }
  primeBtn.addEventListener('click', () => setPrime(!primeNext));
  document.querySelectorAll('[data-move]').forEach((btn) => {
    btn.addEventListener('pointerdown', (e) => {
      e.preventDefault(); e.stopPropagation();
      sendAction('move:' + btn.dataset.move + (primeNext ? "'" : ''));
      btn.classList.add('on');
      if (primeNext) setPrime(false);
    });
    ['pointerup', 'pointercancel', 'pointerleave'].forEach((ev) =>
      btn.addEventListener(ev, () => btn.classList.remove('on')));
    btn.addEventListener('contextmenu', (e) => e.preventDefault());
  });
  $('scrambleBtn').addEventListener('click', () => sendAction('scramble'));
  $('resetBtn').addEventListener('click', () => sendAction('reset'));

  // fullscreen on the stage (so the touch controls stay visible inside it),
  // with a fixed-position fallback for browsers that refuse element
  // fullscreen (e.g. iPhone Safari)
  function toggleFs() {
    try {
      if (stage.classList.contains('fs-fallback')) { stage.classList.remove('fs-fallback'); return; }
      if (document.fullscreenElement) {
        const ep = document.exitFullscreen && document.exitFullscreen();
        if (ep && ep.catch) ep.catch(() => {});
        return;
      }
      if (!stage.requestFullscreen) { stage.classList.add('fs-fallback'); return; }
      const p = stage.requestFullscreen();
      if (p && p.catch) p.catch(() => stage.classList.add('fs-fallback'));
    } catch (err) { stage.classList.add('fs-fallback'); }
  }
  $('fsBtn').addEventListener('click', toggleFs);

  // ---- stats / chart -----------------------------------------------------
  function renderRtt(rtt) {
    const good = S.rtts.filter(Number.isFinite);
    if (!good.length) return;
    const min = Math.min(...good), max = Math.max(...good);
    const avg = good.reduce((a, b) => a + b, 0) / good.length;
    let j = 0;
    for (let i = 1; i < good.length; i++) j += Math.abs(good[i] - good[i - 1]);
    const jitter = good.length > 1 ? j / (good.length - 1) : 0;
    const loss = S.sent ? (S.lost / S.sent) * 100 : 0;

    const v = $('rtt');
    v.innerHTML = fmt(rtt, rtt >= 100 ? 0 : 1) + ' <small>ms</small>';
    v.style.color = rtt < 60 ? 'var(--green)' : rtt < 120 ? 'var(--amber)' : 'var(--red)';

    $('min').textContent = fmt(min, 1) + ' ms';
    $('avg').textContent = fmt(avg, 1) + ' ms';
    $('max').textContent = fmt(max, 1) + ' ms';
    $('jit').textContent = fmt(jitter, 1) + ' ms';
    $('loss').textContent = fmt(loss, loss > 0 && loss < 10 ? 1 : 0) + '%';
    $('loss').style.color = loss > 5 ? 'var(--red)' : loss > 0 ? 'var(--amber)' : '';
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

    let seg = [];
    const segs = [];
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
      $('tLocal').textContent = l ? `${l.address}:${l.port}` : '—';
      $('tRemote').textContent = rr ? `${rr.address}:${rr.port}` : '—';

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
