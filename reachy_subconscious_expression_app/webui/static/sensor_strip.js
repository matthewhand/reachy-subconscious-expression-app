// Kiosk sensor strip: energy spectrograph + audible-volume timeline.
// Data is the robot ambient sensor (RMS + class), not a browser mic and
// not a fake FFT. Left pane is a class-band waterfall; right pane is RMS
// over the last ~5 minutes from GET /ambient_noise/history plus the 1 Hz
// /ws/state snapshot.
(function () {
  const HISTORY = "/ambient_noise/history?since_s=300";
  const POLL_MS = 5000;
  const CLASSES = ["silent", "quiet", "normal", "loud", "very_loud"];
  const CLASS_RGB = {
    silent: [92, 102, 122],
    quiet: [34, 170, 96],
    normal: [56, 148, 230],
    loud: [234, 112, 36],
    very_loud: [228, 62, 62],
  };
  const EMBER = [232, 148, 78];

  function url(p) {
    try {
      if (window.reachyUrl) return window.reachyUrl(p);
      const u = new URL(p, location.origin);
      const tok = new URLSearchParams(location.search).get("token");
      if (tok && !u.searchParams.has("token")) u.searchParams.set("token", tok);
      return u.toString();
    } catch (e) { return p; }
  }

  function clsIndex(name) {
    const i = CLASSES.indexOf(name);
    return i < 0 ? 0 : i;
  }

  function rgba(rgb, a) {
    return "rgba(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + "," + a + ")";
  }

  function fitCanvas(cv) {
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = Math.max(8, cv.clientWidth || 0);
    const h = Math.max(8, cv.clientHeight || 0);
    const pw = Math.round(w * dpr);
    const ph = Math.round(h * dpr);
    if (cv.width !== pw || cv.height !== ph) {
      cv.width = pw;
      cv.height = ph;
    }
    const ctx = cv.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return { ctx: ctx, w: w, h: h };
  }

  function mergeSample(buf, sample) {
    if (!sample || sample.ts == null) return;
    const ts = Number(sample.ts);
    if (!Number.isFinite(ts)) return;
    const last = buf.length ? buf[buf.length - 1] : null;
    if (last && Math.abs(last.ts - ts) < 0.4) {
      last.rms = sample.rms;
      last.classification = sample.classification || last.classification;
      last.suppressed = !!sample.suppressed;
      return;
    }
    buf.push({
      ts: ts,
      rms: (sample.rms == null ? null : Number(sample.rms)),
      classification: sample.classification || "silent",
      suppressed: !!sample.suppressed,
    });
    const cut = ts - 320;
    while (buf.length && buf[0].ts < cut) buf.shift();
  }

  function drawSpectra(cv, samples) {
    const { ctx, w, h } = fitCanvas(cv);
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = "rgba(6, 8, 12, 0.55)";
    ctx.fillRect(0, 0, w, h);
    const n = samples.length;
    if (!n) return;
    const colW = Math.max(1, w / Math.max(n, 80));
    const rowH = h / CLASSES.length;
    const start = Math.max(0, n - Math.ceil(w / colW));
    for (let i = start; i < n; i++) {
      const s = samples[i];
      const x = (i - start) * colW;
      if (s.suppressed || s.rms == null) {
        ctx.fillStyle = "rgba(255,255,255,0.04)";
        ctx.fillRect(x, 0, colW + 0.5, h);
        continue;
      }
      const lvl = clsIndex(s.classification);
      for (let r = 0; r < CLASSES.length; r++) {
        const on = r <= lvl;
        const rgb = CLASS_RGB[CLASSES[r]];
        const a = on ? (0.22 + 0.7 * ((r + 1) / CLASSES.length)) : 0.06;
        ctx.fillStyle = rgba(rgb, a);
        const y = h - (r + 1) * rowH;
        ctx.fillRect(x, y, colW + 0.5, rowH + 0.5);
      }
    }
  }

  function drawVolume(cv, samples, live) {
    const { ctx, w, h } = fitCanvas(cv);
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = "rgba(6, 8, 12, 0.55)";
    ctx.fillRect(0, 0, w, h);
    const pad = 6;
    const listening = !!(live && live.wake_armed);
    const rightPad = listening ? 46 : 8;
    const innerW = w - pad - rightPad;
    const innerH = h - pad * 2;
    const n = samples.length;
    if (innerW < 8) return;
    const thr = (live && live.thresholds) || {};
    const BAND_LINES = [
      { key: "silent", label: "silent", rgb: CLASS_RGB.silent },
      { key: "quiet", label: "quiet", rgb: CLASS_RGB.quiet },
      { key: "normal", label: "normal", rgb: CLASS_RGB.normal },
      { key: "loud", label: "loud", rgb: CLASS_RGB.loud },
    ];
    const sampleMax = samples.length ? Math.max.apply(null, samples.map(function (s) {
      return (s.rms == null || s.suppressed) ? 0 : s.rms;
    })) : 0;
    const thrMax = Math.max.apply(null, [0].concat(BAND_LINES.map(function (L) {
      return Number(thr[L.key]) || 0;
    })));
    const maxRms = Math.max(0.12, sampleMax * 1.15, thrMax * 1.12);
    function yOf(rms) {
      const v = Math.max(0, Math.min(maxRms, rms || 0));
      return pad + innerH - (v / maxRms) * innerH;
    }
    // Room-class cuts (same scale as the RMS line). Shown loud when
    // wake-word is armed — not the model score, the audible bands.
    BAND_LINES.forEach(function (L) {
      const v = thr[L.key];
      if (v == null || v < 0) return;
      const y = yOf(v);
      ctx.beginPath();
      ctx.moveTo(pad, y);
      ctx.lineTo(pad + innerW, y);
      if (listening) {
        ctx.strokeStyle = rgba(L.rgb, 0.92);
        ctx.lineWidth = 1.35;
        ctx.setLineDash([]);
      } else {
        ctx.strokeStyle = rgba(L.rgb, 0.22);
        ctx.lineWidth = 1;
        ctx.setLineDash([3, 4]);
      }
      ctx.stroke();
      ctx.setLineDash([]);
      if (listening) {
        ctx.font = "9px ui-sans-serif, system-ui, sans-serif";
        ctx.textBaseline = "middle";
        ctx.textAlign = "left";
        ctx.fillStyle = rgba(L.rgb, 0.95);
        ctx.fillText(L.label, pad + innerW + 4, y);
      }
    });
    if (!n) return;
    ctx.beginPath();
    let started = false;
    for (let i = 0; i < n; i++) {
      const s = samples[i];
      const x = pad + (i / Math.max(1, n - 1)) * innerW;
      if (s.suppressed || s.rms == null) {
        started = false;
        continue;
      }
      const y = yOf(s.rms);
      if (!started) { ctx.moveTo(x, y); started = true; }
      else ctx.lineTo(x, y);
    }
    const last = samples[n - 1];
    const lastX = pad + innerW;
    ctx.lineTo(lastX, pad + innerH);
    ctx.lineTo(pad, pad + innerH);
    ctx.closePath();
    const g = ctx.createLinearGradient(0, pad, 0, pad + innerH);
    g.addColorStop(0, rgba(EMBER, 0.55));
    g.addColorStop(1, rgba(EMBER, 0.04));
    ctx.fillStyle = g;
    ctx.fill();
    ctx.beginPath();
    started = false;
    for (let i = 0; i < n; i++) {
      const s = samples[i];
      const x = pad + (i / Math.max(1, n - 1)) * innerW;
      if (s.suppressed || s.rms == null) { started = false; continue; }
      const y = yOf(s.rms);
      if (!started) { ctx.moveTo(x, y); started = true; }
      else ctx.lineTo(x, y);
    }
    ctx.strokeStyle = rgba(EMBER, 0.95);
    ctx.lineWidth = 1.5;
    ctx.stroke();
    const now = live && live.rms_now;
    if (now != null && !live.suppressed) {
      const y = yOf(now);
      ctx.fillStyle = rgba(EMBER, 1);
      ctx.beginPath();
      ctx.arc(lastX - 2, y, 3, 0, Math.PI * 2);
      ctx.fill();
    }
  }

  function paintMeta(root, live) {
    const specMeta = root.querySelector("[data-testid='sensor-spec-meta']");
    const volMeta = root.querySelector("[data-testid='sensor-vol-meta']");
    if (!live) {
      if (specMeta) specMeta.textContent = "sensor offline";
      if (volMeta) volMeta.textContent = "—";
      return;
    }
    if (live.suppressed) {
      if (specMeta) specMeta.textContent = "muted · conv holds mic";
      if (volMeta) volMeta.textContent = "muted";
      return;
    }
    const cls = live.classification || "silent";
    if (specMeta) specMeta.textContent = cls.replace("_", " ");
    if (volMeta) {
      const rms = live.rms_now == null ? "—" : Number(live.rms_now).toFixed(3);
      volMeta.textContent = live.wake_armed ? (rms + " · bands") : rms;
    }
  }

  function boot() {
    const root = document.querySelector("[data-testid='sensor-strip']");
    if (!root || root._reachySensors) return;
    root._reachySensors = true;
    const specCv = root.querySelector("[data-testid='sensor-spec']");
    const volCv = root.querySelector("[data-testid='sensor-vol']");
    if (!specCv || !volCv) return;
    const buf = [];
    let live = null;

    function redraw() {
      drawSpectra(specCv, buf);
      drawVolume(volCv, buf, live);
      paintMeta(root, live);
    }

    async function pullHistory() {
      try {
        const r = await fetch(url(HISTORY));
        if (!r.ok) return;
        const j = await r.json();
        (j.samples || []).forEach(function (s) {
          mergeSample(buf, {
            ts: s.ts,
            rms: s.rms,
            classification: s.classification,
            suppressed: s.suppressed,
          });
        });
        if (j.thresholds && live) live.thresholds = j.thresholds;
        else if (j.thresholds) live = { thresholds: j.thresholds };
        buf.sort(function (a, b) { return a.ts - b.ts; });
        redraw();
      } catch (e) {}
    }

    function onWs(ev) {
      const st = (ev && ev.detail) || window.__lastWsState || {};
      const a = st.ambient_noise;
      const g = st.guardian || {};
      const sig = st.signals || {};
      const armed = !!(g.wake_word_armed || sig.wake_word_armed);
      if (!a && live) {
        live.wake_armed = armed;
        redraw();
        return;
      }
      if (!a) return;
      const prevThr = live && live.thresholds;
      live = a;
      if (!live.thresholds && prevThr) live.thresholds = prevThr;
      live.wake_armed = armed;
      mergeSample(buf, {
        ts: a.ts || (Date.now() / 1000),
        rms: a.rms_now,
        classification: a.classification,
        suppressed: a.suppressed,
      });
      redraw();
    }

    function onOverlay() { setTimeout(redraw, 40); }
    window.addEventListener("ws-state-update", onWs);
    window.addEventListener("resize", redraw);
    window.addEventListener("reachy-overlay", onOverlay);
    if (typeof ResizeObserver === "function") {
      try { new ResizeObserver(redraw).observe(root); } catch (e) {}
    }
    pullHistory();
    const historyTimer = setInterval(pullHistory, POLL_MS);
    if (window.__lastWsState) onWs({ detail: window.__lastWsState });

    const observer = new MutationObserver(function () {
      if (!document.body.contains(root)) {
        clearInterval(historyTimer);
        window.removeEventListener("ws-state-update", onWs);
        window.removeEventListener("resize", redraw);
        window.removeEventListener("reachy-overlay", onOverlay);
        observer.disconnect();
      }
    });
    observer.observe(document.body, { childList: true, subtree: true });
  }

  window.reachyMountSensorStrip = boot;
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot, { once: true });
  } else {
    boot();
  }
})();
