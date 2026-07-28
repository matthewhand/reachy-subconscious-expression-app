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
  if (el) el.classList.add('r3d-hidden');
}

function overlayShowFailure() {
  const el = document.getElementById(OVERLAY_ID);
  if (!el || el.classList.contains('r3d-hidden')) return; // a frame made it
  el.classList.add('r3d-failed');
  el.textContent = '3D view unavailable';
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
// transform is ours to set. The daemon pose is expressed in the head's HOME
// frame (small cm-scale translations, identity at rest), so we apply it as a
// delta on the captured rest transform: head_local = restLocal · P. The 6 leg
// rods stay static — the long-deferred "leg rods float" cosmetic (M41).
//
// We target `xl_330`, the actual head-plate link: in the URDF both the `head`
// link and the two antennas hang off xl_330, so reparenting it carries the head
// shell, camera, and antennas together while the antenna joints keep rotating
// relative to it.
function findHeadLink(robot) {
  const names = ['xl_330', 'head'];
  for (const n of names) {
    if (robot.links && robot.links[n]) return robot.links[n];
  }
  let found = null;
  robot.traverse((o) => { if (!found && names.includes(o.name)) found = o; });
  return found;
}

function applyHeadPose(headState, pose) {
  if (!headState || !pose) return;
  const pos = pose.pos;
  const quat = pose.quat;
  if (!Array.isArray(pos) || pos.length < 3) return;
  if (!Array.isArray(quat) || quat.length < 4) return;
  const P = headState._scratchP;
  P.compose(
    headState._scratchV.set(pos[0], pos[1], pos[2]),
    headState._scratchQ.set(quat[0], quat[1], quat[2], quat[3]),
    headState._scratchS.set(1, 1, 1),
  );
  // head_local = restLocal · P
  headState._scratchM.multiplyMatrices(headState.restLocal, P);
  headState.link.matrix.copy(headState._scratchM);
  headState.link.updateMatrixWorld(true);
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
  renderer.setClearColor(0x111317, 1);

  const scene = new THREE.Scene();

  const camera = new THREE.PerspectiveCamera(35, width / height, 0.05, 50);
  camera.position.set(0.6, 0.4, 0.8);
  camera.lookAt(0, 0.1, 0);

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
      renderer.render(scene, camera);
      if (robot) overlayHideFirstFrame(); // first frame with the robot in it
    });
  }

  // OrbitControls (touch + mouse drag to look around).
  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enablePan = false;
  controls.enableDamping = false;
  controls.minDistance = 0.3;
  controls.maxDistance = 2.5;
  controls.target.set(0, 0.1, 0);
  controls.update();
  controls.addEventListener('change', requestRender);

  // Container for the URDF (rotated so +Z is up like ROS/URDF convention).
  const robotRoot = new THREE.Group();
  robotRoot.rotation.x = -Math.PI / 2;
  scene.add(robotRoot);

  let robot = null;
  let headState = null;

  const loader = new URDFLoader();
  // URDF references meshes by `meshes/foo.stl` — resolve those against our
  // static dir.
  loader.packages = '/static/robot-3d';
  loader.load(URDF_URL, (loaded) => {
    robot = loaded;
    resetAllJoints(robot);
    robotRoot.add(robot);

    // Reparent the head link onto robotRoot so we can pose it directly from the
    // streamed head_pose (see applyHeadPose). `.attach()` preserves the head's
    // world transform; we then capture that as its rest matrix relative to
    // robotRoot. Manual matrix control from here on.
    const headLink = findHeadLink(robot);
    if (headLink) {
      robotRoot.attach(headLink);
      headLink.matrixAutoUpdate = false;
      headState = {
        link: headLink,
        restLocal: headLink.matrix.clone(),
        _scratchP: new THREE.Matrix4(),
        _scratchM: new THREE.Matrix4(),
        _scratchV: new THREE.Vector3(),
        _scratchQ: new THREE.Quaternion(),
        _scratchS: new THREE.Vector3(1, 1, 1),
      };
    } else {
      console.warn('[robot_3d] head link not found; head will not animate');
    }

    requestRender();
  }, undefined, (err) => {
    console.error('[robot_3d] URDF load failed:', err);
    overlayShowFailure();
  });

  // ---- WebSocket: /ws/state ------------------------------------------------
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
    if (bootTimer) return;
    bootTimer = setTimeout(() => {
      bootTimer = null;
      if (!boot() && !booted) {
        // Still zero-size (panel hidden) — ResizeObserver / IO will retry.
      }
    }, BOOT_DELAY_MS);
  }

  // 1) Boot on pointer intent against the canvas itself (not document keys).
  const onCanvasInteract = () => {
    if (canvasLaidOut()) boot();
    else scheduleBoot();
  };
  canvas.addEventListener('pointerenter', onCanvasInteract, { once: true });
  canvas.addEventListener('click', onCanvasInteract, { once: true });

  // 2) Boot once the canvas is laid out and intersecting (panel shown).
  if (typeof IntersectionObserver === 'function') {
    const io = new IntersectionObserver((entries) => {
      for (const e of entries) {
        if (e.isIntersecting && canvasLaidOut()) {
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
      if (canvasLaidOut()) scheduleBoot();
    });
    ro.observe(canvas);
  } else if (typeof IntersectionObserver !== 'function') {
    // Last-resort timer (no IO, no RO).
    setTimeout(() => { if (canvasLaidOut()) boot(); }, BOOT_DELAY_MS);
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', init, { once: true });
} else {
  init();
}
