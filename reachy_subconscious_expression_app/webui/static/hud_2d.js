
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

// M92 — 2D HUD data mapping: which robot part is "in use" right now.
//
// Vanilla ES module (dynamically imported from signals.html), no build step.
// It drives the hand-authored SVG schematic on the Signals tab: each part has
// a callout <g class="hud-box" data-part="..."> box; while the part is
// engaged the box gets the `hud-on` class (instant light-up), and when the
// class is removed the CSS transition fades it back out (~1.8 s).
//
// READ-ONLY: every signal below is an existing contract the browser already
// has access to — no new endpoints, no writes.
//
// Part → signal mapping (the authoritative table; mirror of the M92 report):
//
//   head            /ws/state signals.joint_positions.head_pose delta between
//                   1 Hz ticks (pos > EPS_POS m or quat > EPS_QUAT), or the
//                   stewart leg angles (head[1..6]) delta > EPS_RAD.
//   neck (Stewart)  lights together with `head` — the Stewart platform IS the
//                   actuator that moves the head, and the M36 contract does
//                   not separate them. Fallback when joint_positions is
//                   absent (watchdog off): motor_controller.current_primitive
//                   set + motors_at_rest false lights head+neck coarsely.
//   base (yaw)      joint_positions.head[0] (yaw_body in the 7-tuple — same
//                   layout robot_3d.js consumes) delta > EPS_RAD.
//   antennas L/R    joint_positions.antennas[1] / [0] delta > EPS_RAD
//                   (index 0 = right, 1 = left — per robot_3d.js).
//   mic             GET /state guardian.state === 'LISTENING' (the M59.1
//                   live-contract lifecycle state). The ambient-noise sensor
//                   technically holds the mic continuously, so it is NOT
//                   treated as engagement — the box would never go dark.
//   speaker / TTS   guardian.state === 'SPEAKING', OR a NEW
//                   signals.last_announce timestamp on the WS feed (espeak
//                   announce path) → pulse held ANNOUNCE_HOLD_MS.
//   camera          GET /guard/status guard_mode_engaged === true (the M86
//                   privacy-gated camera owner). The conv-app camera tool's
//                   one-shot grabs publish no browser-readable activity flag
//                   today — documented as deferred in the M92 report.
//
// Plumbing reuse: the 1 Hz /ws/state socket (same feed robot_3d.js and the
// top-bar ticker use) + two light polls (/state @3 s — the cadence
// signals.html already polls it at — and /guard/status @5 s).

const WS_PATH = '/ws/state';
const STATE_POLL_MS = 3000;
const GUARD_POLL_MS = 5000;
const ANNOUNCE_HOLD_MS = 4000;

let stopped = false;

// Motion thresholds between consecutive 1 Hz ticks. Generous enough to
// ignore encoder jitter, small enough that any commanded move trips them.
export const EPS_RAD = 0.005;   // joint angle, radians
export const EPS_POS = 0.002;   // head pose translation, metres
export const EPS_QUAT = 0.01;   // head pose quaternion component

export const PARTS = [
  'head', 'neck', 'base', 'antenna-left', 'antenna-right',
  'camera', 'mic', 'speaker',
];

function _emptyMotion() {
  return {
    head: false, neck: false, base: false,
    'antenna-left': false, 'antenna-right': false,
  };
}

