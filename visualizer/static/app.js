/* Wi-Fi Guard — Physics-Driven Wave-Particle RF Field Visualizer */

const $ = (id) => document.getElementById(id);
const fieldCanvas = $("fieldCanvas");
const fctx = fieldCanvas.getContext("2d");
const rssiCanvas = $("rssiCanvas");
const rctx = rssiCanvas.getContext("2d");

const LINE_PALETTE = ["#38f29c", "#4cc9f0", "#ffd166", "#b197fc", "#ff922b", "#ff4d6d", "#66d9e8", "#a9e34b"];

const state = {
  mode: "dual", // dual | wave | particle
  snap: null,
  nodes: new Map(), // bssid -> animated emitter state
  particles: [],
  rxImpacts: [],
  shockwaves: [],
  espWave: null,
  espHist: [],
  selectedBssid: null,
  t: 0,
};

function esc(s) {
  return String(s ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
}

function hashAngle(bssid, ch, band) {
  let h = 0;
  for (let i = 0; i < bssid.length; i++) h = (h * 31 + bssid.charCodeAt(i)) >>> 0;
  // Spread 2.4G and 5G APs smoothly around the 360° field with deterministic spacing
  const bandOff = band === "5G" ? Math.PI : 0;
  const chTerm = ((ch || 1) % 14) * 0.42;
  return (bandOff + chTerm + (h % 360) * 0.01745) % (Math.PI * 2);
}

function statusColor(ap) {
  if (ap.status && ap.status.startsWith("ALERT")) return { hex: "#ff4d6d", rgb: "255,77,109" };
  if (ap.encryption === "OPEN" || ap.encryption === "WEP" || Math.abs(ap.delta_db || 0) >= 4) {
    return { hex: "#ffd166", rgb: "255,209,102" };
  }
  if (ap.status === "TRUSTED") return { hex: "#38f29c", rgb: "56,242,156" };
  return { hex: "#4cc9f0", rgb: "76,201,240" };
}

function dbmToRadiusFrac(dbm) {
  // -25 dBm => 0.22 (very close), -95 dBm => 0.88 (outer rim)
  const clamped = Math.max(-96, Math.min(-24, dbm));
  return 0.22 + ((-24 - clamped) / 72) * 0.66;
}

function dbmToStrength(dbm) {
  return Math.max(0.12, Math.min(1.0, (dbm + 96) / 68));
}

function syncNodes(aps) {
  const seen = new Set();
  // Sort deterministically by band, channel, bssid and space evenly around 360° so labels never overlap
  const ordered = [...aps].sort((a, b) =>
    `${a.band}-${String(a.channel).padStart(3, "0")}-${a.bssid}`.localeCompare(
      `${b.band}-${String(b.channel).padStart(3, "0")}-${b.bssid}`
    )
  );
  const total = Math.max(1, ordered.length);
  ordered.forEach((ap, idx) => {
    seen.add(ap.bssid);
    const existing = state.nodes.get(ap.bssid);
    const targetR = dbmToRadiusFrac(ap.power_dbm);
    const targetAngle = (idx / total) * Math.PI * 2 - Math.PI * 0.5;
    if (existing) {
      existing.ap = ap;
      existing.targetR = targetR;
      existing.targetAngle = targetAngle;
      existing.strength = dbmToStrength(ap.power_dbm);
      existing.col = statusColor(ap);
      if (Math.abs(ap.delta_db || 0) >= 2) existing.pulseBoost = 1.0;
    } else {
      state.nodes.set(ap.bssid, {
        ap,
        angle: targetAngle,
        targetAngle,
        rFrac: targetR,
        targetR,
        strength: dbmToStrength(ap.power_dbm),
        col: statusColor(ap),
        phase: idx * 0.9,
        emitAcc: 0,
        pulseBoost: 0.6,
        x: 0,
        y: 0,
      });
    }
  });
  for (const key of [...state.nodes.keys()]) {
    if (!seen.has(key)) state.nodes.delete(key);
  }
}

/* ======================== WAVE-PARTICLE RENDER LOOP ======================== */

function drawWaveParticleField(dt) {
  const rect = fieldCanvas.getBoundingClientRect();
  const w = Math.max(10, Math.floor(rect.width));
  const h = Math.max(10, Math.floor(rect.height));
  const dpr = window.devicePixelRatio || 1;
  if (fieldCanvas.width !== Math.round(w * dpr) || fieldCanvas.height !== Math.round(h * dpr)) {
    fieldCanvas.width = Math.round(w * dpr);
    fieldCanvas.height = Math.round(h * dpr);
  }
  fctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  // Trail fade for silky photon tails
  fctx.fillStyle = state.mode === "particle" ? "rgba(4, 7, 14, 0.26)" : "rgba(4, 7, 14, 0.42)";
  fctx.fillRect(0, 0, w, h);

  const cx = w * 0.5;
  const cy = h * 0.5;
  const maxR = Math.min(w, h) * 0.44;
  state.t += dt;

  // Update node screen coordinates smoothly
  const nodes = [...state.nodes.values()];
  for (const n of nodes) {
    n.rFrac += (n.targetR - n.rFrac) * Math.min(1, dt * 4.0);
    if (n.targetAngle != null) {
      let da = n.targetAngle - n.angle;
      while (da > Math.PI) da -= Math.PI * 2;
      while (da < -Math.PI) da += Math.PI * 2;
      n.angle += da * Math.min(1, dt * 3.5);
    }
    n.pulseBoost = Math.max(0, n.pulseBoost - dt * 0.8);
    // Gentle orbital breathing proportional to signal jitter
    const wobble = Math.sin(state.t * 1.4 + n.phase) * 0.01;
    const dist = (n.rFrac + wobble) * maxR;
    n.x = cx + Math.cos(n.angle) * dist;
    n.y = cy + Math.sin(n.angle) * dist;
  }

  // 1. Concentric dBm radar range rings
  fctx.strokeStyle = "rgba(38, 60, 88, 0.36)";
  fctx.lineWidth = 1;
  fctx.font = "10px var(--mono), monospace";
  fctx.fillStyle = "rgba(127, 151, 181, 0.55)";
  for (const dbm of [-35, -55, -75, -90]) {
    const rr = dbmToRadiusFrac(dbm) * maxR;
    fctx.beginPath();
    fctx.arc(cx, cy, rr, 0, Math.PI * 2);
    fctx.stroke();
    fctx.fillText(`${dbm} dBm`, cx + 5, cy - rr + 11);
  }

  // 2. WAVE LAYER: 2D interference superposition dots + propagating circular wavefronts
  if (state.mode === "dual" || state.mode === "wave") {
    // Interference field lattice (shows real constructive/destructive overlap between AP waves!)
    if (nodes.length > 0) {
      const step = 26;
      for (let gy = step; gy < h; gy += step) {
        for (let gx = step; gx < w; gx += step) {
          let sum = 0;
          let alertEnergy = 0;
          for (const n of nodes) {
            const dx = gx - n.x;
            const dy = gy - n.y;
            const d = Math.sqrt(dx * dx + dy * dy) + 12;
            const k = n.ap.band === "5G" ? 0.105 : 0.068;
            const spd = n.ap.band === "5G" ? 4.4 : 2.9;
            const atten = (n.strength * 68) / (d + 40);
            const wv = Math.sin(d * k - state.t * spd + n.phase) * atten;
            sum += wv;
            if (n.ap.status && n.ap.status.startsWith("ALERT")) alertEnergy += Math.abs(wv);
          }
          const intensity = Math.min(1, Math.abs(sum) * 0.65);
          if (intensity > 0.14) {
            fctx.fillStyle =
              alertEnergy > 0.25
                ? `rgba(255, 77, 109, ${intensity * 0.45})`
                : sum > 0
                ? `rgba(76, 201, 240, ${intensity * 0.34})`
                : `rgba(56, 242, 156, ${intensity * 0.22})`;
            fctx.beginPath();
            fctx.arc(gx, gy, 1.3 + intensity * 2.2, 0, Math.PI * 2);
            fctx.fill();
          }
        }
      }
    }

    // Concentric expanding electromagnetic ripples from each AP
    for (const n of nodes) {
      const isAlert = n.ap.status && n.ap.status.startsWith("ALERT");
      const isSel = n.ap.bssid === state.selectedBssid;
      const ringCount = isAlert ? 5 : 4;
      const maxWaveR = (0.35 + n.strength * 0.65) * maxR * 0.9;
      const speed = n.ap.band === "5G" ? 0.46 : 0.31;

      for (let i = 0; i < ringCount; i++) {
        const prog = ((state.t * speed + i / ringCount + n.phase * 0.1) % 1.0);
        const rad = prog * maxWaveR;
        const alpha = (1 - prog) * (isSel ? 0.72 : isAlert ? 0.68 : 0.38) * (0.45 + n.strength * 0.55);
        fctx.strokeStyle = `rgba(${n.col.rgb}, ${alpha.toFixed(3)})`;
        fctx.lineWidth = isAlert ? 2.1 : isSel ? 1.8 : 1.25;
        if (isAlert) {
          // Jagged distortion wave for rogue-AP / downgrade anomalies
          fctx.beginPath();
          const segs = 36;
          for (let s = 0; s <= segs; s++) {
            const a = (s / segs) * Math.PI * 2;
            const jitter = Math.sin(a * 9 + state.t * 10) * 3.5;
            const px = n.x + Math.cos(a) * (rad + jitter);
            const py = n.y + Math.sin(a) * (rad + jitter);
            if (s === 0) fctx.moveTo(px, py);
            else fctx.lineTo(px, py);
          }
          fctx.closePath();
          fctx.stroke();
        } else {
          fctx.beginPath();
          fctx.arc(n.x, n.y, rad, 0, Math.PI * 2);
          fctx.stroke();
        }
      }
    }
  }

  // 3. PARTICLE LAYER: Photons streaming along wave-modulated field paths to central Tablet RX
  if (state.mode === "dual" || state.mode === "particle") {
    for (const n of nodes) {
      const isAlert = n.ap.status && n.ap.status.startsWith("ALERT");
      const rate = (5 + n.strength * 18) * (isAlert ? 1.8 : 1.0) * (1 + n.pulseBoost * 1.4);
      n.emitAcc += rate * dt;
      while (n.emitAcc >= 1.0 && state.particles.length < 480) {
        n.emitAcc -= 1.0;
        const dx = cx - n.x;
        const dy = cy - n.y;
        const dist = Math.max(10, Math.hypot(dx, dy));
        state.particles.push({
          sx: n.x,
          sy: n.y,
          tx: cx,
          ty: cy,
          nx: -dy / dist,
          ny: dx / dist,
          prog: 0,
          speed: (0.34 + n.strength * 0.42) * (n.ap.band === "5G" ? 1.2 : 0.92),
          amp: (isAlert ? 14 : 7) + Math.random() * 8,
          freq: (n.ap.band === "5G" ? 15 : 9) + Math.random() * 4,
          phase: Math.random() * Math.PI * 2,
          size: 1.8 + n.strength * 2.1,
          rgb: n.col.rgb,
          isAlert,
        });
      }
    }

    const alive = [];
    for (const p of state.particles) {
      p.prog += p.speed * dt;
      if (p.prog >= 1.0) {
        if (state.rxImpacts.length < 24) {
          state.rxImpacts.push({ r: 8, alpha: 0.65, rgb: p.rgb });
        }
        continue;
      }
      const env = Math.sin(p.prog * Math.PI);
      const waveOff = Math.sin(p.prog * p.freq + p.phase) * p.amp * env;
      const x = p.sx + (p.tx - p.sx) * p.prog + p.nx * waveOff;
      const y = p.sy + (p.ty - p.sy) * p.prog + p.ny * waveOff;
      const alpha = (0.3 + 0.7 * env);

      fctx.fillStyle = `rgba(${p.rgb}, ${(alpha * 0.25).toFixed(2)})`;
      fctx.beginPath();
      fctx.arc(x, y, p.size * 2.4, 0, Math.PI * 2);
      fctx.fill();

      fctx.fillStyle = `rgba(${p.rgb}, ${alpha.toFixed(2)})`;
      fctx.beginPath();
      fctx.arc(x, y, p.size, 0, Math.PI * 2);
      fctx.fill();
      alive.push(p);
    }
    state.particles = alive;
  } else {
    state.particles.length = 0;
  }

  // Impact ripples on central receiver
  const keepImp = [];
  for (const imp of state.rxImpacts) {
    imp.r += dt * 42;
    imp.alpha -= dt * 1.4;
    if (imp.alpha > 0.02) {
      fctx.strokeStyle = `rgba(${imp.rgb}, ${imp.alpha.toFixed(2)})`;
      fctx.lineWidth = 1.2;
      fctx.beginPath();
      fctx.arc(cx, cy, imp.r, 0, Math.PI * 2);
      fctx.stroke();
      keepImp.push(imp);
    }
  }
  state.rxImpacts = keepImp;

  // 4. Central Receiver Node (Tablet + ESP8266 RF Disturbance Shockwaves)
  const hasAlert = state.snap && state.snap.alerts && state.snap.alerts.length > 0;
  const isDisturbed = !!(state.espWave && state.espWave.disturbed);
  const rxCol = hasAlert ? "255,77,109" : isDisturbed ? "255,209,102" : "76,201,240";

  // Emit expanding golden-amber RF disturbance shockwaves & radial photon burst when hand waves over ESP8266!
  if (isDisturbed && Math.random() < dt * 9.0) {
    state.shockwaves.push({ r: 12, alpha: 0.95, rgb: "255,209,102" });
    for (let k = 0; k < 6 && state.particles.length < 520; k++) {
      const ang = Math.random() * Math.PI * 2;
      const dist = maxR * (0.45 + Math.random() * 0.45);
      state.particles.push({
        sx: cx,
        sy: cy,
        tx: cx + Math.cos(ang) * dist,
        ty: cy + Math.sin(ang) * dist,
        nx: -Math.sin(ang),
        ny: Math.cos(ang),
        prog: 0,
        speed: 0.85 + Math.random() * 0.5,
        amp: 12 + Math.random() * 10,
        freq: 14,
        phase: Math.random() * Math.PI * 2,
        size: 2.5 + Math.random() * 1.6,
        rgb: "255,209,102",
        isAlert: false,
      });
    }
  }
  const keepShock = [];
  for (const sw of state.shockwaves) {
    sw.r += dt * 165;
    sw.alpha -= dt * 0.95;
    if (sw.alpha > 0.02 && sw.r < maxR * 1.25) {
      fctx.strokeStyle = `rgba(${sw.rgb}, ${sw.alpha.toFixed(2)})`;
      fctx.lineWidth = 2.6;
      fctx.beginPath();
      const segs = 48;
      for (let s = 0; s <= segs; s++) {
        const a = (s / segs) * Math.PI * 2;
        const ripple = Math.sin(a * 8 + state.t * 14) * 3.5;
        const px = cx + Math.cos(a) * (sw.r + ripple);
        const py = cy + Math.sin(a) * (sw.r + ripple);
        if (s === 0) fctx.moveTo(px, py);
        else fctx.lineTo(px, py);
      }
      fctx.closePath();
      fctx.stroke();
      keepShock.push(sw);
    }
  }
  state.shockwaves = keepShock;

  fctx.fillStyle = `rgba(${rxCol}, ${isDisturbed ? 0.34 : 0.16})`;
  fctx.beginPath();
  fctx.arc(cx, cy, (isDisturbed ? 28 : 20) + Math.sin(state.t * (isDisturbed ? 10 : 3.5)) * 3.0, 0, Math.PI * 2);
  fctx.fill();
  fctx.fillStyle = hasAlert ? "#ff4d6d" : isDisturbed ? "#ffd166" : "#4cc9f0";
  fctx.beginPath();
  fctx.arc(cx, cy, isDisturbed ? 10 : 8, 0, Math.PI * 2);
  fctx.fill();
  fctx.strokeStyle = "#ffffff";
  fctx.lineWidth = 1.5;
  fctx.stroke();
  fctx.font = "700 10px var(--mono), monospace";
  fctx.fillStyle = isDisturbed ? "#ffd166" : "#e6f0fc";
  fctx.textAlign = "center";
  fctx.fillText(isDisturbed ? "⚡ RF DISTURBANCE" : "TABLET / ESP RX", cx, cy + 24);
  fctx.textAlign = "left";

  // 5. Emitter AP Cores + Crisp Labels
  for (const n of nodes) {
    const isSel = n.ap.bssid === state.selectedBssid;
    const isAlert = n.ap.status && n.ap.status.startsWith("ALERT");
    const r = isSel ? 9 : 6.5;

    fctx.fillStyle = `rgba(${n.col.rgb}, 0.24)`;
    fctx.beginPath();
    fctx.arc(n.x, n.y, r + 6 + Math.sin(state.t * 5 + n.phase) * 2, 0, Math.PI * 2);
    fctx.fill();

    fctx.fillStyle = isSel ? "#ffffff" : n.col.hex;
    fctx.beginPath();
    fctx.arc(n.x, n.y, r, 0, Math.PI * 2);
    fctx.fill();

    if (isSel || isAlert) {
      fctx.strokeStyle = isAlert ? "#ff4d6d" : "#ffffff";
      fctx.lineWidth = 1.6;
      fctx.beginPath();
      fctx.arc(n.x, n.y, r + 4, 0, Math.PI * 2);
      fctx.stroke();
    }

    fctx.font = "700 10.5px var(--mono), monospace";
    fctx.fillStyle = isAlert ? "#ff9fb0" : "#e6f0fc";
    fctx.fillText(`${n.ap.ssid.slice(0, 18)} (${n.ap.power_dbm} dBm)`, n.x + 12, n.y - 2);
    fctx.font = "9.5px var(--mono), monospace";
    fctx.fillStyle = "#8aa5c4";
    fctx.fillText(`${n.ap.band} Ch${n.ap.channel} · ${n.ap.encryption}`, n.x + 12, n.y + 10);
  }

  $("fieldStats").textContent = `${nodes.length} APs · ${state.particles.length} photons · ${state.mode.toUpperCase()}`;
}

/* ======================== MULTI-AP RSSI TIMELINE ======================== */

function drawRssiTimeline() {
  const rect = rssiCanvas.getBoundingClientRect();
  const w = Math.max(10, Math.floor(rect.width));
  const h = Math.max(10, Math.floor(rect.height));
  const dpr = window.devicePixelRatio || 1;
  if (rssiCanvas.width !== Math.round(w * dpr) || rssiCanvas.height !== Math.round(h * dpr)) {
    rssiCanvas.width = Math.round(w * dpr);
    rssiCanvas.height = Math.round(h * dpr);
  }
  rctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  rctx.fillStyle = "#04070e";
  rctx.fillRect(0, 0, w, h);

  const snap = state.snap;
  if (!snap || !snap.series) return;

  const padL = 38, padR = 10, padT = 10, padB = 14;
  const cw = w - padL - padR;
  const ch = h - padT - padB;
  const yOf = (dbm) => padT + ((Math.max(-95, Math.min(-25, dbm)) - -25) / (-95 - -25)) * ch;

  rctx.strokeStyle = "rgba(38, 58, 84, 0.4)";
  rctx.font = "9.5px var(--mono), monospace";
  rctx.fillStyle = "#7c94b0";
  for (const v of [-30, -50, -70, -90]) {
    const y = yOf(v);
    rctx.beginPath();
    rctx.moveTo(padL, y);
    rctx.lineTo(w - padR, y);
    rctx.stroke();
    rctx.fillText(`${v}`, 5, y + 3);
  }

  const aps = snap.aps || [];
  aps.slice(0, 8).forEach((ap, idx) => {
    const pts = snap.series[ap.bssid];
    if (!pts || pts.length < 2) return;
    const isAlert = ap.status && ap.status.startsWith("ALERT");
    rctx.strokeStyle = isAlert ? "#ff4d6d" : LINE_PALETTE[idx % LINE_PALETTE.length];
    rctx.lineWidth = ap.bssid === state.selectedBssid || isAlert ? 2.4 : 1.5;
    rctx.beginPath();
    pts.forEach((pt, i) => {
      const x = padL + (i / Math.max(1, pts.length - 1)) * cw;
      const y = yOf(pt.dbm);
      if (i === 0) rctx.moveTo(x, y);
      else rctx.lineTo(x, y);
    });
    rctx.stroke();
  });

  // Overlay live 50 Hz ESP8266 RSSI wave in bright gold/amber!
  if (state.espHist.length >= 2) {
    const pts = state.espHist;
    rctx.strokeStyle = state.espWave && state.espWave.disturbed ? "#ff922b" : "#ffd166";
    rctx.lineWidth = 2.4;
    rctx.beginPath();
    pts.forEach((pt, i) => {
      const x = padL + (i / Math.max(1, pts.length - 1)) * cw;
      const y = yOf(pt.rssi);
      if (i === 0) rctx.moveTo(x, y);
      else rctx.lineTo(x, y);
    });
    rctx.stroke();
  }
}

function handleWaveEvent(w) {
  const prevDist = !!(state.espWave && state.espWave.disturbed);
  state.espWave = w;
  if (Array.isArray(w.history) && w.history.length && !state.espHist.length) {
    state.espHist = w.history.slice(-100);
  } else if (w.rssi != null) {
    state.espHist.push({ t: w.t || Date.now() / 1000, rssi: w.rssi, base: w.base, disturbed: !!w.disturbed });
    if (state.espHist.length > 100) state.espHist.shift();
  }

  const pill = $("espPill");
  const txt = $("espText");
  const toast = $("waveToast");
  pill.classList.toggle("live", !!w.online);
  pill.classList.toggle("disturbed", !!w.disturbed);

  if (!w.online) {
    txt.textContent = "ESP8266 RF Sensor: waiting on UDP :9876…";
    toast.classList.add("hidden");
  } else if (w.calibrating) {
    txt.textContent = `ESP8266 (${w.node}): Calibrating quiet baseline…`;
    toast.classList.add("hidden");
  } else {
    const dStr = `${w.delta_db >= 0 ? "+" : ""}${Number(w.delta_db || 0).toFixed(1)} dB`;
    txt.textContent = `ESP8266 ${w.rssi} dBm · Δ ${dStr} · Score ${Number(w.score || 0).toFixed(1)} (${w.hz || 0} Hz)`;
    if (w.disturbed) {
      toast.textContent = `⚡ HAND / RF WAVE DISTURBANCE · Δ ${dStr} (Score ${Number(w.score || 0).toFixed(1)})`;
      toast.classList.remove("hidden");
      if (!prevDist) {
        state.shockwaves.push({ r: 10, alpha: 1.0, rgb: "255,209,102" });
      }
    } else {
      toast.classList.add("hidden");
    }
  }
  drawRssiTimeline();
}

/* ======================== DOM & INTERACTIONS ======================== */

function renderHud() {
  const hud = $("apHud");
  if (!state.selectedBssid || !state.snap) {
    hud.classList.add("hidden");
    return;
  }
  const ap = (state.snap.aps || []).find((a) => a.bssid === state.selectedBssid);
  if (!ap) {
    hud.classList.add("hidden");
    return;
  }
  hud.classList.remove("hidden");
  const isTrusted = ap.status === "TRUSTED";
  hud.innerHTML = `
    <div class="hud-top">
      <span style="color:${statusColor(ap).hex}">${esc(ap.ssid)}</span>
      <button id="btnCloseHud" style="padding:2px 6px">✕</button>
    </div>
    <div class="hud-grid">
      <div>BSSID: ${esc(ap.bssid)}</div><div>Status: <strong>${esc(ap.status)}</strong></div>
      <div>Band/Ch: ${esc(ap.band)} Ch ${ap.channel}</div><div>Power: ${ap.power_dbm} dBm</div>
      <div>Enc: ${esc(ap.encryption)}</div><div>ΔdB: ${ap.delta_db >= 0 ? "+" : ""}${ap.delta_db}</div>
    </div>
    <div style="display:flex;gap:6px">
      ${
        isTrusted
          ? `<button id="btnToggleTrust" style="flex:1">Remove from Trusted</button>`
          : `<button id="btnToggleTrust" class="btn-primary" style="flex:1">Trust This AP</button>`
      }
    </div>`;
  $("btnCloseHud").onclick = () => {
    state.selectedBssid = null;
    renderHud();
    renderTables();
  };
  $("btnToggleTrust").onclick = async () => {
    const url = isTrusted ? "/api/untrust" : "/api/trust";
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(ap),
    });
    applySnapshot(await res.json());
  };
}

