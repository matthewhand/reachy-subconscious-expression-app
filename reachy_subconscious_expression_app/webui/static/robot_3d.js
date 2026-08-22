// M41 — live 3D Reachy Mini in Operating Mode → Puppet.
//
// Vanilla ES module (loaded with <script type="module"> from glance.html),
// no React, no build step. Pulls three.js + urdf-loader from /static/vendor
// via the page's <script type="importmap">.
//
// Joint mapping (mirrors reachy-mini-desktop-app's URDFRobot.tsx):
//
//   headJoints[0]   → yaw_body
//   headJoints[1..6] → stewart_1..stewart_6
//   antennas[0]     → right_antenna (NEGATED)
//   antennas[1]     → left_antenna  (NEGATED)
//
// The watchdog's `get_current_joint_positions()` returns a 7-tuple for head
// (yaw + 6 stewart legs) plus a 2-tuple for antennas. Verified against the
// upstream SDK in /venvs/apps_venv/.../reachy_mini/reachy_mini.py.
//
// Passive joints, theming, and idle camera tween are explicitly deferred —
// the leg rods will float at large head poses. Tracked in the M41 commit.
//
// Lazy boot: the heavy three.js / URDF init is deferred until the canvas
// scrolls into view OR the user hovers it OR ~1.5 s has elapsed. This lets
// the Playwright e2e screenshot capture finish before WebGL paint scheduling
// starts — headless Chromium's `page.screenshot()` hangs waiting for an
// active WebGL context to settle.

import * as THREE from '/static/vendor/three.min.js';
import { OrbitControls } from '/static/vendor/three/examples/jsm/controls/OrbitControls.js';
import URDFLoader from '/static/vendor/urdf-loader.js';

const URDF_URL = '/static/robot-3d/reachy-mini.urdf';
// Dedicated high-rate joint feed (not the 1 Hz dashboard /ws/state).
const WS_PATH = '/ws/joints';
const BOOT_DELAY_MS = 1500;

const STEWART_NAMES = ['stewart_1', 'stewart_2', 'stewart_3', 'stewart_4', 'stewart_5', 'stewart_6'];

// ---- status overlay (UX pass) ---------------------------------------------
// The template layers `#reachy-3d-overlay` over the canvas ("3D view —
// connecting…", see .r3d-overlay in style.css). We hide it on the first
// frame rendered WITH the robot loaded (the boot-time clear-color frame
// doesn't count — that's exactly the black void this fixes), and swap it
// to "3D view unavailable" when init throws, the URDF load fails, or the
// WebSocket errors before any robot frame arrived. Render logic untouched.
const OVERLAY_ID = 'reachy-3d-overlay';

function overlayHideFirstFrame() {
  const el = document.getElementById(OVERLAY_ID);
  if (el) {
    el.classList.add('r3d-hidden');
    el.classList.remove('r3d-poster-fallback');
  }
  // Kiosk glance keeps the camera poster as the stage; only hide it when the
  // 3D canvas is the hero (Puppet / Operate / faceplate / cockpit).
  if (!kioskHero()) hidePoster();
}

function overlayShowFailure() {
  const el = document.getElementById(OVERLAY_ID);
  if (!el || el.classList.contains('r3d-hidden')) return; // a frame made it
  el.classList.add('r3d-failed');
  el.textContent = '3D view unavailable';
  armPosterFallback();
}

// Brief non-blocking status on the same overlay (pointer-events: none).
let _statusTimer = null;

const POSTER_ID = 'reachy-stage-poster';
const POSTER_FALLBACK_MS = 1500;
const POSTER_POSE = '/static/mode-poses/active.jpg';

function kioskHero() {
  try {
    const html = document.documentElement;
    const dens = html.getAttribute('data-ui-density') || 'simple';
    const stage = html.getAttribute('data-stage') || '';
    return dens === 'simple' && stage === 'kiosk';
  } catch (e) { return false; }
}

function puppetOpen() {
  // Puppet is a left pane, not a lifecycle. 3D lives inside that pane.
  try {
    return document.documentElement.getAttribute('data-overlay-puppet') === 'on';
  } catch (e) { return false; }
}

function kioskHud() {
  // Camera poster is the stage. 3D lives in the puppet pane, not a rail pip.
  return false;
}

function cameraStreamOn() {
  try {
    return document.documentElement.getAttribute('data-camera-stream') !== 'off';
  } catch (e) { return true; }
}

function shouldBoot3d() {
  // Always boot. Simple kiosk used to skip WebGL and show only a camera
  // poster; the poster stays, but live pose now sits on it as a translucent
  // HUD. Puppet / Operate / faceplate / cockpit still use the full viewport.
  return true;
}

function r3dPanel() {
  const img = posterEl();
  return (img && img.closest('.r3d-panel'))
    || document.querySelector('[data-testid="r3d-panel"]');
}

function syncKioskHud() {
  const panel = r3dPanel();
  if (!panel) return;
  // Camera stage stays the poster. Do not hide it when 3D is in the puppet pane.
  panel.classList.remove('r3d-panel--hud');
  panel.removeAttribute('data-r3d-hud');
  if (kioskHero()) applyCameraStream();
}

