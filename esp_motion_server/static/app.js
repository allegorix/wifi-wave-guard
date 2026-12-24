/* ESP Motion Sense — Real-Time RF Waveform & Motion Alert Visualizer */

const $ = (id) => document.getElementById(id);
const waveCanvas = $("waveCanvas");
const waveCtx = waveCanvas.getContext("2d");
const fftCanvas = $("fftCanvas");
const fftCtx = fftCanvas.getContext("2d");

const state = {
  history: [],
  maxPts: 260,
  fft: new Array(31).fill(0),
  events: [],
  status: {
    motion_active: false,
    calibrating: false,
    threshold: 2.4,
    ema_alpha: 0.45,
    quiet_sigma: 0.65,
    sim_enabled: false,
    nodes: [],
  },
  soundOn: false,
  audioCtx: null,
  lastBeepMs: 0,
  rafPending: false,
  fftDirty: false,
};

function scheduleRender(withFft = false) {
  if (withFft) state.fftDirty = true;
  if (state.rafPending) return;
  state.rafPending = true;
  requestAnimationFrame(() => {
    state.rafPending = false;
    drawWaveform();
    if (state.fftDirty) {
      state.fftDirty = false;
      drawFFT();
    }
  });
}

function fmtTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function playAlertChime() {
  if (!state.soundOn) return;
  const now = performance.now();
  if (now - state.lastBeepMs < 1400) return;
  state.lastBeepMs = now;
  try {
    if (!state.audioCtx) state.audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (state.audioCtx.state === "suspended") state.audioCtx.resume();
    const osc = state.audioCtx.createOscillator();
    const gain = state.audioCtx.createGain();
    osc.type = "triangle";
    osc.frequency.setValueAtTime(740, state.audioCtx.currentTime);
    osc.frequency.exponentialRampToValueAtTime(1120, state.audioCtx.currentTime + 0.14);
    gain.gain.setValueAtTime(0.14, state.audioCtx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.001, state.audioCtx.currentTime + 0.25);
    osc.connect(gain);
    gain.connect(state.audioCtx.destination);
    osc.start();
    osc.stop(state.audioCtx.currentTime + 0.26);
  } catch (_e) {}
}

async function apiPost(url, body = {}) {
  const r = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return r.json();
}