// Pure: previous + current `signals.joint_positions` blocks → which motion
// parts moved between the two ticks. Either side may be null (watchdog off).
export function motionFlags(prev, jp) {
  const out = _emptyMotion();
  if (!prev || !jp) return out;

  // base yaw + stewart legs — head is a 7-tuple [yaw, stewart_1..6]
  // (or a legacy 6-tuple of stewart legs only; see robot_3d.js).
  const h0 = prev.head, h1 = jp.head;
  if (Array.isArray(h0) && Array.isArray(h1) && h0.length === h1.length) {
    const hasYaw = h1.length === 7;
    if (hasYaw && Math.abs(h1[0] - h0[0]) > EPS_RAD) out.base = true;
    for (let i = hasYaw ? 1 : 0; i < h1.length; i++) {
      if (Math.abs(h1[i] - h0[i]) > EPS_RAD) { out.head = true; out.neck = true; break; }
    }
  }

  // direct head pose (preferred — the daemon always publishes it)
  const p0 = prev.head_pose, p1 = jp.head_pose;
  if (p0 && p1 && Array.isArray(p0.pos) && Array.isArray(p1.pos)) {
    let dp = 0;
    for (let i = 0; i < 3; i++) dp = Math.max(dp, Math.abs((p1.pos[i] || 0) - (p0.pos[i] || 0)));
    let dq = 0;
    if (Array.isArray(p0.quat) && Array.isArray(p1.quat)) {
      for (let i = 0; i < 4; i++) dq = Math.max(dq, Math.abs((p1.quat[i] || 0) - (p0.quat[i] || 0)));
    }
    if (dp > EPS_POS || dq > EPS_QUAT) { out.head = true; out.neck = true; }
  }

  // antennas — index 0 = right, 1 = left (robot_3d.js convention)
  const a0 = prev.antennas, a1 = jp.antennas;
  if (Array.isArray(a0) && Array.isArray(a1) && a0.length >= 2 && a1.length >= 2) {
    if (Math.abs(a1[0] - a0[0]) > EPS_RAD) out['antenna-right'] = true;
    if (Math.abs(a1[1] - a0[1]) > EPS_RAD) out['antenna-left'] = true;
  }
  return out;
}

// Pure: M36 motor_controller block → coarse "something is moving" fallback,
// used ONLY when joint_positions is absent (watchdog not publishing).
export function motorFallbackActive(mc) {
  return !!(mc && mc.current_primitive && mc.motors_at_rest === false);
}

// Pure: M59.1 guardian block → mic / speaker engagement.
export function guardianFlags(guardian) {
  const state = guardian && guardian.state;
  return {
    mic: state === 'LISTENING',
    speaker: state === 'SPEAKING',
  };
}

// Format a body-yaw value (radians) as a short degree string.
function _yawDeg(rad) {
  if (rad == null || !isFinite(rad)) return null;
  const deg = Math.round(rad * 180 / Math.PI);
  return `${deg >= 0 ? '+' : ''}${deg}°`;
}

// Shorten a primitive name for the callout label (strip snake_case noise).
function _primLabel(name) {
  if (!name) return null;
  return name.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase()).slice(0, 18);
}

