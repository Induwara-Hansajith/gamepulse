(() => {
  const tokenMeta = document.querySelector('meta[name="gamepulse-token"]');
  const TOKEN = tokenMeta ? tokenMeta.getAttribute("content") : "";

  const state = {
    isAdmin: false,
    system: null,
    settings: null,
    power: null,
    flags: null,
    shaders: null,
    network: null,
    dnsBench: [],
    snapshot: null,
    runningGame: null,
    lastGameScanAt: 0,
    discoveredCount: 0,
    pulseHistory: [], // [{t, cpu, ram, gpu}]
    pulseAnim: { rafId: null, lastTs: 0, renderHead: 0, initialized: false, resizeObs: null, cssW: 0, cssH: 0, dpr: 1 },
    activeTab: "dashboard",
    modalCallback: null,
    pollTimer: null,
    pollTick: 0,
    pollInFlight: false,
    pollFailCount: 0,
    lastTelemetryAt: 0,
    topAppsKey: "",
    fanLayoutKey: "",
    fanAnim: { rafId: null, lastTs: 0, rotors: [] },
  };

  const $ = (id) => document.getElementById(id);

  function fmtBytes(bytes) {
    const n = Number(bytes) || 0;
    if (n <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    const i = Math.min(units.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
    return `${(n / Math.pow(1024, i)).toFixed(i >= 2 ? 2 : 0)} ${units[i]}`;
  }

  function escHtml(s) {
    return String(s ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function shortGpuName(name) {
    return String(name || "GPU")
      .replace(/^NVIDIA\s+GeForce\s+/i, "")
      .replace(/^AMD\s+Radeon(?:\(TM\))?\s+/i, "Radeon ")
      .replace(/^Intel\(R\)\s+/i, "Intel ")
      .replace(/\s+GPU$/i, "")
      .trim();
  }

  function highPerfGpuLabel() {
    const gpus = (state.system && state.system.all_gpus) || [];
    const dgpu = gpus.find((g) => g.is_discrete);
    if (dgpu && dgpu.name) {
      return `${shortGpuName(dgpu.name)} (High Perf)`;
    }
    return "High Performance GPU";
  }

  function gpuVendorTip(vendor) {
    if (vendor === "nvidia") {
      return "Tip: In NVIDIA App / Control Panel, setting Shader Cache Size to 10 GB or Unlimited reduces stutter in open-world DX12/Unreal games.";
    }
    if (vendor === "amd") {
      return "Tip: In AMD Software: Adrenalin Edition, keeping Radeon Anti-Lag and up-to-date shader caches enabled helps lower frame-time spikes.";
    }
    if (vendor === "intel") {
      return "Tip: Keep Intel Graphics Software / Arc drivers current so precompiled DX12/Vulkan shader caches stay optimized.";
    }
    return "Tip: Keep your display driver updated for the smoothest shader compilation and frame pacing.";
  }

  async function api(path, opts = {}) {
    const { timeoutMs = 8000, ...fetchOpts } = opts;
    const headers = { "X-GamePulse-Token": TOKEN, ...(fetchOpts.headers || {}) };
    if (fetchOpts.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
    const ctrl = typeof AbortController === "function" ? new AbortController() : null;
    const timer = ctrl ? setTimeout(() => ctrl.abort(), timeoutMs) : null;
    try {
      const resp = await fetch(path, { ...fetchOpts, headers, signal: ctrl ? ctrl.signal : undefined });
      const data = await resp.json().catch(() => ({}));
      return { ok: resp.ok, status: resp.status, data };
    } catch (err) {
      return { ok: false, status: 0, data: { error: err && err.name === "AbortError" ? "Request timed out" : "Connection lost" } };
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  function showToast(title, text, isError = false) {
    const t = $("resultToast");
    $("toastTitle").textContent = title;
    $("toastText").textContent = text || "";
    t.classList.toggle("error", isError);
    t.classList.remove("hidden");
  }

  function openConfirm(title, body, onOk, okLabel = "Confirm") {
    $("modalTitle").textContent = title;
    $("modalBody").textContent = body;
    $("modalOkBtn").textContent = okLabel;
    state.modalCallback = onOk;
    $("confirmModal").classList.remove("hidden");
  }

  function closeConfirm() {
    $("confirmModal").classList.add("hidden");
    state.modalCallback = null;
  }

  // ---------------- Rendering ----------------

  function renderAdminAndBoost() {
    const admin = state.isAdmin;
    const boosted = Boolean(state.snapshot && state.snapshot.active);
    document.title = admin ? "GamePulse (Admin)" : "GamePulse";
    $("adminBadge").classList.toggle("hidden", !admin);
    $("relaunchAdminBtn").classList.toggle("hidden", admin);
    $("boostActivePill").classList.toggle("hidden", !boosted);
    $("restoreBtn").classList.toggle("hidden", !boosted);
    $("cardRestoreBtn").classList.toggle("hidden", !boosted);
    $("boostBtn").classList.toggle("hidden", boosted);
    $("cardBoostBtn").disabled = boosted;

    $("dashBoostState").textContent = boosted ? "Boosted" : "Ready";
    $("dashBoostState").className = `kpi-value ${boosted ? "red" : ""}`;
    if (boosted) {
      const prev = state.snapshot.previous_scheme_name || "previous plan";
      $("dashBoostNote").textContent = `Freed ${fmtBytes(state.snapshot.ram_freed_bytes || 0)} · restores ${prev}`;
    } else {
      $("dashBoostNote").textContent = "All settings reversible via snapshot";
    }
  }

  const TF_CX = 78;
  const TF_CY = 78;
  const TF_ARC_R = 71;
  const TF_ARC_LEN = 2 * Math.PI * TF_ARC_R * 0.75; // 270° open tachometer arc
  const TF_REDUCED_MOTION = Boolean(
    typeof window !== "undefined" &&
      window.matchMedia &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );

  function tfPolar(r, deg) {
    const rad = (deg * Math.PI) / 180;
    return [TF_CX + Math.cos(rad) * r, TF_CY + Math.sin(rad) * r];
  }

  function tfFmt(pt) {
    return `${pt[0].toFixed(2)},${pt[1].toFixed(2)}`;
  }

  function fanSpeedForRatio(ratio, active) {
    if (!active || ratio <= 0) return 0;
    const clamped = Math.min(1, Math.max(0, ratio));
    // Sub-Nyquist curve for 20 blades at 60 Hz (max 320°/s = 5.33°/frame < 9° pitch/2 limit).
    return 72 + Math.pow(clamped, 0.78) * 248;
  }

  function buildTurbofanSvg(idx) {
    const id = `tf${idx}`;

    // 270° tachometer ticks (0..100%, major every 25%, redline 80..100%)
    const ticks = [];
    for (let i = 0; i <= 20; i += 1) {
      const deg = 135 + (i / 20) * 270;
      const major = i % 5 === 0;
      const redline = i >= 16;
      const p1 = tfPolar(major ? 61.2 : 62.8, deg);
      const p2 = tfPolar(65.6, deg);
      const cls = `tf-tick${major ? " major" : ""}${redline ? " redline" : ""}`;
      ticks.push(`<line class="${cls}" x1="${p1[0].toFixed(1)}" y1="${p1[1].toFixed(1)}" x2="${p2[0].toFixed(1)}" y2="${p2[1].toFixed(1)}"/>`);
    }

    // 12 metallic fastener rivets around the outer intake cowl lip
    const rivets = [];
    for (let i = 0; i < 12; i += 1) {
      const p = tfPolar(55.7, i * 30 + 15);
      rivets.push(`<circle cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="0.85" fill="#0d0a0f" stroke="#9aa3b2" stroke-width="0.35" opacity="0.72"/>`);
    }

    // 26 stationary rear Outlet Guide Vanes (OGVs) behind the spinning fan for depth parallax
    const stators = [];
    for (let i = 0; i < 26; i += 1) {
      const deg = i * (360 / 26);
      const p1 = tfPolar(14.5, deg);
      const p2 = tfPolar(49.2, deg + 11);
      stators.push(`<line x1="${p1[0].toFixed(1)}" y1="${p1[1].toFixed(1)}" x2="${p2[0].toFixed(1)}" y2="${p2[1].toFixed(1)}" stroke="#24151d" stroke-width="2.1"/>`);
      stators.push(`<line x1="${p1[0].toFixed(1)}" y1="${p1[1].toFixed(1)}" x2="${p2[0].toFixed(1)}" y2="${p2[1].toFixed(1)}" stroke="#4e1d2d" stroke-width="0.55" opacity="0.55"/>`);
    }

    // 20 wide-chord swept scimitar titanium turbofan blades (clockwise advancing leading edge)
    const blades = [];
    const bladeCount = 20;
    for (let i = 0; i < bladeCount; i += 1) {
      const base = i * (360 / bladeCount);
      const rLead = tfPolar(13.6, base + 5);
      const mLead = tfPolar(31.5, base + 2);
      const tLead = tfPolar(48.7, base - 13);
      const tMid = tfPolar(49.3, base - 19.8);
      const tTrail = tfPolar(48.7, base - 26.5);
      const mTrail = tfPolar(31.5, base - 14.5);
      const rTrail = tfPolar(13.6, base - 6.5);
      const d = `M ${tfFmt(rLead)} Q ${tfFmt(mLead)} ${tfFmt(tLead)} Q ${tfFmt(tMid)} ${tfFmt(tTrail)} Q ${tfFmt(mTrail)} ${tfFmt(rTrail)} Z`;
      const leadEdge = `M ${tfFmt(rLead)} Q ${tfFmt(mLead)} ${tfFmt(tLead)}`;
      const trailEdge = `M ${tfFmt(rTrail)} Q ${tfFmt(mTrail)} ${tfFmt(tTrail)}`;
      const glintR = tfPolar(15.2, base + 3.2);
      const glintT = tfPolar(46.8, base - 14.4);
      blades.push(
        `<path d="${d}" fill="url(#${id}Blade)" stroke="#070406" stroke-width="0.55"/>` +
          `<path d="${trailEdge}" fill="none" stroke="#ff2a50" stroke-width="0.55" opacity="0.22"/>` +
          `<line x1="${glintR[0].toFixed(1)}" y1="${glintR[1].toFixed(1)}" x2="${glintT[0].toFixed(1)}" y2="${glintT[1].toFixed(1)}" stroke="#8f9aa9" stroke-width="0.65" opacity="0.3"/>` +
          `<path d="${leadEdge}" fill="none" stroke="url(#${id}Edge)" stroke-width="1.25" stroke-linecap="round"/>`
      );
    }

    // 6 retention bolts around the conical nosecone spinner base
    const spinnerBolts = [];
    for (let i = 0; i < 6; i += 1) {
      const p = tfPolar(11.9, i * 60 + 20);
      spinnerBolts.push(`<circle cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="0.7" fill="#09070a" stroke="#7d8694" stroke-width="0.35"/>`);
    }

    // Classic jet-engine Archimedean vortex spiral on the nosecone spinner
    const spiralPts = [];
    const spiralOuterPts = [];
    const steps = 46;
    for (let s = 0; s <= steps; s += 1) {
      const t = s / steps;
      const deg = t * 1.65 * 360 - 90;
      const r = 1.1 + t * 9.8;
      const p = tfFmt(tfPolar(r, deg));
      spiralPts.push(p);
      if (s >= 18) spiralOuterPts.push(p);
    }
    const spiralPath = `M ${spiralPts[0]} L ${spiralPts.slice(1).join(" L ")}`;
    const spiralOuterPath = `M ${spiralOuterPts[0]} L ${spiralOuterPts.slice(1).join(" L ")}`;

    const redlineStart = TF_ARC_LEN * 0.8;
    const redlineLen = TF_ARC_LEN * 0.2;

    // 4 stacked identical-viewBox SVG layers so only rotor/blur transform on the GPU compositor thread.
    return `<svg class="tf-layer tf-base-layer" viewBox="0 0 156 156" aria-hidden="true">
      <defs>
        <linearGradient id="${id}Arc" x1="0" y1="1" x2="1" y2="0">
          <stop offset="0%" stop-color="#a80022"/>
          <stop offset="55%" stop-color="#ff1e42"/>
          <stop offset="100%" stop-color="#ff7a90"/>
        </linearGradient>
        <radialGradient id="${id}Cavity" cx="50%" cy="50%" r="50%">
          <stop offset="0%" stop-color="#240812"/>
          <stop offset="62%" stop-color="#0d050a"/>
          <stop offset="100%" stop-color="#030103"/>
        </radialGradient>
        <radialGradient id="${id}CoreGlow" cx="50%" cy="50%" r="50%">
          <stop offset="0%" stop-color="#ff6b81" stop-opacity="0.95"/>
          <stop offset="46%" stop-color="#ff1e42" stop-opacity="0.62"/>
          <stop offset="82%" stop-color="#c80028" stop-opacity="0.28"/>
          <stop offset="100%" stop-color="#520014" stop-opacity="0"/>
        </radialGradient>
      </defs>
      <g transform="translate(${TF_CX},${TF_CY}) rotate(135)">
        <circle class="fan-arc-redline" cx="0" cy="0" r="${TF_ARC_R}" stroke-dasharray="${redlineLen.toFixed(1)} 999" stroke-dashoffset="${(-redlineStart).toFixed(1)}"/>
        <circle class="fan-arc-track" cx="0" cy="0" r="${TF_ARC_R}" stroke-dasharray="${TF_ARC_LEN.toFixed(1)} 999"/>
        <circle class="fan-arc-glow" cx="0" cy="0" r="${TF_ARC_R}" stroke-dasharray="${TF_ARC_LEN.toFixed(1)} 999" stroke-dashoffset="${TF_ARC_LEN.toFixed(1)}" opacity="0"/>
        <circle class="fan-arc-fill" cx="0" cy="0" r="${TF_ARC_R}" stroke="url(#${id}Arc)" stroke-dasharray="${TF_ARC_LEN.toFixed(1)} 999" stroke-dashoffset="${TF_ARC_LEN.toFixed(1)}" opacity="0"/>
      </g>
      <g>${ticks.join("")}</g>
      <circle cx="${TF_CX}" cy="${TF_CY}" r="59.4" fill="#070306" stroke="rgba(255,30,66,0.32)" stroke-width="0.9"/>
      <circle cx="${TF_CX}" cy="${TF_CY}" r="49.4" fill="url(#${id}Cavity)"/>
      <circle class="tf-core-glow" cx="${TF_CX}" cy="${TF_CY}" r="49.4" fill="url(#${id}CoreGlow)" style="opacity:0.06"/>
      <g>${stators.join("")}</g>
    </svg>
    <svg class="tf-layer tf-rotor-layer" viewBox="0 0 156 156" aria-hidden="true">
      <defs>
        <radialGradient id="${id}Blade" gradientUnits="userSpaceOnUse" cx="${TF_CX}" cy="${TF_CY}" r="49">
          <stop offset="26%" stop-color="#16141a"/>
          <stop offset="52%" stop-color="#323742"/>
          <stop offset="78%" stop-color="#525a69"/>
          <stop offset="94%" stop-color="#2b303a"/>
          <stop offset="100%" stop-color="#6d7686"/>
        </radialGradient>
        <radialGradient id="${id}Edge" gradientUnits="userSpaceOnUse" cx="${TF_CX}" cy="${TF_CY}" r="49">
          <stop offset="26%" stop-color="#768090"/>
          <stop offset="72%" stop-color="#d8e0ec"/>
          <stop offset="100%" stop-color="#ffffff"/>
        </radialGradient>
        <radialGradient id="${id}Spinner" cx="38%" cy="34%" r="68%">
          <stop offset="0%" stop-color="#4e5563"/>
          <stop offset="48%" stop-color="#1c1a22"/>
          <stop offset="100%" stop-color="#09060b"/>
        </radialGradient>
        <clipPath id="${id}RotorClip">
          <circle cx="${TF_CX}" cy="${TF_CY}" r="49.2"/>
        </clipPath>
      </defs>
      <g clip-path="url(#${id}RotorClip)">
        <g>${blades.join("")}</g>
        <circle cx="${TF_CX}" cy="${TF_CY}" r="14.6" fill="#1b171f" stroke="#050305" stroke-width="0.9"/>
        <circle cx="${TF_CX}" cy="${TF_CY}" r="13.5" fill="url(#${id}Spinner)" stroke="#4c5361" stroke-width="0.5"/>
        <g>${spinnerBolts.join("")}</g>
        <path d="${spiralPath}" fill="none" stroke="#fff4f6" stroke-width="1.4" stroke-linecap="round" opacity="0.92"/>
        <path d="${spiralOuterPath}" fill="none" stroke="#fff4f6" stroke-width="2.25" stroke-linecap="round" opacity="0.96"/>
        <circle cx="${TF_CX}" cy="${TF_CY}" r="2.0" fill="#2c313b" stroke="#aeb7c6" stroke-width="0.45"/>
      </g>
    </svg>
    <svg class="tf-layer tf-blur-layer" viewBox="0 0 156 156" aria-hidden="true" style="opacity:0">
      <defs>
        <radialGradient id="${id}Blur" cx="50%" cy="50%" r="50%">
          <stop offset="56%" stop-color="#ff4d6d" stop-opacity="0"/>
          <stop offset="84%" stop-color="#ff4d6d" stop-opacity="0.16"/>
          <stop offset="96%" stop-color="#ffffff" stop-opacity="0.24"/>
          <stop offset="100%" stop-color="#ff1e42" stop-opacity="0"/>
        </radialGradient>
        <clipPath id="${id}BlurClip">
          <circle cx="${TF_CX}" cy="${TF_CY}" r="49.2"/>
        </clipPath>
      </defs>
      <g clip-path="url(#${id}BlurClip)">
        <circle cx="${TF_CX}" cy="${TF_CY}" r="46.5" fill="url(#${id}Blur)"/>
        <circle cx="${TF_CX}" cy="${TF_CY}" r="45.8" fill="none" stroke="#ffffff" stroke-width="1.25" stroke-dasharray="18 22 10 26 14 30" opacity="0.32"/>
        <circle cx="${TF_CX}" cy="${TF_CY}" r="39.2" fill="none" stroke="#d8e0ec" stroke-width="1.0" stroke-dasharray="14 28 22 32" opacity="0.22"/>
        <circle cx="${TF_CX}" cy="${TF_CY}" r="31.5" fill="none" stroke="#ff5c77" stroke-width="0.9" stroke-dasharray="10 34 16 38" opacity="0.20"/>
      </g>
    </svg>
    <svg class="tf-layer tf-overlay-layer" viewBox="0 0 156 156" aria-hidden="true">
      <defs>
        <linearGradient id="${id}Cowl" x1="0.15" y1="0.05" x2="0.85" y2="0.95">
          <stop offset="0%" stop-color="#d4dce8"/>
          <stop offset="18%" stop-color="#626a78"/>
          <stop offset="44%" stop-color="#20222b"/>
          <stop offset="68%" stop-color="#131118"/>
          <stop offset="86%" stop-color="#5a606e"/>
          <stop offset="100%" stop-color="#232028"/>
        </linearGradient>
        <linearGradient id="${id}Light" x1="0.1" y1="0.05" x2="0.88" y2="0.92">
          <stop offset="0%" stop-color="#ffffff" stop-opacity="0.18"/>
          <stop offset="36%" stop-color="#ffffff" stop-opacity="0"/>
          <stop offset="68%" stop-color="#000000" stop-opacity="0.10"/>
          <stop offset="100%" stop-color="#000000" stop-opacity="0.46"/>
        </linearGradient>
      </defs>
      <circle cx="${TF_CX}" cy="${TF_CY}" r="49.3" fill="url(#${id}Light)"/>
      <circle cx="${TF_CX}" cy="${TF_CY}" r="48.8" fill="none" stroke="#000000" stroke-width="2.2" opacity="0.55"/>
      <circle cx="${TF_CX}" cy="${TF_CY}" r="55.6" fill="none" stroke="url(#${id}Cowl)" stroke-width="6.4"/>
      <circle cx="${TF_CX}" cy="${TF_CY}" r="52.4" fill="none" stroke="#080508" stroke-width="1.3"/>
      <circle cx="${TF_CX}" cy="${TF_CY}" r="50.8" fill="none" stroke="#1b1218" stroke-width="2.2"/>
      <circle class="tf-intake-ring" cx="${TF_CX}" cy="${TF_CY}" r="50.2" fill="none" stroke="#ff2a50" stroke-width="1" style="opacity:0.14"/>
      <g>${rivets.join("")}</g>
    </svg>`;
  }

  function applyFanVisuals(r) {
    const ratio = Math.min(1, Math.max(0, r.currentRatio));
    const dashOff = TF_ARC_LEN * (1 - ratio);
    const arcOp = ratio > 0.002 ? Math.min(1, ratio * 2.5 + 0.15) : 0;
    const glowOp = arcOp * 0.30;
    const coreOp = 0.06 + (ratio > 0 ? 0.16 + ratio * 0.72 : 0);
    const intakeOp = 0.14 + (ratio > 0 ? 0.22 + ratio * 0.64 : 0);
    const blurOp = Math.max(0, (ratio - 0.12) / 0.88) * 0.74;

    if (Math.abs(dashOff - r.lastDashOff) >= 0.05) {
      r.lastDashOff = dashOff;
      const offStr = dashOff.toFixed(2);
      if (r.arcFill) r.arcFill.setAttribute("stroke-dashoffset", offStr);
      if (r.arcGlow) r.arcGlow.setAttribute("stroke-dashoffset", offStr);
    }
    if (Math.abs(arcOp - r.lastArcOp) >= 0.005) {
      r.lastArcOp = arcOp;
      if (r.arcFill) r.arcFill.style.opacity = arcOp.toFixed(3);
      if (r.arcGlow) r.arcGlow.style.opacity = glowOp.toFixed(3);
    }
    if (r.coreGlow && Math.abs(coreOp - r.lastCoreOp) >= 0.004) {
      r.lastCoreOp = coreOp;
      r.coreGlow.style.opacity = coreOp.toFixed(3);
    }
    if (r.intakeRing && Math.abs(intakeOp - r.lastIntakeOp) >= 0.004) {
      r.lastIntakeOp = intakeOp;
      r.intakeRing.style.opacity = intakeOp.toFixed(3);
    }
    if (r.blurLayer && Math.abs(blurOp - r.lastBlurOp) >= 0.004) {
      r.lastBlurOp = blurOp;
      r.blurLayer.style.opacity = blurOp.toFixed(3);
    }
    if (r.rotorLayer && Math.abs(r.angleDeg - r.lastAngleDeg) >= 0.01) {
      r.lastAngleDeg = r.angleDeg;
      r.rotorLayer.style.transform = `rotate3d(0, 0, 1, ${r.angleDeg.toFixed(3)}deg)`;
    }
    if (r.blurLayer && blurOp > 0.01 && Math.abs(r.blurAngleDeg - r.lastBlurAngleDeg) >= 0.01) {
      r.lastBlurAngleDeg = r.blurAngleDeg;
      r.blurLayer.style.transform = `rotate3d(0, 0, 1, ${r.blurAngleDeg.toFixed(3)}deg)`;
    }
  }

  function tickFanAnimation(ts) {
    const anim = state.fanAnim;
    if (document.hidden || state.activeTab !== "dashboard" || TF_REDUCED_MOTION) {
      anim.rafId = null;
      anim.lastTs = 0;
      return;
    }
    const dt = anim.lastTs ? Math.min(0.05, Math.max(0.001, (ts - anim.lastTs) / 1000)) : 1 / 60;
    anim.lastTs = ts;
    const ratioEase = 1 - Math.exp(-dt * 4.2);
    const velEase = 1 - Math.exp(-dt * 3.2);
    let anyActive = false;

    for (const r of anim.rotors) {
      const targetSpeed = fanSpeedForRatio(r.targetRatio, r.targetActive);
      const ratioDiff = r.targetRatio - r.currentRatio;
      const velDiff = targetSpeed - r.currentDegPerSec;

      r.currentRatio += ratioDiff * ratioEase;
      if (Math.abs(r.targetRatio - r.currentRatio) < 0.0006) r.currentRatio = r.targetRatio;

      r.currentDegPerSec += velDiff * velEase;
      if (!r.targetActive && r.currentDegPerSec < 0.25) r.currentDegPerSec = 0;
      else if (Math.abs(targetSpeed - r.currentDegPerSec) < 0.15) r.currentDegPerSec = targetSpeed;

      if (r.currentDegPerSec > 0) {
        r.angleDeg = (r.angleDeg + r.currentDegPerSec * dt) % 360;
        r.blurAngleDeg = (r.blurAngleDeg + r.currentDegPerSec * 0.42 * dt) % 360;
        anyActive = true;
      } else if (Math.abs(r.targetRatio - r.currentRatio) >= 0.0006 || r.targetActive) {
        anyActive = true;
      }
      applyFanVisuals(r);
    }

    if (anyActive) {
      anim.rafId = requestAnimationFrame(tickFanAnimation);
    } else {
      anim.rafId = null;
      anim.lastTs = 0;
    }
  }

  function ensureFanAnimation() {
    if (TF_REDUCED_MOTION || document.hidden || state.activeTab !== "dashboard") return;
    const anim = state.fanAnim;
    if (anim.rafId !== null) return;
    if (anim.rotors.some((r) => r.targetActive || r.currentDegPerSec > 0 || Math.abs(r.targetRatio - r.currentRatio) >= 0.0006)) {
      anim.lastTs = 0;
      anim.rafId = requestAnimationFrame(tickFanAnimation);
    }
  }

  function renderFans(fansData, gpu) {
    if (!fansData) return;
    const fans = Array.isArray(fansData.fans) ? fansData.fans : [];
    const temps = fansData.temperatures || {};
    const srcLabel = fansData.source || (fansData.probing ? "Probing" : fansData.needs_admin ? "Admin Needed" : "Unavailable");
    $("fanSourcePill").textContent = srcLabel;
    $("fanSourceSub").textContent = fansData.model
      ? `Hardware: ${fansData.model} · Real-time turbofan tachometer & thermals`
      : "Real-time turbofan tachometer & thermal monitor";
    $("fanAdminBtn").classList.toggle("hidden", state.isAdmin || !fansData.needs_admin);
    $("fanStatusNote").textContent = fansData.status_note || "";

    if (temps.cpu_c != null) {
      $("tempCpuLabel").textContent = "CPU Temp";
      $("tempCpuVal").textContent = `${Math.round(temps.cpu_c)}°C`;
    } else if (temps.system_c != null) {
      $("tempCpuLabel").textContent = "System Temp";
      $("tempCpuVal").textContent = `${Math.round(temps.system_c)}°C`;
    } else {
      $("tempCpuLabel").textContent = "System Temp";
      $("tempCpuVal").textContent = "N/A";
    }
    $("tempGpuVal").textContent = temps.gpu_c != null ? `${Math.round(temps.gpu_c)}°C` : "N/A";
    $("tempPowerVal").textContent =
      gpu && gpu.power_draw_w != null ? `${gpu.power_draw_w.toFixed(1)} W` : "N/A";

    const container = $("fanGauges");
    const layoutKey = fans.map((f) => `${f.role || ""}:${f.label || ""}`).join("|");
    if (state.fanLayoutKey !== layoutKey || container.children.length !== fans.length) {
      state.fanLayoutKey = layoutKey;
      container.innerHTML = fans
        .map(
          (f, idx) => `<div class="fan-gauge-card" data-fan-idx="${idx}">
            <div class="fan-svg-wrap">${buildTurbofanSvg(idx)}</div>
            <div class="fan-readout-row">
              <strong>—</strong>
              <span>RPM</span>
            </div>
            <div class="fan-meta">
              <strong>${escHtml(f.label || "Fan")}</strong>
              <span></span>
            </div>
          </div>`
        )
        .join("");
      state.fanAnim.rotors = Array.from(container.children).map((card, idx) => {
        const initDeg = (idx * 27) % 360;
        const r = {
          card,
          rotorLayer: card.querySelector(".tf-rotor-layer"),
          blurLayer: card.querySelector(".tf-blur-layer"),
          arcFill: card.querySelector(".fan-arc-fill"),
          arcGlow: card.querySelector(".fan-arc-glow"),
          coreGlow: card.querySelector(".tf-core-glow"),
          intakeRing: card.querySelector(".tf-intake-ring"),
          valEl: card.querySelector(".fan-readout-row strong"),
          unitEl: card.querySelector(".fan-readout-row span"),
          srcEl: card.querySelector(".fan-meta span"),
          angleDeg: initDeg,
          blurAngleDeg: initDeg,
          currentRatio: 0,
          targetRatio: 0,
          currentDegPerSec: 0,
          targetActive: false,
          lastDashOff: -1,
          lastArcOp: -1,
          lastCoreOp: -1,
          lastIntakeOp: -1,
          lastBlurOp: -1,
          lastAngleDeg: -1,
          lastBlurAngleDeg: -1,
          lastGlowStr: "",
          lastValText: "",
          lastUnitText: "",
          lastSrcText: "",
        };
        applyFanVisuals(r);
        return r;
      });
    }

    fans.forEach((f, idx) => {
      const r = state.fanAnim.rotors[idx];
      if (!r) return;
      const hasRpm = f.rpm != null;
      const hasPct = f.pct != null;
      const maxRpm = Math.max(2000, Number(f.max_rpm || 6000));
      const ratio = hasRpm
        ? Math.min(1, Math.max(0, Number(f.rpm) / maxRpm))
        : hasPct
        ? Math.min(1, Math.max(0, Number(f.pct) / 100))
        : 0;
      const valText = hasRpm
        ? Number(f.rpm).toLocaleString()
        : hasPct
        ? `${Math.round(Number(f.pct))}`
        : "—";
      const unitText = hasRpm ? "RPM" : hasPct ? "% SPEED" : "RPM";
      const active = (hasRpm && Number(f.rpm) > 0) || (hasPct && Number(f.pct) > 0);
      const subSrc = f.source || (fansData.needs_admin ? "Admin req." : "No sensor");
      const glowStr = active ? Math.max(0.12, ratio).toFixed(2) : "0";

      r.card.classList.toggle("active", active);
      if (r.lastGlowStr !== glowStr) {
        r.lastGlowStr = glowStr;
        r.card.style.setProperty("--fan-glow", glowStr);
      }
      if (r.valEl && r.lastValText !== valText) {
        r.lastValText = valText;
        r.valEl.textContent = valText;
      }
      if (r.unitEl && r.lastUnitText !== unitText) {
        r.lastUnitText = unitText;
        r.unitEl.textContent = unitText;
      }
      if (r.srcEl && r.lastSrcText !== subSrc) {
        r.lastSrcText = subSrc;
        r.srcEl.textContent = subSrc;
      }

      r.targetRatio = active ? ratio : 0;
      r.targetActive = active;
      if (TF_REDUCED_MOTION) {
        r.currentRatio = r.targetRatio;
        r.currentDegPerSec = 0;
        applyFanVisuals(r);
      }
    });
    ensureFanAnimation();

    const gpuFan = fans.find((f) => f.role === "gpu");
    if (gpuFan && gpuFan.rpm != null) {
      $("gpuFanInline").textContent = `GPU Fan Speed: ${Number(gpuFan.rpm).toLocaleString()} RPM (${gpuFan.source || "sensor"})`;
    } else if (gpuFan && gpuFan.pct != null) {
      $("gpuFanInline").textContent = `GPU Fan Speed: ${Math.round(Number(gpuFan.pct))}% (${gpuFan.source || "driver"})`;
    } else if (fansData.needs_admin) {
      $("gpuFanInline").textContent = "GPU Fan Speed: Unlock Admin required for OEM BIOS RPM sensor";
    } else {
      $("gpuFanInline").textContent = "GPU Fan Speed: N/A (not exposed by driver / BIOS)";
    }
  }

  function renderRunningGame(runningGame) {
    state.runningGame = runningGame || null;
    const pill = $("playingPill");
    const banner = $("nowPlayingBanner");
    if (runningGame && runningGame.name) {
      pill.textContent = `PLAYING: ${runningGame.name}`;
      pill.classList.remove("hidden");
      banner.classList.remove("hidden");
      $("nowPlayingTitle").textContent = `Running now: ${runningGame.name}`;
      const src = runningGame.source ? String(runningGame.source).toUpperCase() : "GAME";
      const savedTxt = runningGame.saved ? "In Games Library" : "Detected automatically (not saved yet)";
      $("nowPlayingMeta").textContent = ` · ${src} · ${runningGame.exe_name} · ${savedTxt}`;
      $("nowPlayingAddBtn").classList.toggle("hidden", Boolean(runningGame.saved));
      const boosted = Boolean(state.snapshot && state.snapshot.active);
      $("nowPlayingBoostBtn").disabled = boosted;
      $("nowPlayingBoostBtn").textContent = boosted ? "Boost Active" : "Boost Now";
    } else {
      pill.classList.add("hidden");
      banner.classList.add("hidden");
    }
  }

  function renderScanSummary() {
    const count = ((state.settings && state.settings.games) || []).length;
    if (state.lastGameScanAt > 0) {
      const ts = new Date(state.lastGameScanAt * 1000).toLocaleTimeString();
      $("gamesScanSub").textContent = `Tracking ${count} game(s) · Last auto-scan: ${ts} · Steam, Epic, GOG, Xbox, Ubisoft, EA, Battle.net, Riot & DirectX`;
    } else {
      $("gamesScanSub").textContent = `Tracking ${count} game(s) · Auto-detecting installed libraries...`;
    }
  }

  function renderTelemetry(tel, watcherNote, watchedGame, runningGame) {
    if (!tel) return;
    const cpu = tel.cpu || {};
    const mem = tel.memory || {};
    const gpu = tel.gpu;
    const pwr = tel.power || {};
    const hasBat = Boolean(pwr.has_battery);

    const parts = [];
    if (state.isAdmin) parts.push("Admin active");
    if (!hasBat) parts.push("Desktop / AC");
    else if (pwr.ac_online === true) parts.push("AC Online");
    else if (pwr.ac_online === false) parts.push(`Battery ${pwr.battery_pct ?? ""}%`.trim());
    if (watchedGame) parts.push(`Playing: ${watchedGame}`);
    else if (watcherNote) parts.push(watcherNote);
    $("statusLine").textContent = parts.join(" · ") || "Lightweight Windows game optimizer";

    if (!hasBat) $("acPill").textContent = "AC";
    else $("acPill").textContent = pwr.ac_online === false ? `BAT ${pwr.battery_pct ?? ""}%`.trim() : "AC";
    $("watchBadge").textContent = state.settings && state.settings.auto_watch_games
      ? "Auto-Boost"
      : state.settings && state.settings.auto_detect_games !== false
      ? "Auto-Detect"
      : "Watch Off";

    renderFans(tel.fans, gpu);
    if (tel.network) renderNetworkSummary(tel.network);
    if (runningGame !== undefined) renderRunningGame(runningGame);

    // CPU
    const cpuPct = Number(cpu.total_pct || 0);
    $("dashCpuVal").textContent = `${cpuPct.toFixed(0)}%`;
    $("dashCpuBar").style.width = `${Math.min(100, cpuPct)}%`;
    $("cpuCoreBadge").textContent = `${cpu.logical_cores || 0} cores`;
    $("dashCpuName").textContent = cpu.name || "CPU";
    $("cpuTabTotal").textContent = `${cpuPct.toFixed(1)}%`;
    const archTag = cpu.arch ? ` · ${cpu.arch}` : "";
    $("cpuFullSpec").textContent = `${cpu.name || ""} · ${cpu.logical_cores || 0} logical cores${archTag}`;

    const cores = cpu.cores_pct || [];
    const grid = $("coresGrid");
    if (grid.children.length !== cores.length) {
      grid.innerHTML = cores
        .map(
          (_, i) =>
            `<div class="core-cell"><div class="core-bar-bg"><div class="core-bar-fill" id="coreFill${i}"></div></div><div class="core-val" id="coreVal${i}">0%</div><div class="core-lbl">C${i}</div></div>`
        )
        .join("");
    }
    cores.forEach((pct, i) => {
      const f = $(`coreFill${i}`);
      const v = $(`coreVal${i}`);
      if (f) f.style.height = `${Math.max(2, Math.min(100, pct))}%`;
      if (v) v.textContent = `${Math.round(pct)}%`;
    });

    // RAM
    const ramPct = Number(mem.load_pct || 0);
    $("dashRamVal").textContent = `${ramPct}%`;
    $("dashRamBar").style.width = `${Math.min(100, ramPct)}%`;
    $("ramAvailBadge").textContent = `${fmtBytes(mem.available_bytes)} free`;
    $("dashRamNote").textContent = `${fmtBytes(mem.used_bytes)} / ${fmtBytes(mem.total_bytes)}`;

    const totalMem = Math.max(1, Number(mem.total_bytes || 1));
    const usedW = Math.min(100, (Number(mem.used_bytes || 0) / totalMem) * 100);
    const cacheW = Math.min(100 - usedW, (Number(mem.cache_bytes || 0) / totalMem) * 100);
    $("memSegUsed").style.width = `${usedW}%`;
    $("memSegCache").style.width = `${cacheW}%`;
    $("memUsedStat").textContent = fmtBytes(mem.used_bytes);
    $("memAvailStat").textContent = fmtBytes(mem.available_bytes);
    $("memCacheStat").textContent = fmtBytes(mem.cache_bytes);
    $("memCommitStat").textContent = `${fmtBytes(mem.commit_total_bytes)} / ${fmtBytes(mem.commit_limit_bytes)}`;

    // GPU (universal: NVIDIA nvidia-smi OR AMD / Intel / Qualcomm / fallback via Windows PDH)
    let gpuPct = 0;
    if (gpu) {
      const hasUtil = gpu.util_pct != null;
      gpuPct = hasUtil ? Number(gpu.util_pct) : 0;
      $("dashGpuVal").textContent = hasUtil ? `${gpuPct.toFixed(0)}%` : "N/A";
      $("dashGpuBar").style.width = hasUtil ? `${Math.min(100, gpuPct)}%` : "0%";
      $("gpuTempBadge").textContent =
        gpu.temp_c != null ? `${Math.round(gpu.temp_c)}°C` : String(gpu.vendor || "GPU").toUpperCase();

      const shortGpu = shortGpuName(gpu.name);
      if (gpu.vram_total_mb) {
        $("dashGpuNote").textContent = `${shortGpu} · ${Math.round(gpu.vram_used_mb || 0)}/${Math.round(gpu.vram_total_mb)} MB`;
      } else if (gpu.vram_shared_mb != null && gpu.vram_shared_mb > 0) {
        $("dashGpuNote").textContent = `${shortGpu} · ${Math.round(gpu.vram_shared_mb)} MB shared`;
      } else {
        $("dashGpuNote").textContent = shortGpu;
      }

      $("gpuCardTitle").textContent = gpu.name || "GPU Telemetry";
      const allGpus = Array.isArray(gpu.all_gpus) ? gpu.all_gpus : [];
      const extraCount = Math.max(0, allGpus.length - 1);
      const src = gpu.source || "Adapter Info";
      const extraTxt = extraCount > 0 ? ` · +${extraCount} secondary adapter(s)` : "";
      const drvTxt = gpu.driver_version ? ` · Driver ${gpu.driver_version}` : "";
      $("gpuCardSub").textContent = `Source: ${src}${drvTxt}${extraTxt}`;
      $("gpuPstatePill").textContent = gpu.pstate || String(gpu.vendor || "GPU").toUpperCase();
      $("gpuUtilStat").textContent = hasUtil ? `${gpuPct.toFixed(0)}%` : "N/A";
      $("gpuTempStat").textContent = gpu.temp_c != null ? `${gpu.temp_c.toFixed(0)}°C` : "N/A";
      $("gpuPowerStat").textContent = gpu.power_draw_w != null ? `${gpu.power_draw_w.toFixed(1)} W` : "N/A";
      $("gpuClockStat").textContent =
        gpu.clock_mhz != null
          ? `${Math.round(gpu.clock_mhz)}${gpu.clock_max_mhz ? ` / ${Math.round(gpu.clock_max_mhz)}` : ""} MHz`
          : "N/A";
      $("gpuMemClockStat").textContent = gpu.mem_clock_mhz != null ? `${Math.round(gpu.mem_clock_mhz)} MHz` : "N/A";

      if (gpu.vram_total_mb) {
        $("gpuVramLabel").textContent = "VRAM Used";
        $("gpuVramStat").textContent = `${Math.round(gpu.vram_used_mb || 0)} / ${Math.round(gpu.vram_total_mb)} MB`;
        $("gpuVramBar").style.width = `${Math.min(100, ((gpu.vram_used_mb || 0) / gpu.vram_total_mb) * 100)}%`;
      } else if (gpu.vram_shared_mb != null) {
        $("gpuVramLabel").textContent = "Shared GPU Mem";
        $("gpuVramStat").textContent = `${Math.round(gpu.vram_shared_mb)} MB`;
        $("gpuVramBar").style.width = "0%";
      } else {
        $("gpuVramLabel").textContent = "VRAM Used";
        $("gpuVramStat").textContent = "N/A";
        $("gpuVramBar").style.width = "0%";
      }
      $("gpuVendorTip").textContent = gpuVendorTip(gpu.vendor);
    } else {
      $("dashGpuVal").textContent = "N/A";
      $("dashGpuBar").style.width = "0%";
      $("gpuTempBadge").textContent = "--";
      $("dashGpuNote").textContent = "No physical GPU detected";
      $("gpuCardSub").textContent = "No display adapter counters available";
      $("gpuVendorTip").textContent = gpuVendorTip("other");
    }

    // Timestamped rolling history (66s buffer so spline segments exit cleanly off the left edge)
    const sampleTs = performance.now();
    state.pulseHistory.push({ t: sampleTs, cpu: cpuPct, ram: ramPct, gpu: gpuPct });
    const cutoff = sampleTs - (PULSE_WINDOW_MS + 6000);
    while (state.pulseHistory.length > 2 && state.pulseHistory[1].t < cutoff) {
      state.pulseHistory.shift();
    }
    if (TF_REDUCED_MOTION) {
      state.pulseAnim.renderHead = sampleTs;
      drawPulseChart(sampleTs);
    } else {
      ensurePulseAnimation();
    }

    // Top memory apps (skip rebuilding DOM when unchanged)
    const apps = tel.top_apps || [];
    const topAppsKey = apps.map((a) => `${a.name_lower}:${a.count}:${a.ram_bytes}:${a.priority}`).join("|");
    if (state.topAppsKey !== topAppsKey) {
      state.topAppsKey = topAppsKey;
      $("topAppsBody").innerHTML = apps
        .map((a) => {
          const badge = a.anti_cheat
            ? `<span class="badge-ac">Anti-Cheat</span>`
            : a.protected
            ? `<span class="badge-lock">Protected</span>`
            : `<span class="badge-safe">Safe</span>`;
          const btn = a.protected || a.anti_cheat
            ? `<button class="btn btn-sm btn-ghost" disabled>Locked</button>`
            : `<button class="btn btn-sm btn-ghost trim-app-btn" data-name="${escHtml(a.name_lower)}">Trim</button>`;
          return `<tr>
            <td><strong>${escHtml(a.name)}</strong></td>
            <td>${a.count}</td>
            <td>${fmtBytes(a.ram_bytes)}</td>
            <td>${escHtml(String(a.priority || "normal").replace("_", " "))}</td>
            <td>${badge}</td>
            <td>${btn}</td>
          </tr>`;
        })
        .join("");
      document.querySelectorAll(".trim-app-btn").forEach((el) => {
        el.addEventListener("click", () => trimSingleApp(el.dataset.name));
      });
    }
  }

  const PULSE_POLL_MS = 1000;
  const PULSE_WINDOW_MS = 60000;
  const PULSE_LAG_MS = 1150;

  function buildMonotoneTangents(pts, key) {
    const n = pts.length;
    const m = new Array(n).fill(0);
    if (n < 2) return m;
    const d = new Array(n - 1);
    const h = new Array(n - 1);
    for (let i = 0; i < n - 1; i += 1) {
      const dt = Math.max(1e-3, pts[i + 1].t - pts[i].t);
      h[i] = dt;
      d[i] = (pts[i + 1][key] - pts[i][key]) / dt;
    }
    m[0] = d[0];
    m[n - 1] = d[n - 2];
    for (let i = 1; i < n - 1; i += 1) {
      if (d[i - 1] * d[i] <= 0) {
        m[i] = 0;
      } else {
        m[i] = (d[i - 1] + d[i]) * 0.5;
      }
    }
    // Fritsch-Carlson limiter: guarantees zero overshoot beyond neighboring samples
    for (let i = 0; i < n - 1; i += 1) {
      if (Math.abs(d[i]) < 1e-9) {
        m[i] = 0;
        m[i + 1] = 0;
        continue;
      }
      const a = m[i] / d[i];
      const b = m[i + 1] / d[i];
      const s = a * a + b * b;
      if (s > 9) {
        const tau = 3 / Math.sqrt(s);
        m[i] = tau * a * d[i];
        m[i + 1] = tau * b * d[i];
      }
    }
    return m;
  }

  function evalHermite(p0, p1, m0, m1, t, key) {
    const h = Math.max(1e-3, p1.t - p0.t);
    const u = Math.max(0, Math.min(1, (t - p0.t) / h));
    const u2 = u * u;
    const u3 = u2 * u;
    const y0 = p0[key];
    const y1 = p1[key];
    return (
      (2 * u3 - 3 * u2 + 1) * y0 +
      (u3 - 2 * u2 + u) * h * m0 +
      (-2 * u3 + 3 * u2) * y1 +
      (u3 - u2) * h * m1
    );
  }

  function syncPulseCanvasSize(canvas) {
    const rect = canvas.getBoundingClientRect();
    if (rect.width < 10 || rect.height < 10) return null;
    const dpr = Math.min(2.5, window.devicePixelRatio || 1);
    const w = Math.round(rect.width);
    const h = Math.round(rect.height);
    const anim = state.pulseAnim;
    if (anim.cssW !== w || anim.cssH !== h || anim.dpr !== dpr || canvas.width !== Math.round(w * dpr)) {
      anim.cssW = w;
      anim.cssH = h;
      anim.dpr = dpr;
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }
    return { w, h, dpr };
  }

  function drawPulseChart(renderNow) {
    const canvas = $("pulseChart");
    if (!canvas) return;
    const dims = syncPulseCanvasSize(canvas);
    if (!dims) return;
    const { w, h, dpr } = dims;
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const padL = 34;
    const padR = 10;
    const padT = 10;
    const padB = 22;
    const plotW = Math.max(10, w - padL - padR);
    const plotH = Math.max(10, h - padT - padB);
    const baseLineY = padT + plotH;

    // Horizontal percentage grid + vertical time grid
    ctx.font = "11px Segoe UI, system-ui, sans-serif";
    ctx.lineWidth = 1;
    ctx.textBaseline = "middle";
    ctx.textAlign = "left";
    for (let pct = 0; pct <= 100; pct += 25) {
      const y = Math.round(baseLineY - (plotH * pct) / 100) + 0.5;
      ctx.strokeStyle = pct === 0 ? "rgba(182, 148, 157, 0.24)" : "rgba(182, 148, 157, 0.12)";
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(padL + plotW, y);
      ctx.stroke();
      ctx.fillStyle = "#9d7681";
      ctx.fillText(`${pct}%`, 2, y);
    }

    ctx.textBaseline = "alphabetic";
    const timeMarks = [
      { label: "-60s", frac: 0, align: "left" },
      { label: "-45s", frac: 0.25, align: "center" },
      { label: "-30s", frac: 0.5, align: "center" },
      { label: "-15s", frac: 0.75, align: "center" },
      { label: "Live", frac: 1, align: "right" },
    ];
    for (const tm of timeMarks) {
      const x = Math.round(padL + plotW * tm.frac) + 0.5;
      ctx.strokeStyle = tm.frac === 1 ? "rgba(255, 30, 66, 0.22)" : "rgba(182, 148, 157, 0.08)";
      ctx.beginPath();
      ctx.moveTo(x, padT);
      ctx.lineTo(x, baseLineY);
      ctx.stroke();
      ctx.textAlign = tm.align;
      ctx.fillStyle = tm.frac === 1 ? "#ff6b81" : "#7f5f69";
      ctx.fillText(tm.label, x, h - 5);
    }
    ctx.textAlign = "left";

    const hist = state.pulseHistory;
    if (hist.length === 0) return;
    const head = renderNow != null ? renderNow : hist[hist.length - 1].t;
    const xOf = (t) => padL + plotW - ((head - t) / PULSE_WINDOW_MS) * plotW;
    const yOf = (val) => baseLineY - (Math.max(0, Math.min(100, val)) / 100) * plotH;
    const pulseWave = 0.5 + 0.5 * Math.sin(performance.now() * 0.0055);

    const seriesList = [
      { key: "ram", color: "#ff6b81", topAlpha: 0.16, glow: "rgba(255, 107, 129, 0.28)" },
      { key: "gpu", color: "#ff9f43", topAlpha: 0.14, glow: "rgba(255, 159, 67, 0.24)" },
      { key: "cpu", color: "#ff1e42", topAlpha: 0.28, glow: "rgba(255, 30, 66, 0.42)" },
    ];

    const dots = [];
    ctx.save();
    ctx.beginPath();
    ctx.rect(padL, padT - 4, plotW + 1, plotH + 6);
    ctx.clip();

    for (const s of seriesList) {
      if (hist.length === 1) {
        dots.push({ x: padL + plotW, y: yOf(hist[0][s.key]), color: s.color, glow: s.glow });
        continue;
      }
      const tangents = buildMonotoneTangents(hist, s.key);
      // Clip end of visible curve right at `head` so the leading edge rides continuously at plotRight
      let endIdx = hist.length - 1;
      while (endIdx > 0 && hist[endIdx - 1].t > head) endIdx -= 1;
      const headSeg = Math.max(0, Math.min(hist.length - 2, endIdx - 1));
      const headClamped = Math.max(hist[0].t, Math.min(hist[hist.length - 1].t, head));
      const headVal = evalHermite(hist[headSeg], hist[headSeg + 1], tangents[headSeg], tangents[headSeg + 1], headClamped, s.key);
      const headX = xOf(headClamped);
      const headY = yOf(headVal);

      // Build smooth path through monotone cubic Bezier segments
      const firstX = xOf(hist[0].t);
      const firstY = yOf(hist[0][s.key]);
      ctx.beginPath();
      ctx.moveTo(firstX, firstY);
      for (let i = 0; i <= headSeg; i += 1) {
        const p0 = hist[i];
        const p1 = hist[i + 1];
        const segDt = Math.max(1e-3, p1.t - p0.t);
        if (i === headSeg && headClamped < p1.t) {
          // Exact de Casteljau split of cubic Hermite segment at u = (headClamped - p0.t) / segDt
          const u = Math.max(0, Math.min(1, (headClamped - p0.t) / segDt));
          const x0 = xOf(p0.t);
          const y0 = yOf(p0[s.key]);
          const x3 = xOf(p1.t);
          const y3 = yOf(p1[s.key]);
          const scaleY = -plotH / 100;
          const dx = ((segDt / PULSE_WINDOW_MS) * plotW) / 3;
          const x1 = x0 + dx;
          const y1 = y0 + (tangents[i] * segDt / 3) * scaleY;
          const x2 = x3 - dx;
          const y2 = y3 - (tangents[i + 1] * segDt / 3) * scaleY;
          const qx0 = x0 + (x1 - x0) * u;
          const qy0 = y0 + (y1 - y0) * u;
          const qx1 = x1 + (x2 - x1) * u;
          const qy1 = y1 + (y2 - y1) * u;
          const rx0 = qx0 + (qx1 - qx0) * u;
          const ry0 = qy0 + (qy1 - qy0) * u;
          ctx.bezierCurveTo(qx0, qy0, rx0, ry0, headX, headY);
        } else {
          const x0 = xOf(p0.t);
          const y0 = yOf(p0[s.key]);
          const x3 = xOf(p1.t);
          const y3 = yOf(p1[s.key]);
          const scaleY = -plotH / 100;
          const dx = ((segDt / PULSE_WINDOW_MS) * plotW) / 3;
          const y1 = y0 + (tangents[i] * segDt / 3) * scaleY;
          const y2 = y3 - (tangents[i + 1] * segDt / 3) * scaleY;
          ctx.bezierCurveTo(x0 + dx, y1, x3 - dx, y2, x3, y3);
        }
      }

      // Soft translucent glow halo under line (faster & crisper than canvas shadowBlur)
      ctx.lineJoin = "round";
      ctx.lineCap = "round";
      ctx.strokeStyle = s.glow;
      ctx.lineWidth = 5;
      ctx.stroke();

      // Main crisp curve stroke
      ctx.strokeStyle = s.color;
      ctx.lineWidth = 2.1;
      ctx.stroke();

      // Vertical gradient fill beneath the smooth curve
      const grad = ctx.createLinearGradient(0, padT, 0, baseLineY);
      const hex = s.color;
      const r = parseInt(hex.slice(1, 3), 16);
      const g = parseInt(hex.slice(3, 5), 16);
      const b = parseInt(hex.slice(5, 7), 16);
      grad.addColorStop(0, `rgba(${r}, ${g}, ${b}, ${s.topAlpha})`);
      grad.addColorStop(1, `rgba(${r}, ${g}, ${b}, 0)`);
      ctx.lineTo(headX, baseLineY);
      ctx.lineTo(firstX, baseLineY);
      ctx.closePath();
      ctx.fillStyle = grad;
      ctx.fill();

      dots.push({ x: headX, y: headY, color: s.color, glow: s.glow });
    }

    ctx.restore();

    // Draw pulsing live-edge dots unclipped at the right margin
    for (const d of dots) {
      ctx.beginPath();
      ctx.arc(d.x, d.y, 4.2 + pulseWave * 2.8, 0, Math.PI * 2);
      ctx.fillStyle = d.glow;
      ctx.fill();

      ctx.beginPath();
      ctx.arc(d.x, d.y, 3.0, 0, Math.PI * 2);
      ctx.fillStyle = d.color;
      ctx.fill();
    }
  }

  function tickPulseAnimation(ts) {
    const anim = state.pulseAnim;
    if (document.hidden || state.activeTab !== "dashboard" || TF_REDUCED_MOTION) {
      anim.rafId = null;
      anim.lastTs = 0;
      return;
    }
    const hist = state.pulseHistory;
    if (hist.length > 0) {
      const dt = anim.lastTs ? Math.min(0.05, Math.max(0, (ts - anim.lastTs) / 1000)) : 0;
      anim.lastTs = ts;
      const targetHead = hist[hist.length - 1].t;
      if (hist.length === 1) {
        anim.renderHead = targetHead;
        anim.initialized = false;
      } else if (!anim.initialized || targetHead - anim.renderHead > 4500 || anim.renderHead > targetHead + 50) {
        // Initialize just behind latest sample so the dot starts gliding smoothly on frame 1
        anim.renderHead = Math.max(hist[0].t, targetHead - Math.min(PULSE_LAG_MS, targetHead - hist[0].t));
        anim.initialized = true;
      } else {
        // Constant-velocity phase-locked scroll tracking PULSE_LAG_MS behind latest sample
        const desired = Math.max(hist[0].t, targetHead - PULSE_LAG_MS);
        const err = desired - anim.renderHead;
        const speed = Math.max(0.55, Math.min(1.85, 1.0 + err / 2400));
        anim.renderHead = Math.min(targetHead, anim.renderHead + speed * dt * 1000);
      }
      drawPulseChart(anim.renderHead);
    }
    anim.rafId = requestAnimationFrame(tickPulseAnimation);
  }

  function ensurePulseAnimation() {
    if (TF_REDUCED_MOTION || document.hidden || state.activeTab !== "dashboard") return;
    if (state.pulseAnim.rafId !== null) return;
    state.pulseAnim.lastTs = 0;
    state.pulseAnim.rafId = requestAnimationFrame(tickPulseAnimation);
  }

  function bindPulseResizeObserver() {
    const canvas = $("pulseChart");
    if (!canvas || state.pulseAnim.resizeObs) return;
    if (typeof ResizeObserver === "function") {
      state.pulseAnim.resizeObs = new ResizeObserver(() => {
        if (state.activeTab === "dashboard") drawPulseChart(state.pulseAnim.initialized ? state.pulseAnim.renderHead : undefined);
      });
      state.pulseAnim.resizeObs.observe(canvas);
    } else {
      window.addEventListener("resize", () => {
        if (state.activeTab === "dashboard") drawPulseChart(state.pulseAnim.initialized ? state.pulseAnim.renderHead : undefined);
      });
    }
  }

  function renderPower(power) {
    if (!power) return;
    state.power = power;
    const active = power.active_scheme;
    $("activeSchemeChip").textContent = `Power: ${active ? active.name : "Unknown"}`;

    if (power.warnings && power.warnings.length) {
      $("powerWarnText").textContent = power.warnings[0];
      $("powerWarnBanner").classList.remove("hidden");
    } else {
      $("powerWarnBanner").classList.add("hidden");
    }

    $("schemeSelect").innerHTML = (power.schemes || [])
      .map((s) => `<option value="${escHtml(s.guid)}" ${s.active ? "selected" : ""}>${escHtml(s.name)}</option>`)
      .join("");

    $("presetGrid").innerHTML = (power.presets || [])
      .map(
        (p) =>
          `<button class="preset-btn" data-preset="${escHtml(p.id)}"><strong>${escHtml(p.label)}</strong><span>${escHtml(p.description)}</span></button>`
      )
      .join("");
    document.querySelectorAll(".preset-btn").forEach((btn) => {
      btn.addEventListener("click", () => applyPreset(btn.dataset.preset));
    });

    const list = $("cpuControlsList");
    const supported = (power.settings || []).filter((s) => s.supported);
    if (!supported.length) {
      list.innerHTML = `<div class="muted">This PC's active power scheme does not expose adjustable processor settings (common on locked Modern Standby or VM environments).</div>`;
      return;
    }

    list.innerHTML = supported
      .map((s) => {
        if (s.alias === "PERFBOOSTMODE") {
          const optsAc = (s.choices || [])
            .map((c) => `<option value="${c.value}" ${c.value === s.ac ? "selected" : ""}>${escHtml(c.label)}</option>`)
            .join("");
          const optsDc = (s.choices || [])
            .map((c) => `<option value="${c.value}" ${c.value === s.dc ? "selected" : ""}>${escHtml(c.label)}</option>`)
            .join("");
          return `<div class="ctrl-row" data-alias="${escHtml(s.alias)}">
            <div class="ctrl-top"><strong>${escHtml(s.label)}</strong><span class="muted">${escHtml(s.alias)}</span></div>
            <div class="ctrl-desc">${escHtml(s.desc)}</div>
            <div class="ctrl-inputs">
              <label class="ctrl-slider">AC <select id="ac_${escHtml(s.alias)}">${optsAc}</select></label>
              <label class="ctrl-slider">DC <select id="dc_${escHtml(s.alias)}">${optsDc}</select></label>
              <button class="btn btn-sm btn-ghost apply-cpu-btn" data-alias="${escHtml(s.alias)}">Apply</button>
            </div>
          </div>`;
        }
        return `<div class="ctrl-row" data-alias="${escHtml(s.alias)}">
          <div class="ctrl-top"><strong>${escHtml(s.label)}</strong><span class="muted">${escHtml(s.alias)}</span></div>
          <div class="ctrl-desc">${escHtml(s.desc)}</div>
          <div class="ctrl-inputs">
            <label class="ctrl-slider">AC <input type="range" id="ac_${escHtml(s.alias)}" min="${s.min}" max="${s.max}" value="${s.ac ?? 0}" /><span class="ctrl-val" id="acv_${escHtml(s.alias)}">${s.ac ?? 0}%</span></label>
            <label class="ctrl-slider">DC <input type="range" id="dc_${escHtml(s.alias)}" min="${s.min}" max="${s.max}" value="${s.dc ?? 0}" /><span class="ctrl-val" id="dcv_${escHtml(s.alias)}">${s.dc ?? 0}%</span></label>
            <button class="btn btn-sm btn-ghost apply-cpu-btn" data-alias="${escHtml(s.alias)}">Apply</button>
          </div>
        </div>`;
      })
      .join("");

    list.querySelectorAll('input[type="range"]').forEach((rng) => {
      rng.addEventListener("input", () => {
        const lblId = rng.id.startsWith("ac_") ? rng.id.replace("ac_", "acv_") : rng.id.replace("dc_", "dcv_");
        const lbl = $(lblId);
        if (lbl) lbl.textContent = `${rng.value}%`;
      });
    });
    list.querySelectorAll(".apply-cpu-btn").forEach((btn) => {
      btn.addEventListener("click", () => applyCpuSetting(btn.dataset.alias));
    });
  }

  function renderGpu(flags, shaders) {
    if (flags) {
      state.flags = flags;
      $("flagGameMode").checked = Boolean(flags.game_mode);
      $("flagWindowed").checked = Boolean(flags.windowed_optimizations);
      if (flags.hags === null || flags.hags === undefined) {
        $("flagHags").checked = false;
        $("flagHags").disabled = !state.isAdmin;
        $("hagsDesc").innerHTML = `Managed by Windows/driver default on this PC. <em class="tag-admin">Admin + Restart</em>`;
      } else {
        $("flagHags").checked = Boolean(flags.hags);
        $("flagHags").disabled = !state.isAdmin;
        $("hagsDesc").innerHTML = `Reduces scheduling latency on supported GPUs (needed for frame gen). <em class="tag-admin">Admin + Restart</em>`;
      }
    }
    if (shaders) {
      state.shaders = shaders;
      const items = (shaders.items || []).filter((item) => item.exists);
      $("shaderCardSub").textContent = `Total found: ${fmtBytes(shaders.total_bytes || 0)} across ${items.length} cache location(s) — clear only if corrupted or low on space`;
      $("shaderList").innerHTML = items.length
        ? items
            .map(
              (item) => `<div class="shader-card">
                <label class="shader-info">
                  <input type="checkbox" class="shader-chk" data-id="${escHtml(item.id)}" ${item.total_bytes > 0 ? "" : "disabled"} />
                  <div>
                    <strong>${escHtml(item.name)}</strong>
                    <small>${escHtml(item.description)} (${item.file_count} files)</small>
                  </div>
                </label>
                <span class="shader-size">${fmtBytes(item.total_bytes)}</span>
              </div>`
            )
            .join("")
        : `<div class="muted">No NVIDIA, AMD, Intel, or DirectX shader caches found on this PC yet.</div>`;
    }
  }

  function renderSettings(settings) {
    if (!settings) return;
    state.settings = settings;
    $("optBoostRam").checked = Boolean(settings.boost_trim_ram);
    $("optBoostStandby").checked = Boolean(settings.boost_purge_standby);
    $("optBoostPower").checked = Boolean(settings.boost_switch_power);
    $("optBoostLower").checked = Boolean(settings.boost_lower_priority);
    $("optBoostClose").checked = Boolean(settings.boost_close_apps);
    $("optBoostNetwork").checked = Boolean(settings.boost_optimize_network);
    $("optBoostNetworkNetTab").checked = Boolean(settings.boost_optimize_network);
    $("optAutoWatch").checked = Boolean(settings.auto_watch_games);
    $("optAutoDetectGames").checked = settings.auto_detect_games !== false;
    $("optAutoWatchGamesTab").checked = Boolean(settings.auto_watch_games);
    $("optBoostPreset").value = settings.boost_power_preset || "gaming";
    $("optGamePrio").value = settings.boost_game_priority || "above_normal";
    $("optRamAutoTrim").checked = Boolean(settings.ram_auto_trim_enabled);
    $("optRamThreshold").value = settings.ram_auto_trim_threshold_pct || 85;
    $("optRamMidGame").checked = Boolean(settings.ram_trim_during_game);

    const games = settings.games || [];
    const hpLabel = highPerfGpuLabel();
    if (!games.length) {
      $("savedGamesBody").innerHTML = `<tr><td colspan="4" class="muted">No games detected yet. Click <strong>Rescan Now</strong> or <strong>Browse .exe</strong>.</td></tr>`;
    } else {
      $("savedGamesBody").innerHTML = games
        .map((g, idx) => {
          const pref = g.gpu_pref == null ? 0 : g.gpu_pref;
          const srcTag = g.source ? `<span class="store-tag">${escHtml(String(g.source).toUpperCase())}</span>` : "";
          return `<tr>
            <td><strong>${escHtml(g.name)}</strong>${srcTag}<br/><small class="muted">${escHtml(g.exe_name)}</small></td>
            <td>
              <select class="game-pref-sel" data-idx="${idx}">
                <option value="0" ${pref === 0 ? "selected" : ""}>Windows Auto</option>
                <option value="1" ${pref === 1 ? "selected" : ""}>iGPU (Power Saving)</option>
                <option value="2" ${pref === 2 ? "selected" : ""}>${escHtml(hpLabel)}</option>
              </select>
            </td>
            <td><input type="checkbox" class="game-auto-chk" data-idx="${idx}" ${g.auto_boost !== false ? "checked" : ""} /></td>
            <td>
              <button class="btn btn-sm btn-primary game-launch-btn" data-idx="${idx}">Boost &amp; Play</button>
              <button class="btn btn-sm btn-ghost game-del-btn" data-idx="${idx}">Remove</button>
            </td>
          </tr>`;
        })
        .join("");

      document.querySelectorAll(".game-pref-sel").forEach((sel) => {
        sel.addEventListener("change", () => setGamePref(Number(sel.dataset.idx), Number(sel.value)));
      });
      document.querySelectorAll(".game-auto-chk").forEach((chk) => {
        chk.addEventListener("change", () => toggleGameAuto(Number(chk.dataset.idx), chk.checked));
      });
      document.querySelectorAll(".game-launch-btn").forEach((btn) => {
        btn.addEventListener("click", () => launchGame(Number(btn.dataset.idx)));
      });
      document.querySelectorAll(".game-del-btn").forEach((btn) => {
        btn.addEventListener("click", () => removeGame(Number(btn.dataset.idx)));
      });
    }

    const apps = settings.close_app_list || [];
    $("closeAppChips").innerHTML = apps
      .map(
        (name, idx) =>
          `<span class="chip">${escHtml(name)} <button data-idx="${idx}" class="rm-app-chip" title="Remove">×</button></span>`
      )
      .join("");
    document.querySelectorAll(".rm-app-chip").forEach((btn) => {
      btn.addEventListener("click", () => removeCloseApp(Number(btn.dataset.idx)));
    });
    renderScanSummary();
  }

  function renderHistory(history) {
    if (!history) return;
    $("historySummarySub").textContent =
      `Boosts: ${history.total_boosts || 0} · RAM freed: ${fmtBytes(history.total_ram_freed_bytes || 0)} · Shaders cleared: ${fmtBytes(history.total_shader_freed_bytes || 0)}`;
    const entries = history.entries || [];
    if (!entries.length) {
      $("historyList").innerHTML = `<div class="muted">No optimization runs recorded yet.</div>`;
      return;
    }
    $("historyList").innerHTML = entries
      .slice(0, 20)
      .map((e) => {
        const dt = new Date(e.timestamp).toLocaleString();
        let detail = "";
        if (e.kind === "ram_clean") detail = `RAM freed ${fmtBytes(e.ram_freed_bytes || 0)} (${e.reason || "manual"})`;
        else if (e.kind === "boost") detail = `Boost (${e.trigger || "manual"}) · freed ${fmtBytes(e.ram_freed_bytes || 0)}`;
        else if (e.kind === "restore") detail = `Restore (${e.reason || "manual"})`;
        else if (e.kind === "shader_clean") detail = `Cleared ${fmtBytes(e.shader_freed_bytes || 0)} shaders`;
        else if (e.kind === "network_dns_flush") detail = "Flushed Windows DNS cache";
        else if (e.kind === "network_dns_change") detail = `Changed DNS → ${e.preset || "preset"} (${e.adapter || "adapter"})`;
        else if (e.kind === "network_profile_apply") detail = "Applied gaming network profile";
        else if (e.kind === "network_restore") detail = `Restored network settings (${e.actions || 0} item(s))`;
        else detail = e.kind || "event";
        return `<div class="hist-row"><div><strong>${escHtml(detail)}</strong><br/><small>${escHtml(dt)}</small></div></div>`;
      })
      .join("");
  }

  // ---------------- Actions ----------------

  async function savePartialSettings(patch) {
    const { ok, data } = await api("/api/settings", { method: "POST", body: JSON.stringify(patch) });
    if (ok && data.settings) renderSettings(data.settings);
  }

  async function runRamClean(opts) {
    const { ok, data } = await api("/api/ram/optimize", { method: "POST", body: JSON.stringify(opts) });
    if (!ok) {
      showToast("RAM Clean failed", data.error || "Error", true);
      return;
    }
    const r = data.result;
    const msg = `Available RAM: ${fmtBytes(r.before_available_bytes)} → ${fmtBytes(r.after_available_bytes)} (freed ${fmtBytes(r.ram_freed_bytes)}).` +
      (r.warnings && r.warnings.length ? ` Note: ${r.warnings.join(" ")}` : "");
    showToast("RAM Optimized", msg);
    renderTelemetry(data.telemetry);
    renderHistory(data.history);
  }

  async function trimSingleApp(name) {
    const { ok, data } = await api("/api/ram/trim-app", { method: "POST", body: JSON.stringify({ name }) });
    if (ok && data.ok) showToast("Trimmed", `Trimmed ${data.trimmed} process(es) of ${name}.`);
    else showToast("Skipped", data.blocked ? `${name} is protected.` : `Could not trim ${name}.`, true);
    if (data.telemetry) renderTelemetry(data.telemetry);
  }

  async function doBoost() {
    const { ok, data } = await api("/api/boost", { method: "POST", body: JSON.stringify({}) });
    if (!ok) {
      showToast("Boost skipped", data.error || "Already boosted", true);
      return;
    }
    state.snapshot = data.snapshot;
    renderAdminAndBoost();
    renderPower(data.power);
    renderTelemetry(data.telemetry);
    renderHistory(data.history);
    const msg = (data.actions || []).join(" · ") + (data.warnings && data.warnings.length ? ` | Note: ${data.warnings.join(" ")}` : "");
    showToast("Game Boost Active", msg);
  }

  async function doRestore() {
    const { ok, data } = await api("/api/restore", { method: "POST", body: JSON.stringify({}) });
    if (!ok) {
      showToast("Restore skipped", data.error || "Nothing to restore", true);
      return;
    }
    state.snapshot = null;
    renderAdminAndBoost();
    renderPower(data.power);
    renderTelemetry(data.telemetry);
    renderHistory(data.history);
    showToast("Restored", (data.actions || []).join(" · ") || "Snapshot restored.");
  }

  async function applyPreset(preset) {
    const { ok, data } = await api("/api/power/preset", { method: "POST", body: JSON.stringify({ preset }) });
    if (!ok) {
      showToast("Power preset failed", data.error || "Error", true);
      return;
    }
    renderPower(data.state);
    showToast("Power Plan Updated", data.message || preset);
  }

  async function applyCpuSetting(alias) {
    const acEl = $(`ac_${alias}`);
    const dcEl = $(`dc_${alias}`);
    const payload = { alias };
    if (acEl) payload.ac = Number(acEl.value);
    if (dcEl) payload.dc = Number(dcEl.value);
    const { ok, data } = await api("/api/power/setting", { method: "POST", body: JSON.stringify(payload) });
    if (ok) {
      renderPower(data.power);
      showToast("Applied", data.message);
    } else {
      showToast("Could not apply setting", data.message || "Error", true);
    }
  }

  async function toggleFlag(flag, enabled, el) {
    const { ok, data } = await api("/api/gpu/flag", { method: "POST", body: JSON.stringify({ flag, enabled }) });
    if (ok) {
      renderGpu(data.gaming_flags, null);
      showToast("Updated", data.message);
    } else {
      el.checked = !enabled;
      showToast("Could not change flag", data.message || "Error", true);
    }
  }

  function fmtBitsPerSec(bps) {
    const n = Number(bps) || 0;
    if (n <= 0) return "0 Kbps";
    if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)} Mbps`;
    return `${Math.round(n / 1000)} Kbps`;
  }

  function renderNetworkSummary(summary) {
    if (!summary) return;
    if (state.network) state.network.summary = summary;

    const pill = $("pingPill");
    if (summary.current_ms != null) {
      pill.textContent = `Ping ${Math.round(summary.current_ms)} ms`;
      pill.classList.toggle("warn", summary.current_ms > 90 || summary.loss_pct > 0);
      pill.classList.remove("hidden");
    } else if (summary.loss_pct > 0 && summary.count > 0) {
      pill.textContent = `Ping LOST (${summary.loss_pct}%)`;
      pill.classList.add("warn");
      pill.classList.remove("hidden");
    }

    $("netPingVal").textContent = summary.current_ms != null ? `${Math.round(summary.current_ms)} ms` : "—";
    $("netPingBadge").textContent = summary.host || "1.1.1.1";
    $("netPingNote").textContent =
      summary.avg_ms != null
        ? `Avg ${summary.avg_ms} ms · Min ${summary.min_ms} · Max ${summary.max_ms}`
        : "Waiting for ICMP reply...";

    const j = summary.jitter_ms;
    $("netJitterVal").textContent = j != null ? `${j.toFixed(1)} ms` : "—";
    $("netJitterBadge").textContent =
      j == null ? "—" : j <= 5 ? "Rock Solid" : j <= 15 ? "Good" : "Unstable";
    $("netLossVal").textContent = `${Number(summary.loss_pct || 0).toFixed(summary.loss_pct % 1 === 0 ? 0 : 1)}%`;
    $("netLossBadge").textContent = `${summary.count || 0} probes`;

    $("netTrafficVal").textContent = `↓ ${fmtBitsPerSec(summary.down_bps)}`;
    $("netTrafficNote").textContent = `↑ ${fmtBitsPerSec(summary.up_bps)} upload`;
    $("netLinkBadge").textContent = summary.rx_link_mbps != null ? `${summary.rx_link_mbps} Mbps link` : "No link";

    if (state.activeTab === "network") {
      drawPingChart(summary.ping_history || []);
    }
  }

  function renderNetworkFull(netData) {
    if (!netData) return;
    state.network = netData;
    const ad = netData.adapter;
    const sum = netData.summary || {};
    renderNetworkSummary(sum);

    if (ad) {
      const kindTag = String(ad.kind || "net").toUpperCase();
      $("netAdapterTitle").textContent = `${ad.description} (${kindTag})`;
      const errs = (ad.in_errors || 0) + (ad.out_errors || 0);
      const mtuTxt = ad.mtu ? ` · MTU ${ad.mtu}` : "";
      $("netAdapterSub").textContent = `${ad.alias} · Link ${ad.rx_link_mbps ?? "?"}↓ / ${ad.tx_link_mbps ?? "?"}↑ Mbps${mtuTxt} · Errors/discards: ${errs}`;
      if (ad.kind === "wifi") {
        $("netAdapterTip").textContent =
          "Tip: Connected over Wi-Fi. Switching to Ethernet (or 5/6 GHz Wi-Fi closer to the router) usually cuts ping jitter more than any software tweak.";
      } else if (ad.kind === "ethernet") {
        $("netAdapterTip").textContent =
          "Tip: Wired Ethernet detected — lowest baseline jitter. Red vertical ticks on the chart mark dropped packets.";
      } else {
        $("netAdapterTip").textContent = "Real-time Win32 ICMP latency probe. Red vertical ticks mark dropped packets.";
      }
    } else {
      $("netAdapterTitle").textContent = "No Active Network Adapter";
      $("netAdapterSub").textContent = "Connect Ethernet or Wi-Fi to inspect latency and DNS settings.";
    }

    // Sync target host dropdown without clobbering while user types custom host
    const curHost = sum.host || "1.1.1.1";
    const presetValues = new Set(["1.1.1.1", "8.8.8.8", "9.9.9.9"]);
    if (document.activeElement !== $("netPingHostInput") && document.activeElement !== $("netPingHostSel")) {
      if (presetValues.has(curHost)) {
        $("netPingHostSel").value = curHost;
        $("netPingHostInput").classList.add("hidden");
      } else {
        $("netPingHostSel").value = "custom";
        $("netPingHostInput").value = curHost;
        $("netPingHostInput").classList.remove("hidden");
      }
    }

    // Restore button visibility / enabled state
    $("netRestoreBtn").disabled = !netData.has_snapshot || !state.isAdmin;
    $("netApplyProfileBtn").disabled = !state.isAdmin;

    // Safe reversible tweaks list
    const tweaks = netData.tweaks || [];
    $("netTweaksList").innerHTML = tweaks
      .map((t) => {
        const curBadge = t.current_value ? `<span class="net-tweak-meta">${escHtml(t.current_value)}</span>` : "";
        return `<div class="flag-row">
          <div>
            <strong>${escHtml(t.label)}${curBadge}</strong>
            <p>${escHtml(t.description)} <em class="tag-admin">Admin</em></p>
          </div>
          <label class="switch">
            <input type="checkbox" class="net-tweak-chk" data-key="${escHtml(t.key)}" ${t.enabled ? "checked" : ""} ${state.isAdmin ? "" : "disabled"} />
            <span></span>
          </label>
        </div>`;
      })
      .join("");
    document.querySelectorAll(".net-tweak-chk").forEach((chk) => {
      chk.addEventListener("change", () => toggleNetworkTweak(chk.dataset.key, chk.checked, chk));
    });

    // DNS presets + benchmark overlay
    const dns = netData.dns || {};
    const activeServers = (dns.active_servers || []).join(", ") || "Automatic / DHCP";
    const modeLabel = dns.preset === "auto" ? "DHCP / Auto" : String(dns.preset || "custom").toUpperCase();
    $("netDnsCurrentSub").textContent = `Active DNS (${modeLabel}): ${activeServers}`;

    const benchMap = new Map();
    (state.dnsBench || []).forEach((b) => benchMap.set(b.preset_id, b));
    const presets = dns.presets || [];
    $("netDnsPresetList").innerHTML = presets
      .map((p) => {
        const isActive = dns.preset === p.id;
        const b = benchMap.get(p.id);
        const fastBadge = b && b.fastest ? `<span class="badge-fastest">Fastest</span>` : "";
        const rttTxt = b
          ? b.avg_ms != null
            ? `${b.avg_ms} ms`
            : "Timeout"
          : "";
        const serversTxt = p.servers && p.servers.length ? p.servers.join(" / ") : (dns.dhcp_servers || []).join(" / ") || "Router / ISP automatic";
        return `<div class="dns-row ${isActive ? "active" : ""}">
          <div class="dns-row-info">
            <strong>${escHtml(p.label)} ${fastBadge}</strong>
            <small>${escHtml(serversTxt)} · ${escHtml(p.description)}</small>
          </div>
          <div class="dns-row-right">
            ${rttTxt ? `<span class="dns-rtt">${escHtml(rttTxt)}</span>` : ""}
            <button class="btn btn-sm ${isActive ? "btn-ghost" : "btn-primary"} net-dns-apply-btn" data-preset="${escHtml(p.id)}" ${isActive || !state.isAdmin ? "disabled" : ""}>${isActive ? "Active" : "Apply"}</button>
          </div>
        </div>`;
      })
      .join("");
    document.querySelectorAll(".net-dns-apply-btn").forEach((btn) => {
      btn.addEventListener("click", () => applyDns(btn.dataset.preset));
    });
  }

  function drawPingChart(samples) {
    const canvas = $("pingChart");
    if (!canvas) return;
    const rect = canvas.getBoundingClientRect();
    if (rect.width < 10 || rect.height < 10) return;
    const dpr = Math.min(2.5, window.devicePixelRatio || 1);
    const w = Math.round(rect.width);
    const h = Math.round(rect.height);
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const padL = 42;
    const padR = 12;
    const padT = 12;
    const padB = 20;
    const plotW = Math.max(10, w - padL - padR);
    const plotH = Math.max(10, h - padT - padB);
    const baseY = padT + plotH;

    const okRtts = samples.filter((s) => s.ok && s.rtt_ms != null).map((s) => Number(s.rtt_ms));
    const rawMax = okRtts.length ? Math.max(...okRtts) : 50;
    const maxY = Math.max(20, Math.ceil((rawMax * 1.25) / 10) * 10);

    ctx.font = "11px Segoe UI, system-ui, sans-serif";
    ctx.textBaseline = "middle";
    ctx.textAlign = "left";
    ctx.lineWidth = 1;
    for (let i = 0; i <= 4; i += 1) {
      const val = Math.round((maxY * i) / 4);
      const y = Math.round(baseY - (plotH * i) / 4) + 0.5;
      ctx.strokeStyle = i === 0 ? "rgba(182, 148, 157, 0.24)" : "rgba(182, 148, 157, 0.11)";
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(padL + plotW, y);
      ctx.stroke();
      ctx.fillStyle = "#9d7681";
      ctx.fillText(`${val}ms`, 2, y);
    }

    if (!samples.length) {
      ctx.textAlign = "center";
      ctx.fillStyle = "#7f5f69";
      ctx.fillText("Collecting live latency probes...", padL + plotW / 2, padT + plotH / 2);
      return;
    }

    const totalSlots = Math.max(1, 39);
    const startOffset = Math.max(0, 40 - samples.length);
    const pts = [];
    for (let i = 0; i < samples.length; i += 1) {
      const s = samples[i];
      const x = padL + ((startOffset + i) / totalSlots) * plotW;
      if (!s.ok || s.rtt_ms == null) {
        ctx.strokeStyle = "rgba(255, 30, 66, 0.65)";
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.moveTo(x, padT);
        ctx.lineTo(x, baseY);
        ctx.stroke();
        continue;
      }
      pts.push({ t: i, v: Math.min(maxY, Math.max(0, Number(s.rtt_ms))), x });
    }

    if (pts.length === 1) {
      const y = baseY - (pts[0].v / maxY) * plotH;
      ctx.beginPath();
      ctx.arc(pts[0].x, y, 3.2, 0, Math.PI * 2);
      ctx.fillStyle = "#ff1e42";
      ctx.fill();
      return;
    }

    if (pts.length >= 2) {
      const tangents = buildMonotoneTangents(pts, "v");
      const yOf = (v) => baseY - (v / maxY) * plotH;
      ctx.beginPath();
      ctx.moveTo(pts[0].x, yOf(pts[0].v));
      for (let i = 0; i < pts.length - 1; i += 1) {
        const p0 = pts[i];
        const p1 = pts[i + 1];
        const segDt = Math.max(1e-3, p1.t - p0.t);
        const dx = (p1.x - p0.x) / 3;
        const scaleY = -plotH / maxY;
        ctx.bezierCurveTo(
          p0.x + dx,
          yOf(p0.v) + ((tangents[i] * segDt) / 3) * scaleY,
          p1.x - dx,
          yOf(p1.v) - ((tangents[i + 1] * segDt) / 3) * scaleY,
          p1.x,
          yOf(p1.v)
        );
      }
      ctx.lineJoin = "round";
      ctx.lineCap = "round";
      ctx.strokeStyle = "rgba(255, 30, 66, 0.36)";
      ctx.lineWidth = 4.6;
      ctx.stroke();
      ctx.strokeStyle = "#ff1e42";
      ctx.lineWidth = 2.1;
      ctx.stroke();

      const last = pts[pts.length - 1];
      const grad = ctx.createLinearGradient(0, padT, 0, baseY);
      grad.addColorStop(0, "rgba(255, 30, 66, 0.24)");
      grad.addColorStop(1, "rgba(255, 30, 66, 0)");
      ctx.lineTo(last.x, baseY);
      ctx.lineTo(pts[0].x, baseY);
      ctx.closePath();
      ctx.fillStyle = grad;
      ctx.fill();

      ctx.beginPath();
      ctx.arc(last.x, yOf(last.v), 3.2, 0, Math.PI * 2);
      ctx.fillStyle = "#ff4d6d";
      ctx.fill();
    }
  }

  async function toggleNetworkTweak(key, enabled, el) {
    const { ok, data } = await api("/api/network/tweak", {
      method: "POST",
      body: JSON.stringify({ key, enabled }),
    });
    if (ok && data.network) {
      renderNetworkFull(data.network);
      showToast("Network Updated", data.message);
    } else {
      el.checked = !enabled;
      showToast("Could not update setting", data.message || "Error", true);
    }
  }

  async function applyNetworkProfile() {
    const btn = $("netApplyProfileBtn");
    btn.disabled = true;
    const { ok, data } = await api("/api/network/apply-profile", {
      method: "POST",
      body: JSON.stringify({ include_nagle: false }),
    });
    btn.disabled = !state.isAdmin;
    if (data.network) renderNetworkFull(data.network);
    if (data.history) renderHistory(data.history);
    if (ok) {
      const msg = (data.actions || []).join(" · ") + (data.warnings && data.warnings.length ? ` | Note: ${data.warnings.join(" ")}` : "");
      showToast("Network Profile Applied", msg);
    } else {
      showToast("Profile Failed", (data.warnings || [data.error || "Error"]).join(" "), true);
    }
  }

  async function restoreNetwork() {
    const { ok, data } = await api("/api/network/restore", { method: "POST", body: "{}" });
    if (data.network) renderNetworkFull(data.network);
    if (data.history) renderHistory(data.history);
    if (ok) showToast("Network Restored", (data.actions || []).join(" · ") || "Original values restored.");
    else showToast("Restore Skipped", data.error || "Nothing to restore", true);
  }

  async function flushDns() {
    const btn = $("netFlushDnsBtn");
    btn.disabled = true;
    const { ok, data } = await api("/api/network/flush-dns", { method: "POST", body: "{}" });
    btn.disabled = false;
    if (data.network) renderNetworkFull(data.network);
    if (data.history) renderHistory(data.history);
    showToast(ok ? "DNS Flushed" : "Flush Failed", data.message || "", !ok);
  }

  async function runDnsBenchmark() {
    const btn = $("netBenchDnsBtn");
    btn.disabled = true;
    btn.textContent = "Testing...";
    $("netDnsBenchNote").textContent = "Sending ICMP latency probes to Cloudflare, Google, Quad9, and your ISP DNS...";
    const { ok, data } = await api("/api/network/dns/benchmark", { method: "POST", body: "{}", timeoutMs: 15000 });
    btn.disabled = false;
    btn.textContent = "Benchmark DNS";
    if (!ok) {
      showToast("Benchmark Failed", data.error || "Error", true);
      return;
    }
    state.dnsBench = data.results || [];
    if (data.network) renderNetworkFull(data.network);
    const top = state.dnsBench.find((r) => r.fastest);
    if (top) {
      $("netDnsBenchNote").textContent = `Fastest measured: ${top.label} (${top.avg_ms} ms avg, ${top.jitter_ms ?? 0} ms jitter, ${top.loss_pct}% loss).`;
    } else {
      $("netDnsBenchNote").textContent = "No DNS servers responded to ICMP ping.";
    }
  }

  async function applyDns(preset) {
    const { ok, data } = await api("/api/network/dns/apply", {
      method: "POST",
      body: JSON.stringify({ preset }),
      timeoutMs: 15000,
    });
    if (data.network) renderNetworkFull(data.network);
    if (data.history) renderHistory(data.history);
    showToast(ok ? "DNS Updated" : "DNS Change Failed", data.message || data.error || "", !ok);
  }

  async function applyPingHost() {
    const sel = $("netPingHostSel").value;
    const raw = sel === "custom" ? $("netPingHostInput").value.trim() : sel;
    if (!raw) return;
    const { ok, data } = await api("/api/network/ping-host", {
      method: "POST",
      body: JSON.stringify({ host: raw }),
    });
    if (data.network) renderNetworkFull(data.network);
    showToast(ok ? "Ping Target Updated" : "Invalid Host", data.message || "", !ok);
  }

  async function clearSelectedShaders() {
    const ids = Array.from(document.querySelectorAll(".shader-chk:checked")).map((c) => c.dataset.id);
    if (!ids.length) {
      showToast("Nothing selected", "Check at least one shader cache first.", true);
      return;
    }
    openConfirm(
      "Clear Shader Caches?",
      "Games may briefly stutter while shaders recompile on next launch. Locked active cache files are skipped automatically.",
      async () => {
        const { ok, data } = await api("/api/gpu/shaders/clear", {
          method: "POST",
          body: JSON.stringify({ cache_ids: ids, confirm: true }),
        });
        if (!ok) {
          showToast("Clear failed", data.error || "Error", true);
          return;
        }
        renderGpu(null, data.result.caches);
        renderHistory(data.history);
        showToast("Shaders Cleared", `Freed ${fmtBytes(data.result.shader_freed_bytes)} (${data.result.files_deleted} files removed, ${data.result.files_skipped} skipped).`);
      },
      "Clear Shaders"
    );
  }

  async function setGamePref(idx, pref) {
    const g = state.settings.games[idx];
    const { ok, data } = await api("/api/games/pref", {
      method: "POST",
      body: JSON.stringify({ exe_path: g.exe_path, pref }),
    });
    if (ok) {
      g.gpu_pref = data.pref;
      showToast("GPU Preference Saved", data.message);
    } else {
      showToast("Failed", data.message || "Error", true);
    }
  }

  async function toggleGameAuto(idx, checked) {
    const games = [...state.settings.games];
    games[idx] = { ...games[idx], auto_boost: checked };
    await savePartialSettings({ games });
  }

  async function removeGame(idx) {
    const target = state.settings.games[idx];
    const games = state.settings.games.filter((_, i) => i !== idx);
    const removed = [...(state.settings.removed_game_paths || [])];
    if (target && target.exe_path) removed.push(target.exe_path);
    await savePartialSettings({ games, removed_game_paths: removed });
  }

  async function rescanGamesNow() {
    const btn = $("rescanGamesBtn");
    btn.disabled = true;
    btn.textContent = "Scanning...";
    const { ok, data } = await api("/api/games/rescan", { method: "POST", body: JSON.stringify({}) });
    btn.disabled = false;
    btn.textContent = "Rescan Now";
    if (!ok) {
      showToast("Scan failed", data.error || "Error", true);
      return;
    }
    state.lastGameScanAt = data.last_game_scan_at || 0;
    state.discoveredCount = data.discovered_count || 0;
    renderSettings(data.settings);
    showToast("Games Scanned", `Found ${data.discovered_count} installed game(s); added ${data.added_count} new.`);
  }

  async function launchGame(idx) {
    const g = state.settings.games[idx];
    const { ok, data } = await api("/api/games/launch", {
      method: "POST",
      body: JSON.stringify({ exe_path: g.exe_path, boost_first: true }),
    });
    if (ok) {
      state.snapshot = data.snapshot;
      renderAdminAndBoost();
      showToast("Launched", `Boosted and launched ${g.name}.`);
    } else {
      showToast("Launch failed", data.error || "Error", true);
    }
  }

  async function discoverGames() {
    const { ok, data } = await api("/api/games/discover");
    if (!ok) return;
    const savedSet = new Set((state.settings.games || []).map((g) => g.exe_path.toLowerCase()));
    const list = data.games || [];
    $("discoverDrawer").classList.remove("hidden");
    $("discoverList").innerHTML = list.length
      ? list
          .map((g, i) => {
            const added = savedSet.has(g.exe_path.toLowerCase());
            const srcBadge = g.source ? ` [${String(g.source).toUpperCase()}]` : "";
            return `<div class="discover-item">
              <div><strong>${escHtml(g.name)}${escHtml(srcBadge)}</strong><small>${escHtml(g.exe_path)}</small></div>
              <button class="btn btn-sm ${added ? "btn-ghost" : "btn-primary"} add-disc-btn" data-idx="${i}" ${added ? "disabled" : ""}>${added ? "Added" : "Add"}</button>
            </div>`;
          })
          .join("")
      : `<div class="muted">No Steam, Epic, GOG, Xbox, or DirectX game entries found. Use Browse .exe instead.</div>`;

    document.querySelectorAll(".add-disc-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const g = list[Number(btn.dataset.idx)];
        const normLow = String(g.exe_path || "").toLowerCase();
        const games = [...(state.settings.games || []), { name: g.name, exe_path: g.exe_path, source: g.source, auto_boost: true, prefer_dgpu: true }];
        const removed = (state.settings.removed_game_paths || []).filter((p) => String(p).toLowerCase() !== normLow);
        await savePartialSettings({ games, removed_game_paths: removed });
        btn.textContent = "Added";
        btn.disabled = true;
        btn.className = "btn btn-sm btn-ghost";
      });
    });
  }

  async function browseGame() {
    const { ok, data } = await api("/api/games/browse", { method: "POST", body: JSON.stringify({}) });
    if (ok && data.exe_path) {
      const name = data.exe_path.split(/[\\/]/).pop().replace(/\.exe$/i, "");
      const games = [...(state.settings.games || []), { name, exe_path: data.exe_path, source: "manual", auto_boost: true, prefer_dgpu: true }];
      await savePartialSettings({ games });
      showToast("Game Added", name);
    }
  }

  async function addCloseApp() {
    const raw = $("closeAppInput").value.trim().toLowerCase();
    if (!raw) return;
    const exe = raw.endsWith(".exe") ? raw : `${raw}.exe`;
    const list = [...(state.settings.close_app_list || []), exe];
    $("closeAppInput").value = "";
    await savePartialSettings({ close_app_list: list });
  }

  async function removeCloseApp(idx) {
    const list = (state.settings.close_app_list || []).filter((_, i) => i !== idx);
    await savePartialSettings({ close_app_list: list });
  }

  async function relaunchAdmin() {
    const btn = $("relaunchAdminBtn");
    btn.disabled = true;
    btn.textContent = "Requesting...";
    const { ok, data } = await api("/api/relaunch-admin", { method: "POST", body: JSON.stringify({}) });
    if (ok && data.ok) {
      showToast("Opening Admin window", "Handing off to elevated GamePulse (Admin)...");
      return;
    }
    btn.disabled = false;
    btn.textContent = "Unlock Admin";
    showToast(data.cancelled ? "Cancelled" : "Admin Relaunch Failed", data.error || "Error", !data.cancelled);
  }

  // ---------------- Init & Polling ----------------

  function markLiveUpdated() {
    state.lastTelemetryAt = Date.now();
    const sub = $("livePulseSub");
    if (sub) {
      const ts = new Date(state.lastTelemetryAt).toLocaleTimeString();
      const mode = TF_REDUCED_MOTION ? "1s sampling" : "1s · 60fps stream";
      const spanSec =
        state.pulseHistory.length >= 2
          ? Math.min(60, Math.round((state.pulseHistory[state.pulseHistory.length - 1].t - state.pulseHistory[0].t) / 1000))
          : 0;
      sub.textContent = `Live · ${mode} · updated ${ts} (${spanSec}/60s)`;
      sub.classList.remove("amber");
    }
  }

  async function pollTelemetry() {
    if (document.hidden || state.pollInFlight) return;
    state.pollInFlight = true;
    try {
      state.pollTick += 1;
      const forceProcs = state.activeTab === "ram" && state.pollTick % 3 === 0;
      const { ok, data } = await api(`/api/telemetry?procs=${forceProcs ? "1" : "0"}`, { timeoutMs: 6000 });
      if (!ok || !data || !data.telemetry) {
        state.pollFailCount += 1;
        if (state.pollFailCount >= 2) {
          const sub = $("livePulseSub");
          if (sub) {
            sub.textContent = "Disconnected — GamePulse server stopped. Relaunch GamePulse.";
            sub.classList.add("amber");
          }
          $("statusLine").textContent = "Disconnected · relaunch GamePulse to resume live telemetry";
        }
        return;
      }
      state.pollFailCount = 0;
      state.snapshot = data.snapshot;
      const prevScan = state.lastGameScanAt;
      state.lastGameScanAt = data.last_game_scan_at || state.lastGameScanAt;
      state.discoveredCount = data.discovered_count || state.discoveredCount;
      renderAdminAndBoost();
      renderTelemetry(data.telemetry, data.watcher_note, data.active_watched_game, data.running_game);
      markLiveUpdated();
      if (
        (data.last_game_scan_at && data.last_game_scan_at !== prevScan) ||
        (typeof data.games_count === "number" && state.settings && data.games_count !== (state.settings.games || []).length)
      ) {
        const gRes = await api("/api/games");
        if (gRes.ok && gRes.data.settings) renderSettings(gRes.data.settings);
      }
    } catch {
      state.pollFailCount += 1;
    } finally {
      state.pollInFlight = false;
    }
  }

  async function init() {
    const { ok, data } = await api("/api/status");
    if (!ok) {
      showToast("Startup error", data.error || "Could not load status", true);
      return;
    }
    $("verTag").textContent = `v${data.version || "1.2.1"}`;
    state.isAdmin = Boolean(data.is_admin);
    state.system = data.system || null;
    state.snapshot = data.snapshot;
    state.lastGameScanAt = data.last_game_scan_at || 0;
    state.discoveredCount = data.discovered_count || 0;
    renderSettings(data.settings);
    renderAdminAndBoost();
    renderTelemetry(data.telemetry, data.watcher_note, data.active_watched_game, data.running_game);
    markLiveUpdated();
    renderPower(data.power);
    renderGpu(data.gaming_flags, data.shaders);
    if (data.network) renderNetworkFull(data.network);
    renderHistory(data.history);

    // Tabs
    document.querySelectorAll(".tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
        document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
        tab.classList.add("active");
        state.activeTab = tab.dataset.tab;
        $(`panel-${state.activeTab}`).classList.add("active");
        if (state.activeTab === "dashboard") {
          drawPulseChart(state.pulseAnim.initialized ? state.pulseAnim.renderHead : undefined);
          ensurePulseAnimation();
          ensureFanAnimation();
        } else if (state.activeTab === "network") {
          if (state.network) renderNetworkFull(state.network);
          api("/api/network").then(({ ok: nOk, data: nData }) => {
            if (nOk && nData) renderNetworkFull(nData);
          });
        }
      });
    });

    // Top actions
    $("toastCloseBtn").addEventListener("click", () => $("resultToast").classList.add("hidden"));
    $("modalCancelBtn").addEventListener("click", closeConfirm);
    $("modalOkBtn").addEventListener("click", async () => {
      const fn = state.modalCallback;
      closeConfirm();
      if (fn) await fn();
    });
    $("relaunchAdminBtn").addEventListener("click", relaunchAdmin);
    $("fanAdminBtn").addEventListener("click", relaunchAdmin);
    $("boostBtn").addEventListener("click", doBoost);
    $("cardBoostBtn").addEventListener("click", doBoost);
    $("nowPlayingBoostBtn").addEventListener("click", doBoost);
    $("nowPlayingAddBtn").addEventListener("click", async () => {
      const rg = state.runningGame;
      if (!rg || !rg.exe_path) return;
      const normLow = String(rg.exe_path || "").toLowerCase();
      const games = [...(state.settings.games || []), { name: rg.name, exe_path: rg.exe_path, source: rg.source || "auto", auto_boost: true, prefer_dgpu: true }];
      const removed = (state.settings.removed_game_paths || []).filter((p) => String(p).toLowerCase() !== normLow);
      await savePartialSettings({ games, removed_game_paths: removed });
      showToast("Saved", `${rg.name} added to your Games Library.`);
    });
    $("restoreBtn").addEventListener("click", doRestore);
    $("cardRestoreBtn").addEventListener("click", doRestore);
    $("fixBalancedBtn").addEventListener("click", () => applyPreset("balanced"));

    // Boost profile toggles
    const toggleMap = [
      ["optBoostRam", "boost_trim_ram"],
      ["optBoostStandby", "boost_purge_standby"],
      ["optBoostPower", "boost_switch_power"],
      ["optBoostLower", "boost_lower_priority"],
      ["optBoostClose", "boost_close_apps"],
      ["optBoostNetwork", "boost_optimize_network"],
      ["optBoostNetworkNetTab", "boost_optimize_network"],
      ["optAutoWatch", "auto_watch_games"],
      ["optAutoWatchGamesTab", "auto_watch_games"],
      ["optAutoDetectGames", "auto_detect_games"],
      ["optRamAutoTrim", "ram_auto_trim_enabled"],
      ["optRamMidGame", "ram_trim_during_game"],
    ];
    toggleMap.forEach(([id, key]) => {
      $(id).addEventListener("change", () => savePartialSettings({ [key]: $(id).checked }));
    });
    $("optBoostPreset").addEventListener("change", () => savePartialSettings({ boost_power_preset: $("optBoostPreset").value }));
    $("optGamePrio").addEventListener("change", () => savePartialSettings({ boost_game_priority: $("optGamePrio").value }));
    $("optRamThreshold").addEventListener("change", () => savePartialSettings({ ram_auto_trim_threshold_pct: Number($("optRamThreshold").value) }));

    // RAM actions
    $("cardRamQuickBtn").addEventListener("click", () => runRamClean({ trim_working_sets: true, purge_standby: state.isAdmin, low_priority_only: true }));
    $("ramSmartBtn").addEventListener("click", () => runRamClean({ trim_working_sets: true, purge_standby: true }));
    $("ramTrimBtn").addEventListener("click", () => runRamClean({ trim_working_sets: true, purge_standby: false }));
    $("ramStandbyBtn").addEventListener("click", () => runRamClean({ trim_working_sets: false, purge_standby: true }));
    $("ramFlushBtn").addEventListener("click", () => runRamClean({ trim_working_sets: false, flush_modified: true, purge_standby: true }));

    // Power scheme selector
    $("applySchemeBtn").addEventListener("click", async () => {
      const guid = $("schemeSelect").value;
      const { ok, data } = await api("/api/power/scheme", { method: "POST", body: JSON.stringify({ guid }) });
      if (ok) {
        renderPower(data.power);
        showToast("Power Scheme Changed", data.message);
      } else showToast("Failed", data.message || "Error", true);
    });

    // GPU & Shaders
    $("flagGameMode").addEventListener("change", (e) => toggleFlag("game_mode", e.target.checked, e.target));
    $("flagWindowed").addEventListener("change", (e) => toggleFlag("windowed_optimizations", e.target.checked, e.target));
    $("flagHags").addEventListener("change", (e) => toggleFlag("hags", e.target.checked, e.target));
    $("rescanShadersBtn").addEventListener("click", async () => {
      const { ok, data } = await api("/api/gpu");
      if (ok) renderGpu(data.gaming_flags, data.shaders);
    });
    $("clearShadersBtn").addEventListener("click", clearSelectedShaders);

    // Network
    $("netPingHostSel").addEventListener("change", () => {
      $("netPingHostInput").classList.toggle("hidden", $("netPingHostSel").value !== "custom");
    });
    $("netPingHostBtn").addEventListener("click", applyPingHost);
    $("netPingHostInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter") applyPingHost();
    });
    $("netApplyProfileBtn").addEventListener("click", applyNetworkProfile);
    $("netRestoreBtn").addEventListener("click", restoreNetwork);
    $("netFlushDnsBtn").addEventListener("click", flushDns);
    $("netBenchDnsBtn").addEventListener("click", runDnsBenchmark);

    // Games & Settings
    $("rescanGamesBtn").addEventListener("click", rescanGamesNow);
    $("discoverGamesBtn").addEventListener("click", discoverGames);
    $("closeDiscoverBtn").addEventListener("click", () => $("discoverDrawer").classList.add("hidden"));
    $("browseGameBtn").addEventListener("click", browseGame);
    $("addCloseAppBtn").addEventListener("click", addCloseApp);
    $("closeAppInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter") addCloseApp();
    });
    $("createShortcutBtn").addEventListener("click", async () => {
      const { ok, data } = await api("/api/shortcut", { method: "POST", body: JSON.stringify({}) });
      showToast(ok ? "Shortcut Created" : "Shortcut Failed", data.message || "", !ok);
    });
    $("openLogsBtn").addEventListener("click", () => api("/api/open-logs", { method: "POST", body: JSON.stringify({}) }));

    // Heartbeat & lifetime
    bindPulseResizeObserver();
    ensurePulseAnimation();
    api("/api/heartbeat", { method: "POST", body: "{}" });
    setInterval(() => api("/api/heartbeat", { method: "POST", body: "{}" }), 15000);
    state.pollTimer = setInterval(pollTelemetry, PULSE_POLL_MS);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        pollTelemetry();
        ensurePulseAnimation();
        ensureFanAnimation();
      }
    });
    window.addEventListener("beforeunload", () => {
      try {
        navigator.sendBeacon("/api/bye", JSON.stringify({}));
      } catch {}
    });
  }

  init();
})();