function renderTables() {
  const snap = state.snap;
  if (!snap) return;
  const aps = snap.aps || [];
  const alerts = snap.alerts || [];

  const top = $("topbar");
  top.classList.toggle("alert", alerts.length > 0);
  top.classList.toggle("ok", alerts.length === 0);
  $("bannerTitle").textContent = alerts.length
    ? `⚠ WI-FI GUARD · ${alerts.length} ANOMALY ALERT(S)`
    : "WI-FI GUARD · BASELINE VERIFIED";
  $("bannerSub").textContent = snap.error
    ? `Scanner notice: ${snap.error}`
    : `Scan #${snap.scan_count} · ${aps.length} APs · Trusted SSIDs: ${snap.trusted_ssids.join(", ") || "none yet"}`;

  $("sourceTag").textContent = `Source: ${snap.source}`;
  $("scanClock").textContent = snap.last_scan_utc ? snap.last_scan_utc.slice(11, 19) + " UTC" : "—";
  $("apCount").textContent = String(aps.length);
  $("alertCount").textContent = String(alerts.length);
  $("btnTestRogue").classList.toggle("btn-active", !!snap.test_rogue);
  $("btnTestRogue").textContent = snap.test_rogue ? "Stop Test Anomaly" : "Test Anomaly";

  const alHist = snap.alert_history || [];
  $("alertList").innerHTML = alHist.length
    ? alHist
        .slice(0, 12)
        .map(
          (al) => `<div class="al-item">
            <div><strong>[${esc(al.severity)}] ${esc(al.status)}</strong> <span class="mono small muted">${esc(al.timestamp_utc.slice(11, 19))}</span></div>
            <div>${esc(al.reasons.join("; "))}</div>
            <div class="mono small muted">${esc(al.bssid)} · ${esc(al.band)} Ch ${al.channel} · ${al.power_dbm} dBm · ${esc(al.encryption)}</div>
          </div>`
        )
        .join("")
    : `<div class="empty-ok">All visible APs match your defensive baseline. Tap <strong>Test Anomaly</strong> to preview an alert wave.</div>`;

  $("apTbody").innerHTML = aps.length
    ? aps
        .map((ap) => {
          const sel = ap.bssid === state.selectedBssid ? "sel" : "";
          const tag = ap.status.startsWith("ALERT")
            ? `<span class="tag tag-al">${esc(ap.status.replace("ALERT:", ""))}</span>`
            : ap.status === "TRUSTED"
            ? `<span class="tag tag-ok">TRUSTED</span>`
            : `<span class="tag tag-obs">OBSERVED</span>`;
          return `<tr class="${sel}" data-bssid="${esc(ap.bssid)}">
            <td><strong>${esc(ap.ssid)}</strong><div class="mono small muted">${esc(ap.bssid)}</div></td>
            <td class="mono">${esc(ap.band)} / ${ap.channel}</td>
            <td class="mono">${ap.power_dbm} dBm <span class="muted">(${ap.delta_db >= 0 ? "+" : ""}${ap.delta_db})</span></td>
            <td class="mono">${esc(ap.encryption)}</td>
            <td>${tag}</td>
          </tr>`;
        })
        .join("")
    : `<tr><td colspan="5" class="muted" style="text-align:center;padding:16px">No APs detected yet…</td></tr>`;
}