export function mount(root) {
  if (!root) return null;
  const boxes = {};
  root.querySelectorAll('.hud-box[data-part]').forEach((el) => {
    boxes[el.getAttribute('data-part')] = el;
  });

  // Capture original label text for each box so we can restore them.
  const originalLabel = {};
  Object.entries(boxes).forEach(([part, el]) => {
    const t = el.querySelector('text');
    if (t) originalLabel[part] = t.textContent;
  });

  function _setLabel(part, text) {
    const t = boxes[part] && boxes[part].querySelector('text');
    if (t) t.textContent = text != null ? text : (originalLabel[part] || part);
  }

  const live = {
    motion: _emptyMotion(),
    guardian: { mic: false, speaker: false },
    camera: false,
    speakerPulseUntil: 0,
    expr: null,       // current_primitive when motors active (expression/dance)
    yawRad: null,     // latest body-yaw reading (radians)
  };
  let prevJp = null;
  let lastAnnounceTs;
  let pulseTimer = null;

  function render() {
    const now = Date.now();
    const on = {
      head: live.motion.head,
      neck: live.motion.neck,
      base: live.motion.base,
      'antenna-left': live.motion['antenna-left'],
      'antenna-right': live.motion['antenna-right'],
      camera: live.camera,
      mic: live.guardian.mic,
      speaker: live.guardian.speaker || now < live.speakerPulseUntil,
    };
    PARTS.forEach((part) => {
      const el = boxes[part];
      if (el) el.classList.toggle('hud-on', !!on[part]);
    });

    // Label priority: expression/dance running → show primitive name on
    // head + neck + base (mutually exclusive with motor-angle display).
    // Otherwise show the live yaw angle on the base callout.
    if (live.expr) {
      const label = _primLabel(live.expr);
      _setLabel('head', label);
      _setLabel('neck', label);
      _setLabel('base', label);
    } else {
      _setLabel('head', null);  // restore original
      _setLabel('neck', null);  // restore original
      const yaw = _yawDeg(live.yawRad);
      _setLabel('base', yaw ? `body yaw · ${yaw}` : null);
    }

    // Re-render once when the announce pulse expires so the fade starts.
    if (live.speakerPulseUntil > now && !live.guardian.speaker) {
      clearTimeout(pulseTimer);
      pulseTimer = setTimeout(render, live.speakerPulseUntil - now + 30);
    }
  }

  function onWsMessage(data) {
    const signals = (data && data.signals) || {};
    const jp = signals.joint_positions || null;
    if (jp) {
      live.motion = motionFlags(prevJp, jp);
      // Extract body yaw from head[0] in the 7-tuple layout.
      if (Array.isArray(jp.head) && jp.head.length === 7) {
        live.yawRad = jp.head[0];
      }
    } else if (motorFallbackActive(signals.motor_controller)) {
      live.motion = Object.assign(_emptyMotion(), { head: true, neck: true });
    } else {
      live.motion = _emptyMotion();
    }
    prevJp = jp;

    // Track active expression/dance — only while motors are moving so the
    // label clears as soon as the primitive finishes (motors_at_rest → true).
    const mc = signals.motor_controller || {};
    live.expr = (mc.current_primitive && mc.motors_at_rest === false)
      ? mc.current_primitive : null;

    const ann = signals.last_announce;
    const ts = ann && ann.timestamp;
    if (ts && ts !== lastAnnounceTs) {
      // First tick only sets the baseline — a pre-existing announce marker
      // must not light the speaker on page load.
      if (lastAnnounceTs !== undefined) live.speakerPulseUntil = Date.now() + ANNOUNCE_HOLD_MS;
      lastAnnounceTs = ts;
    } else if (lastAnnounceTs === undefined) {
      lastAnnounceTs = ts || null;
    }
    render();
  }

  // ---- /ws/state (1 Hz) — same reconnect pattern as robot_3d.js ----------
  let ws = null;
  function connectWs() {
    if (stopped) return;
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    try {
      ws = new WebSocket(`${proto}//${location.host}${WS_PATH}`);
    } catch (e) {
      setTimeout(connectWs, 2000);
      return;
    }
    ws.addEventListener('message', (ev) => {
      let data;
      try { data = JSON.parse(ev.data); } catch (e) { return; }
      onWsMessage(data);
    });
    ws.addEventListener('close', () => {
      ws = null;
      if (!stopped) setTimeout(connectWs, 2000);
    });
    ws.addEventListener('error', () => { try { ws.close(); } catch (_) { /* noop */ } });
  }
  stopped = false;
  connectWs();

  // ---- GET /state @3 s — guardian lifecycle (mic / speaker) --------------
  async function pollState() {
    try {
      const r = await _reachyFetch('/state');
      if (!r.ok) return;
      const body = await r.json();
      live.guardian = guardianFlags(body.guardian);
      render();
    } catch (e) { /* offline — keep last */ }
  }
  pollState();
  const statePoll = setInterval(pollState, STATE_POLL_MS);

  // ---- GET /guard/status @5 s — camera owner ------------------------------
  async function pollGuard() {
    try {
      const r = await _reachyFetch('/guard/status');
      if (!r.ok) return;
      const body = await r.json();
      live.camera = body.guard_mode_engaged === true;
      render();
    } catch (e) { /* offline — keep last */ }
  }
  pollGuard();
  const guardPoll = setInterval(pollGuard, GUARD_POLL_MS);

  render();

  return {
    // exposed for debugging/tests
    _live: live,
    stop() {
      stopped = true;
      clearInterval(statePoll);
      clearInterval(guardPoll);
      clearTimeout(pulseTimer);
      try { if (ws) ws.close(); } catch (_) { /* noop */ }
    },
  };
}