function posterEl() {
  return document.getElementById(POSTER_ID);
}

function hidePoster() {
  const img = posterEl();
  if (!img) return;
  img.hidden = true;
  img.classList.remove('glance-stage__poster--on');
  // Drop src so the browser stops fetching /camera/latest.jpg.
  try { img.removeAttribute('src'); } catch (e) {}
  const panel = img.closest('.r3d-panel');
  if (panel) panel.classList.remove('r3d-panel--poster');
}

function showPoster(src) {
  const img = posterEl();
  if (!img || !src) return;
  img.src = src;
  img.hidden = false;
  img.removeAttribute('hidden');
  img.classList.add('glance-stage__poster--on');
  const panel = img.closest('.r3d-panel');
  if (panel) panel.classList.add('r3d-panel--poster');
  const ov = document.getElementById(OVERLAY_ID);
  if (ov) {
    ov.classList.add('r3d-hidden');
    ov.classList.add('r3d-poster-fallback');
  }
}

function tokenUrl(path) {
  if (typeof window !== 'undefined' && typeof window.reachyUrl === 'function') {
    return window.reachyUrl(path);
  }
  try {
    const u = new URL(path, location.origin);
    const tok = new URLSearchParams(location.search).get('token');
    if (tok && !u.searchParams.has('token')) u.searchParams.set('token', tok);
    return u.toString();
  } catch (_) { return path; }
}

function bust(url) {
  const join = url.indexOf('?') >= 0 ? '&' : '?';
  return url + join + 't=' + Date.now();
}

let _captureInFlight = false;

async function requestLiveCapture() {
  if (!cameraStreamOn() || _captureInFlight) return;
  _captureInFlight = true;
  try {
    await reachyFetch('/camera/capture', { method: 'POST' });
  } catch (e) {}
  _captureInFlight = false;
}

async function loadPosterSrc() {
  if (!cameraStreamOn()) return null;
  // Prefer a live/recent camera frame over a hours-old gallery JPEG.
  try {
    const meta = await reachyFetch('/camera/latest');
    if (meta.ok) {
      const b = await meta.json();
      if (b && b.ok && b.url && b.stale !== true) {
        return tokenUrl(bust(b.url));
      }
    }
  } catch (e) {}
  try {
    const r = await reachyFetch('/camera/latest.jpg', { method: 'GET' });
    if (r.ok) return tokenUrl(bust('/camera/latest.jpg'));
  } catch (e) {}
  try {
    const r = await reachyFetch('/guard/latest_capture');
    if (r.ok) {
      const b = await r.json();
      if (b && b.ok && b.url) return tokenUrl(b.url);
    }
  } catch (e) {}
  const thumb = document.querySelector('[data-testid="topbar-thumb-img"]');
  const thumbSrc = thumb && (thumb.currentSrc || thumb.getAttribute('src'));
  if (thumbSrc) return thumbSrc;
  return tokenUrl(POSTER_POSE);
}

let _posterPoll = null;

function stopPosterPoll() {
  if (_posterPoll) {
    clearInterval(_posterPoll);
    _posterPoll = null;
  }
}

function startPosterPoll() {
  if (!kioskHero() || !cameraStreamOn() || _posterPoll) return;
  _posterPoll = setInterval(() => {
    if (!kioskHero() || !cameraStreamOn()) {
      stopPosterPoll();
      hidePoster();
      return;
    }
    loadPosterSrc().then((src) => {
      if (!src || !cameraStreamOn()) return;
      const img = posterEl();
      if (img) showPoster(src);
    }).catch(() => {});
  }, 4000);
}

let _streamApplied = null;

function applyCameraStream() {
  const on = cameraStreamOn();
  if (!on) {
    stopPosterPoll();
    hidePoster();
    _streamApplied = false;
    return;
  }
  if (!kioskHero()) {
    _streamApplied = true;
    return;
  }
  const turningOn = _streamApplied !== true;
  _streamApplied = true;
  if (turningOn) requestLiveCapture();
  loadPosterSrc().then((src) => {
    if (!cameraStreamOn() || !src) return;
    showPoster(src);
  }).catch(() => {
    if (cameraStreamOn()) showPoster(tokenUrl(POSTER_POSE));
  });
  startPosterPoll();
}

function armPosterFallback() {
  if (kioskHero() && !cameraStreamOn()) {
    hidePoster();
    return;
  }
  const delay = kioskHero() ? 0 : POSTER_FALLBACK_MS;
  if (kioskHero()) requestLiveCapture();
  loadPosterSrc().then((src) => {
    const wait = delay;
    setTimeout(() => {
      const ov = document.getElementById(OVERLAY_ID);
      // Real robot frame already painted as the hero — leave the canvas.
      // Kiosk still wants the poster as the stage.
      if (!kioskHero() && ov && ov.classList.contains('r3d-hidden') && !ov.classList.contains('r3d-poster-fallback')) {
        return;
      }
      if (kioskHero() && !cameraStreamOn()) return;
      showPoster(src);
    }, wait);
  }).catch(() => {
    if (kioskHero() && !cameraStreamOn()) return;
    showPoster(tokenUrl(POSTER_POSE));
  });
  startPosterPoll();
}

