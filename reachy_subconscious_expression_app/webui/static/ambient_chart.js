
function _reachyUrl(p) {
  try {
    if (typeof window !== 'undefined' && window.reachyUrl) return window.reachyUrl(p);
    var u = new URL(p, location.origin);
    var tok = new URLSearchParams(location.search).get('token');
    if (tok && !u.searchParams.has('token')) u.searchParams.set('token', tok);
    return u.toString();
  } catch (e) { return p; }
}
function _reachyFetch(p, init) { return fetch(_reachyUrl(p), init); }

// M50.5 — ambient-noise time-series chart, vanilla JS (no chart-lib dep).
//
// Replaces M50.3's client-side 5-min sparkline (which lost its trend on
// every page reload) with a server-backed chart: data comes from
// GET /ambient_noise/history?since_s=<n>, so the full 1h–5h window
// survives reload + browser switches. Server max since_s is 18000 (5 h);
// larger values are rejected with 422 (not clamped).
//
// Renders inline SVG so it works without a bundler and inherits the
// page's dark theme. Threshold bands use the M50.3 badge palette so the
// chart "matches" the live RMS bar above it.
//
// Public API:
//
//   import { mount } from '/static/ambient_chart.js';
//   mount(document.getElementById('ambient-chart'), { sinceS: 3600 });
//
// The mount returns nothing; the renderer self-manages a 5 s refresh
// timer and a window-pill toolbar.

// Server Query le=18000 (5 h). Values above that 422 — do not offer them.
const MAX_SINCE_S = 18000;
const WINDOW_PILLS = [
  { label: '5 min',   s: 300 },
  { label: '30 min',  s: 1800 },
  { label: '1 h',     s: 3600 },
  { label: '5 h max', s: 18000 },
];

const BAND_COLORS = {
  silent:    'rgba(107, 114, 128, 0.18)', // gray
  quiet:     'rgba(22, 163, 74, 0.18)',   // green
  normal:    'rgba(37, 99, 235, 0.18)',   // blue
  loud:      'rgba(234, 88, 12, 0.20)',   // orange
  very_loud: 'rgba(220, 38, 38, 0.22)',   // red
};

const CLASS_COLOR = {
  silent:    '#6b7280',
  quiet:     '#16a34a',
  normal:    '#2563eb',
  loud:      '#ea580c',
  very_loud: '#dc2626',
};

const REFRESH_MS = 5000;
const DEFAULT_HEIGHT = 180;
const CHART_PAD = { top: 8, right: 8, bottom: 22, left: 36 };
const LINE_COLOR = '#60a5fa';   // primary

function fmtTime(epoch) {
  if (epoch == null) return '—';
  const d = new Date(epoch * 1000);
  return d.toLocaleTimeString();
}

function fmtAxisTime(epoch) {
  // HH:MM only — chart X-axis ticks are short
  const d = new Date(epoch * 1000);
  return d.toTimeString().slice(0, 5);
}

function svgEl(tag, attrs = {}) {
  const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v != null) el.setAttribute(k, String(v));
  }
  return el;
}

function bandY(value, yMax, height) {
  const clamped = Math.max(0, Math.min(yMax, value));
  return height - (clamped / yMax) * height;
}

/**
 * Render the chart into a fresh <svg>. Caller replaces the container's
 * existing chart node with what we return.
 */
