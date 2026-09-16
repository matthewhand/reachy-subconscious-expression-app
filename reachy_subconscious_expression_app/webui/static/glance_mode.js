function expressLive(cat) {
  cat = cat || { dances: [], emotions: [], audio_pick_filter: 'all', degraded: true, counts: {} };
  return {
    catalog: cat,
    kind: 'all',
    name: '',
    catalogQuery: '',
    degraded: !!(cat.degraded || (!(cat.dances||[]).length && !(cat.emotions||[]).length && !(cat.counts && cat.counts.library_total))),
    fireBusy: false,
    firePhase: '',
    firingName: '',
    previewBusy: false,
    previewing: false,
    _previewTimer: null,
    motorBusy: false,
    nudgeStep: 5,
    puppetDrawer: 'anim',
    setPuppetDrawer(id) {
      this.puppetDrawer = id;
      if (id === 'motors') this.resyncPuppetMotors();
    },
    nudgeJoints: [
      { id: 'body_yaw', label: 'Base yaw', min: -60, max: 60, group: 'Torso' },
      { id: 'head_yaw', label: 'Head yaw', min: -40, max: 40, group: 'Head' },
      { id: 'head_pitch', label: 'Head pitch', min: -25, max: 25, group: 'Head' },
      { id: 'head_roll', label: 'Head roll', min: -20, max: 20, group: 'Head' },
      { id: 'antenna_left', label: 'Antenna L', min: -80, max: 80, group: 'Antennas' },
      { id: 'antenna_right', label: 'Antenna R', min: -80, max: 80, group: 'Antennas' },
    ],
    cmdAngles: { body_yaw: 0, head_yaw: 0, head_pitch: 0, head_roll: 0, antenna_left: 0, antenna_right: 0 },
    liveAngles: { body_yaw: 0, head_yaw: 0, head_pitch: 0, head_roll: 0, antenna_left: 0, antenna_right: 0 },
    _dragJoint: null,
    _desiredLock: {},
    _jointsWs: null,
    _jointsRetry: null,
    _jointT: null,
    _pendingJoint: null,
    _lastPosted: {},
    ttsHistory: [],
    scheduleBands: [],
    scheduleNow: 'Schedule…',
    scheduleNext: '',
    scheduleNowPct: 0,
    _schedTimer: null,
    injectBusy: false,
    fireOk: null,
    res: '',
    motorRes: '',
    ttsBusy: false,
    ttsOk: null,
    ttsRes: '',
    announceOn: false,
    _url(p) {
      try {
        const u = new URL(p, location.origin);
        const t = new URLSearchParams(location.search).get('token');
        if (t && !u.searchParams.has('token')) u.searchParams.set('token', t);
        return u.toString();
      } catch (e) { return p; }
    },
    _fetch(p, init) { return fetch(this._url(p), init); },
    pool() {
      if (this.kind === 'all') {
        return [...(this.catalog.emotions || []), ...(this.catalog.dances || [])];
      }
      return (this.kind === 'dance' ? this.catalog.dances : this.catalog.emotions) || [];
    },
    syncAnnounceFromWs(st) {
      const a = st && st.header && st.header.audio;
      if (a && typeof a.announce_tts_enabled === 'boolean') {
        this.announceOn = !!a.announce_tts_enabled;
      }
    },
    normalizeTtsField() {
      const el = this.$refs && this.$refs.puppetTtsInput;
      if (!el) return;
      const t = (el.innerText || el.textContent || '').replace(/\u00a0/g, ' ').trim();
      if (!t) el.innerHTML = '';
    },
    _patchAnnounceOn() {
      this.announceOn = true;
      if (!window.__lastWsState) window.__lastWsState = {};
      if (!window.__lastWsState.header) window.__lastWsState.header = {};
      const cur = Object.assign({}, window.__lastWsState.header.audio || {});
      window.__lastWsState.header.audio = Object.assign(cur, {
        announce_tts_enabled: true,
        announce_tts_label: 'announce: on',
      });
      window.dispatchEvent(new CustomEvent('ws-state-update', {
        detail: window.__lastWsState,
      }));
    },
    async playTts() {
      if (this.busy || this.isPending()) {
        this.ttsOk = false;
        this.ttsRes = 'Wait for mode switch to finish';
        return;
      }
      this.normalizeTtsField();
      const el = this.$refs && this.$refs.puppetTtsInput;
      const text = ((el && (el.innerText || el.textContent)) || '').replace(/\u00a0/g, ' ').trim();
      if (!text) {
        this.ttsOk = false;
        this.ttsRes = 'Enter text to speak';
        return;
      }
      if (this.speakersMutedNow()) {
        this.ttsOk = false;
        this.ttsRes = 'Speakers muted (vol 0%) — turn SFX on before Speak';
        return;
      }
      this.ttsBusy = true;
      this.ttsOk = null;
      this.ttsRes = this.announceOn ? 'Speaking…' : 'Enabling Announce + speaking…';
      try {
        // arm=1 turns announce gate on when default-off (tools pad one-click).
        const fd = new FormData();
        fd.append('text', text);
        fd.append('arm', '1');
        const r = await this._fetch('/voice/preview', { method: 'POST', body: fd });
        const b = await r.json().catch(() => ({}));
        this.ttsOk = !!(r.ok && b.ok);
        if (this.ttsOk) {
          if (b.announce_armed) this._patchAnnounceOn();
          this.rememberTts(text);
          this.ttsRes = 'Spoke via ' + (b.engine_id || 'tts')
            + (b.announce_armed ? ' · Announce turned on' : '');
        } else {
          this.ttsRes = b.error || b.hint || 'Speak failed — check Voice engine';
        }
      } catch (e) {
        this.ttsOk = false;
        this.ttsRes = 'Speak failed';
      } finally {
        this.ttsBusy = false;
      }
    },
    loadTtsHistory() {
      try {
        const raw = localStorage.getItem('reachy-puppet-tts-history');
        const arr = JSON.parse(raw);
        if (!Array.isArray(arr)) { this.ttsHistory = []; return; }
        this.ttsHistory = arr.filter((x) => x && typeof x.text === 'string').slice(0, 20);
      } catch (e) { this.ttsHistory = []; }
    },
    rememberTts(text) {
      const t = (text || '').replace(/\u00a0/g, ' ').trim();
      if (!t) return;
      const rest = (this.ttsHistory || []).filter((x) => x && x.text !== t);
      this.ttsHistory = [{ text: t, ts: Date.now() }].concat(rest).slice(0, 20);
      try {
        localStorage.setItem('reachy-puppet-tts-history', JSON.stringify(this.ttsHistory));
      } catch (e) {}
    },
    async replayTts(text) {
      const el = this.$refs && this.$refs.puppetTtsInput;
      if (el) el.innerText = text;
      await this.playTts();
    },
    _schedFmt(m) {
      const n = ((Number(m) % 1440) + 1440) % 1440;
      const h = Math.floor(n / 60);
      const min = n % 60;
      return (h < 10 ? '0' : '') + h + ':' + (min < 10 ? '0' : '') + min;
    },
    _schedLabel(k) {
      if (k === 'sleep') return 'Sleep';
      if (k === 'quiet') return 'Quiet';
      if (k === 'guard') return 'Guard';
      return k || '';
    },
    loadScheduleSummary() {
      const DAY = 1440;
      let raw = null;
      try {
        raw = JSON.parse(localStorage.getItem('reachy-schedule.v1')
          || localStorage.getItem('lab.rhythm.v1') || 'null');
      } catch (e) { raw = null; }
      const src = (raw && typeof raw === 'object') ? raw : {
        sleep: [{ start: 1320, end: 1440 }, { start: 0, end: 420 }],
        quiet: [{ start: 780, end: 840 }],
        guard: [],
      };
      const bands = [];
      ['sleep', 'quiet', 'guard'].forEach((k) => {
        (Array.isArray(src[k]) ? src[k] : []).forEach((s, i) => {
          const a = Number(s && s.start);
          const b = Number(s && s.end);
          if (!isFinite(a) || !isFinite(b) || b <= a) return;
          bands.push({
            id: k + '-' + i + '-' + a,
            key: k, start: a, end: b,
            left: (a / DAY) * 100,
            width: ((b - a) / DAY) * 100,
          });
        });
      });
      this.scheduleBands = bands;
      const d = new Date();
      const now = d.getHours() * 60 + d.getMinutes();
      this.scheduleNowPct = (now / DAY) * 100;
      let cur = null;
      ['guard', 'quiet', 'sleep'].forEach((k) => {
        if (cur) return;
        bands.forEach((b) => {
          if (!cur && b.key === k && b.start <= now && now < b.end) cur = b;
        });
      });
      this.scheduleNow = cur
        ? ('Now: ' + this._schedLabel(cur.key) + ' until ' + this._schedFmt(cur.end))
        : 'Now: no window';
      let next = null;
      bands.forEach((b) => {
        if (b.start > now && (!next || b.start < next.start)) next = b;
      });
      if (!next) {
        bands.forEach((b) => {
          if (!next || b.start < next.start) next = b;
        });
        this.scheduleNext = next
          ? ('Next: ' + this._schedLabel(next.key) + ' ' + this._schedFmt(next.start) + ' (tomorrow)')
          : '';
      } else {
        this.scheduleNext = 'Next: ' + this._schedLabel(next.key)
          + ' at ' + this._schedFmt(next.start);
      }
    },
    jointGroupStart(j, idx) {
      if (!j) return false;
      if (!idx) return true;
      const prev = this.nudgeJoints[idx - 1];
      return !prev || prev.group !== j.group;
    },
    cmdAngle(id) {
      const v = this.cmdAngles && this.cmdAngles[id];
      if (v == null || Number.isNaN(Number(v))) return 0;
      return Math.round(Number(v));
    },
    liveAngle(id) {
      const v = this.liveAngles && this.liveAngles[id];
      if (v == null || Number.isNaN(Number(v))) return null;
      return Number(v);
    },
    _fmtDeg(v) {
      const n = Math.round(Number(v) || 0);
      return (n > 0 ? '+' : '') + n + '°';
    },
    isDesiredPending(id) {
      return !!(this._desiredLock && this._desiredLock[id]);
    },
    _setDesired(id, deg) {
      const v = this._clampJoint(id, deg);
      this.cmdAngles = Object.assign({}, this.cmdAngles, { [id]: v });
      this._desiredLock = Object.assign({}, this._desiredLock, { [id]: true });
      return v;
    },
    fmtDesired(id) { return this._fmtDeg(this.cmdAngle(id)); },
    fmtLiveNow(id) {
      const live = this.liveAngle(id);
      return live == null ? 'now —' : ('now ' + this._fmtDeg(live));
    },
    fmtAngle(id) {
      if (this.isDesiredPending(id)) {
        return this.fmtDesired(id) + ' · ' + this.fmtLiveNow(id);
      }
      const live = this.liveAngle(id);
      return this._fmtDeg(live == null ? this.cmdAngle(id) : live);
    },
    _jointPct(j, deg) {
      const min = Number(j.min);
      const max = Number(j.max);
      const span = max - min;
      if (!span) return 50;
      const pct = ((Number(deg) - min) / span) * 100;
      return Math.max(0, Math.min(100, pct));
    },
    cmdFillStyle(j) {
      const v = this.cmdAngle(j.id);
      const mid = this._jointPct(j, 0);
      const pct = this._jointPct(j, v);
      const left = Math.min(mid, pct);
      return { left: left + '%', width: Math.abs(pct - mid) + '%' };
    },
    liveNeedleStyle(j) {
      const live = this.liveAngles && this.liveAngles[j.id];
      const v = (live == null || Number.isNaN(Number(live))) ? this.cmdAngle(j.id) : Number(live);
      return { left: this._jointPct(j, v) + '%' };
    },
    _eulerDegFromQuat(q) {
      if (!q || q.length < 4) return null;
      let x = +q[0], y = +q[1], z = +q[2], w = +q[3];
      const n = Math.hypot(x, y, z, w);
      if (!n) return null;
      x /= n; y /= n; z /= n; w /= n;
      const roll = Math.atan2(2 * (w * x + y * z), 1 - 2 * (x * x + y * y));
      const pitch = Math.asin(Math.max(-1, Math.min(1, 2 * (w * y - z * x))));
      const yaw = Math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z));
      const d = 180 / Math.PI;
      return { roll: roll * d, pitch: pitch * d, yaw: yaw * d };
    },
    jointsToAngles(jp) {
      const out = Object.assign({}, this.liveAngles || {});
      const head = jp && jp.head;
      if (Array.isArray(head) && head.length) out.body_yaw = head[0] * 180 / Math.PI;
      const ants = jp && jp.antennas;
      if (Array.isArray(ants) && ants.length >= 2) {
        // SDK antennas = [right, left]; +deg = raise (right motor is negated).
        out.antenna_right = -ants[0] * 180 / Math.PI;
        out.antenna_left = ants[1] * 180 / Math.PI;
      }
      const e = this._eulerDegFromQuat(jp && jp.head_pose && jp.head_pose.quat);
      if (e) {
        out.head_roll = e.roll;
        out.head_pitch = e.pitch;
        // Neck-relative: daemon quat is world look (includes torso yaw).
        let rel = e.yaw - (out.body_yaw || 0);
        rel = ((rel + 180) % 360 + 360) % 360 - 180;
        out.head_yaw = rel;
      }
      return out;
    },
    applyLiveAngles(angles) {
      if (!angles) return;
      this.liveAngles = Object.assign({}, this.liveAngles, angles);
      const next = Object.assign({}, this.cmdAngles);
      const lock = Object.assign({}, this._desiredLock);
      (this.nudgeJoints || []).forEach((j) => {
        if (this._dragJoint === j.id) return;
        if (angles[j.id] == null || Number.isNaN(Number(angles[j.id]))) return;
        const live = Number(angles[j.id]);
        if (lock[j.id]) {
          if (Math.abs(live - this.cmdAngle(j.id)) <= 1.75) {
            delete lock[j.id];
            next[j.id] = live;
          }
          return;
        }
        next[j.id] = live;
      });
      this.cmdAngles = next;
      this._desiredLock = lock;
    },
    resyncDesiredFromLive() {
      // UI-only: copy live motor angles into desired/cmd without nudging.
      const next = Object.assign({}, this.liveAngles || {});
      (this.nudgeJoints || []).forEach((j) => {
        if (next[j.id] == null || Number.isNaN(Number(next[j.id]))) {
          next[j.id] = this.cmdAngle(j.id);
        } else {
          next[j.id] = Number(next[j.id]);
        }
      });
      this._desiredLock = {};
      this.cmdAngles = next;
    },
    async resyncPuppetMotors() {
      await this.loadPose();
      this.resyncDesiredFromLive();
    },
    connectJointsWs() {
      if (this._jointsRetry) { clearTimeout(this._jointsRetry); this._jointsRetry = null; }
      const prev = this._jointsWs;
      this._jointsWs = null;
      if (prev) { try { prev.close(); } catch (e) {} }
      let url;
      try {
        url = this._url('/ws/joints').replace(/^https:/i, 'wss:').replace(/^http:/i, 'ws:');
      } catch (e) { return; }
      let ws;
      try { ws = new WebSocket(url); } catch (e) { return; }
      this._jointsWs = ws;
      ws.addEventListener('message', (ev) => {
        let data;
        try { data = JSON.parse(ev.data); } catch (e) { return; }
        const jp = (data && data.joint_positions) || null;
        if (!jp) return;
        this.applyLiveAngles(this.jointsToAngles(jp));
      });
      ws.addEventListener('close', () => {
        if (this._jointsWs !== ws) return;
        this._jointsWs = null;
        this._jointsRetry = setTimeout(() => this.connectJointsWs(), 2000);
      });
    },
    disconnectJointsWs() {
      if (this._jointsRetry) { clearTimeout(this._jointsRetry); this._jointsRetry = null; }
      const ws = this._jointsWs;
      this._jointsWs = null;
      if (!ws) return;
      try { ws.close(); } catch (e) {}
    },
    async loadPose() {
      try {
        const r = await this._fetch('/control/pose');
        const j = await r.json().catch(() => ({}));
        if (!(r.ok && j.ok)) return;
        if (j.live) this.applyLiveAngles(j.live);
        else if (j.pose) this.applyLiveAngles(j.pose);
      } catch (e) {}
    },
    beginJointDrag(id) { this._dragJoint = id; },
    endJointDrag(id) {
      if (this._dragJoint === id) this._dragJoint = null;
    },
    onJointSlider(id, raw) {
      const deg = Number(raw);
      if (Number.isNaN(deg)) return;
      this._dragJoint = id;
      this._setDesired(id, deg);
      clearTimeout(this._jointT);
      this._jointT = setTimeout(() => this.commitJoint(id, deg), 120);
    },
    _clampJoint(id, deg) {
      const spec = (this.nudgeJoints || []).find((j) => j.id === id);
      if (!spec) return deg;
      return Math.max(spec.min, Math.min(spec.max, deg));
    },
    _nudgeGuardNote() {
      return (this.guardEngaged || this.liveMode === 'guard')
        ? 'queued — Guard holds motors' : '';
    },
    _applyPoseResponse(pose, edited) {
      if (!pose) return;
      const keys = edited ? [edited] : Object.keys(pose);
      const patch = {};
      keys.forEach((k) => {
        if (pose[k] != null && !Number.isNaN(Number(pose[k]))) patch[k] = Number(pose[k]);
      });
      this.cmdAngles = Object.assign({}, this.cmdAngles, patch);
      this._lastPosted = Object.assign({}, this._lastPosted, patch);
    },
    async commitJoint(id, raw) {
      if (Number.isNaN(Number(raw))) return;
      const deg = this._setDesired(id, Number(raw));
      if (this.motorsRestBlocked()) { this.motorRes = 'E-stop — clear before motion'; return; }
      if (this._lastPosted[id] != null && Math.abs(this._lastPosted[id] - deg) < 0.51) return;
      if (this.motorBusy) {
        this._pendingJoint = { id: id, deg: deg };
        return;
      }
      this.motorBusy = true;
      try {
        if (!(await this.ensureAwakeForMotion())) { this.motorRes = 'Could not wake motors'; return; }
        const r = await this._fetch('/control/nudge', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ joint: id, deg: deg }),
        });
        const j = await r.json().catch(() => ({}));
        if (r.ok && j.ok) {
          this._applyPoseResponse(j.pose, id);
          const note = this._nudgeGuardNote();
          this.motorRes = note || (id + ' ' + (deg > 0 ? '+' : '') + Math.round(deg) + '°');
        } else {
          this.motorRes = j.error || 'nudge failed';
        }
      } catch (e) {
        this.motorRes = 'network/HTTP failed';
      } finally {
        this.motorBusy = false;
        const p = this._pendingJoint;
        this._pendingJoint = null;
        if (p && (p.id !== id || Math.abs(p.deg - deg) >= 0.51)) {
          this.commitJoint(p.id, p.deg);
        }
      }
    },
    visible() {
      // Name substring via catalogQuery (contenteditable; live pages forbid <input>).
      // SFX on/off is the pad Sound Effects toggle, not a catalog split.
      let all = this.pool();
      const q = (this.catalogQuery || '').trim().toLowerCase();
      if (q) all = all.filter(e => ((e && e.name) || '').toLowerCase().includes(q));
      return all;
    },
    pick(e) { 
      if (this.name === e.name) {
        this.name = '';
        this.previewing = false;
        this._stopAvatarPreview();
      } else {
        this.name = e.name;
      }
      this.res = ''; 
      this.fireOk = null; 
    },
    _stopAvatarPreview() {
      if (this._previewTimer) {
        try { clearTimeout(this._previewTimer); } catch (e) {}
        this._previewTimer = null;
      }
      try {
        if (typeof window.reachyStopPreview === 'function') window.reachyStopPreview();
      } catch (e) {}
    },
    _playAvatarPreview(frames, durationS) {
      this._stopAvatarPreview();
      if (!frames || !frames.length) return false;
      try {
        if (typeof window.reachyPlayPreview !== 'function') return false;
        window.reachyPlayPreview(frames, durationS);
      } catch (e) {
        return false;
      }
      const lastT = frames[frames.length - 1] && frames[frames.length - 1].t;
      const ms = Math.max(250, Math.round((durationS || lastT || 0) * 1000) + 80);
      this._previewTimer = setTimeout(() => {
        this.previewing = false;
        this._previewTimer = null;
      }, ms);
      return true;
    },
    async ensureAwakeForMotion() {
      // Sleep stops the subconscious; wake body-only so a queued desire can
      // run. Guard stays engaged — the desire is held until patrol yields.
      try {
        if (window.Alpine && Alpine.$data(document.body).killPending) return false;
      } catch (e) {}
      const sleeping = this.liveMode === 'sleep' || this.robotState === 'sleeping';
      if (!sleeping) return true;
      try {
        const params = new URLSearchParams({ conversation: 'false', reason: 'puppet' });
        const r = await this._fetch('/wake', {
          method: 'POST',
          headers: { 'content-type': 'application/x-www-form-urlencoded' },
          body: params.toString(),
        });
        const j = await r.json().catch(() => ({}));
        return !!(r.ok && j.ok !== false);
      } catch (e) {
        return false;
      }
    },
    pickRandom() {
      const pool = this.visible();
      if (!pool.length) return null;
      return pool[Math.floor(Math.random() * pool.length)];
    },
    async play(mode) {
      if (!this.name) {
        if (mode === 'preview') return;
        const e = this.pickRandom();
        if (!e || !e.name) { this.res = 'No primitives'; return; }
        this.name = e.name;
      }
      const isPreview = mode === 'preview';
      if (!isPreview) {
        this.previewing = false;
        this._stopAvatarPreview();
      }
      if (!isPreview && (this.fireBusy || this.previewBusy)) return;
      // One motor owner: enqueue. Guard holds the move; Sleep wakes body-only
      // first so the subconscious can drain. E-stop still refuses.
      if (!isPreview && this.motorsRestBlocked()) {
        this.fireOk = false; this.res = 'E-stop — clear before motion'; return;
      }
      if (!isPreview && !(await this.ensureAwakeForMotion())) {
        this.fireOk = false;
        this.res = this.res || 'Could not wake motors for puppet';
        return;
      }
      if (isPreview) {
        this.previewBusy = true;
        this.res = 'previewing: ' + this.name + '…';
      } else {
        this.fireBusy = true;
        this.firingName = this.name;
        this.firePhase = 'firing';
        this.res = 'firing: ' + this.name + '…';
      }
      this.fireOk = null;
      try {
        let r, b;
        if (isPreview) {
          r = await this._fetch('/express/preview', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              intent: 'acknowledge', prosody: 'calm',
              primitives: [this.name], intensity: 0.5,
            }),
          });
          b = await r.json();
          this.fireOk = !!(r.ok && b.ok);
          this.previewing = !!this.fireOk;
          if (this.fireOk) {
            const played = this._playAvatarPreview(b.frames, b.duration_s);
            // Preview is one-shot on the avatar. Fire never starts this player.
            this.res = played
              ? ('preview: ' + (b.sequence || [this.name]).join(' → '))
              : ('preview resolved, avatar idle — ' + (b.sequence || [this.name]).join(' → '));
          } else {
            this.res = b.error || 'preview failed';
          }
        } else {
          this.previewing = false;
          let actualKind = this.kind;
          if (actualKind === 'all') {
            actualKind = (this.catalog.emotions || []).some(x => x.name === this.name) ? 'emotion' : 'dance';
          }
          r = await this._fetch('/express/' + actualKind + '/' + encodeURIComponent(this.name), {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ prosody: 'calm', intensity: 0.5 }),
          });
          b = await r.json();
          this.fireOk = !!(r.ok && b.ok);
          if (this.fireOk) {
            this.firePhase = 'queued';
            this.syncFireFromWs(window.__lastWsState);
            if (this.firePhase === 'queued') {
              this.res = (this.guardEngaged || this.liveMode === 'guard')
                ? ('queued: ' + this.firingName + ' — Guard holds motors')
                : ('queued: ' + this.firingName);
            }
          } else {
            this.firePhase = '';
            this.firingName = '';
            this.res = b.error || 'fire failed';
          }
        }
      } catch (e) {
        this.fireOk = false;
        this.firePhase = '';
        this.firingName = '';
        this.res = 'network/HTTP failed';
      } finally {
        this.fireBusy = false;
        this.previewBusy = false;
      }
    },
    _livePrimitive(st) {
      const sig = st && st.signals;
      const mc = (sig && sig.motor_controller) || (st && st.subconscious) || null;
      const p = mc && (mc.current_primitive || mc.current_motion);
      return p ? String(p) : '';
    },
    _fireRemaining(st) {
      const mc = st && st.signals && st.signals.motor_controller;
      const rem = mc && mc.remaining_s;
      if (rem == null || Number.isNaN(Number(rem)) || Number(rem) <= 0) return '';
      return ' · ' + Math.ceil(Number(rem)) + 's';
    },
    _primMatchesFire(prim) {
      const n = (this.firingName || '').toLowerCase();
      if (!n || !prim) return false;
      const p = String(prim).toLowerCase();
      return p === n || p.indexOf(n) >= 0 || n.indexOf(p) >= 0;
    },
    fireStatusClass() {
      if (this.fireOk === false) return 't-danger';
      if (this.firePhase === 'playing' || this.firePhase === 'firing') return 't-info';
      return 'muted';
    },
    syncFireFromWs(st) {
      if (!this.firingName) return;
      const prim = this._livePrimitive(st);
      const playing = this._primMatchesFire(prim);
      if (playing) {
        this.firePhase = 'playing';
        this.fireOk = true;
        this.res = 'playing: ' + (prim || this.firingName) + this._fireRemaining(st);
        return;
      }
      if (this.firePhase === 'playing') {
        this.firePhase = 'done';
        this.res = 'done: ' + this.firingName;
        this.firingName = '';
      }
    },
    async nudgeJoint(joint, dir) {
      if (this.motorsRestBlocked()) { this.motorRes = 'E-stop — clear before motion'; return; }
      const delta = (Number(this.nudgeStep) || 5) * (dir < 0 ? -1 : 1);
      const live = this.liveAngle(joint);
      const from = this.isDesiredPending(joint)
        ? this.cmdAngle(joint)
        : (live == null ? this.cmdAngle(joint) : live);
      const expect = this._setDesired(joint, from + delta);
      if (this.motorBusy) {
        this._pendingJoint = { id: joint, deg: expect };
        this.motorRes = (joint || '') + ' → ' + this._fmtDeg(expect);
        return;
      }
      this.motorBusy = true;
      try {
        if (!(await this.ensureAwakeForMotion())) { this.motorRes = 'Could not wake motors'; return; }
        const r = await this._fetch('/control/nudge', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ joint: joint, deg: expect }),
        });
        const j = await r.json().catch(() => ({}));
        if (r.ok && j.ok) {
          this._applyPoseResponse(j.pose, joint);
          const note = this._nudgeGuardNote();
          this.motorRes = note || ((joint || '') + ' → ' + this._fmtDeg(expect));
        } else {
          this.motorRes = j.error || 'nudge failed';
        }
      } catch (e) {
        this.motorRes = 'network/HTTP failed';
      } finally {
        this.motorBusy = false;
        const p = this._pendingJoint;
        this._pendingJoint = null;
        if (p && (p.id !== joint || Math.abs(p.deg - expect) >= 0.51)) {
          this.commitJoint(p.id, p.deg);
        }
      }
    },
    async resetHead() {
      if (this.motorBusy) return;
      if (this.motorsRestBlocked()) { this.motorRes = 'E-stop — clear before motion'; return; }
      this.motorBusy = true;
      try {
        if (!(await this.ensureAwakeForMotion())) { this.motorRes = 'Could not wake motors'; return; }
        const r = await this._fetch('/control/reset_head', { method: 'POST' });
        const j = await r.json().catch(() => ({}));
        const ok = !!(r.ok && j.ok);
        this.motorRes = ok ? 'reset head' : (j.error || 'reset head err');
        if (ok) {
          const z = { body_yaw: 0, head_yaw: 0, head_pitch: 0, head_roll: 0, antenna_left: 0, antenna_right: 0 };
          this.cmdAngles = Object.assign({}, z);
          this._desiredLock = { head_yaw: true, head_pitch: true, head_roll: true };
          this._lastPosted = Object.assign({}, z);
        }
      } catch (e) {
        this.motorRes = 'network/HTTP failed';
      } finally {
        this.motorBusy = false;
      }
    },
    async stand() {
      if (this.motorBusy) return;
      if (this.motorsRestBlocked()) { this.motorRes = 'E-stop — clear before motion'; return; }
      this.motorBusy = true;
      try {
        if (!(await this.ensureAwakeForMotion())) { this.motorRes = 'Could not wake motors'; return; }
        const r = await this._fetch('/control/stand_up_straight', { method: 'POST' });
        const j = await r.json().catch(() => ({}));
        const ok = !!(r.ok && j.ok);
        this.motorRes = ok
          ? ((this.guardEngaged || this.liveMode === 'guard')
              ? 'stand queued — plays when Guard releases'
              : 'stand queued')
          : (j.error || 'stand err');
      } catch (e) {
        this.motorRes = 'network/HTTP failed';
      } finally {
        this.motorBusy = false;
      }
    },
    fireBlockReason() {
      try {
        if (typeof this.motorsRestBlocked === 'function' && this.motorsRestBlocked()) {
          return 'E-stop — clear before motion';
        }
      } catch (e) {}
      return '';
    },
    motorsRestBlocked() {
      /* Only e-stop refuses. Sleep wakes body-only; Guard queues. */
      try {
        if (window.Alpine && Alpine.$data(document.body).killPending) return true;
        const st = window.__lastWsState;
        return !!(st && st.subconscious && st.subconscious.estop_pending);
      } catch (e) { return false; }
    },
    speakersMutedNow() {
      try {
        const a = window.__lastWsState && window.__lastWsState.header
          && window.__lastWsState.header.audio;
        return !!(a && (a.speakers_muted || (a.animation_sound_enabled === false && a.pre_silent_volume != null)));
      } catch (e) { return false; }
    },
    async simulateWake() {
      if (this.injectBusy) return;
      this.injectBusy = true;
      try {
        try {
          if (!window.confirm('Inject LIVE wake? This can start a real conversation on the robot.')) {
            this.motorRes = 'inject cancelled';
            this.wakeMsg = 'inject cancelled';
            this.wakeOk = false;
            return;
          }
        } catch (e) {}
        // Prefer Sleep-pad default / first listening word; empty → server picks armed head.
        const armed = Array.isArray(this.wakeArmed) ? this.wakeArmed : [];
        const model = this.wakeDefault || armed[0] || '';
        const fd = new FormData(); fd.append('model', model);
        const r = await this._fetch('/simulate/wake', { method: 'POST', body: fd });
        const b = await r.json().catch(() => ({}));
        const ok = !!(r.ok && b.ok);
        this.motorRes = ok ? 'inject wake ok (live — may open chat)' : 'inject wake fail';
        this.wakeOk = ok;
        this.wakeMsg = this.motorRes;
      } catch (e) {
        this.motorRes = 'inject wake fail';
        this.wakeOk = false;
        this.wakeMsg = this.motorRes;
      } finally {
        this.injectBusy = false;
      }
    },
    async simulateText() {
      if (this.injectBusy) return;
      this.injectBusy = true;
      try {
        let text = 'hello from puppet';
        try {
          const typed = window.prompt('Inject text (live control channel)', text);
          if (typed === null) { this.motorRes = 'inject cancelled'; return; }
          text = (typed || '').trim() || text;
        } catch (e) {}
        const fd = new FormData();
        fd.append('text', text); fd.append('role', 'user');
        const r = await this._fetch('/simulate/text', { method: 'POST', body: fd });
        const b = await r.json().catch(() => ({}));
        this.motorRes = (r.ok && b.ok) ? 'inject text ok (live)' : 'inject text fail';
      } catch (e) {
        this.motorRes = 'inject text fail';
      } finally {
        this.injectBusy = false;
      }
    },
  };
}