function drawWaveform() {
  const rect = waveCanvas.getBoundingClientRect();
  const w = Math.max(10, Math.floor(rect.width));
  const h = Math.max(10, Math.floor(rect.height));
  const dpr = window.devicePixelRatio || 1;
  if (waveCanvas.width !== Math.round(w * dpr) || waveCanvas.height !== Math.round(h * dpr)) {
    waveCanvas.width = Math.round(w * dpr);
    waveCanvas.height = Math.round(h * dpr);
  }
  waveCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
  waveCtx.fillStyle = "#060b11";
  waveCtx.fillRect(0, 0, w, h);

  const pts = state.history;
  if (pts.length < 2) {
    waveCtx.fillStyle = "#6c849f";
    waveCtx.font = "13px var(--sans), sans-serif";
    waveCtx.textAlign = "center";
    waveCtx.fillText("Waiting for ESP8266 RSSI packets (or click 'Simulator: OFF' to test)", w / 2, h / 2);
    waveCtx.textAlign = "left";
    return;
  }

  // Dynamic Y scale centered around baseline with at least +/- 10 dB span
  let minV = Infinity, maxV = -Infinity;
  for (const p of pts) {
    minV = Math.min(minV, p.raw, p.smooth, p.base);
    maxV = Math.max(maxV, p.raw, p.smooth, p.base);
  }
  const mid = 0.5 * (minV + maxV);
  const halfSpan = Math.max(9.0, 0.55 * (maxV - minV) + 2.5);
  const yMin = mid - halfSpan;
  const yMax = mid + halfSpan;

  const padL = 48, padR = 10, padT = 14, padB = 18;
  const cw = w - padL - padR;
  const ch = h - padT - padB;
  const xOf = (i) => padL + (i / (state.maxPts - 1)) * cw;
  const yOf = (v) => padT + (1 - (v - yMin) / (yMax - yMin)) * ch;

  // Grid & dBm labels
  waveCtx.strokeStyle = "rgba(38, 58, 84, 0.45)";
  waveCtx.lineWidth = 1;
  waveCtx.font = "10.5px var(--mono), monospace";
  waveCtx.fillStyle = "#7c94b0";
  const stepDb = halfSpan > 18 ? 10 : 5;
  const firstTick = Math.ceil(yMin / stepDb) * stepDb;
  for (let v = firstTick; v <= yMax; v += stepDb) {
    const y = yOf(v);
    waveCtx.beginPath();
    waveCtx.moveTo(padL, y);
    waveCtx.lineTo(w - padR, y);
    waveCtx.stroke();
    waveCtx.fillText(`${v.toFixed(0)}`, 6, y + 3);
  }

  const offset = Math.max(0, state.maxPts - pts.length);

  // Shaded red zones where motion was active
  for (let i = 0; i < pts.length; i++) {
    if (pts[i].motion) {
      const x0 = xOf(offset + i);
      const x1 = xOf(offset + i + 1);
      waveCtx.fillStyle = "rgba(255, 92, 108, 0.20)";
      waveCtx.fillRect(x0, padT, Math.max(2, x1 - x0), ch);
    }
  }

  // Quiet +/- threshold band around baseline
  const bandDb = state.status.threshold * Math.max(0.35, state.status.quiet_sigma);
  waveCtx.beginPath();
  for (let i = 0; i < pts.length; i++) {
    const x = xOf(offset + i);
    const y = yOf(pts[i].base + bandDb);
    if (i === 0) waveCtx.moveTo(x, y);
    else waveCtx.lineTo(x, y);
  }
  for (let i = pts.length - 1; i >= 0; i--) {
    const x = xOf(offset + i);
    const y = yOf(pts[i].base - bandDb);
    waveCtx.lineTo(x, y);
  }
  waveCtx.closePath();
  waveCtx.fillStyle = "rgba(255, 209, 102, 0.07)";
  waveCtx.fill();

  // Baseline (dashed amber)
  waveCtx.strokeStyle = "rgba(255, 209, 102, 0.72)";
  waveCtx.setLineDash([5, 4]);
  waveCtx.lineWidth = 1.3;
  waveCtx.beginPath();
  pts.forEach((p, i) => {
    const x = xOf(offset + i), y = yOf(p.base);
    if (i === 0) waveCtx.moveTo(x, y);
    else waveCtx.lineTo(x, y);
  });
  waveCtx.stroke();
  waveCtx.setLineDash([]);

  // Raw RSSI (translucent)
  waveCtx.strokeStyle = "rgba(76, 201, 240, 0.30)";
  waveCtx.lineWidth = 1.1;
  waveCtx.beginPath();
  pts.forEach((p, i) => {
    const x = xOf(offset + i), y = yOf(p.raw);
    if (i === 0) waveCtx.moveTo(x, y);
    else waveCtx.lineTo(x, y);
  });
  waveCtx.stroke();

  // Filtered RSSI (bold cyan / red when alert)
  waveCtx.strokeStyle = state.status.motion_active ? "#ff6b7b" : "#4cc9f0";
  waveCtx.lineWidth = 2.2;
  waveCtx.beginPath();
  pts.forEach((p, i) => {
    const x = xOf(offset + i), y = yOf(p.smooth);
    if (i === 0) waveCtx.moveTo(x, y);
    else waveCtx.lineTo(x, y);
  });
  waveCtx.stroke();
}

