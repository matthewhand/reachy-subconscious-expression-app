/* Object-detection overlay on the glance webcam poster.
   Boxes come from GET /camera/detections (real detector bbox [x,y,w,h]).
   Fade ~1.5s after last hit for that box. No invented boxes. */
(function () {
  const FADE_MS = 1500;
  const POLL_MS = 250;
  let timer = null;
  let raf = null;
  let boxes = {};

  function $(id) { return document.getElementById(id); }

  async function reachyGet(path) {
    if (typeof window.reachyFetch === 'function') {
      return window.reachyFetch(path);
    }
    let url = path;
    if (typeof window.reachyUrl === 'function') url = window.reachyUrl(path);
    return fetch(url, { credentials: 'same-origin' });
  }

  function streamOff() {
    try {
      return document.documentElement.getAttribute('data-camera-stream') === 'off';
    } catch (e) { return false; }
  }

  function mapBox(bbox, fw, fh, host) {
    if (!bbox || !fw || !fh || !host) return null;
    const cw = host.clientWidth, ch = host.clientHeight;
    if (!cw || !ch) return null;
    const img = $('reachy-stage-poster');
    let px = 0.5, py = 0.5;
    try {
      const pos = (getComputedStyle(img || host).objectPosition || '50% 50%').trim().split(/\s+/);
      const frac = function (tok, fb) {
        if (!tok) return fb;
        if (tok === 'left' || tok === 'top') return 0;
        if (tok === 'right' || tok === 'bottom') return 1;
        if (tok === 'center') return 0.5;
        if (tok.endsWith('%')) return parseFloat(tok) / 100;
        return fb;
      };
      px = frac(pos[0], 0.5);
      py = frac(pos[1], 0.5);
    } catch (e) {}
    const scale = Math.max(cw / fw, ch / fh);
    const dw = fw * scale, dh = fh * scale;
    const ox = (cw - dw) * px;
    const oy = (ch - dh) * py;
    return {
      x: ox + bbox[0] * scale,
      y: oy + bbox[1] * scale,
      w: bbox[2] * scale,
      h: bbox[3] * scale
    };
  }

  function paint() {
    const svg = $('reachy-detect-overlay');
    if (!svg) return;
    const host = svg.parentElement || svg;
    const now = Date.now();
    const cw = host.clientWidth || 0;
    const ch = host.clientHeight || 0;
    if (cw && ch) {
      svg.setAttribute('viewBox', '0 0 ' + cw + ' ' + ch);
      svg.setAttribute('width', String(cw));
      svg.setAttribute('height', String(ch));
    }
    let out = '';
    Object.keys(boxes).forEach(function (key) {
      const b = boxes[key];
      const age = now - (b.last || 0);
      if (age >= FADE_MS) {
        delete boxes[key];
        return;
      }
      const mapped = mapBox(b.bbox, b.fw, b.fh, host);
      if (!mapped) return;
      const op = Math.max(0, 1 - age / FADE_MS);
      const x = mapped.x, y = mapped.y, w = mapped.w, h = mapped.h;
      const label = String(b.label || '?').replace(/[<>&]/g, '');
      const tw = Math.max(28, label.length * 7 + 10);
      const lx = x;
      const ly = Math.max(0, y - 16);
      out += '<g opacity="' + op.toFixed(3) + '">'
        + '<rect class="glance-detect-box" x="' + x.toFixed(1) + '" y="' + y.toFixed(1)
        + '" width="' + Math.max(1, w).toFixed(1) + '" height="' + Math.max(1, h).toFixed(1) + '" rx="3"/>'
        + '<rect class="glance-detect-label-bg" x="' + lx.toFixed(1) + '" y="' + ly.toFixed(1)
        + '" width="' + tw + '" height="16" rx="2"/>'
        + '<text class="glance-detect-label" x="' + (lx + 5).toFixed(1) + '" y="' + (ly + 12).toFixed(1) + '">'
        + label + '</text></g>';
    });
    if (svg.innerHTML !== out) svg.innerHTML = out;
  }

  async function ensureStream() {
    if (!streamOff()) return true;
    try {
      const post = (typeof window.reachyFetch === 'function')
        ? window.reachyFetch('/camera/stream', {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ enabled: true }),
          })
        : fetch((typeof window.reachyUrl === 'function' ? window.reachyUrl('/camera/stream') : '/camera/stream'), {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ enabled: true }),
          });
      const r = await post;
      if (r && r.ok) {
        try { document.documentElement.setAttribute('data-camera-stream', 'on'); } catch (e) {}
        try { localStorage.setItem('reachy-camera-stream', 'on'); } catch (e) {}
        try {
          if (window.Alpine) {
            const om = document.querySelector('[data-testid="glance-mode"]');
            const d = om && Alpine.$data(om);
            if (d) d.cameraStreamOn = true;
            const hud = window.reachyHud;
            if (hud) hud.cameraStreamOn = true;
          }
        } catch (e) {}
        try {
          if (typeof window.reachyApplyCameraStream === 'function') window.reachyApplyCameraStream();
        } catch (e) {}
        return true;
      }
    } catch (e) {}
    return false;
  }

  async function kickCapture() {
    try {
      if (typeof window.reachyFetch === 'function') {
        await window.reachyFetch('/camera/capture', { method: 'POST' });
      }
    } catch (e) {}
  }

  async function poll() {
    if (streamOff()) {
      boxes = {};
      return;
    }
    try {
      const r = await reachyGet('/camera/detections');
      const j = await r.json().catch(function () { return {}; });
      if (!j || j.ok === false) {
        boxes = {};
        return;
      }
      if (j.stream === false || j.enabled === false) {
        boxes = {};
        return;
      }
      const now = Date.now();
      const fw = j.frame_w || 0;
      const fh = j.frame_h || 0;
      (j.detections || []).forEach(function (d) {
        const bb = d && d.bbox;
        if (!bb || bb.length < 4) return; // label-only: do not invent a box
        const qx = Math.round(bb[0] / 16) * 16;
        const qy = Math.round(bb[1] / 16) * 16;
        const qw = Math.round(bb[2] / 16) * 16;
        const qh = Math.round(bb[3] / 16) * 16;
        const key = (d.label || '?') + '|' + qx + ',' + qy + ',' + qw + ',' + qh;
        const prev = boxes[key];
        boxes[key] = {
          label: d.label || '?',
          bbox: [bb[0], bb[1], bb[2], bb[3]],
          fw: fw || (prev && prev.fw) || 0,
          fh: fh || (prev && prev.fh) || 0,
          last: now
        };
      });
    } catch (e) {}
  }

  function loop() {
    paint();
    if (timer) raf = requestAnimationFrame(loop);
    else raf = null;
  }

  function start() {
    try { document.documentElement.setAttribute('data-detect-overlay', 'on'); } catch (e) {}
    ensureStream().then(function () { kickCapture(); poll(); }).catch(function () { poll(); });
    if (!timer) {
      timer = setInterval(poll, POLL_MS);
    }
    if (!raf) raf = requestAnimationFrame(loop);
  }

  function stop(clear) {
    try { document.documentElement.setAttribute('data-detect-overlay', 'off'); } catch (e) {}
    if (timer) { clearInterval(timer); timer = null; }
    if (raf) { try { cancelAnimationFrame(raf); } catch (e) {} raf = null; }
    if (clear !== false) {
      boxes = {};
      paint();
    }
  }

  function setEnabled(on) {
    if (on) start();
    else stop(true);
  }

  window.reachyDetectOverlay = { start: start, stop: stop, setEnabled: setEnabled };

  function boot() {
    var on = true;
    try { on = localStorage.getItem('reachy-detect-overlay') !== 'off'; } catch (e) {}
    setEnabled(on);
    document.addEventListener('click', function (ev) {
      const el = ev.target && ev.target.closest && ev.target.closest('[data-testid="toggle-object-detection"]');
      if (!el) return;
      setTimeout(poll, 250);
    }, true);
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