function flashStatus(msg, { failed = false } = {}) {
  const el = document.getElementById(OVERLAY_ID);
  if (!el) return;
  el.textContent = msg;
  el.classList.remove('r3d-hidden');
  if (failed) el.classList.add('r3d-failed');
  else el.classList.remove('r3d-failed');
  if (_statusTimer) clearTimeout(_statusTimer);
  _statusTimer = setTimeout(() => {
    _statusTimer = null;
    // Only re-hide when we're not in a hard-failure state without a robot frame.
    if (!el.classList.contains('r3d-failed') || el.textContent !== '3D view unavailable') {
      el.classList.add('r3d-hidden');
      el.classList.remove('r3d-failed');
    }
  }, 2800);
}

function reachyFetch(path, init) {
  if (typeof window !== 'undefined' && typeof window.reachyFetch === 'function') {
    return window.reachyFetch(path, init);
  }
  try {
    const u = new URL(path, location.origin);
    const tok = new URLSearchParams(location.search).get('token');
    if (tok && !u.searchParams.has('token')) u.searchParams.set('token', tok);
    return fetch(u.toString(), init);
  } catch (_) {
    return fetch(path, init);
  }
}

// ---- click avatar → random animation --------------------------------------
// Single click (not orbit-drag) on the robot mesh POSTs a random dance or
// emotion via the same /express/{kind}/{name} path as Fire. Catalog is
// GET /primitives, cached after first click.
let _catalogCache = null;
let _fireInFlight = false;

async function loadPrimitiveCatalog() {
  if (_catalogCache) return _catalogCache;
  const r = await reachyFetch('/primitives');
  if (!r.ok) throw new Error('catalog HTTP ' + r.status);
  const b = await r.json();
  const dances = (b.dances || []).map((e) => ({ kind: 'dance', name: e.name })).filter((e) => e.name);
  const emotions = (b.emotions || []).map((e) => ({ kind: 'emotion', name: e.name })).filter((e) => e.name);
  _catalogCache = dances.concat(emotions);
  return _catalogCache;
}

function fireBlockedReason() {
  // E-stop only. Sleep wakes body-only; Guard queues the move.
  try {
    const st = window.__lastWsState;
    const sub = st && st.subconscious;
    if (sub && sub.estop_pending) return 'E-stop — clear before motion';
    if (window.Alpine && Alpine.$data(document.body).killPending) {
      return 'E-stop — clear before motion';
    }
  } catch (_) { /* offline WS — let the server decide */ }
  return '';
}

async function ensureAwakeForMotion() {
  try {
    const st = window.__lastWsState;
    const g = st && st.guardian;
    const sleeping = (g && (String(g.state || '').toLowerCase() === 'sleeping'
      || g.mode === 'sleep'))
      || (st && st.signals && String(st.signals.current_state || '').toLowerCase() === 'sleeping');
    if (!sleeping) return true;
    const body = new URLSearchParams({ conversation: 'false', reason: 'puppet' });
    const r = await reachyFetch('/wake', {
      method: 'POST',
      headers: { 'content-type': 'application/x-www-form-urlencoded' },
      body: body.toString(),
    });
    const j = await r.json().catch(() => ({}));
    return !!(r.ok && j.ok !== false);
  } catch (e) {
    return false;
  }
}

async function fireRandomAnimation() {
  if (_fireInFlight) return;
  const block = fireBlockedReason();
  if (block) {
    flashStatus(block, { failed: true });
    return;
  }
  if (!(await ensureAwakeForMotion())) {
    flashStatus('Could not wake motors for puppet', { failed: true });
    return;
  }
  _fireInFlight = true;
  try {
    const pool = await loadPrimitiveCatalog();
    if (!pool.length) {
      flashStatus('No primitives in catalog', { failed: true });
      return;
    }
    const pick = pool[Math.floor(Math.random() * pool.length)];
    flashStatus('Queuing ' + pick.name + '…');
    const r = await reachyFetch(
      '/express/' + pick.kind + '/' + encodeURIComponent(pick.name),
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ prosody: 'calm', intensity: 0.5 }),
      },
    );
    const b = await r.json().catch(() => ({}));
    if (r.ok && b.ok) {
      flashStatus('Queued ' + pick.name);
    } else {
      flashStatus(b.error || ('Fire failed (' + r.status + ')'), { failed: true });
    }
  } catch (e) {
    flashStatus('Fire failed', { failed: true });
    console.warn('[robot_3d] random animation failed', e);
  } finally {
    _fireInFlight = false;
  }
}

