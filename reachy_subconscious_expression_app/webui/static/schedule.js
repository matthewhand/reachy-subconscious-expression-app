(function () {
  'use strict';
  function apiFetch(p, init) {
    if (typeof window.reachyFetch === 'function') return window.reachyFetch(p, init);
    if (typeof window.labFetch === 'function') return window.labFetch(p, init);
    var u = new URL(p, location.origin);
    var tok = new URLSearchParams(location.search).get('token');
    if (tok && !u.searchParams.has('token')) u.searchParams.set('token', tok);
    return fetch(u.toString(), init);
  }

  var DAY = 1440, MIN = 15, LS_KEY = 'lab.rhythm.v1', LS_KEY2 = 'reachy-schedule.v1';
  var LANES = [
    { key: 'sleep', name: 'Sleep', sub: 'local' },
    { key: 'quiet', name: 'Quiet', sub: 'quiet hours' },
    { key: 'guard', name: 'Guard', sub: 'proposed' }
  ];
  var PRIO = { guard: 0, quiet: 1, sleep: 2 };
  var inner = document.getElementById('rh-inner');
  if (!inner) return;
  var tip = document.getElementById('rh-tip');
  var sumUl = document.getElementById('rh-summary');
  var jsonPre = document.getElementById('rh-json');
  var srEl = document.getElementById('rh-sr');
  var undoRow = document.getElementById('rh-undo');
  var tracks = {}, laneNames = {}, nowEl = null;
  var uid = 0, drag = null, cancelPending = false, derQueued = false;
  var undoStash = null, undoTimer = null;

  function defaultsRaw() {
    return {
      sleep: [{ start: 1320, end: 1440 }, { start: 0, end: 420 }],
      quiet: [{ start: 1320, end: 1440 }, { start: 0, end: 420 }],
      guard: []
    };
  }
  function normalize(raw) {
    var out = { sleep: [], quiet: [], guard: [] };
    ['sleep', 'quiet', 'guard'].forEach(function (k) {
      (Array.isArray(raw[k]) ? raw[k] : []).forEach(function (s) {
        if (s && isFinite(s.start) && isFinite(s.end) &&
            s.start >= 0 && s.end <= DAY && s.end - s.start >= MIN) {
          out[k].push({ id: 'k' + (++uid), start: Math.round(s.start), end: Math.round(s.end) });
        }
      });
    });
    return out;
  }
  function freshDefaults() { return normalize(defaultsRaw()); }
  function load() {
    try {
      var raw = localStorage.getItem(LS_KEY2) || localStorage.getItem(LS_KEY);
      return raw ? normalize(JSON.parse(raw)) : freshDefaults();
    } catch (e) { return freshDefaults(); }
  }
  function save() {
    try {
      var out = {};
      ['sleep', 'quiet', 'guard'].forEach(function (k) {
        out[k] = state[k].map(function (s) { return { start: s.start, end: s.end }; });
      });
      var blob = JSON.stringify(out);
      localStorage.setItem(LS_KEY, blob);
      localStorage.setItem(LS_KEY2, blob);
    } catch (e) {}
  }
  var state = load();

  // ---- live night-volume sync -------------------------------------------
  var liveNv = null;
  var liveLoaded = false;
  function parseHHMM(text) {
    var p = String(text || '').split(':');
    var h = parseInt(p[0], 10), m = parseInt(p[1], 10);
    if (!isFinite(h) || !isFinite(m) || h < 0 || h > 23 || m < 0 || m > 59) return null;
    return h * 60 + m;
  }
  function windowToSegs(start, end) {
    var s = parseHHMM(start), e = parseHHMM(end);
    if (s == null || e == null || s === e) return [];
    if (s < e) return [{ start: s, end: e }];
    return [{ start: s, end: DAY }, { start: 0, end: e }];
  }
  function applyLiveWindow(j) {
    liveNv = { enabled: !!j.enabled,
               start: String(j.start || ''), end: String(j.end || ''),
               volume_pct: typeof j.volume_pct === 'number' ? j.volume_pct : 20 };
    if (liveNv.enabled && liveNv.start && liveNv.end) {
      var segs = windowToSegs(liveNv.start, liveNv.end);
      var norm = normalize({ quiet: segs, sleep: segs });
      state.quiet = norm.quiet;
      state.sleep = norm.sleep;
    } else {
      state.quiet = [];
    }
    save();
    renderAll();
  }
  function curWindow() {
    var quiets = state.quiet.slice().sort(byStart);
    if (quiets.length) return nightVolume(quiets);
    var sleeps = state.sleep.slice().sort(byStart);
    return sleeps.length ? nightVolume(sleeps) : null;
  }
  function setSync(txt, color) {
    var el = document.getElementById('rh-sync');
    if (!el) return;
    el.textContent = txt;
    el.style.color = color || '';
    el.style.borderColor = color || '';
  }
  function syncChip() {
    if (!liveLoaded) { setSync('checking…', 'var(--muted)'); return; }
    if (!liveNv) { setSync('offline', 'var(--muted)'); return; }
    var cur = curWindow();
    var same = (!cur && !liveNv.enabled) ||
      (cur && liveNv.enabled &&
       cur.start === liveNv.start && cur.end === liveNv.end);
    setSync(same ? 'synced · live' : 'edited — not applied',
            same ? 'var(--ok)' : 'var(--warn)');
    if (!same) clearAppliedMsg();
  }
  function clearAppliedMsg() {
    var msgEl = document.getElementById('rh-apply-msg');
    if (msgEl && msgEl.dataset.mode === 'applied') {
      msgEl.textContent = '';
      delete msgEl.dataset.mode;
    }
  }
  function loadLive() {
    apiFetch('/night_volume').then(function (r) {
      if (!r.ok) throw 0;
      return r.json();
    }).then(function (j) {
      liveLoaded = true;
      applyLiveWindow(j);
      var msgEl = document.getElementById('rh-apply-msg');
      if (msgEl && msgEl.dataset.mode !== 'applied') msgEl.textContent = '';
      syncChip();
    }).catch(function () {
      liveLoaded = true;
      liveNv = null;
      syncChip();
    });
  }
  document.getElementById('rh-apply').addEventListener('click', function () {
    var btn = this, msgEl = document.getElementById('rh-apply-msg');
    btn.disabled = true;
    msgEl.textContent = 'applying…';
    msgEl.style.color = 'var(--muted)';
    var win = curWindow();
    var body = win
      ? { enabled: true, start: win.start, end: win.end }
      : { enabled: false };
    apiFetch('/night_volume', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    }).then(function () {
      if (liveNv) {
        liveNv.enabled = !!body.enabled;
        liveNv.start = String(body.start || '');
        liveNv.end = String(body.end || '');
      } else {
        liveNv = { enabled: !!body.enabled,
                   start: String(body.start || ''),
                   end: String(body.end || '') };
      }
      msgEl.textContent = 'applied ✓ — scheduler picks it up within a minute';
      msgEl.style.color = 'var(--ok)';
      msgEl.dataset.mode = 'applied';
      syncChip();
      loadLive();
      btn.disabled = false;
    }).catch(function (e) {
      msgEl.textContent = 'apply failed — ' + (e && e.message ? e.message : 'network');
      msgEl.style.color = 'var(--bad)';
      msgEl.dataset.mode = 'error';
      syncChip();
      btn.disabled = false;
    });
  });

  function pad(n) { return (n < 10 ? '0' : '') + n; }
  function fmt(m) { return pad(Math.floor(m / 60)) + ':' + pad(m % 60); }
  function snap(m) { return Math.round(m / MIN) * MIN; }
  function clamp(v, a, b) { return Math.max(a, Math.min(b, v)); }
  function byStart(a, b) { return a.start - b.start; }

  function findSeg(id) {
    for (var i = 0; i < LANES.length; i++) {
      var arr = state[LANES[i].key];
      for (var j = 0; j < arr.length; j++) {
        if (arr[j].id === id) return { seg: arr[j], lane: LANES[i].key };
      }
    }
    return null;
  }
  function freeGaps(lane, skipId) {
    var segs = state[lane].filter(function (s) { return s.id !== skipId; })
      .slice().sort(byStart);
    var gaps = [], cur = 0;
    segs.forEach(function (o) {
      if (o.start > cur) gaps.push([cur, o.start]);
      if (o.end > cur) cur = o.end;
    });
    if (cur < DAY) gaps.push([cur, DAY]);
    return gaps;
  }
  function placeInGap(lane, skipId, want, len) {
    var best = null, bestD = Infinity;
    freeGaps(lane, skipId).forEach(function (g) {
      if (g[1] - g[0] < len) return;
      var p = clamp(want, g[0], g[1] - len);
      var d = Math.abs(p - want);
      if (d < bestD) { bestD = d; best = p; }
    });
    return best;
  }
  function owningGap(lane, seg) {
    var g = null;
    freeGaps(lane, seg.id).forEach(function (x) {
      if (x[0] <= seg.start && seg.end <= x[1]) g = x;
    });
    return g;
  }
  function mergeIvs(list) {
    var ivs = list.slice().sort(function (a, b) { return a[0] - b[0]; });
    var out = [];
    ivs.forEach(function (iv) {
      var last = out[out.length - 1];
      if (last && iv[0] <= last[1]) last[1] = Math.max(last[1], iv[1]);
      else out.push(iv.slice());
    });
    return out;
  }
  function conflictPieces(seg, lane) {
    var hi = [];
    Object.keys(PRIO).forEach(function (k) {
      if (PRIO[k] < PRIO[lane]) {
        state[k].forEach(function (s) { hi.push([s.start, s.end]); });
      }
    });
    var pieces = [];
    mergeIvs(hi).forEach(function (iv) {
      var s = Math.max(seg.start, iv[0]), e = Math.min(seg.end, iv[1]);
      if (s < e) pieces.push([s, e]);
    });
    return pieces;
  }

  function buildRuler() {
    var host = document.getElementById('rh-ruler');
    for (var h = 0; h <= 24; h++) {
      var major = h % 3 === 0;
      var t = document.createElement('div');
      t.className = 'rh-tick' + (major ? ' rh-tick-major' : '');
      t.style.left = (h / 24 * 100) + '%';
      host.appendChild(t);
      if (major) {
        var lb = document.createElement('span');
        lb.className = 'rh-tick-label' + (h === 0 ? ' rh-tick-first' : '') +
          (h === 24 ? ' rh-tick-last' : '');
        lb.textContent = pad(h) + ':00';
        lb.style.left = (h / 24 * 100) + '%';
        host.appendChild(lb);
      }
    }
  }
  function buildLanes() {
    LANES.forEach(function (ln) {
      laneNames[ln.key] = ln.name;
      var row = document.createElement('div');
      row.className = 'rh-row rh-lane rh-lane-' + ln.key;
      var lab = document.createElement('div');
      lab.className = 'rh-lane-label';
      lab.textContent = ln.name;
      var sub = document.createElement('span');
      sub.textContent = ln.sub;
      lab.appendChild(sub);
      row.appendChild(lab);
      var tr = document.createElement('div');
      tr.className = 'rh-track';
      tr.dataset.lane = ln.key;
      tr.dataset.testid = 'lab-rhythm-lane-' + ln.key;
      tr.setAttribute('role', 'group');
      tr.setAttribute('aria-label', ln.name + ' lane, drag empty space to add a band');
      row.appendChild(tr);
      inner.appendChild(row);
      tracks[ln.key] = tr;
    });
    nowEl = document.createElement('div');
    nowEl.className = 'rh-now';
    nowEl.dataset.testid = 'lab-rhythm-now-marker';
    nowEl.setAttribute('role', 'img');
    nowEl.setAttribute('aria-label', 'Current time marker');
    inner.appendChild(nowEl);
  }

  function paintSeg(el, seg) {
    el.style.left = (seg.start / DAY * 100) + '%';
    el.style.width = ((seg.end - seg.start) / DAY * 100) + '%';
    el.querySelector('.rh-seg-time').textContent = fmt(seg.start) + '–' + fmt(seg.end);
  }
  function renderAll(focusId) {
    LANES.forEach(function (ln) {
      var tr = tracks[ln.key];
      tr.textContent = '';
      state[ln.key].slice().sort(byStart).forEach(function (seg, i) {
        var el = document.createElement('div');
        el.className = 'rh-seg';
        el.dataset.id = seg.id;
        el.dataset.testid = 'lab-rhythm-seg-' + ln.key + '-' + i;
        el.tabIndex = 0;
        el.setAttribute('role', 'button');
        el.setAttribute('aria-label', ln.name + ' ' + fmt(seg.start) + ' to ' +
          fmt(seg.end) + ', arrow keys adjust, Delete removes');
        el.style.left = (seg.start / DAY * 100) + '%';
        el.style.width = ((seg.end - seg.start) / DAY * 100) + '%';
        var tm = document.createElement('span');
        tm.className = 'rh-seg-time';
        tm.textContent = fmt(seg.start) + '–' + fmt(seg.end);
        el.appendChild(tm);
        var len = seg.end - seg.start;
        conflictPieces(seg, ln.key).forEach(function (p) {
          var h = document.createElement('div');
          h.className = 'rh-hatch';
          h.style.left = ((p[0] - seg.start) / len * 100) + '%';
          h.style.width = ((p[1] - p[0]) / len * 100) + '%';
          el.appendChild(h);
        });
        ['l', 'r'].forEach(function (side) {
          var e = document.createElement('div');
          e.className = 'rh-edge rh-edge-' + side;
          el.appendChild(e);
        });
        tr.appendChild(el);
      });
    });
    updateDerived();
    if (focusId) {
      var el = inner.querySelector('[data-id="' + focusId + '"]');
      if (el) el.focus();
    }
  }

  function nightVolume(sleeps) {
    if (!sleeps.length) return null;
    if (sleeps.length === 1 && sleeps[0].start === 0 && sleeps[0].end === DAY)
      return { start: '00:00', end: '23:59' };
    var tail = null, head = null;
    sleeps.forEach(function (s) {
      if (s.end === DAY && (!tail || s.start < tail.start)) tail = s;
      if (s.start === 0 && (!head || s.end > head.end)) head = s;
    });
    if (tail && head)
      return { start: fmt(tail.start),
               end: head.end >= DAY ? '23:59' : fmt(head.end) };
    var first = sleeps[0], last = sleeps[sleeps.length - 1];
    return { start: fmt(first.start),
             end: last.end >= DAY ? '23:59' : fmt(last.end) };
  }
  function updateDerived() {
    var sleeps = state.sleep.slice().sort(byStart);
    var quiets = state.quiet.slice().sort(byStart);
    var guards = state.guard.slice().sort(byStart);
    var toWin = function (s) { return { from: fmt(s.start), to: fmt(s.end) }; };
    var total = 0;
    (quiets.length ? quiets : sleeps).forEach(function (s) { total += s.end - s.start; });
    var qWin = nightVolume(quiets);
    var nv = qWin || nightVolume(sleeps);
    var pct = liveNv && typeof liveNv.volume_pct === 'number' ? liveNv.volume_pct : null;
    var cfg = {
      night_volume: nv
        ? { enabled: true, start: nv.start, end: nv.end,
            volume_pct: pct }
        : { enabled: false },
      autosleep_note: 'autosleep is idle-duration based (idle_s in Settings); ' +
        'not schedulable on this timeline',
      quiet_hours: nv
        ? { start: nv.start, end: nv.end, volume_pct: pct }
        : { enabled: false },
      guard_windows: { proposed: true, windows: guards.map(toWin) }
    };
    jsonPre.textContent = JSON.stringify(cfg, null, 2);
    var lines = [];
    if (total > 0) {
      lines.push('Night-volume window ' + Math.floor(total / 60) + ' h ' +
        pad(total % 60) + ' min across ' + sleeps.length +
        (sleeps.length === 1 ? ' band.' : ' bands.'));
    } else lines.push('No night volume window scheduled.');
    if (nv) {
      lines.push('Quiet hours from ' + nv.start + ' to ' + nv.end +
        (pct != null ? ' at ' + pct + '%.' : '.'));
    } else lines.push('No quiet hours.');
    lines.push(quiets.length
      ? 'Quiet-hours band ' + quiets.map(toWin).map(function (q) { return q.from + '–' + q.to; }).join(', ') + '.'
      : 'No quiet-hours band.');
    lines.push(guards.length
      ? 'Guard windows (proposed): ' + cfg.guard_windows.windows.map(function (g) { return g.from + '–' + g.to; }).join(', ') + '.'
      : 'No guard windows.');
    sumUl.textContent = '';
    lines.forEach(function (t) {
      var li = document.createElement('li');
      li.textContent = t;
      sumUl.appendChild(li);
    });
    if (!drag && srEl) srEl.textContent = lines.join(' ');
    syncChip();
  }
  function scheduleDerived() {
    if (derQueued) return;
    derQueued = true;
    requestAnimationFrame(function () { derQueued = false; updateDerived(); });
  }

  function updateNow() {
    var d = new Date();
    var m = d.getHours() * 60 + d.getMinutes() + d.getSeconds() / 60;
    nowEl.style.left = 'calc(var(--lw) + (100% - var(--lw)) * ' + (m / DAY).toFixed(6) + ')';
  }

  function xToMin(ev, track) {
    var r = track.getBoundingClientRect();
    return clamp((ev.clientX - r.left) / r.width * DAY, 0, DAY);
  }
  function paintGhost() {
    var a = Math.min(drag.a, drag.b), b = Math.max(drag.a, drag.b);
    var busy = state[drag.lane].some(function (s) { return s.start < b && a < s.end; });
    drag.ghost.style.display = 'flex';
    drag.ghost.style.left = (a / DAY * 100) + '%';
    drag.ghost.style.width = ((b - a) / DAY * 100) + '%';
    drag.ghost.style.borderColor = busy ? 'var(--bad)' : '';
    drag.ghost.style.background =
      busy ? 'rgba(255,123,123,.14)' : 'rgba(126,182,255,.16)';
    drag.ghost.style.color = busy ? 'var(--bad)' : 'var(--info)';
    drag.ghost.textContent = b - a >= MIN
      ? fmt(a) + '–' + fmt(b) + (busy ? ' · occupied — snaps to gap' : '') : '';
  }

  inner.addEventListener('pointerdown', function (ev) {
    if (drag || (ev.button !== undefined && ev.button !== 0)) return;
    var track = ev.target.closest('.rh-track');
    if (!track) return;
    var segEl = ev.target.closest('.rh-seg');
    if (segEl && !track.contains(segEl)) segEl = null;
    ev.preventDefault();
    var cap = segEl || track;
    try { cap.setPointerCapture(ev.pointerId); } catch (e) {}
    var m0 = snap(xToMin(ev, track));
    if (segEl) {
      var hit = findSeg(segEl.dataset.id);
      var edge = ev.target.closest('.rh-edge');
      drag = {
        type: 'seg',
        mode: edge ? (edge.classList.contains('rh-edge-l') ? 'l' : 'r') : 'move',
        lane: track.dataset.lane, seg: hit.seg, el: segEl, track: track,
        m0: m0, s0: hit.seg.start, e0: hit.seg.end, moved: false
      };
      segEl.classList.add('dragging');
    } else {
      var ghost = document.createElement('div');
      ghost.className = 'rh-ghost';
      ghost.dataset.testid = 'lab-rhythm-seg-create';
      track.appendChild(ghost);
      drag = { type: 'create', lane: track.dataset.lane, track: track,
               ghost: ghost, a: m0, b: m0 };
      paintGhost();
    }
  });

  inner.addEventListener('pointermove', function (ev) {
    if (!drag) return;
    var m = snap(xToMin(ev, drag.track));
    if (drag.type === 'create') {
      if (m === drag.b) return;
      drag.b = m;
      paintGhost();
      return;
    }
    var seg = drag.seg, len = drag.e0 - drag.s0;
    if (drag.mode === 'move') {
      var want = clamp(snap(drag.s0 + (m - drag.m0)), 0, DAY - len);
      var p = placeInGap(drag.lane, seg.id, want, len);
      if (p === null || p === seg.start) return;
      seg.start = p; seg.end = p + len;
    } else if (drag.mode === 'l') {
      var gl = owningGap(drag.lane, seg);
      if (!gl) return;
      var ns = clamp(Math.min(m, drag.e0 - MIN), gl[0], drag.e0 - MIN);
      if (ns === seg.start) return;
      seg.start = ns;
    } else {
      var gr = owningGap(drag.lane, seg);
      if (!gr) return;
      var ne = clamp(Math.max(m, drag.s0 + MIN), drag.s0 + MIN, gr[1]);
      if (ne === seg.end) return;
      seg.end = ne;
    }
    drag.moved = true;
    paintSeg(drag.el, seg);
    scheduleDerived();
  });

  function finishDrag() {
    if (!drag) return;
    var d = drag;
    drag = null;
    if (d.type === 'create') {
      d.ghost.remove();
      if (cancelPending) { cancelPending = false; return; }
      var a = snap(Math.min(d.a, d.b)), b = snap(Math.max(d.a, d.b));
      if (b - a >= MIN) {
        var p = placeInGap(d.lane, null, a, b - a);
        if (p !== null) {
          var seg = { id: 'k' + (++uid), start: p, end: p + (b - a) };
          state[d.lane].push(seg);
          save();
          renderAll(seg.id);
        }
      }
      return;
    }
    d.el.classList.remove('dragging');
    if (cancelPending) {
      cancelPending = false;
      d.seg.start = d.s0; d.seg.end = d.e0;
    }
    if (d.moved || d.seg.start !== d.s0) { save(); renderAll(d.seg.id); }
  }
  inner.addEventListener('pointerup', finishDrag);
  inner.addEventListener('pointercancel', finishDrag);
  addEventListener('keydown', function (ev) {
    if (drag && ev.key === 'Escape') { cancelPending = true; finishDrag(); }
  }, true);

  inner.addEventListener('dblclick', function (ev) {
    var segEl = ev.target.closest('.rh-seg');
    if (segEl) removeById(segEl.dataset.id);
  });
  function removeById(id) {
    var hit = findSeg(id);
    if (!hit) return;
    var idx = state[hit.lane].indexOf(hit.seg);
    undoStash = { lane: hit.lane, seg: hit.seg, idx: idx };
    state[hit.lane].splice(idx, 1);
    save();
    renderAll();
    showUndo();
  }
  function showUndo() {
    clearTimeout(undoTimer);
    undoRow.classList.add('show');
    undoTimer = setTimeout(function () {
      undoRow.classList.remove('show');
      undoStash = null;
    }, 6000);
  }
  document.getElementById('rh-undo-btn').addEventListener('click', function () {
    if (!undoStash) return;
    var u = undoStash;
    undoStash = null;
    clearTimeout(undoTimer);
    undoRow.classList.remove('show');
    u.seg.id = 'k' + (++uid);
    state[u.lane].splice(Math.min(u.idx, state[u.lane].length), 0, u.seg);
    save();
    renderAll(u.seg.id);
  });

  inner.addEventListener('keydown', function (ev) {
    var segEl = ev.target.closest('.rh-seg');
    if (!segEl) return;
    var hit = findSeg(segEl.dataset.id);
    if (!hit) return;
    var handled = true;
    if (ev.key === 'ArrowLeft' || ev.key === 'ArrowRight') {
      var dir = ev.key === 'ArrowLeft' ? -1 : 1;
      var seg = hit.seg, len = seg.end - seg.start;
      var want = clamp(seg.start + dir * (ev.shiftKey ? 60 : MIN), 0, DAY - len);
      var p = placeInGap(hit.lane, seg.id, want, len);
      if (p !== null && p !== seg.start) {
        seg.start = p; seg.end = p + len;
        save(); renderAll(seg.id);
      }
    } else if (ev.key === 'Delete' || ev.key === 'Backspace') {
      removeById(segEl.dataset.id);
    } else if (ev.key !== 'Enter' && ev.key !== ' ') {
      handled = false;
    }
    if (handled) ev.preventDefault();
  });

  inner.addEventListener('mousemove', function (ev) {
    var segEl = ev.target.closest('.rh-seg');
    var hit = segEl ? findSeg(segEl.dataset.id) : null;
    if (!hit) { tip.classList.remove('show'); return; }
    tip.textContent = laneNames[hit.lane] + ' · ' + fmt(hit.seg.start) + ' – ' + fmt(hit.seg.end);
    tip.style.left = Math.min(ev.clientX + 14, window.innerWidth - tip.offsetWidth - 8) + 'px';
    tip.style.top = (ev.clientY - 30) + 'px';
    tip.classList.add('show');
  });
  inner.addEventListener('mouseleave', function () { tip.classList.remove('show'); });

  function copyText(text, done) {
    function fallback() {
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand('copy'); done(); } catch (e) {}
      ta.remove();
    }
    if (navigator.clipboard && navigator.clipboard.writeText)
      navigator.clipboard.writeText(text).then(done, fallback);
    else fallback();
  }
  document.getElementById('rh-copy').addEventListener('click', function () {
    var btn = this;
    copyText(jsonPre.textContent, function () {
      var old = btn.textContent;
      btn.textContent = 'Copied';
      setTimeout(function () { btn.textContent = old; }, 1400);
    });
  });
  document.getElementById('rh-restore').addEventListener('click', function () {
    state = freshDefaults();
    save();
    renderAll();
    clearTimeout(undoTimer);
    undoStash = null;
    undoRow.classList.remove('show');
  });

  buildRuler();
  buildLanes();
  renderAll();
  updateNow();
  setInterval(updateNow, 30000);
  loadLive();
  window.addEventListener('reachy-schedule-open', function () {
    renderAll();
    updateNow();
    loadLive();
  });
})();