function renderChart(container, data, sinceS) {
  const width = container.clientWidth || 600;
  const height = DEFAULT_HEIGHT;
  const innerW = width - CHART_PAD.left - CHART_PAD.right;
  const innerH = height - CHART_PAD.top - CHART_PAD.bottom;

  const svg = svgEl('svg', {
    width: '100%',
    height,
    viewBox: `0 0 ${width} ${height}`,
    role: 'img',
    'aria-label': 'Ambient-noise RMS over time',
    style: 'background:var(--bg);border:1px solid var(--border);border-radius:4px;display:block',
  });

  // ---- compute y-domain: 0..max(0.5, loud, 1.5*maxRms) so quiet series
  // still fill the plot (the threshold bands top out at `loud`) (#326) ----
  const th = data.thresholds || { silent: 0.005, quiet: 0.025, normal: 0.08, loud: 0.16 };
  const rmsVals = (data.samples || [])
    .map(s => s.rms)
    .filter(v => v != null && !Number.isNaN(v));
  const maxRms = rmsVals.length ? Math.max(...rmsVals) : 0;
  const yMax = Math.max(0.5, th.loud, maxRms * 1.5);

  // ---- ts domain: [ts_now - sinceS, ts_now] ----
  const tsEnd = data.ts_now || (Date.now() / 1000);
  const tsStart = tsEnd - sinceS;

  function xOf(ts) {
    const f = (ts - tsStart) / Math.max(1, sinceS);
    return CHART_PAD.left + Math.max(0, Math.min(1, f)) * innerW;
  }
  function yOf(rms) {
    return CHART_PAD.top + bandY(rms, yMax, innerH);
  }

  // ---- threshold bands as faint horizontal stripes ----
  // Each band: [lo, hi, color]. very_loud is open-ended → capped at yMax.
  const bands = [
    [0,            th.silent,   BAND_COLORS.silent],
    [th.silent,    th.quiet,    BAND_COLORS.quiet],
    [th.quiet,     th.normal,   BAND_COLORS.normal],
    [th.normal,    th.loud,     BAND_COLORS.loud],
    [th.loud,      yMax,        BAND_COLORS.very_loud],
  ];
  for (const [lo, hi, color] of bands) {
    if (hi <= lo) continue;
    const y1 = yOf(hi);     // top of band (higher value → smaller y)
    const y2 = yOf(lo);     // bottom of band
    svg.appendChild(svgEl('rect', {
      x: CHART_PAD.left, y: y1,
      width: innerW, height: Math.max(0, y2 - y1),
      fill: color,
    }));
  }

  // ---- y-axis (left): 0 + each threshold + yMax ----
  const yTicks = [0, th.silent, th.quiet, th.normal, th.loud, yMax]
    .filter((v, i, a) => v <= yMax && a.indexOf(v) === i);
  for (const v of yTicks) {
    const y = yOf(v);
    svg.appendChild(svgEl('line', {
      x1: CHART_PAD.left, y1: y, x2: width - CHART_PAD.right, y2: y,
      stroke: 'var(--border)', 'stroke-width': 0.5, 'stroke-dasharray': '2,3',
    }));
    const label = svgEl('text', {
      x: CHART_PAD.left - 4, y: y + 3,
      'text-anchor': 'end', fill: 'var(--muted)', 'font-size': '9',
      'font-family': 'monospace',
    });
    label.textContent = v.toFixed(2);
    svg.appendChild(label);
  }

  // ---- x-axis: 5 evenly spaced ticks (start, +25%, +50%, +75%, end) ----
  const tickCount = 5;
  for (let i = 0; i < tickCount; i++) {
    const f = i / (tickCount - 1);
    const ts = tsStart + f * sinceS;
    const x = CHART_PAD.left + f * innerW;
    svg.appendChild(svgEl('line', {
      x1: x, y1: CHART_PAD.top + innerH,
      x2: x, y2: CHART_PAD.top + innerH + 3,
      stroke: 'var(--muted)', 'stroke-width': 1,
    }));
    const label = svgEl('text', {
      x, y: height - 6,
      'text-anchor': 'middle', fill: 'var(--muted)', 'font-size': '9',
      'font-family': 'monospace',
    });
    label.textContent = fmtAxisTime(ts);
    svg.appendChild(label);
  }

  // ---- the RMS line ----
  const samples = (data.samples || []).slice().sort((a, b) => a.ts - b.ts);
  // Build a polyline; suppressed samples (rms===null) break the line so
  // the conv-app window shows as a gap instead of a misleading 0.
  let pathD = '';
  let pen = 'M';
  for (const s of samples) {
    if (s.rms == null) {
      pen = 'M';   // next non-null restarts the stroke
      continue;
    }
    const x = xOf(s.ts);
    const y = yOf(s.rms);
    pathD += `${pen}${x.toFixed(1)},${y.toFixed(1)} `;
    pen = 'L';
  }
  if (pathD) {
    svg.appendChild(svgEl('path', {
      d: pathD.trim(),
      stroke: LINE_COLOR, 'stroke-width': 1.5, fill: 'none',
      'stroke-linejoin': 'round', 'stroke-linecap': 'round',
    }));
  }

  // ---- "no data yet" hint ----
  if (samples.length === 0) {
    const t = svgEl('text', {
      x: width / 2, y: height / 2,
      'text-anchor': 'middle', fill: 'var(--muted)', 'font-size': '12',
    });
    t.textContent = 'No samples yet — publisher writes one every ~5s.';
    svg.appendChild(t);
  }

  return svg;
}