function applyHeadJoints(robot, head) {
  if (!Array.isArray(head)) return;
  // Accept 6- or 7-tuple. If 6, treat as [stewart_1..6] with yaw=0.
  if (head.length === 7) {
    if (robot.joints['yaw_body']) robot.setJointValue('yaw_body', head[0]);
    STEWART_NAMES.forEach((n, i) => {
      if (robot.joints[n]) robot.setJointValue(n, head[i + 1]);
    });
  } else if (head.length === 6) {
    if (robot.joints['yaw_body']) robot.setJointValue('yaw_body', 0);
    STEWART_NAMES.forEach((n, i) => {
      if (robot.joints[n]) robot.setJointValue(n, head[i]);
    });
  }
}

function applyAntennaJoints(robot, antennas) {
  if (!Array.isArray(antennas) || antennas.length < 2) return;
  if (robot.joints['left_antenna']) robot.setJointValue('left_antenna', -antennas[1]);
  if (robot.joints['right_antenna']) robot.setJointValue('right_antenna', -antennas[0]);
}

// Direct head-pose driving.
//
// The URDF is a TREE but the Stewart neck is a CLOSED LOOP: the head plate
// hangs off a single leg through six PASSIVE joints, so driving the 6 leg
// angles can't move the head plate — only the passive-joint solution can. This
// host's daemon runs AnalyticalKinematics and never emits those passives (and
// `placo` isn't installed to synthesise them). So instead we pose the head link
// directly from the head's 4x4 pose (`head_pose` = {pos:[x,y,z],
// quat:[x,y,z,w]}), which the daemon DOES expose cheaply.
//
// The head plate is reparented out of the leg chain onto `robotRoot` so its
// transform is ours to set. The 6 leg rods stay static — the long-deferred
// "leg rods float" cosmetic (M41).
//
// Pose frame (critical for height): the SDK/daemon report a *command* pose
// where identity ≈ rest and z is relative to home. Physical/URDF world z is
// cmd_z + HEAD_Z_OFFSET — same convention as AnalyticalKinematics
// (`head_z_offset = 0.177`). We place the head at kinematics home height once
// and LOCK that vertical: live `pos` (esp. z heave in dances/emotions) is NOT
// applied, only the quaternion. Otherwise every animation bobs the mesh up and
// down by centimetres even when the operator only cares about look direction.
//
// We target `xl_330`, the actual head-plate link: in the URDF both the `head`
// link and the two antennas hang off xl_330, so reparenting it carries the head
// shell, camera, and antennas together while the antenna joints keep rotating
// relative to it. Daemon pose is for the `head` frame, so:
//   T_xl = T_head_abs · inv(T_xl→head)   (fixed URDF joint head_frame)

// Kinematics home height (metres). Keep in sync with
// reachy_mini.kinematics (head_z_offset / kinematics_data.json).
const HEAD_Z_OFFSET = 0.177;
// When true, ignore streamed pos entirely (orientation only). When false,
// apply pos.x/pos.y but still lock vertical to restZ.
const HEAD_LOCK_TRANSLATION = true;

// Reachy Mini SDK sleep (reachy_mini.goto_sleep): if far from home, go to
// INIT_HEAD_POSE (~1s), then SLEEP_HEAD_POSE + folded antennas (~2s).
const INIT_HEAD_POSE = { pos: [0, 0, 0], quat: [0, 0, 0, 1] };
const INIT_ANTENNAS = [-0.1745, 0.1745];
const SLEEP_HEAD_POSE = {
  pos: [-0.021, 0.001, -0.044],
  quat: [0, 0.211214165, -0.002060221, 0.977437636],
};
const SLEEP_ANTENNAS = [-3.05, 3.05];
const SLEEP_CENTER_MS = 1000;
const SLEEP_DROP_MS = 2000;
const SLEEP_WAKE_MS = 2000;

// inv(T) for fixed URDF joint `head_frame` (parent xl_330 → child head):
//   origin xyz="-0.00611127 0.00370522 0.0291364"
//         rpy="1.70724 0.544115 -0.97213"
// URDF rpy is fixed-axis roll/pitch/yaw (R = Rz·Ry·Rx). THREE.Euler orders
// do not match that convention, so the 4x4 is precomputed (column-major,
// THREE.Matrix4.fromArray layout) rather than rebuilt from euler angles.
const INV_HEAD_FRAME_ELEMENTS = [
  0.48215786083054574, 0.17664703625971512, -0.858090683913985, 0,
  -0.7067890653204324, -0.5003124359757887, -0.5001366648741538, 0,
  -0.5176610999319741, 0.8476339369023818, -0.11637738022737704, 0,
  0.020648186722822433, -0.021763696061853435, -8.957920105932126e-08, 1,
];

function makeInvHeadFrameMatrix() {
  return new THREE.Matrix4().fromArray(INV_HEAD_FRAME_ELEMENTS);
}

function findHeadLink(robot) {
  const names = ['xl_330', 'head'];
  for (const n of names) {
    if (robot.links && robot.links[n]) return robot.links[n];
  }
  let found = null;
  robot.traverse((o) => { if (!found && names.includes(o.name)) found = o; });
  return found;
}