function applySnapshot(snap) {
  state.snap = snap;
  syncNodes(snap.aps || []);
  renderTables();
  renderHud();
  drawRssiTimeline();
}

function setup() {
  document.querySelectorAll(".mode-btn").forEach((b) => {
    b.onclick = () => {
      document.querySelectorAll(".mode-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      state.mode = b.dataset.mode;
    };
  });

  $("btnEnrollAll").onclick = async () => {
    const r = await fetch("/api/enroll-all", { method: "POST" });
    applySnapshot(await r.json());
  };
  $("btnTestRogue").onclick = async () => {
    const next = !(state.snap && state.snap.test_rogue);
    const r = await fetch("/api/test-rogue", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: next }),
    });
    applySnapshot(await r.json());
  };
  $("btnScanNow").onclick = () => fetch("/api/scan-now", { method: "POST" });
  $("btnCalWave").onclick = () =>
    fetch("/api/wave/calibrate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ seconds: 4 }),
    });

  $("apTbody").addEventListener("click", (e) => {
    const tr = e.target.closest("tr[data-bssid]");
    if (tr) {
      state.selectedBssid = tr.dataset.bssid;
      renderTables();
      renderHud();
      drawRssiTimeline();
    }
  });

  fieldCanvas.addEventListener("click", (e) => {
    const rect = fieldCanvas.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const my = e.clientY - rect.top;
    let best = null, bestD = 26;
    for (const n of state.nodes.values()) {
      const d = Math.hypot(n.x - mx, n.y - my);
      if (d < bestD) { bestD = d; best = n.ap.bssid; }
    }
    state.selectedBssid = best;
    renderTables();
    renderHud();
    drawRssiTimeline();
  });

  // SSE stream
  const connect = () => {
    const es = new EventSource("/api/events");
    es.addEventListener("scan", (e) => applySnapshot(JSON.parse(e.data)));
    es.addEventListener("wave", (e) => handleWaveEvent(JSON.parse(e.data)));
    es.onerror = () => setTimeout(() => { if (es.readyState === EventSource.CLOSED) connect(); }, 2500);
  };
  connect();

  // 60 fps animation loop
  let last = performance.now();
  const loop = (now) => {
    const dt = Math.min(0.05, (now - last) / 1000);
    last = now;
    drawWaveParticleField(dt);
    requestAnimationFrame(loop);
  };
  requestAnimationFrame(loop);
}

setup();
