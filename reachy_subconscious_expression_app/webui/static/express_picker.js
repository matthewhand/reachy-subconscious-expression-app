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
  previewBusy: false,
  fireBusy: false,
  preview: null,
  previewErr: null,
  fireMsg: null,

  init() {
    const l = this.list();
    if (l.length) this.name = l[0].name;
  },

  list() {
    return (this.kind === 'dance' ? this.catalog.dances : this.catalog.emotions) || [];
  },

  selected() {
    return this.list().find((e) => e.name === this.name) || null;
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
    if (!this.name || this.isPlaying(ws)) return;  // belt + braces with :disabled
    this.fireBusy = true;
    this.fireMsg = null;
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
      this.fireMsg = (r.ok && b.ok)
        ? ('queued ' + this.kind + ' "' + this.name + '" — queue depth ' + b.queue_depth)
        : ('failed: ' + (b.error || ('HTTP ' + r.status)));
    } catch (e) {
      this.fireMsg = 'failed: ' + e;
    } finally {
      this.fireBusy = false;
      setTimeout(() => { this.fireMsg = null; }, 6000);
    }
  },
});