function applyHeadPose(headState, pose, opts) {
  if (!headState || !pose) return;
  const pos = pose.pos;
  const quat = pose.quat;
  if (!Array.isArray(quat) || quat.length < 4) return;
  // Capture rest translation once (kinematics home height). Never follow
  // streamed z — dances/emotions heave several cm and read as "bobbing".
  // Sleep is the exception: followPos applies cmd xyz (z is a 4 cm drop).
  if (headState.restZ == null) {
    headState.restZ = HEAD_Z_OFFSET;
  }
  const followPos = !!(opts && opts.followPos) || !HEAD_LOCK_TRANSLATION;
  let px = 0;
  let py = 0;
  let pz = headState.restZ;
  if (followPos && Array.isArray(pos) && pos.length >= 3) {
    px = pos[0];
    py = pos[1];
    pz = headState.restZ + pos[2];
  }
  const P = headState._scratchP;
  P.compose(
    headState._scratchV.set(px, py, pz),
    headState._scratchQ.set(quat[0], quat[1], quat[2], quat[3]),
    headState._scratchS.set(1, 1, 1),
  );
  // T_xl = T_head_abs · inv(T_xl→head)
  headState._scratchM.multiplyMatrices(P, headState.invHeadFrame);
  headState.link.matrix.copy(headState._scratchM);
  headState.link.updateMatrixWorld(true);
}

function copyPose(p) {
  const pos = (p && p.pos) ? p.pos : [0, 0, 0];
  const quat = (p && p.quat) ? p.quat : [0, 0, 0, 1];
  return { pos: [pos[0] || 0, pos[1] || 0, pos[2] || 0], quat: [quat[0] || 0, quat[1] || 0, quat[2] || 0, quat[3] || 1] };
}

function robotIsSleeping() {
  // Live lifecycle only. The Sleep *tab* is the operator panel, not motors —
  // treating data-mode=sleep as rest froze the avatar while the robot stood.
  try {
    const st = window.__lastWsState;
    const s = ((st && st.guardian && st.guardian.state)
      || (st && st.signals && st.signals.current_state) || '').toString().toLowerCase();
    return s === 'sleeping';
  } catch (e) {
    return false;
  }
}

function resetAllJoints(robot) {
  if (!robot || !robot.joints) return;
  if (robot.joints['yaw_body']) robot.setJointValue('yaw_body', 0);
  STEWART_NAMES.forEach(n => { if (robot.joints[n]) robot.setJointValue(n, 0); });
  if (robot.joints['left_antenna']) robot.setJointValue('left_antenna', 0);
  if (robot.joints['right_antenna']) robot.setJointValue('right_antenna', 0);
}

