// M44 — Express tab picker component (templates/express.html).
//
// Alpine component factory; the template passes the server-rendered
// catalog (same per-entry shape as GET /primitives: {name, description,
// mood_category}). All robot interaction goes through the existing safe
// /express/* REST family — this file never touches motors:
//   POST /express/preview          dry-run, nothing enqueued
//   POST /express/{kind}/{name}    enqueue one primitive by name
// Busy state comes from the M36 motor-state block on the shared
// /ws/state feed (wsState.signals.motor_controller) — the same read
// path the Signals tab uses.
window.expressPicker = (catalog) => ({
  catalog: catalog || { dances: [], emotions: [] },
  kind: 'dance',
  name: '',
  prosody: 'calm',
  intensity: 0.5,
  catalogQuery: '',
  previewBusy: false,
  fireBusy: false,
  preview: null,
  previewErr: null,
  fireMsg: null,
  fireOk: null,

  /* UX30 — WS staleness tracking. wsLastSeen is updated each time wsState
     changes; a 10-second watchdog flips wsStale so the Fire button is no
     longer permanently locked when the feed drops mid-play. */
  wsLastSeen: null,
  wsStale: false,

  init() {
    const l = this.list();
    if (l.length) this.name = l[0].name;

    // Watch the parent-scope wsState (shared from base.html) and record
    // the timestamp of each real update.
    this.$watch('wsState', () => { this.wsLastSeen = Date.now(); this.wsStale = false; });

    // 5-second interval: mark stale if no WS message arrived in 10 s.
    setInterval(() => {
      this.wsStale = this.wsLastSeen === null
        ? false   // never received anything — show offline, not stale
        : (Date.now() - this.wsLastSeen > 10_000);
    }, 5_000);
  },

  list() {
    return (this.kind === 'dance' ? this.catalog.dances : this.catalog.emotions) || [];
  },

  selected() {
    return this.list().find((e) => e.name === this.name) || null;
  },

  /* Browse-catalog grid. Returns the entries for the ACTIVE kind (same
     source as list() / the dropdown), filtered live by catalogQuery as a
     case-insensitive substring over name, mood_category, or description.
     An empty query returns the full list. */
  filteredCatalog() {
    const q = (this.catalogQuery || '').trim().toLowerCase();
    const all = this.list();
    if (!q) return all;
    return all.filter((e) => {
      const hay = [e.name, e.mood_category, e.description]
        .filter(Boolean).join(' ').toLowerCase();
      return hay.includes(q);
    });
  },

  /* Click-to-select from the grid: select this primitive so the existing
     dropdown + Preview/Fire reflect it. Reset any stale preview. */
  pickCard(entry) {
    if (!entry) return;
    this.name = entry.name;
    this.preview = null;
    this.previewErr = null;
  },

  kindChanged() {
    const l = this.list();
    this.name = l.length ? l[0].name : '';
    this.preview = null;
    this.previewErr = null;
  },

  /* M36 contract: a primitive is playing iff current_primitive is set. */
  isPlaying(ws) {
    return !!(ws && ws.signals && ws.signals.motor_controller
              && ws.signals.motor_controller.current_primitive);
  },

  async doPreview() {
    if (!this.name) return;
    this.previewBusy = true;
    this.preview = null;
    this.previewErr = null;
    try {
      const r = await fetch('/express/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          intent: 'acknowledge',   // inert: primitives are explicit
          prosody: this.prosody,
          primitives: [this.name],
          intensity: Number(this.intensity),
        }),
      });
      const b = await r.json();
      if (r.ok && b.ok) this.preview = b;
      else this.previewErr = b.error || ('HTTP ' + r.status);
    } catch (e) {
      this.previewErr = String(e);
    } finally {
      this.previewBusy = false;
    }
  },

  async doFire(ws) {
    if (!this.name || (this.isPlaying(ws) && !this.wsStale)) return;  // belt + braces with :disabled
    this.fireBusy = true;
    this.fireMsg = null;
    this.fireOk = null;
    try {
      const r = await fetch('/express/' + this.kind + '/' + encodeURIComponent(this.name), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          prosody: this.prosody,
          intensity: Number(this.intensity),
        }),
      });
      const b = await r.json();
      if (r.ok && b.ok) {
        this.fireOk = true;
        this.fireMsg = 'queued ✓';
        setTimeout(() => { this.fireMsg = ''; this.fireOk = null; }, 4000);
      } else {
        this.fireOk = false;
        this.fireMsg = b.error || ('HTTP ' + r.status);
        setTimeout(() => { this.fireMsg = ''; this.fireOk = null; }, 4000);
      }
    } catch (e) {
      this.fireOk = false;
      this.fireMsg = 'failed: ' + e;
      setTimeout(() => { this.fireMsg = ''; this.fireOk = null; }, 4000);
    } finally {
      this.fireBusy = false;
    }
  },
});