function operatingMode(cat, initialMode, modePinned, initialLiveMode) {
  const puppet = expressLive(cat);
  const start = initialMode || 'active';
  // Confirmed lifecycle only (null when guardian missing/unknown). Panel
  // default (start) is separate — never seed liveMode from panel alone.
  const liveSeed = (initialLiveMode === 'sleep' || initialLiveMode === 'active'
    || initialLiveMode === 'guard') ? initialLiveMode : null;
  return {
    ...puppet,
    mode: start === 'puppet' ? (liveSeed || 'active') : start,
    puppetToolsOpen: start === 'puppet' || (typeof reachyOverlay !== 'undefined' && reachyOverlay.isOn('puppet')),
    padView: (start === 'guard' ? 'guard'
      : (start === 'puppet' ? 'puppet'
        : (start === 'sleep' ? 'sleep' : 'statue'))),
    liveMode: liveSeed,
    desiredMode: null,
    modePinned: !!modePinned,
    busy: false,
    msg: null,
    sfxEnabled: false,
    wakewordEnabled: true,
    objectDetectionEnabled: (function () {
      try {
        return document.documentElement.getAttribute('data-detect-overlay') !== 'off'
          && localStorage.getItem('reachy-detect-overlay') !== 'off';
      } catch (e) { return true; }
    })(),
    chatEnabled: true,
    chatBusy: false,
    cameraStreamOn: (function () {
      try { return document.documentElement.getAttribute('data-camera-stream') !== 'off'; }
      catch (e) { return true; }
    })(),
    cameraStreamBusy: false,
    robotState: null,
    activeAgentRuns: [],
    runningAgentsCount: 0,
    personaName: null,
    personaId: null,
    personaBusy: false,
    personaMsg: null,
    personaPickerOpen: false,
    personaList: [],
    personaListErr: null,
    guardEngaged: false,
    guardStreamKey: 0,
    guardStreamErr: false,
    guardLatest: null,
    guardLatestDet: null,
    guardPoll: null,
    _guardFrameId: null,
    lockedOn: false,
    trackedLabel: null,
    panBusy: false,
    panMsg: null,
    patrolEnabled: true,
    patrolBusy: false,
    patrolMsg: null,
    headPitch: null,
    pitchBusy: false,
    pitchMsg: null,
    notifyExpression: true,
    notifyExpressionBusy: false,
    notifyExpressionMsg: null,
    // Sleep-panel wake-word pad (armed set + mic master). Full engine/threshold
    // editor stays on Settings → Wake words (live pages forbid form controls).
    wakeArmed: [],
    wakeAvailable: [],
    wakeDefault: null,
    wakeLibrary: null,
    wakeSource: null,
    wakeBroken: {},
    wakeStopWord: 'stop',
    wakeRoutes: {},       // name -> {kind, label, short}
    wakeActionWords: {},  // {help, guard} model ids
    wakeListening: true,
    wakeBusy: false,
    _wakeLockedPrev: null,
    wakeMsg: null,
    wakeOk: null,
    wakeDirty: false,
    _wakeLoadGen: 0,
    _pendingSince: null,
    _pendingTimer: null,
    _wakeBeforeUnload: null,
    hud() {
      // Sensor dock is nested x-data; announce/volume live on <body>.
      try {
        if (window.reachyHud) return window.reachyHud;
        if (window.Alpine && typeof Alpine.$data === 'function') {
          return Alpine.$data(document.body) || {};
        }
      } catch (e) {}
      return {};
    },
    init() {
      this.hydrateFromWs();
      this.syncAnnounceFromWs(window.__lastWsState);
      this.startGuardPollIfNeeded();
      if (!window.__lastWsState) this.refreshFromState();
      this.loadCurrentPersona();
      this.loadNotifyExpression();
      this.loadWakePad();
      this.loadTtsHistory();
      this.loadPose();
      this.connectJointsWs();
      this.loadScheduleSummary();
      this.loadPadToggles();
      if (this._schedTimer) clearInterval(this._schedTimer);
      this._schedTimer = setInterval(() => this.loadScheduleSummary(), 30000);
      // Dirty listening-set: warn on full page leave (mode tabs use selectMode confirm).
      this._wakeBeforeUnload = (e) => {
        if (!this.wakeDirty) return;
        e.preventDefault();
        e.returnValue = '';
      };
      try { window.addEventListener('beforeunload', this._wakeBeforeUnload); } catch (e) {}
      this._onOverlay = (ev) => {
        if (!ev || !ev.detail) return;
        if (ev.detail.name === 'puppet') {
          this.puppetToolsOpen = !!ev.detail.on;
          if (!ev.detail.on) this.syncCompactOverlay(this.mode, { dismiss: true });
        }
      };
      try { window.addEventListener('reachy-overlay', this._onOverlay); } catch (e) {}
      if (start === 'puppet') {
        try { if (window.reachyOverlay) window.reachyOverlay.set('puppet', true); } catch (e) {}
      }
      this.syncCompactOverlay(this.mode);
    },
    destroy() {
      this._stopAvatarPreview();
      this.disconnectJointsWs();
      if (this._jointT) { clearTimeout(this._jointT); this._jointT = null; }
      if (this._schedTimer) { clearInterval(this._schedTimer); this._schedTimer = null; }
      this.stopGuardPoll();
      this._clearPendingWatch();
      if (this._wakeBeforeUnload) {
        try { window.removeEventListener('beforeunload', this._wakeBeforeUnload); } catch (e) {}
        this._wakeBeforeUnload = null;
      }
      if (this._onOverlay) {
        try { window.removeEventListener('reachy-overlay', this._onOverlay); } catch (e) {}
        this._onOverlay = null;
      }
    },
    guardStreamSrc() {
      if (!this.guardEngaged || this.mode !== 'guard') return '';
      return this._url('/guard/stream?t=' + this.guardStreamKey);
    },
    reloadStream() {
      this.guardStreamErr = false;
      this.guardStreamKey = Date.now();
    },
    onModeHotkey(detail) {
      if (detail && detail.key === '4') {
        this.togglePuppetTools();
        return;
      }
      const map = { '1': 'sleep', '2': 'active', '3': 'guard' };
      const m = detail && map[detail.key];
      if (m) this.selectMode(m);
    },
    syncCompactOverlay(mode, opts) {
      const ov = window.reachyOverlay;
      if (!ov || typeof ov.isCompact !== 'function' || !ov.isCompact()) return;
      const dismiss = !!(opts && opts.dismiss);
      const m = mode || this.mode;
      const puppetOpen = !dismiss && (!!this.puppetToolsOpen || ov.focus() === 'puppet');
      if (puppetOpen) {
        this.puppetToolsOpen = true;
        ov.set('puppet', true, { auto: true });
        return;
      }
      if (m === 'sleep') ov.set('modes', true, { auto: true });
      else if (m === 'guard') ov.set('guard', true, { auto: true });
      else if (m === 'active' && !dismiss) {
        this.puppetToolsOpen = true;
        ov.set('puppet', true, { auto: true });
      }
    },
    togglePuppetTools() {
      const next = !this.puppetToolsOpen;
      this.puppetToolsOpen = next;
      try {
        if (window.reachyOverlay) window.reachyOverlay.set('puppet', next);
      } catch (e) {}
      if (next) this.resyncPuppetMotors();
      if (!next) this.syncCompactOverlay(this.mode, { dismiss: true });
      this.$nextTick(() => {
        try {
          if (document.documentElement.getAttribute('data-stage') === 'kiosk') return;
        } catch (e) {}
        const el = document.querySelector('[data-testid="panel-puppet"]');
        if (el && typeof window.reachyMakeDraggable === 'function') {
          window.reachyMakeDraggable(el);
        }
      });
    },
    consequenceLine() {
      // Tips folded into unifiedStatus(); kept for callers / tests.
      const m = this.mode;
      if (m === 'sleep') return 'Sleep: de-energizes motors · ends chat · wake-word only';
      if (m === 'active') return 'Active: wake + open conversation · chat lives here only';
      if (m === 'guard') return 'Guard: camera patrol · ends chat · base may pan';
      if (m === 'puppet') return 'Puppet tools: ends chat · frees motors for Fire (not a lifecycle)';
      return '';
    },
    /* Priority: error → switching → context (tip folded in). */
    statusTone() {
      if (this.msg) {
        const m = String(this.msg);
        if (/fail|error|err\b|could not|rejected|blocked|offline/i.test(m)
            && !/requested|waiting|starting|switching|hang-up requested/i.test(m)) {
          return 'error';
        }
      }
      if (this.busy || this.isPending()) return 'switching';
      if (this.msg && /fail|error|err\b|could not|rejected/i.test(String(this.msg))) return 'error';
      return 'context';
    },
    unifiedStatus() {
      // error / operator msg first
      if (this.msg) return this.msg;
      // switching
      if (this.isPending()) {
        return 'Going to ' + this.desiredMode + '… (now: ' + (this.liveMode || '?') + ')';
      }
      if (this.busy) return 'Mode switch in progress…';
      // context: panel/robot strip + mode tip
      const strip = this.modeStatusStrip();
      const tip = this.consequenceLine();
      if (strip && tip) {
        // Avoid repeating the mode name twice when strip already names it.
        if (tip.toLowerCase().indexOf((this.mode || '').toLowerCase()) === 0) {
          const rest = tip.replace(/^[^:]+:\s*/, '');
          if (rest && strip.toLowerCase().indexOf(rest.toLowerCase()) < 0) {
            return strip + ' · ' + rest;
          }
        }
        return strip + ' · ' + tip;
      }
      return strip || tip || '';
    },
    _chatAllowed() {
      if (this.chatEnabled === false) return false;
      try {
        const b = window.Alpine && Alpine.$data(document.body);
        if (b && b.chatEnabled === false) return false;
      } catch (e) {}
      return true;
    },
    wakeLockedByChat() {
      return this.chatLive();
    },
    wakeListeningShown() {
      return !!this.wakeListening && !this.wakeLockedByChat();
    },
    chatLive() {
      // In-call only. conscious.alive is the conv-loop heartbeat (always on
      // while Active+chat-gate). Do not treat that as a live turn — it locked
      // the wake toggle and made Chat look stuck.
      try {
        const st = window.__lastWsState
          || (window.Alpine && Alpine.$data(document.body)
              && Alpine.$data(document.body).wsState);
        const c = st && st.conscious;
        if (c && c.session_id) return true;
      } catch (e) {}
      const s = (this.robotState || '').toLowerCase();
      return s === 'thinking' || s === 'speaking' || s === 'conversing' || s === 'muted';
    },
    /** Confirmed live lifecycle (not unknown/empty/offline). */
    lifecycleConfirmed() {
      const s = (this.robotState || '').toLowerCase();
      if (!s || s === 'unknown') return false;
      if (!this.liveMode) return false;
      try {
        const body = Alpine.$data(document.body);
        // No live WS → never paint NOW / confirmed lifecycle (stale snapshot).
        // _wsEverOk distinguishes never-connected vs reconnecting for copy only.
        if (body && body.wsConnected === false) return false;
      } catch (e) {}
      return true;
    },
    activeLiveChipClass() {
      if (this.chatLive()) return 'chip--awake chip--state-listening';
      const s = (this.robotState || '').toLowerCase();
      if (!s || s === 'unknown' || !this.liveMode) return ''; // neutral, not chip--awake
      if (s === 'sleeping' || this.liveMode === 'sleep') return 'chip--sleeping';
      if (this.guardEngaged || this.liveMode === 'guard') return 'chip--guard';
      return 'chip--awake';
    },
    activeStateLabel() {
      if (this.guardEngaged || this.liveMode === 'guard') return 'guard';
      const s = (this.robotState || '').toLowerCase();
      if (!s || s === 'unknown') return s || 'unknown';
      if (s === 'idle') return 'awake';
      if (s === 'sleeping') return 'sleeping';
      if (s === 'listening') return 'listening';
      if (s === 'thinking' || s === 'conversing') return 'thinking';
      if (s === 'speaking') return 'speaking';
      if (s === 'muted') return 'muted';
      return s;
    },
    activeHint() {
      const s = (this.robotState || '').toLowerCase();
      // Unknown/offline before any Awake copy (honesty).
      if (!s || s === 'unknown' || !this.liveMode) {
        return 'Lifecycle unknown/offline — waiting for guardian';
      }
      if (this.chatLive()) {
        return 'In conversation — Hang up ends chat, robot stays awake';
      }
      if (this.guardEngaged || this.liveMode === 'guard') {
        return 'Guard holds chat — exit Guard or stay here after Active';
      }
      if (this.liveMode === 'sleep' || s === 'sleeping') {
        return 'Sleeping — use Active tab or a wake word';
      }
      if (this.liveMode === 'active' || s === 'idle') {
        return 'Awake, not chatting — speak when ready; Hang up is idle until a chat starts';
      }
      return 'Conversation controls for the Active lifecycle';
    },
    activeLiveEmptyVisible() {
      if (this.chatLive()) return false;
      const s = (this.robotState || '').toLowerCase();
      if (!s || s === 'unknown' || !this.liveMode) return true;
      return this.liveMode === 'active' || s === 'idle';
    },
    activeLiveEmptyCopy() {
      const s = (this.robotState || '').toLowerCase();
      if (!s || s === 'unknown' || !this.liveMode) {
        return 'Lifecycle unknown/offline — not confirmed awake. Waiting for guardian.';
      }
      return 'Awake — not chatting. Speak when ready, or change persona above.';
    },
    hangBusyOuter() {
      try { return !!(Alpine.$data(document.body).hangBusy); } catch (e) { return false; }
    },
    _clearHangMsg() {
      clearTimeout(this._hangMsgT);
      this._hangMsgT = setTimeout(() => {
        if (this.msg && this.msg.indexOf('Hang-up') === 0) this.msg = null;
      }, 4000);
    },
    async hangUpChat() {
      try {
        const root = Alpine.$data(document.body);
        if (root && typeof root.hangUpChat === 'function') {
          const ok = await root.hangUpChat();
          this.msg = ok ? 'Hang-up requested · robot stays awake' : 'Hang up failed';
          this._clearHangMsg(); return;
        }
      } catch (e) {}
      try {
        const r = await this._fetch('/control/terminate_conversation', { method: 'POST' });
        const b = await r.json().catch(() => ({}));
        this.msg = (r.ok && b.ok !== false) ? 'Hang-up requested · robot stays awake' : (b.error || 'Hang up failed');
      } catch (e) { this.msg = 'Hang up failed'; }
      this._clearHangMsg();
    },
    _armPendingWatch(desired) {
      this._pendingSince = Date.now();
      if (this._pendingTimer) clearTimeout(this._pendingTimer);
      this._pendingTimer = setTimeout(() => {
        if (this.desiredMode && this.desiredMode === desired && this.desiredMode !== this.liveMode) {
          // Unlock tabs so "Retry mode tab" is real — stuck pending was a hard lock.
          this.desiredMode = null;
          this._clearPendingWatch();
          this.msg = 'Still waiting for robot — request may not have landed. Mode tabs unlocked — retry or check offline chip.';
        }
      }, 10000);
    },
    _clearPendingWatch() {
      this._pendingSince = null;
      if (this._pendingTimer) { clearTimeout(this._pendingTimer); this._pendingTimer = null; }
    },
    hydrateFromWs() {
      if (window.__lastWsState) this.onWs(window.__lastWsState);
    },
    async refreshFromState() {
      try {
        const st = await (await this._fetch('/state')).json();
        this.applyLiveFromPayload(st);
      } catch (e) {}
    },
    isPending() {
      return !!(this.desiredMode && this.desiredMode !== this.liveMode);
    },
    tileClass(v) {
      return {
        'mode-tab--active': this.padView === v,
        'mode-tab--live': false,
        'mode-tab--robot-awake': false,
        'mode-tab--pending': false,
      };
    },
    selectView(v) {
      if (v === 'chat') v = 'animated';
      if (v !== 'glance' && v !== 'watch' && v !== 'guard' && v !== 'puppet'
          && v !== 'statue' && v !== 'animated') return;
      this.padView = v;
      try { document.documentElement.setAttribute('data-pad-view', v); } catch (e) {}
      if (v === 'glance' || v === 'watch') {
        this.puppetToolsOpen = false;
        try {
          if (typeof reachyOverlay !== 'undefined') {
            reachyOverlay.set('puppet', false, { auto: true });
          }
        } catch (e) {}
      }
    },
    tabClass(m) {
      if (m === 'puppet') {
        return {
          'mode-tab--active': !!this.puppetToolsOpen,
          'mode-tab--live': false,
          'mode-tab--robot-awake': false,
          'mode-tab--pending': false,
        };
      }
      // "live" highlight only when the selected panel IS that lifecycle mode.
      const robotHere = this.liveMode === m;
      const viewingThis = this.mode === m;
      return {
        'mode-tab--active': viewingThis,
        'mode-tab--live': robotHere && viewingThis,
        'mode-tab--robot-awake': robotHere && !viewingThis,
        'mode-tab--pending': this.desiredMode === m && this.desiredMode !== this.liveMode,
      };
    },
    badgeFor(m) {
      if (this.desiredMode === m && this.desiredMode !== this.liveMode) return '';
      return '';
    },
    badgeTitle(m) {
      if (this.desiredMode === m && this.desiredMode !== this.liveMode) {
        return 'Switching — waiting for robot';
      }
      if (!this.lifecycleConfirmed() || this.liveMode !== m) return '';
      if (this.mode === m) return 'Robot is in this mode now';
      if (this.mode === 'puppet') {
        return 'Robot lifecycle is ' + m + ' (Puppet is tools only — not a lifecycle)';
      }
      return 'Robot is in ' + m + ' while you view another panel';
    },
    statusLine() {
      // Legacy helper — unifiedStatus() is the strip source of truth.
      if (this.msg) return this.msg;
      if (this.isPending()) {
        return 'Going to ' + this.desiredMode + '… (now: ' + (this.liveMode || '?') + ')';
      }
      return null;
    },
    modeFromLive(st) {
      if (!st) return null;
      const sig = st.signals || {};
      const s = (sig.current_state
        || (st.guardian && st.guardian.state)
        || '').toString().toLowerCase();
      // Sleep wins a stale guard_mode_engaged flag (LLM / idle sleep exits
      // Guard; the dashboard must not keep showing Guard).
      if (s === 'sleeping') return 'sleep';
      const guard = !!(sig.guard_mode_engaged
        || (st.guard && st.guard.engaged)
        || (st.guard_frame && st.guard_frame.engaged)
        || (st.guardian && st.guardian.guard_mode_engaged));
      if (guard) return 'guard';
      // Empty / unknown are not confirmed Active (do not set liveMode).
      if (!s || s === 'unknown') return null;
      // Only real active-lifecycle tokens → 'active'
      if (s === 'idle' || s === 'listening' || s === 'thinking'
          || s === 'speaking' || s === 'muted' || s === 'conversing') {
        return 'active';
      }
      return null;
    },
    applyLiveFromPayload(st) {
      if (!st) return;
      const sig = st.signals || {};
      this.robotState = (sig.current_state || (st.guardian && st.guardian.state) || '').toString().toLowerCase() || null;
      if (st.agents) { this.activeAgentRuns = st.agents.active_runs || []; this.runningAgentsCount = st.agents.running_count || 0; } else { this.activeAgentRuns = []; this.runningAgentsCount = 0; }
      const p = (st.header && st.header.persona) || st.persona || st.current_persona;
      if (p) {
        this.personaName = p.name || p.id || p;
        this.personaId = p.id || null;
      }
      const gFromState = (sig.guard_mode_engaged
        || (st.guard && st.guard.engaged)
        || (st.guard_frame && st.guard_frame.engaged)
        || (st.guardian && st.guardian.guard_mode_engaged));
      if (gFromState !== undefined && gFromState !== null
          && (sig.guard_mode_engaged != null
              || (st.guard && st.guard.engaged != null)
              || (st.guard_frame && st.guard_frame.engaged != null)
              || (st.guardian && Object.prototype.hasOwnProperty.call(st.guardian, 'guard_mode_engaged')))) {
        this.guardEngaged = !!gFromState;
      }
      const live = this.modeFromLive(st);
      if (live === 'sleep') this.guardEngaged = false;
      if (!live) {
        // Explicit unknown/empty clears confirmed liveMode (no stale "now").
        const s = (this.robotState || '').toLowerCase();
        if (!s || s === 'unknown') this.liveMode = null;
        return;
      }
      this.liveMode = live;
      if (this.desiredMode && this.desiredMode === live) {
        this.desiredMode = null;
        this.modePinned = false;
        this._clearPendingWatch();
        if (live === 'active') this.msg = 'Conversation starting…';
        else if (live === 'sleep') this.msg = this.wakeListening ? 'Sleeping — wake-word armed' : 'Sleeping — Wake-up off';
        else if (live === 'guard') this.msg = 'Guard engaged';
        else this.msg = null;
        this.applyMode(live, false);
        return;
      }
      if (this.desiredMode && this.desiredMode !== live) {
        // Already showing the desired mode — do not re-applyMode thrash
        // (would re-loadWakePad and fight unsaved pad edits).
        if (this.mode !== this.desiredMode) {
          this.applyMode(this.desiredMode, true);
        }
        return;
      }
      // LLM / idle / wake-word changes the robot without a dashboard click.
      // A pinned Guard panel must follow live Sleep, not stay highlighted.
      this.modePinned = false;
      this.applyMode(live, false);
    },
    syncWakeLockFromChat() {
      const locked = this.chatLive();
      if (locked === this._wakeLockedPrev) return;
      this._wakeLockedPrev = locked;
      if (locked) {
        this.wakeListening = false;
        try {
          const b = Alpine.$data(document.body);
          if (b) b.wakeListening = false;
        } catch (e) {}
      } else {
        this.loadWakePad();
        try {
          const b = Alpine.$data(document.body);
          if (b && typeof b.loadWakeListening === 'function') b.loadWakeListening();
        } catch (e) {}
      }
    },
    onWs(st) {
      this.applyLiveFromPayload(st);
      this.syncAnnounceFromWs(st);
      this.syncFireFromWs(st);
      this.syncWakeLockFromChat();
      const gf = st && st.guard_frame;
      if (gf && gf.id && gf.id !== this._guardFrameId) {
        this._guardFrameId = gf.id;
        if (this.mode === 'guard') this.loadGuardCaptures();
      }
    },
    async loadCurrentPersona() {
      try {
        const j = await (await this._fetch('/personas/current')).json();
        if (j && (j.name || j.id)) {
          this.personaName = j.name || j.id;
          this.personaId = j.id || null;
        }
      } catch (e) {}
    },
    async openPersonaPicker() {
      this._personaReturn = document.activeElement;
      this.personaPickerOpen = true; this.personaListErr = null; this.personaMsg = null;
      this.$nextTick(() => { if (this.$refs.personaClose) this.$refs.personaClose.focus(); });
      if (!this.personaList.length) {
        try {
          const j = await (await this._fetch('/personas/list')).json();
          this.personaList = j.personas || [];
          if (!this.personaList.length) this.personaListErr = 'No personas found';
        } catch (e) { this.personaListErr = 'Could not load personas'; }
      }
    },
    closePersonaPicker() {
      this.personaPickerOpen = false;
      this.$nextTick(() => {
        try { if (this._personaReturn && this._personaReturn.focus) this._personaReturn.focus(); } catch (e) {}
        this._personaReturn = null;
      });
    },
    async selectPersona(p) {
      if (!p || this.personaBusy) return;
      this.personaBusy = true;
      this.personaMsg = null;
      try {
        const fd = new FormData();
        fd.append('name', p.name || p.id);
        const r = await this._fetch('/personas/select', { method: 'POST', body: fd });
        const j = await r.json().catch(() => ({}));
        if (!r.ok || j.ok === false) {
          this.personaMsg = j.error || 'Select failed';
        } else {
          this.personaName = j.name || p.name;
          this.personaId = j.id || p.id;
          this.personaMsg = 'Persona → ' + this.personaName;
          this.closePersonaPicker();
          setTimeout(() => { if (this.personaMsg && this.personaMsg.indexOf('Persona') === 0) this.personaMsg = null; }, 2500);
        }
      } catch (e) {
        this.personaMsg = String(e);
      } finally {
        this.personaBusy = false;
      }
    },
    applyMode(m, pin) {
      if (m === 'puppet') {
        const wasOpen = this.puppetToolsOpen;
        this.puppetToolsOpen = true;
        try {
          if (window.reachyOverlay) window.reachyOverlay.set('puppet', true);
        } catch (e) {}
        if (!wasOpen) this.resyncPuppetMotors();
        return;
      }
      const prev = this.mode;
      this.mode = m;
      if (m === 'sleep') this.padView = 'sleep';
      else if (m === 'guard') this.padView = 'guard';
      else if (m === 'active' && this.padView !== 'statue' && this.padView !== 'animated') {
        this.padView = (this.padView === 'chat') ? 'animated' : 'statue';
      }
      if (pin) this.modePinned = true;
      if (pin) this._syncModeUrl(m);
      if (m !== 'active') this.closePersonaPicker();
      if (m === 'guard') this.startGuardPoll();
      else this.stopGuardPoll();
      // Only (re)load the pad when *entering* sleep — not every re-apply.
      if (m === 'sleep' && prev !== 'sleep') this.loadWakePad();
      this.syncCompactOverlay(m);
      if (m === 'sleep' || m === 'active' || m === 'guard') {
        this.resyncPuppetMotors();
      }
    },
    // ---- Sleep wake-word pad ------------------------------------------------
    wakeModels() {
      const stop = this.wakeStopWord || 'stop';
      return (this.wakeAvailable || []).filter((n) => n && n !== stop);
    },
    wakeIsArmed(n) {
      return (this.wakeArmed || []).indexOf(n) >= 0;
    },
    wakeIsBroken(n) {
      return !!(this.wakeBroken && this.wakeBroken[n]);
    },
    wakeRoute(n) {
      const r = (this.wakeRoutes && this.wakeRoutes[n]) || null;
      return r || { kind: 'other', label: '…', short: '…' };
    },
    wakeRouteShort(n) {
      return this.wakeRoute(n).short || this.wakeRoute(n).label || '…';
    },
    wakeRouteKind(n) {
      return this.wakeRoute(n).kind || 'other';
    },
    wakeArmedCountLabel() {
      const a = (this.wakeArmed || []).length;
      const t = this.wakeModels().length;
      if (!t && !a) return this.wakeBusy ? ' · loading…' : '';
      return ' · listening for ' + a + ' of ' + t;
    },
    wakeWordSpoken(n) {
      return String(n || '').replace(/_/g, ' ');
    },
    wakeArmedSpoken() {
      return (this.wakeArmed || []).map((n) => this.wakeWordSpoken(n));
    },
    wakeArmedPhrase() {
      const w = this.wakeArmedSpoken();
      if (!w.length) return 'a wake word';
      if (w.length === 1) return w[0];
      if (w.length === 2) return w[0] + ' or ' + w[1];
      return w.slice(0, -1).join(', ') + ', or ' + w[w.length - 1];
    },
    wakeListeningButtonLabel() {
      return 'Wake';
    },
    _syncHudWakeArmed() {
      try {
        const h = this.hud();
        if (h) h.wakeArmed = (this.wakeArmed || []).slice();
      } catch (e) {}
    },
    async loadWakePad(opts) {
      const force = !!(opts && opts.force);
      // Skip server refresh while the operator has unsaved pad edits
      // (unless force, e.g. after a successful save or explicit refresh).
      if (this.wakeDirty && !force) return;
      const gen = ++this._wakeLoadGen;
      try {
        const [armedR, listenR] = await Promise.all([
          this._fetch('/wake_words/armed'),
          this._fetch('/listening'),
        ]);
        // Ignore stale responses if a newer load started (or user edited mid-flight).
        // Edits bump _wakeLoadGen so force-refresh cannot clobber a later toggle.
        if (gen !== this._wakeLoadGen) return;
        if (this.wakeDirty && !force) return;
        if (armedR.ok) {
          const j = await armedR.json();
          this.wakeArmed = Array.isArray(j.armed) ? j.armed.slice() : [];
          this._syncHudWakeArmed();
          this.wakeAvailable = Array.isArray(j.available) ? j.available.slice() : [];
          this.wakeDefault = j.default || null;
          this.wakeLibrary = j.library || null;
          this.wakeSource = j.source || null;
          this.wakeBroken = (j.broken && typeof j.broken === 'object') ? j.broken : {};
          this.wakeStopWord = j.stop_word || 'stop';
          this.wakeRoutes = (j.routes && typeof j.routes === 'object') ? j.routes : {};
          this.wakeActionWords = (j.action_words && typeof j.action_words === 'object')
            ? j.action_words : {};
          // Force path replaces local pad state — clear dirty so Save ★ / leave
          // confirm do not lie after a successful reload from server.
          if (force) {
            this.wakeDirty = false;
            if (this.wakeMsg && /Unsaved/i.test(String(this.wakeMsg))) {
              this.wakeMsg = null;
              this.wakeOk = null;
            }
          }
        }
        if (gen !== this._wakeLoadGen) return;
        if (listenR.ok) {
          const lj = await listenR.json();
          if (lj && typeof lj.enabled === 'boolean') this.wakeListening = lj.enabled;
        }
      } catch (e) {
        if (gen !== this._wakeLoadGen) return;
        this.wakeOk = false;
        this.wakeMsg = 'Could not load wake words';
      }
    },
    async refreshWakePad() {
      // Explicit Refresh discards pad edits — confirm when dirty (parity with leave-Sleep).
      if (this.wakeDirty) {
        let ok = true;
        try {
          ok = window.confirm(
            'Discard unsaved listening-set edits and reload from server?'
          );
        } catch (e) { ok = true; }
        if (!ok) return;
        this.wakeDirty = false;
        this.wakeMsg = null;
      }
      await this.loadWakePad({ force: true });
    },
    wakeToggle(n) {
      if (!n || this.wakeBusy || this.wakeIsBroken(n)) return;
      if (this.wakeIsArmed(n)) {
        if (this.wakeArmed.length <= 1) {
          this.wakeOk = false;
          this.wakeMsg = 'Keep at least one word on Listening';
          return;
        }
        this.wakeArmed = this.wakeArmed.filter((x) => x !== n);
        if (this.wakeDefault === n) this.wakeDefault = this.wakeArmed[0] || null;
      } else {
        this.wakeArmed = this.wakeArmed.concat([n]);
        if (!this.wakeDefault) this.wakeDefault = n;
      }
      this.wakeDirty = true;
      // Invalidate in-flight loadWakePad so a late force response cannot wipe this edit.
      this._wakeLoadGen++;
      this.wakeMsg = 'Unsaved — click Save listening set';
      this.wakeOk = null;
      this._syncHudWakeArmed();
    },
    wakeSetDefault(n) {
      if (!n || !this.wakeIsArmed(n) || this.wakeIsBroken(n)) return;
      this.wakeDefault = n;
      this.wakeDirty = true;
      this._wakeLoadGen++;
      this.wakeMsg = 'Unsaved — click Save listening set';
      this.wakeOk = null;
    },
    async wakeSave() {
      if (this.wakeBusy) return;
      if (!this.wakeArmed.length) {
        this.wakeOk = false;
        this.wakeMsg = 'Keep at least one word on Listening';
        return;
      }
      this.wakeBusy = true;
      this.wakeMsg = null;
      this.wakeOk = null;
      try {
        const r = await this._fetch('/wake_words/armed', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({
            armed: this.wakeArmed,
            default: this.wakeDefault || null,
            library: this.wakeLibrary || null,
          }),
        });
        const b = await r.json().catch(() => ({}));
        this.wakeOk = !!(r.ok && b.ok !== false);
        this.wakeMsg = this.wakeOk
          ? 'Saved ✓ — mic will listen for these words within ~2 s'
          : (b.error || ('Save failed (' + r.status + ')'));
        if (this.wakeOk) {
          this.wakeDirty = false;
          if (Array.isArray(b.armed)) this.wakeArmed = b.armed.slice();
          this._syncHudWakeArmed();
          if (b.default) this.wakeDefault = b.default;
          if (b.library) this.wakeLibrary = b.library;
          if (b.source) this.wakeSource = b.source;
          if (b.broken && typeof b.broken === 'object') this.wakeBroken = b.broken;
        }
      } catch (e) {
        this.wakeOk = false;
        this.wakeMsg = 'Save failed: ' + e;
      } finally {
        this.wakeBusy = false;
      }
    },
    async setWakeListening(on) {
      if (this.wakeLockedByChat()) return;
      if (this.wakeBusy) return;
      const prev = this.wakeListening;
      this.wakeListening = !!on;
      this.wakeBusy = true;
      this.wakeMsg = null;
      try {
        // Off: only flip /listening enabled=false — never wipe the armed list
        // so morning On still has words. On: if the pad is empty, restore the
        // previous armed set from GET (do not POST armed []).
        if (on) {
          const local = Array.isArray(this.wakeArmed) ? this.wakeArmed : [];
          if (!local.length) {
            try {
              const ar = await this._fetch('/wake_words/armed');
              if (ar.ok) {
                const aj = await ar.json();
                if (Array.isArray(aj.armed) && aj.armed.length) {
                  this.wakeArmed = aj.armed.slice();
                  if (aj.default) this.wakeDefault = aj.default;
                }
              }
            } catch (e) { /* keep local pad */ }
          }
        }
        const r = await this._fetch('/listening', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ enabled: !!on }),
        });
        const b = await r.json().catch(() => ({}));
        if (!r.ok || b.ok === false) {
          this.wakeListening = prev;
          this.wakeOk = false;
          this.wakeMsg = b.error || 'Wake-up toggle failed';
        } else {
          this.wakeOk = true;
          this.wakeMsg = on
            ? 'Wake-up on — voice wake armed'
            : 'Wake-up off — stay asleep, no night noise';
        }
      } catch (e) {
        this.wakeListening = prev;
        this.wakeOk = false;
        this.wakeMsg = 'Wake-up toggle failed: ' + e;
      } finally {
        this.wakeBusy = false;
        try {
          const b = Alpine.$data(document.body);
          if (b) {
            b.wakeListening = this.wakeListening;
            b.wakeBusy = this.wakeBusy;
          }
        } catch (e2) {}
      }
    },
    openSchedule() {
      try {
        const h = this.hud();
        if (h && typeof h.openSchedule === 'function') h.openSchedule();
      } catch (e) {}
    },
    startGuardPollIfNeeded() {
      if (this.mode === 'guard') this.startGuardPoll();
    },
    startGuardPoll() {
      this.loadGuard();
      this.loadNotifyExpression();
      if (this.guardPoll) return;
      this.guardPoll = setInterval(() => this.loadGuard(), 4000);
    },
    async loadNotifyExpression() {
      try {
        const j = await (await this._fetch('/notify/expression')).json();
        this.notifyExpression = j.enabled !== false;
      } catch (e) {}
    },
    async setNotifyExpression(on) {
      if (this.notifyExpressionBusy) return;
      const prev = this.notifyExpression;
      this.notifyExpression = !!on;
      this.notifyExpressionBusy = true;
      this.notifyExpressionMsg = null;
      try {
        const r = await this._fetch('/notify/expression', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ enabled: !!on }),
        });
        const j = await r.json().catch(() => ({}));
        if (!r.ok || j.ok === false) {
          this.notifyExpression = prev;
          this.notifyExpressionMsg = j.error || 'Save failed';
          return;
        }
        this.notifyExpression = !!on;
        this.notifyExpressionMsg = on ? 'Saved ✓ — gestures on' : 'Saved ✓ — speech only';
        setTimeout(() => { this.notifyExpressionMsg = null; }, 2500);
      } catch (e) {
        this.notifyExpression = prev;
        this.notifyExpressionMsg = String(e);
      } finally {
        this.notifyExpressionBusy = false;
      }
    },
    stopGuardPoll() {
      if (this.guardPoll) { clearInterval(this.guardPoll); this.guardPoll = null; }
    },
    async loadGuard() {
      try {
        const s = await (await this._fetch('/guard/status')).json();
        const eng = !!(s.engaged || s.guard_mode_engaged);
        if (eng && !this.guardEngaged) this.guardStreamKey = Date.now();
        this.guardEngaged = eng;
        this.lockedOn = !!(s.locked_on);
        this.trackedLabel = s.tracked_label || null;
        if (s.patrol_enabled !== undefined && s.patrol_enabled !== null) {
          this.patrolEnabled = !!s.patrol_enabled;
        }
        if (Object.prototype.hasOwnProperty.call(s, 'head_pitch')) this.headPitch = s.head_pitch;
        if (this.guardEngaged && this.robotState !== 'sleeping' && this.liveMode !== 'sleep') {
          this.liveMode = 'guard';
        }
      } catch (e) {}
      await this.loadGuardCaptures();
    },
    async setHeadPitch(deg) {
      if (!this.guardEngaged || this.pitchBusy) return;
      this.pitchBusy = true; this.pitchMsg = null;
      try {
        const r = await this._fetch('/guard/head_pitch', {
          method: 'POST', headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ pitch: deg }),
        });
        const j = await r.json().catch(() => ({}));
        if (!r.ok || j.ok === false) { this.pitchMsg = j.error || j.hint || 'Head pitch failed'; return; }
        this.headPitch = (j.pitch === undefined) ? deg : j.pitch;
        this.pitchMsg = deg === null ? 'Head follows sweep' : ('Head ' + this.headPitch + '° queued');
        setTimeout(() => { this.pitchMsg = null; }, 2500);
      } catch (e) { this.pitchMsg = String(e); }
      finally { this.pitchBusy = false; }
    },
    async setPatrolEnabled(on) {
      if (!this.guardEngaged || this.patrolBusy) return;
      const prev = this.patrolEnabled;
      this.patrolEnabled = !!on; this.patrolBusy = true; this.patrolMsg = null;
      try {
        const r = await this._fetch('/guard/patrol', {
          method: 'POST', headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ enabled: !!on }),
        });
        const j = await r.json().catch(() => ({}));
        if (!r.ok || j.ok === false) {
          this.patrolEnabled = prev; this.patrolMsg = j.error || 'Patrol toggle failed'; return;
        }
        this.patrolEnabled = j.enabled !== undefined ? !!j.enabled
          : (j.patrol_enabled !== undefined ? !!j.patrol_enabled : !!on);
        this.patrolMsg = this.patrolEnabled ? 'Auto-sweep on' : 'Hold — pan still works';
        setTimeout(() => { this.patrolMsg = null; }, 2500);
      } catch (e) { this.patrolEnabled = prev; this.patrolMsg = String(e); }
      finally { this.patrolBusy = false; }
    },
    async loadGuardCaptures() {
      try {
        const r = await this._fetch('/guard/latest_capture');
        if (!r.ok) { this.guardLatest = null; }
        else {
          const b = await r.json();
          this.guardLatest = (b && b.ok) ? b : null;
        }
      } catch (e) { this.guardLatest = null; }
      try {
        const r = await this._fetch('/guard/latest_capture?prefer_detection=1');
        if (!r.ok) { this.guardLatestDet = null; }
        else {
          const b = await r.json();
          this.guardLatestDet = (b && b.ok && b.via_detection) ? b : null;
        }
      } catch (e) { this.guardLatestDet = null; }
    },
    guardLatestTitle() {
      if (!this.guardLatest) return '';
      const when = new Date((this.guardLatest.ts || 0) * 1000).toLocaleString();
      return 'Latest capture · ' + when;
    },
    guardDetTitle() {
      if (!this.guardLatestDet) return '';
      const when = new Date((this.guardLatestDet.ts || 0) * 1000).toLocaleString();
      const det = (this.guardLatestDet.detections && this.guardLatestDet.detections.length)
        ? this.guardLatestDet.detections.join(', ')
        : 'detected';
      return 'Detection · ' + det + ' · ' + when;
    },
    async pan(d) {
      if (!this.guardEngaged) {
        this.panMsg = 'Pan requires Guard ENGAGED';
        return;
      }
      if (this.panBusy) return;
      this.panBusy = true;
      this.panMsg = 'Queue pan ' + d + '…';
      try {
        const r = await this._fetch('/guard/pan', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ direction: d }),
        });
        const j = await r.json().catch(() => ({}));
        if (r.ok && j.ok !== false) {
          this.panMsg = (j.engaged === false)
            ? ('Pan ' + d + ' queued — not engaged')
            : ('Pan ' + d + ' queued for next patrol step');
        } else {
          this.panMsg = j.error || ('Pan ' + d + ' failed');
        }
        clearTimeout(this._panMsgT);
        this._panMsgT = setTimeout(() => { this.panMsg = null; }, 3000);
      } catch (e) {
        this.panMsg = 'Pan failed: ' + e;
      } finally {
        this.panBusy = false;
      }
      this.loadGuard();
    },
    async loadPadToggles() {
      try {
        const r = await this._fetch('/control/conversation');
        const j = await r.json().catch(() => ({}));
        if (r.ok && j.enabled != null) this.chatEnabled = !!j.enabled;
        try { const h = this.hud(); if (h) h.chatEnabled = this.chatEnabled; } catch (e) {}
      } catch (e) {}
      try {
        const r = await this._fetch('/primitives/animation_audio');
        const j = await r.json().catch(() => ({}));
        if (r.ok && j.enabled != null) this.sfxEnabled = !!j.enabled;
      } catch (e) {}
      try {
        const r = await this._fetch('/camera/stream');
        const j = await r.json().catch(() => ({}));
        if (r.ok && j.enabled != null) this.cameraStreamOn = !!j.enabled;
      } catch (e) {
        try {
          this.cameraStreamOn = document.documentElement.getAttribute('data-camera-stream') !== 'off';
        } catch (e2) {}
      }
      try {
        const h = this.hud();
        if (h) h.cameraStreamOn = this.cameraStreamOn;
        const v = this.cameraStreamOn ? 'on' : 'off';
        document.documentElement.setAttribute('data-camera-stream', v);
        localStorage.setItem('reachy-camera-stream', v);
      } catch (e) {}
      try {
        const raw = localStorage.getItem('reachy-detect-overlay');
        if (raw === 'off') this.objectDetectionEnabled = false;
        else if (raw === 'on') this.objectDetectionEnabled = true;
      } catch (e) {}
      this._applyDetectOverlay(false);
    },
    async togglePadChat() {
      if (this.chatBusy) return;
      this.chatBusy = true;
      const next = !this.chatEnabled;
      try {
        const r = await this._fetch('/control/conversation', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ enabled: next }),
        });
        const j = await r.json().catch(() => ({}));
        if (r.ok && j.ok !== false) {
          this.chatEnabled = j.enabled != null ? !!j.enabled : next;
          try {
            const h = this.hud();
            if (h) h.chatEnabled = this.chatEnabled;
          } catch (e) {}
          if (this.chatEnabled && (this.mode === 'active' || this.liveMode === 'active')) {
            const params = new URLSearchParams({
              conversation: 'true',
              reason: 'chat-toggle',
              pad_view: this.padView || 'animated',
            });
            await this._fetch('/wake', {
              method: 'POST',
              headers: { 'content-type': 'application/x-www-form-urlencoded' },
              body: params.toString(),
            });
          }
        }
      } catch (e) {
      } finally {
        this.chatBusy = false;
      }
    },
    async togglePadWebcam() {
      if (this.cameraStreamBusy) return;
      this.cameraStreamBusy = true;
      const prev = this.cameraStreamOn;
      const next = !prev;
      this.cameraStreamOn = next;
      const paint = (on) => {
        const v = on ? 'on' : 'off';
        try { document.documentElement.setAttribute('data-camera-stream', v); } catch (e) {}
        try { localStorage.setItem('reachy-camera-stream', v); } catch (e) {}
        try {
          const h = this.hud();
          if (h) h.cameraStreamOn = on;
        } catch (e) {}
        try {
          if (typeof window.reachyApplyCameraStream === 'function') {
            window.reachyApplyCameraStream();
          }
        } catch (e) {}
      };
      paint(next);
      try {
        const r = await this._fetch('/camera/stream', {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ enabled: next }),
        });
        const j = await r.json().catch(() => ({}));
        if (!r.ok || j.ok === false) {
          this.cameraStreamOn = prev;
          paint(prev);
        } else if (j.enabled != null) {
          this.cameraStreamOn = !!j.enabled;
          paint(this.cameraStreamOn);
        }
      } catch (e) {
        this.cameraStreamOn = prev;
        paint(prev);
      } finally {
        this.cameraStreamBusy = false;
      }
    },
    _applyDetectOverlay(persist) {
      const on = !!this.objectDetectionEnabled;
      if (persist !== false) {
        try { localStorage.setItem('reachy-detect-overlay', on ? 'on' : 'off'); } catch (e) {}
      }
      try { document.documentElement.setAttribute('data-detect-overlay', on ? 'on' : 'off'); } catch (e) {}
      try {
        if (window.reachyDetectOverlay) window.reachyDetectOverlay.setEnabled(on);
      } catch (e) {}
    },
    async toggleSfx() {
      const want = !!this.sfxEnabled;
      try {
        const r = await this._fetch('/primitives/animation_audio', {
          method: 'PUT',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ enabled: want })
        });
        const j = await r.json().catch(() => ({}));
        if (!r.ok || j.ok === false) this.sfxEnabled = !want;
        else if (j.enabled != null) this.sfxEnabled = !!j.enabled;
      } catch (e) {
        this.sfxEnabled = !want;
      }
    },
    async toggleWakeword() {
      let body = this.wakewordEnabled ? { armed: ["hey reachy", "reachy"] } : { armed: [] };
      await this._fetch('/wake_words/armed', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(body)
      });
    },
    async toggleObjectDetection() {
      this._applyDetectOverlay();
    },
    modeStatusStrip() {
      const view = this.mode || '?';
      const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);
      if (this.isPending()) {
        const robot = this.liveMode || '?';
        return 'Switching → ' + this.desiredMode + '… (now ' + robot + ')';
      }
      // No bare "now" when link/state unconfirmed (unknown/offline).
      if (!this.lifecycleConfirmed()) {
        if (view === 'puppet') {
          return 'Puppet tools open · robot lifecycle: unconfirmed';
        }
        return 'Panel: ' + view + ' · robot: unconfirmed';
      }
      const robot = this.liveMode || '?';
      // Puppet is not a robot lifecycle — say so so "Active / now" is not misread.
      if (view === 'puppet') {
        return 'Puppet tools open · robot lifecycle: ' + cap(robot) + ' (tools only)';
      }
      if (view === robot) return cap(view);
      return 'Panel: ' + view + ' · robot: ' + robot;
    },
    _syncModeUrl(m) {
      // Keep ?mode= in the address bar so refresh / share match the open panel.
      try {
        const u = new URL(location.href);
        if (m) u.searchParams.set('mode', m);
        else u.searchParams.delete('mode');
        history.replaceState(null, '', u.pathname + u.search + u.hash);
      } catch (e) { /* noop */ }
    },
    modeHighlight(which) {
      if (which === 'sleep') return this.mode === 'sleep';
      if (which === 'guard') return this.mode === 'guard';
      return this.mode === 'active' && this.padView === which;
    },
    async selectMode(m) {
      if (m === 'sleep') this.padView = 'sleep';
      else if (m === 'guard' || m === 'puppet') this.padView = m;
      else if (m === 'active'
          && this.padView !== 'statue'
          && this.padView !== 'animated') {
        if (this.padView === 'chat') this.padView = 'animated';
        else this.padView = 'statue';
      }
      try { document.documentElement.setAttribute('data-pad-view', this.padView); } catch (e) {}
      if (m === 'puppet') {
        this.togglePuppetTools();
        return;
      }
      // Leaving Sleep with unsaved listening edits — confirm or stay.
      if (this.mode === 'sleep' && m !== 'sleep' && this.wakeDirty) {
        let ok = true;
        try {
          ok = window.confirm(
            'Unsaved listening-set edits on Sleep. Leave and discard them?'
          );
        } catch (e) { ok = true; }
        if (!ok) return;
        this.wakeDirty = false;
        this.wakeMsg = null;
      }
      this._modeGen = (this._modeGen || 0) + 1;
      const gen = this._modeGen;
      if (m === this.liveMode && !this.isPending()) {
        this.applyMode(m, true);
        this.desiredMode = null;
        this.msg = null;
        return;
      }
      // Snapshot panel before optimistic switch so API failure can revert
      // (pinned panels would otherwise never snap back to liveMode).
      const prevMode = this.mode;
      const prevPinned = this.modePinned;
      const stillMine = () => gen === this._modeGen;
      const revertPanel = () => {
        if (!stillMine()) return;
        this.mode = prevMode;
        this.modePinned = prevPinned;
        this.desiredMode = null;
        this._clearPendingWatch();
        if (prevMode === 'guard') this.startGuardPoll();
        else this.stopGuardPoll();
        this._syncModeUrl(prevMode);
      };
      this.applyMode(m, true);
      this.desiredMode = m;
      this.msg = null;
      if (m === 'sleep') {
        if (!(await this.requestTransition('/sleep', 'Sleep', 'sleep', null, true))) {
          revertPanel();
        }
      } else if (m === 'active') {
        if (this.guardEngaged || this.liveMode === 'guard') {
          if (!(await this.requestTransition('/guard/exit', 'Exit guard', null, null, true))) {
            revertPanel();
            return;
          }
          if (!stillMine()) return;
        }
        let chat = this._chatAllowed();
        if (!(await this.requestTransition('/wake', 'Active', 'active', {
          conversation: chat, reason: 'active', pad_view: this.padView,
        }, true))) {
          revertPanel();
        }
      } else if (m === 'guard') {
        if (!(await this.requestTransition('/guard/enter', 'Enter guard', 'guard', null, true))) {
          revertPanel();
        }
      }
    },
    async requestTransition(path, label, desiredOnOk, formBody, outerBusy) {
      if (this.busy && !outerBusy) return false;
      if (!outerBusy) this.busy = true;
      this.msg = null;
      try {
        const opts = { method: 'POST' };
        if (formBody && typeof formBody === 'object') {
          const params = new URLSearchParams();
          Object.keys(formBody).forEach(function (k) {
            params.set(k, String(formBody[k]));
          });
          opts.headers = { 'content-type': 'application/x-www-form-urlencoded' };
          opts.body = params.toString();
        }
        const r = await this._fetch(path, opts);
        const j = await r.json().catch(() => ({}));
        if (!r.ok || j.ok === false) {
          this.msg = j.error || (label + ' failed (' + r.status + ')');
          this.desiredMode = null;
          this._clearPendingWatch();
          return false;
        }
        if (desiredOnOk) {
          this.desiredMode = desiredOnOk;
          this.applyMode(desiredOnOk, true);
          this.msg = null;
          this._armPendingWatch(desiredOnOk);
        } else {
          this.msg = null;
        }
        if (path.indexOf('/guard/') === 0) this.loadGuard();
        return true;
      } catch (e) {
        this.msg = String(e);
        this.desiredMode = null;
        this._clearPendingWatch();
        return false;
      } finally {
        if (!outerBusy) this.busy = false;
      }
    },
  };
}