function bootRobot(canvas) {
  // Prefer client dimensions at boot when the layout has already sized the canvas.
  const width = canvas.clientWidth || canvas.width || 640;
  const height = canvas.clientHeight || canvas.height || 480;

  // `preserveDrawingBuffer: true` keeps the rendered frame readable from
  // canvas.toDataURL() / drawImage(). It's a small perf hit (~5%) but means
  // the canvas always shows the latest rendered frame to compositors that
  // sample asynchronously (screen recorders, dev tools, screenshot tooling).
  const renderer = new THREE.WebGLRenderer({
    canvas,
    antialias: true,
    alpha: true,
    preserveDrawingBuffer: true,
  });
  renderer.setPixelRatio(window.devicePixelRatio || 1);
  renderer.setSize(width, height, false);
  function applyClear() {
    // HUD pip: translucent so the camera poster reads through the glass.
    // Full viewport: opaque house background.
    if (kioskHud()) renderer.setClearColor(0x07080c, 0.38);
    else renderer.setClearColor(0x111317, 1);
  }
  applyClear();

  const scene = new THREE.Scene();

  const camera = new THREE.PerspectiveCamera(35, width / height, 0.05, 50);
  // Pulled back 3/4 so the full Mini (and the sleep drop) stays in the pip.
  // A high look-at is a top-down blob; a camera inside the mesh is empty.
  camera.position.set(0.72, 0.30, 0.92);
  camera.lookAt(0, 0.14, 0);

  // Lights — soft three-point.
  scene.add(new THREE.AmbientLight(0xffffff, 0.55));
  const key = new THREE.DirectionalLight(0xffffff, 0.9);
  key.position.set(2, 3, 2);
  scene.add(key);
  const fill = new THREE.DirectionalLight(0xb8c4ff, 0.35);
  fill.position.set(-2, 1, -1);
  scene.add(fill);

  // On-demand render: schedule one rAF per change. Saves CPU + cooperates
  // with Playwright's wait-for-stable-paint heuristic.
  let renderPending = false;
  function requestRender() {
    if (renderPending) return;
    renderPending = true;
    requestAnimationFrame(() => {
      renderPending = false;
      applyClear();
      renderer.render(scene, camera);
      if (robot) overlayHideFirstFrame(); // first frame with the robot in it
    });
  }

  // OrbitControls (touch + mouse drag to look around).
  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enablePan = false;
  controls.enableRotate = false; // overlay drag moves the pip, not the camera
  controls.enableZoom = false;
  controls.enableDamping = false;
  controls.minDistance = 0.3;
  controls.maxDistance = 2.5;
  controls.target.set(0, 0.14, 0);
  controls.update();
  controls.addEventListener('change', requestRender);

  // Container for the URDF (rotated so +Z is up like ROS/URDF convention).
  const robotRoot = new THREE.Group();
  robotRoot.rotation.x = -Math.PI / 2;
  scene.add(robotRoot);

  let robot = null;
  let headState = null;

  // ---- single-click avatar → random animation (not orbit drag) ------------
  const raycaster = new THREE.Raycaster();
  const pointerNdc = new THREE.Vector2();
  const CLICK_MAX_MOVE_PX = 6;
  const CLICK_MAX_MS = 500;
  let pointerDown = null;

  function hitRobot(clientX, clientY) {
    if (!robot) return false;
    const rect = canvas.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    pointerNdc.x = ((clientX - rect.left) / rect.width) * 2 - 1;
    pointerNdc.y = -((clientY - rect.top) / rect.height) * 2 + 1;
    raycaster.setFromCamera(pointerNdc, camera);
    // Head is reparented onto robotRoot — include it so a face-click counts.
    const roots = [robot];
    if (headState && headState.link) roots.push(headState.link);
    const hits = raycaster.intersectObjects(roots, true);
    return hits.length > 0;
  }

  canvas.style.cursor = 'grab';
  canvas.title = 'Drag to move · tap robot to play';

  canvas.addEventListener('pointerdown', (ev) => {
    if (ev.button !== 0) return;
    pointerDown = { x: ev.clientX, y: ev.clientY, t: performance.now() };
    canvas.style.cursor = 'grabbing';
  });
  canvas.addEventListener('pointerup', (ev) => {
    canvas.style.cursor = 'grab';
    if (!pointerDown || ev.button !== 0) { pointerDown = null; return; }
    const dx = ev.clientX - pointerDown.x;
    const dy = ev.clientY - pointerDown.y;
    const dt = performance.now() - pointerDown.t;
    pointerDown = null;
    if (dx * dx + dy * dy > CLICK_MAX_MOVE_PX * CLICK_MAX_MOVE_PX) return;
    if (dt > CLICK_MAX_MS) return;
    if (!hitRobot(ev.clientX, ev.clientY)) return;
    fireRandomAnimation();
  });
  canvas.addEventListener('pointerleave', () => {
    pointerDown = null;
    canvas.style.cursor = 'grab';
  });

  const loader = new URDFLoader();
  // URDF references meshes by `meshes/foo.stl` — resolve those against our
  // static dir.
  loader.packages = '/static/robot-3d';
  loader.load(URDF_URL, (loaded) => {
    robot = loaded;
    resetAllJoints(robot);
    robotRoot.add(robot);

    // Reparent the head link onto robotRoot so we can pose it directly from the
    // streamed head_pose (see applyHeadPose). Manual matrix control from here
    // on. Place at kinematics home immediately — the URDF tree at joint-zero is
    // ~2.7 cm lower than AnalyticalKinematics home (HEAD_Z_OFFSET).
    const headLink = findHeadLink(robot);
    if (headLink) {
      robotRoot.attach(headLink);
      headLink.matrixAutoUpdate = false;
      headState = {
        link: headLink,
        invHeadFrame: makeInvHeadFrameMatrix(),
        restZ: HEAD_Z_OFFSET, // locked vertical (URDF +Z / scene up after root rot)
        _scratchP: new THREE.Matrix4(),
        _scratchM: new THREE.Matrix4(),
        _scratchV: new THREE.Vector3(),
        _scratchQ: new THREE.Quaternion(),
        _scratchS: new THREE.Vector3(1, 1, 1),
      };
      applyHeadPose(headState, { pos: [0, 0, 0], quat: [0, 0, 0, 1] });
    } else {
      console.warn('[robot_3d] head link not found; head will not animate');
    }

    requestRender();
  }, undefined, (err) => {
    console.error('[robot_3d] URDF load failed:', err);
    overlayShowFailure();
  });

  // ---- sleep: center (home) then drop — matches SDK goto_sleep ------------
  let lastLivePose = copyPose(INIT_HEAD_POSE);
  let lastLiveAnt = INIT_ANTENNAS.slice();
  let sleepPhase = null; // null | 'center' | 'drop' | 'hold'
  let sleepT0 = 0;
  let sleepFrom = copyPose(INIT_HEAD_POSE);
  let sleepFromAnt = INIT_ANTENNAS.slice();
  const _sleepQa = new THREE.Quaternion();
  const _sleepQb = new THREE.Quaternion();
  const _sleepPose = { pos: [0, 0, 0], quat: [0, 0, 0, 1] };

  function easeSmooth(t) {
    const x = Math.max(0, Math.min(1, t));
    return x * x * (3 - 2 * x);
  }

  function mixPose(a, b, t, out) {
    const u = easeSmooth(t);
    out.pos[0] = a.pos[0] + (b.pos[0] - a.pos[0]) * u;
    out.pos[1] = a.pos[1] + (b.pos[1] - a.pos[1]) * u;
    out.pos[2] = a.pos[2] + (b.pos[2] - a.pos[2]) * u;
    _sleepQa.set(a.quat[0], a.quat[1], a.quat[2], a.quat[3]);
    _sleepQb.set(b.quat[0], b.quat[1], b.quat[2], b.quat[3]);
    _sleepQa.slerp(_sleepQb, u);
    out.quat[0] = _sleepQa.x;
    out.quat[1] = _sleepQa.y;
    out.quat[2] = _sleepQa.z;
    out.quat[3] = _sleepQa.w;
    return out;
  }

  function mixAnt(a, b, t) {
    const u = easeSmooth(t);
    return [a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u];
  }

  function applySleepSample(pose, ant) {
    if (headState) applyHeadPose(headState, pose, { followPos: true });
    if (robot) applyAntennaJoints(robot, ant);
    requestRender();
  }

  function tickSleep() {
    if (!sleepPhase || sleepPhase === 'hold') return;
    const now = performance.now();
    if (sleepPhase === 'center') {
      const t = (now - sleepT0) / SLEEP_CENTER_MS;
      applySleepSample(
        mixPose(sleepFrom, INIT_HEAD_POSE, t, _sleepPose),
        mixAnt(sleepFromAnt, INIT_ANTENNAS, t),
      );
      if (t >= 1) {
        sleepPhase = 'drop';
        sleepT0 = now;
        sleepFrom = copyPose(INIT_HEAD_POSE);
        sleepFromAnt = INIT_ANTENNAS.slice();
      }
    } else if (sleepPhase === 'drop') {
      const t = (now - sleepT0) / SLEEP_DROP_MS;
      applySleepSample(
        mixPose(sleepFrom, SLEEP_HEAD_POSE, t, _sleepPose),
        mixAnt(sleepFromAnt, SLEEP_ANTENNAS, t),
      );
      if (t >= 1) sleepPhase = 'hold';
    } else if (sleepPhase === 'wake') {
      const t = (now - sleepT0) / SLEEP_WAKE_MS;
      applySleepSample(
        mixPose(sleepFrom, INIT_HEAD_POSE, t, _sleepPose),
        mixAnt(sleepFromAnt, INIT_ANTENNAS, t),
      );
      if (t >= 1) sleepPhase = null;
    }
    if (sleepPhase && sleepPhase !== 'hold') requestAnimationFrame(tickSleep);
  }

  function startWakeAnim() {
    if (sleepPhase === 'center' || sleepPhase === 'wake') {
      if (sleepPhase === 'center') sleepPhase = null;
      return;
    }
    sleepFrom = copyPose(_sleepPose);
    sleepFromAnt = (sleepPhase === 'drop' || sleepPhase === 'hold')
      ? SLEEP_ANTENNAS.slice()
      : INIT_ANTENNAS.slice();
    sleepPhase = 'wake';
    sleepT0 = performance.now();
    requestAnimationFrame(tickSleep);
  }

  function startSleepAnim() {
    sleepFrom = copyPose(lastLivePose);
    sleepFromAnt = lastLiveAnt.slice();
    sleepPhase = 'center';
    sleepT0 = performance.now();
    requestAnimationFrame(tickSleep);
  }

  function syncSleep() {
    if (robotIsSleeping()) {
      if (!sleepPhase || sleepPhase === 'wake') startSleepAnim();
    } else if (sleepPhase && sleepPhase !== 'wake') {
      startWakeAnim();
    }
  }

  // ---- WebSocket: /ws/joints ------------------------------------------------
  let ws = null;
  function connectWs() {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const url = `${proto}//${location.host}${WS_PATH}`;
    try {
      ws = new WebSocket(url);
    } catch (e) {
      console.warn('[robot_3d] ws construct failed; retry in 2s', e);
      setTimeout(connectWs, 2000);
      return;
    }
    ws.addEventListener('message', (ev) => {
      if (!robot) return;
      let data;
      try { data = JSON.parse(ev.data); } catch (e) { return; }
      // /ws/joints: { joint_positions }  |  legacy /ws/state: { signals.joint_positions }
      const jp = (data && data.joint_positions)
        || (data && data.signals && data.signals.joint_positions)
        || null;
      if (!jp) return; // watchdog absent → stay at neutral pose
      if (jp.head_pose) lastLivePose = copyPose(jp.head_pose);
      if (Array.isArray(jp.antennas) && jp.antennas.length >= 2) {
        lastLiveAnt = [jp.antennas[0], jp.antennas[1]];
      }
      // Live joints always win. A held rest pose used to ignore stand-up
      // (Sleep tab or stale sleepPhase) while the physical robot was upright.
      if (sleepPhase === 'hold' || sleepPhase === 'wake') sleepPhase = null;
      if (sleepPhase) return;
      // Prefer the direct head pose (correct head motion). Fall back to the
      // legacy leg-angle path only if no pose is streamed (older watchdog).
      if (jp.head_pose && headState) {
        applyHeadPose(headState, jp.head_pose);
      } else {
        applyHeadJoints(robot, jp.head);
      }
      applyAntennaJoints(robot, jp.antennas);
      requestRender();
    });
    ws.addEventListener('close', () => {
      ws = null;
      setTimeout(connectWs, 2000);
    });
    ws.addEventListener('error', () => {
      overlayShowFailure(); // no-op once a robot frame has rendered
      try { ws.close(); } catch (_) { /* noop */ }
    });
  }
  connectWs();

  window.addEventListener('ws-state-update', syncSleep);
  setInterval(syncSleep, 400);
  syncSleep();

  // First paint — clear color shows immediately.
  requestRender();

  // Resume on tab visible.
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) requestRender();
  });

  // Resize: prefer canvas client box; ResizeObserver catches CSS layout changes
  // (mobile stack, panel show) that window.resize alone can miss.
  function applyCanvasSize() {
    const w = canvas.clientWidth || width;
    const h = canvas.clientHeight || height;
    if (w > 0 && h > 0) {
      renderer.setSize(w, h, false);
      camera.aspect = w / h;
      camera.updateProjectionMatrix();
      requestRender();
    }
  }
  if (typeof ResizeObserver === 'function') {
    const ro = new ResizeObserver(() => applyCanvasSize());
    ro.observe(canvas);
  }
  window.addEventListener('resize', applyCanvasSize);
}