function drawFFT() {
  const rect = fftCanvas.getBoundingClientRect();
  const w = Math.max(10, Math.floor(rect.width));
  const h = Math.max(10, Math.floor(rect.height));
  const dpr = window.devicePixelRatio || 1;
  if (fftCanvas.width !== Math.round(w * dpr) || fftCanvas.height !== Math.round(h * dpr)) {
    fftCanvas.width = Math.round(w * dpr);
    fftCanvas.height = Math.round(h * dpr);
  }
  fftCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
  fftCtx.fillStyle = "#060b11";
  fftCtx.fillRect(0, 0, w, h);

  const bins = state.fft;
  const padL = 8, padR = 8, padT = 10, padB = 18;
  const cw = w - padL - padR;
  const ch = h - padT - padB;
  const barW = Math.max(3, cw / bins.length - 2);
  const maxMag = Math.max(3.0, ...bins);

  bins.forEach((val, idx) => {
    const bh = (val / maxMag) * ch;
    const x = padL + idx * (cw / bins.length);
    const y = padT + ch - bh;
    const isHumanBand = idx >= 0 && idx <= 11; // ~0.5 - 6 Hz walking/waving band
    fftCtx.fillStyle = val > 1.8 && isHumanBand ? "#ff5c6c" : isHumanBand ? "#38f29c" : "#4cc9f0";
    fftCtx.fillRect(x, y, barW, bh);
  });

  fftCtx.fillStyle = "#7c94b0";
  fftCtx.font = "9.5px var(--mono), monospace";
  fftCtx.fillText("0.5 Hz", padL, h - 4);
  fftCtx.fillText("Walking/Wave (1-5 Hz)", w * 0.24, h - 4);
  fftCtx.fillText("15 Hz", w - 38, h - 4);
}

function renderStatus() {
  const st = state.status;
  const ban = $("statusBanner");
  ban.classList.remove("clear", "alert", "calibrating");
  if (st.calibrating) {
    ban.classList.add("calibrating");
    $("statusTitle").textContent = "CALIBRATING QUIET ROOM BASELINE…";
    $("statusSub").textContent = "Stay still for 5 seconds while ambient noise floor σ is measured.";
  } else if (st.motion_active) {
    ban.classList.add("alert");
    $("statusTitle").textContent = "⚠ MOTION / INTERFERENCE DETECTED";
    $("statusSub").textContent = "2.4 GHz Fresnel-zone wave disturbance exceeds calibrated threshold!";
  } else {
    ban.classList.add("clear");
    $("statusTitle").textContent = "CLEAR · MONITORING";
    const online = (st.nodes || []).filter((n) => n.online).length;
    $("statusSub").textContent =
      online > 0
        ? `${online} sensor node(s) streaming live · Quiet σ = ${st.quiet_sigma} dB`
        : "Waiting for ESP8266 UDP packets on port 9876 (or toggle Simulator)…";
  }

  $("rngThresh").value = st.threshold;
  $("lblThresh").textContent = Number(st.threshold).toFixed(1);
  $("rngAlpha").value = st.ema_alpha;
  $("lblAlpha").textContent = Number(st.ema_alpha).toFixed(2);

  $("btnSimToggle").textContent = st.sim_enabled ? "Simulator: ON" : "Simulator: OFF";
  $("btnSimToggle").classList.toggle("btn-active", !!st.sim_enabled);

  const nodes = st.nodes || [];
  $("nodesBox").innerHTML = nodes.length
    ? nodes
        .map(
          (n) => `<div class="node-pill">
            <span class="${n.online ? "node-online" : "node-offline"}">● ${n.node} (${n.ip})</span>
            <span>${n.rssi} dBm · ch ${n.ch || "?"}</span>
          </div>`
        )
        .join("")
    : `<span class="small muted">No ESP8266 nodes streaming yet. Flash firmware or click <strong>Simulator</strong>.</span>`;
}

function renderEvents() {
  $("evCount").textContent = String(state.events.length);
  if (!state.events.length) {
    $("eventList").innerHTML = `<div class="empty-msg">No motion disturbances detected yet.</div>`;
    return;
  }
  $("eventList").innerHTML = state.events
    .slice(0, 50)
    .map(
      (ev) => `<div class="ev-item ${ev.active ? "active" : ""}">
        <div class="ev-top">
          <span>${ev.active ? "🔴 ACTIVE MOTION" : "Motion Event"} · ${ev.node}</span>
          <span class="mono muted">${fmtTime(ev.start_utc)}</span>
        </div>
        <div class="mono small muted">
          Peak Δ ${ev.peak_delta_db} dB · Score ${ev.peak_score} · Dur ${ev.duration_s}s (${ev.min_rssi}..${ev.max_rssi} dBm)
        </div>
      </div>`
    )
    .join("");
}