function renderPills(currentSinceS, onPick) {
  const wrap = document.createElement('div');
  wrap.style.display = 'flex';
  wrap.style.gap = '4px';
  wrap.style.flexWrap = 'wrap';
  wrap.style.marginBottom = '6px';
  for (const p of WINDOW_PILLS) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'ambient-pill';
    b.textContent = p.label;
    const active = p.s === currentSinceS;
    b.setAttribute('aria-pressed', active ? 'true' : 'false');
    b.setAttribute('aria-label', `Ambient window ${p.label}`);
    b.style.cssText = `
      padding:2px 8px;font-size:11px;border-radius:10px;cursor:pointer;
      border:1px solid ${active ? '#2d7a44' : 'var(--border)'};
      background:${active ? '#1e4d2b' : 'var(--bg-2)'};
      color:var(--fg);font-family:inherit;
    `;
    b.addEventListener('click', () => onPick(p.s));
    wrap.appendChild(b);
  }
  return wrap;
}

function renderMeta(data) {
  const div = document.createElement('div');
  div.style.cssText = 'font-size:11px;color:var(--muted);margin-top:4px;display:flex;gap:14px;flex-wrap:wrap';
  const last = (data.samples && data.samples.length)
    ? data.samples[data.samples.length - 1] : null;
  const lastRms = last && last.rms != null ? last.rms.toFixed(3) : '—';
  const lastClass = last ? last.classification : '—';
  div.innerHTML = `
    <span>samples: <strong>${data.count}</strong></span>
    <span>last rms: <strong>${lastRms}</strong></span>
    <span>last class:
      <strong style="color:${CLASS_COLOR[lastClass] || 'var(--muted)'}">${lastClass}</strong>
    </span>
    <span style="margin-left:auto;color:var(--muted)">refreshed ${fmtTime(data.ts_now)}</span>
  `;
  return div;
}

/**
 * mount(container, options)
 *
 *   container — DOM element to render into (will be cleared)
 *   options.sinceS — initial window in seconds (default 3600 / 1 h)
 *   options.refreshMs — auto-refresh cadence in ms (default 5000)
 */
export function mount(container, options = {}) {
  if (!container) return;
  let sinceS = Math.min(options.sinceS || 3600, MAX_SINCE_S);
  const refreshMs = options.refreshMs || REFRESH_MS;

  // Internal slots so re-render only swaps the chart node + meta, not
  // the whole container (avoids the pill bar flickering on every tick).
  const pillsSlot = document.createElement('div');
  const chartSlot = document.createElement('div');
  const metaSlot = document.createElement('div');
  container.innerHTML = '';
  container.appendChild(pillsSlot);
  container.appendChild(chartSlot);
  container.appendChild(metaSlot);

  let timer = null;
  let inFlight = false;

  function renderPillsBar() {
    const hadFocus = pillsSlot.contains(document.activeElement);
    pillsSlot.innerHTML = '';
    pillsSlot.appendChild(renderPills(sinceS, (s) => {
      sinceS = Math.min(s, MAX_SINCE_S);
      renderPillsBar();
      fetchAndRender();
    }));
    // #351 — the bar full-rebuilds on each pick; restore focus to the
    // active pill so keyboard users don't lose their place.
    if (hadFocus) {
      const active = pillsSlot.querySelector('.ambient-pill[aria-pressed="true"]');
      if (active) active.focus();
    }
  }

  async function fetchAndRender() {
    if (inFlight) return;
    inFlight = true;
    try {
      // Clamp so a stale caller / bad option never 422s the chart fetch.
      const q = Math.min(sinceS, MAX_SINCE_S);
      const r = await _reachyFetch(`/ambient_noise/history?since_s=${q}`);
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const data = await r.json();
      chartSlot.innerHTML = '';
      chartSlot.appendChild(renderChart(container, data, sinceS));
      metaSlot.innerHTML = '';
      metaSlot.appendChild(renderMeta(data));
    } catch (e) {
      chartSlot.innerHTML = `
        <div style="padding:8px;font-size:11px;color:var(--muted);
                    background:var(--bg-2);border:1px solid var(--border);border-radius:4px">
          chart fetch failed: ${String(e)}
        </div>`;
    } finally {
      inFlight = false;
    }
  }

  renderPillsBar();
  fetchAndRender();
  timer = setInterval(fetchAndRender, refreshMs);

  // Stop polling if the container is removed from the DOM (basic
  // cleanup; the Signals tab is single-page so this rarely fires, but
  // it keeps tests from leaking timers).
  const observer = new MutationObserver(() => {
    if (!document.body.contains(container)) {
      clearInterval(timer);
      observer.disconnect();
    }
  });
  observer.observe(document.body, { childList: true, subtree: true });
}