function init() {
  const canvas = document.getElementById('reachy-3d');
  if (!canvas) return;

  let booted = false;
  let bootTimer = null;

  // Puppet panel is often display:none at first paint (x-show). Booting WebGL
  // then yields a 0×0 client box and a black/stale view until a lucky resize.
  // Wait until the canvas has a real layout size AND (intersecting OR explicit
  // pointer intent on the canvas). Do NOT boot on global keydown — mode keys
  // 1–4 / H hangup would spin WebGL while the panel is still hidden.
  function canvasLaidOut() {
    return !!(canvas.clientWidth > 0 && canvas.clientHeight > 0);
  }

  function boot() {
    if (booted) return;
    if (!shouldBoot3d()) return false;
    if (!canvasLaidOut()) return false;
    booted = true;
    if (bootTimer) { clearTimeout(bootTimer); bootTimer = null; }
    try {
      bootRobot(canvas);
    } catch (e) {
      console.error('[robot_3d] init failed:', e);
      overlayShowFailure();
    }
    return true;
  }

  function scheduleBoot() {
    if (booted) return;
    if (!shouldBoot3d()) return;
    if (bootTimer) return;
    bootTimer = setTimeout(() => {
      bootTimer = null;
      if (!boot() && !booted) {
        // Still zero-size (panel hidden) — ResizeObserver / IO will retry.
      }
    }, BOOT_DELAY_MS);
  }

  // Camera poster if the robot mesh isn't on screen in ~1.5s (kiosk: immediately).
  // Size the canvas as a HUD pip *before* layout/boot so clientWidth is 228px,
  // not the full-bleed stage.
  syncKioskHud();
  armPosterFallback();

  // 1) Boot on pointer intent against the canvas itself (not document keys).
  const onCanvasInteract = () => {
    if (!shouldBoot3d()) return;
    if (canvasLaidOut()) boot();
    else scheduleBoot();
  };
  canvas.addEventListener('pointerenter', onCanvasInteract, { once: true });
  canvas.addEventListener('click', onCanvasInteract, { once: true });

  // 2) Boot once the canvas is laid out and intersecting (panel shown).
  if (typeof IntersectionObserver === 'function') {
    const io = new IntersectionObserver((entries) => {
      for (const e of entries) {
        if (e.isIntersecting && canvasLaidOut() && shouldBoot3d()) {
          scheduleBoot();
          return;
        }
      }
    });
    io.observe(canvas);
  }

  // 3) When Puppet opens (display:none → block), size flips 0 → positive.
  // ResizeObserver catches that even if IntersectionObserver already fired false.
  if (typeof ResizeObserver === 'function') {
    const ro = new ResizeObserver(() => {
      if (booted) return;
      if (canvasLaidOut() && shouldBoot3d()) scheduleBoot();
    });
    ro.observe(canvas);
  } else if (typeof IntersectionObserver !== 'function') {
    // Last-resort timer (no IO, no RO).
    setTimeout(() => { if (canvasLaidOut() && shouldBoot3d()) boot(); }, BOOT_DELAY_MS);
  }

  // Density / stage / mode flips: keep HUD vs full-viewport in sync, then boot.
  const watchBoot = () => {
    syncKioskHud();
    if (!booted && shouldBoot3d()) scheduleBoot();
  };
  try {
    new MutationObserver(watchBoot).observe(document.documentElement, {
      attributes: true, attributeFilter: ['data-stage', 'data-ui-density', 'data-overlay-puppet', 'data-r3d-popout', 'data-camera-stream'],
    });
    const shell = document.querySelector('[data-testid="glance-mode"]');
    if (shell) {
      new MutationObserver(watchBoot).observe(shell, {
        attributes: true, attributeFilter: ['data-mode'],
      });
    }
  } catch (e) {}
}

if (typeof window !== 'undefined') {
  window.reachyApplyCameraStream = applyCameraStream;
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', init, { once: true });
} else {
  init();
}