function handleSample(s) {
  state.history.push(s);
  if (state.history.length > state.maxPts) state.history.shift();
  if (s.fft) state.fft = s.fft;

  const prevMotion = state.status.motion_active;
  state.status.motion_active = !!s.motion;
  state.status.calibrating = !!s.calibrating;
  if (!prevMotion && s.motion) {
    playAlertChime();
    renderStatus();
  } else if (prevMotion !== s.motion) {
    renderStatus();
  }

  $("mRssi").textContent = `${s.smooth.toFixed(1)} dBm`;
  $("mBase").textContent = `${s.base.toFixed(1)} dBm`;
  $("mDelta").textContent = `${s.delta >= 0 ? "+" : ""}${s.delta.toFixed(2)} dB`;
  $("mScore").textContent = s.score.toFixed(2);
  $("mRate").textContent = `${s.hz} Hz · σ ${state.status.quiet_sigma}`;

  const pct = Math.min(100, (s.score / Math.max(1, state.status.threshold * 1.5)) * 100);
  const bar = $("scoreBar");
  bar.style.width = `${pct}%`;
  bar.style.background = s.score >= state.status.threshold ? "#ff5c6c" : s.score >= state.status.threshold * 0.65 ? "#ffd166" : "#38f29c";

  scheduleRender(!!s.fft);
}

function connectSSE() {
  const es = new EventSource("/api/events");
  es.addEventListener("sample", (e) => handleSample(JSON.parse(e.data)));
  es.addEventListener("status", (e) => {
    state.status = JSON.parse(e.data);
    renderStatus();
  });
  es.addEventListener("alert", (e) => {
    const ev = JSON.parse(e.data);
    const idx = state.events.findIndex((x) => x.id === ev.id);
    if (idx >= 0) state.events[idx] = ev;
    else state.events.unshift(ev);
    if (ev.active) playAlertChime();
    renderEvents();
  });
  es.onerror = () => {
    setTimeout(() => {
      if (es.readyState === EventSource.CLOSED) connectSSE();
    }, 2500);
  };
}

function setupControls() {
  window.addEventListener("resize", () => {
    drawWaveform();
    drawFFT();
  });

  $("btnCalibrate").onclick = () => apiPost("/api/calibrate", { seconds: 5 });
  $("btnSimToggle").onclick = () => apiPost("/api/sim", { enabled: !state.status.sim_enabled });
  $("btnSimPass").onclick = () => apiPost("/api/sim", { enabled: true, trigger_pass: true });
  $("btnClearLog").onclick = async () => {
    await apiPost("/api/events/clear");
    state.events = [];
    renderEvents();
  };
  $("btnSound").onclick = () => {
    state.soundOn = !state.soundOn;
    $("btnSound").textContent = state.soundOn ? "Chime: ON" : "Chime: OFF";
    $("btnSound").classList.toggle("btn-active", state.soundOn);
    if (state.soundOn) playAlertChime();
  };
  $("rngThresh").oninput = (e) => ($("lblThresh").textContent = Number(e.target.value).toFixed(1));
  $("rngThresh").onchange = (e) => apiPost("/api/config", { threshold: Number(e.target.value) });
  $("rngAlpha").oninput = (e) => ($("lblAlpha").textContent = Number(e.target.value).toFixed(2));
  $("rngAlpha").onchange = (e) => apiPost("/api/config", { ema_alpha: Number(e.target.value) });
}

async function boot() {
  setupControls();
  try {
    const init = await (await fetch("/api/state", { cache: "no-store" })).json();
    if (init.udp_port) $("udpBadge").textContent = `UDP :${init.udp_port}`;
    if (init.status) state.status = init.status;
    if (init.history) state.history = init.history.slice(-state.maxPts);
    if (init.events) state.events = init.events;
    renderStatus();
    renderEvents();
    drawWaveform();
    drawFFT();
  } catch (_e) {}
  connectSSE();
}

boot();
