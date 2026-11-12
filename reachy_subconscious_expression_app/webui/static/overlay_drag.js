// Drag / resize position:fixed overlays (modes on Operate).
// Kiosk glance is in-flow panes — skip drag and 3D popout there.
// Pointer events cover mouse + touch. Positions persist in localStorage.
(function () {
  const STORE = "reachy-overlay-pos";
  const POP_STORE = "reachy-r3d-popout";
  const HUD_KEY = "r3d-hud";
  const HUD_DOCK = 108;
  const HUD_FREE = 280;
  const HUD_MIN = 88;
  const HUD_MAX = 520;
  const PRESETS = {
    "r3d-hud": { square: true, minW: HUD_MIN, maxW: HUD_MAX, minH: HUD_MIN, maxH: HUD_MAX },
    modes: { square: false, minW: 88, maxW: 360, minH: 160, maxH: 640 },
  };

  function loadAll() {
    try { return JSON.parse(localStorage.getItem(STORE) || "{}") || {}; }
    catch (e) { return {}; }
  }
  function save(key, pos, replace) {
    const all = loadAll();
    all[key] = replace ? Object.assign({}, pos) : Object.assign({}, all[key] || {}, pos);
    try { localStorage.setItem(STORE, JSON.stringify(all)); } catch (e) {}
  }

  function specFor(key) {
    return PRESETS[key] || { square: false, minW: 88, maxW: 1400, minH: 72, maxH: 800 };
  }

  function railLeft() {
    const shell = document.querySelector(".mode-shell--stage");
    let rail = 124;
    if (shell) {
      const v = parseFloat(getComputedStyle(shell).getPropertyValue("--kiosk-rail"));
      if (v > 0) rail = v;
    }
    return window.innerWidth - rail;
  }

  function overRail(el) {
    const r = el.getBoundingClientRect();
    return (r.left + r.width * 0.55) >= railLeft();
  }

  function clampPos(el, left, top) {
    const w = el.offsetWidth || 0;
    const h = el.offsetHeight || 0;
    const maxL = Math.max(0, window.innerWidth - w);
    const maxT = Math.max(0, window.innerHeight - h);
    return {
      left: Math.min(maxL, Math.max(0, left)),
      top: Math.min(maxT, Math.max(0, top)),
    };
  }

  function applyPos(el, pos) {
    el.style.position = "fixed";
    el.style.zIndex = "20";
    el.style.left = pos.left + "px";
    el.style.top = pos.top + "px";
    el.style.right = "auto";
    el.style.bottom = "auto";
  }

  function applySize(el, size) {
    const s = Math.round(size);
    el.style.position = "fixed";
    el.style.zIndex = "20";
    el.style.width = s + "px";
    el.style.height = s + "px";
    el.style.minWidth = s + "px";
    el.style.minHeight = s + "px";
    el.style.maxWidth = s + "px";
    el.style.maxHeight = s + "px";
  }

  function applyBox(el, w, h, spec) {
    const width = Math.round(Math.min(spec.maxW, Math.max(spec.minW, w)));
    const height = spec.square
      ? width
      : Math.round(Math.min(spec.maxH, Math.max(spec.minH, h)));
    el.style.position = "fixed";
    el.style.zIndex = "20";
    el.style.width = width + "px";
    el.style.height = height + "px";
    el.style.maxWidth = "none";
    el.style.maxHeight = "none";
    el.style.minWidth = spec.minW + "px";
    el.style.minHeight = spec.minH + "px";
    return { width: width, height: height };
  }

  function popWobble(el) {
    el.classList.remove("r3d-hud--pop");
    void el.offsetWidth;
    el.classList.add("r3d-hud--pop");
    window.setTimeout(function () { el.classList.remove("r3d-hud--pop"); }, 600);
  }

  function hudEl() {
    return document.getElementById("reachy-3d-hud");
  }

  function isPopout() {
    return document.documentElement.getAttribute("data-r3d-popout") === "on";
  }

  function setPopoutAttr(on) {
    document.documentElement.setAttribute("data-r3d-popout", on ? "on" : "off");
    try { localStorage.setItem(POP_STORE, on ? "on" : "off"); } catch (e) {}
  }

  function popoutSize() {
    return Math.round(Math.min(HUD_MAX, Math.max(HUD_FREE,
      Math.min(window.innerWidth * 0.48, window.innerHeight * 0.56))));
  }

  function clearHudInline(el) {
    el.style.left = "";
    el.style.top = "";
    el.style.right = "";
    el.style.bottom = "";
    el.style.width = "";
    el.style.height = "";
    el.style.minWidth = "";
    el.style.minHeight = "";
    el.style.maxWidth = "";
    el.style.maxHeight = "";
  }

  function setHudMode(el, free, opts) {
    const expand = !(opts && opts.silent);
    const next = free ? HUD_FREE : HUD_DOCK;
    const r = el.getBoundingClientRect();
    applySize(el, next);
    el.classList.toggle("r3d-hud--free", !!free);
    el.classList.toggle("r3d-hud--docked", !free);
    if (!free) {
      el.classList.remove("r3d-hud--popout");
      setPopoutAttr(false);
    }
    const pos = clampPos(el, r.left, r.top);
    applyPos(el, pos);
    save(HUD_KEY, { left: pos.left, top: pos.top, free: !!free, size: next, popout: isPopout() });
    if (expand) popWobble(el);
  }

  function popoutHud(opts) {
    const el = hudEl();
    if (!el) return;
    const silent = !!(opts && opts.silent);
    const next = popoutSize();
    applySize(el, next);
    applyPos(el, clampPos(el, 24, 80));
    el.classList.add("r3d-hud--free", "r3d-hud--popout");
    el.classList.remove("r3d-hud--docked");
    setPopoutAttr(true);
    save(HUD_KEY, {
      left: 24, top: 80, free: true, popout: true, size: next,
    });
    if (!silent) popWobble(el);
  }

  function dockHud() {
    const el = hudEl();
    if (!el) return;
    clearHudInline(el);
    el.classList.remove("r3d-hud--free", "r3d-hud--popout");
    el.classList.add("r3d-hud--docked");
    setPopoutAttr(false);
    save(HUD_KEY, { popout: false, free: false }, true);
  }

  function persistBox(el, key, extra) {
    const r = el.getBoundingClientRect();
    const pos = clampPos(el, r.left, r.top);
    applyPos(el, pos);
    const rec = Object.assign({
      left: pos.left,
      top: pos.top,
      width: r.width,
      height: r.height,
    }, extra || {});
    save(key, rec);
    return rec;
  }

  function isKiosk() {
    try { return document.documentElement.getAttribute("data-stage") === "kiosk"; }
    catch (e) { return false; }
  }

  function makeDraggable(el, opts) {
    if (!el || el._reachyDrag) return;
    if (isKiosk()) return;
    const key = (opts && opts.storageKey) || el.getAttribute("data-overlay-drag") || el.id;
    const handleSel = (opts && opts.handle) || el.getAttribute("data-overlay-handle") || "";
    const spec = specFor(key);
    const resizable = key === HUD_KEY || el.hasAttribute("data-overlay-resize");
    el._reachyDrag = true;
    el.classList.add("overlay-draggable");
    if (resizable) el.classList.add("overlay-draggable--resize");

    const saved = loadAll()[key];
    let popout = false;
    try { popout = localStorage.getItem(POP_STORE) === "on"; } catch (e) {}
    if (saved && saved.popout === true) popout = true;

    if (key === HUD_KEY && popout) {
      popoutHud({ silent: true });
    } else if (key === HUD_KEY) {
      // Stay docked in the modes rail — do not force a floating pip box.
      clearHudInline(el);
      el.classList.remove("r3d-hud--free", "r3d-hud--popout");
      el.classList.add("r3d-hud--docked");
      setPopoutAttr(false);
    } else {
      if (saved && typeof saved.left === "number" && typeof saved.top === "number") {
        applyPos(el, saved);
      }
      if (key !== "modes" && saved && saved.width && saved.height) {
        applyBox(el, saved.width, saved.height, spec);
      }
    }

    let grip = el.querySelector(".overlay-resize");
    if (resizable && !grip) {
      grip = document.createElement("button");
      grip.type = "button";
      grip.className = "overlay-resize";
      grip.setAttribute("data-testid", key === HUD_KEY ? "r3d-resize" : (key + "-resize"));
      grip.setAttribute("aria-label", "Resize");
      grip.title = "Resize";
      el.appendChild(grip);
    }

    let drag = null;
    let resize = null;

    function onDown(ev) {
      if (ev.button != null && ev.button !== 0) return;
      if (ev.target.closest(".overlay-resize")) {
        const rect = el.getBoundingClientRect();
        resize = { x: ev.clientX, y: ev.clientY, w: rect.width, h: rect.height };
        el.classList.add("is-resizing");
        try { el.setPointerCapture(ev.pointerId); } catch (e) {}
        ev.preventDefault();
        ev.stopPropagation();
        return;
      }
      if (handleSel && !ev.target.closest(handleSel)) return;
      if (ev.target.closest("button, a, input, select, textarea, [contenteditable]")) return;
      if (key === HUD_KEY && !isPopout()) return;
      const rect = el.getBoundingClientRect();
      drag = {
        dx: ev.clientX - rect.left,
        dy: ev.clientY - rect.top,
        wasRail: key === HUD_KEY ? overRail(el) : null,
      };
      el.classList.add("is-dragging");
      try { el.setPointerCapture(ev.pointerId); } catch (e) {}
      ev.preventDefault();
    }

    function onMove(ev) {
      if (resize) {
        const nextW = resize.w + (ev.clientX - resize.x);
        const nextH = spec.square
          ? nextW
          : resize.h + (ev.clientY - resize.y);
        if (spec.square) {
          applySize(el, Math.min(spec.maxW, Math.max(spec.minW, nextW)));
          el.classList.add("r3d-hud--free");
          el.classList.remove("r3d-hud--docked");
        } else {
          applyBox(el, nextW, nextH, spec);
        }
        applyPos(el, clampPos(el, el.getBoundingClientRect().left, el.getBoundingClientRect().top));
        return;
      }
      if (!drag) return;
      applyPos(el, clampPos(el, ev.clientX - drag.dx, ev.clientY - drag.dy));
      if (key === HUD_KEY) {
        const nowRail = overRail(el);
        if (drag.wasRail && !nowRail && !el.classList.contains("r3d-hud--free")) {
          setHudMode(el, true);
          drag.wasRail = false;
        }
      }
    }

    function onUp(ev) {
      if (resize) {
        resize = null;
        el.classList.remove("is-resizing");
        try { el.releasePointerCapture(ev.pointerId); } catch (e) {}
        const extra = key === HUD_KEY
          ? { free: true, size: el.getBoundingClientRect().width, popout: isPopout() }
          : {};
        persistBox(el, key, extra);
        return;
      }
      if (!drag) return;
      const leaving = drag.wasRail === true;
      drag = null;
      el.classList.remove("is-dragging");
      try { el.releasePointerCapture(ev.pointerId); } catch (e) {}
      if (key === HUD_KEY) {
        const nowRail = overRail(el);
        if (nowRail && (el.classList.contains("r3d-hud--free") || isPopout())) {
          dockHud();
        } else if (!nowRail && leaving && !el.classList.contains("r3d-hud--free")) {
          setHudMode(el, true);
        } else {
          persistBox(el, key, {
            free: el.classList.contains("r3d-hud--free"),
            popout: isPopout(),
            size: el.getBoundingClientRect().width,
          });
        }
        return;
      }
      if (key === "modes") {
        const r = el.getBoundingClientRect();
        const pos = clampPos(el, r.left, r.top);
        applyPos(el, pos);
        save(key, { left: pos.left, top: pos.top }, true);
        return;
      }
      persistBox(el, key);
    }

    el.addEventListener("pointerdown", onDown);
    el.addEventListener("pointermove", onMove);
    el.addEventListener("pointerup", onUp);
    el.addEventListener("pointercancel", onUp);

    window.addEventListener("resize", function () {
      const r = el.getBoundingClientRect();
      if (!el.style.left || r.width < 2 || r.height < 2) return;
      applyPos(el, clampPos(el, r.left, r.top));
    });
  }

  function bindHudButtons() {
    document.querySelectorAll("[data-testid='r3d-popout']").forEach(function (btn) {
      if (btn._reachyPop) return;
      btn._reachyPop = true;
      btn.addEventListener("click", function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        popoutHud();
      });
    });
    document.querySelectorAll("[data-testid='r3d-dock']").forEach(function (btn) {
      if (btn._reachyDock) return;
      btn._reachyDock = true;
      btn.addEventListener("click", function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        dockHud();
      });
    });
    const ghost = document.getElementById("reachy-3d-dock");
    if (ghost && !ghost._reachyDock) {
      ghost._reachyDock = true;
      ghost.addEventListener("click", function (ev) {
        ev.preventDefault();
        dockHud();
      });
    }
  }

  var MAIN_VIEW_STORE = "reachy-main-view";
  var phoneViewport = window.matchMedia("(max-width: 700px)");

  function storedMainView() {
    try {
      return localStorage.getItem(MAIN_VIEW_STORE) === "avatar" ? "avatar" : "camera";
    } catch (e) { return "camera"; }
  }

  function readMainView() {
    var attr = "";
    try { attr = document.documentElement.getAttribute("data-main-view") || ""; } catch (e) {}
    if (attr === "avatar" || attr === "camera") return attr;
    return storedMainView();
  }

  function writeMainView(name) {
    var next = name === "avatar" ? "avatar" : "camera";
    try { document.documentElement.setAttribute("data-main-view", next); } catch (e) {}
    try { localStorage.setItem(MAIN_VIEW_STORE, next); } catch (e) {}
    return next;
  }

  function syncSwapButtons(view) {
    var avatarMain = view === "avatar";
    var title = avatarMain
      ? "Swap: make webcam the main view"
      : "Swap: make avatar the main view";
    var label = avatarMain ? "Webcam" : "Avatar";
    document.querySelectorAll("[data-swap-main-view]").forEach(function (btn) {
      btn.setAttribute("title", title);
      btn.setAttribute("aria-label", title);
      btn.setAttribute("aria-pressed", avatarMain ? "true" : "false");
      var lab = btn.querySelector(".view-swap__label");
      if (lab) lab.textContent = label;
    });
  }

  function placeMainView(name) {
    var main = document.querySelector("[data-view-slot='main']");
    var side = document.querySelector("[data-view-slot='side']");
    var camera = document.querySelector("[data-testid='glance-camera']");
    var avatar = document.getElementById("reachy-3d-hud");
    if (!main || !side || !camera || !avatar) return;
    var view = name === "avatar" ? "avatar" : "camera";
    if (view === "avatar") {
      if (avatar.parentElement !== main) main.appendChild(avatar);
      if (camera.parentElement !== side) side.appendChild(camera);
    } else {
      if (camera.parentElement !== main) main.appendChild(camera);
      if (avatar.parentElement !== side) side.appendChild(avatar);
    }
    syncSwapButtons(view);
    try { window.dispatchEvent(new Event("resize")); } catch (e) {}
  }

  function applyMainView() {
    var view = phoneViewport.matches && isKiosk() ? "camera" : storedMainView();
    document.documentElement.setAttribute("data-main-view", view);
    placeMainView(view);
  }

  function toggleMainView() {
    placeMainView(writeMainView(readMainView() === "avatar" ? "camera" : "avatar"));
  }

  function bindSwapButtons() {
    document.querySelectorAll("[data-swap-main-view]").forEach(function (btn) {
      if (btn._reachySwap) return;
      btn._reachySwap = true;
      btn.addEventListener("click", function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        toggleMainView();
      });
    });
  }

  function boot() {
    applyMainView();
    bindSwapButtons();
    if (isKiosk()) {
      dockHud();
      return;
    }
    document.querySelectorAll("[data-overlay-drag]").forEach(function (el) {
      makeDraggable(el);
    });
    bindHudButtons();
  }

  window.reachyMakeDraggable = makeDraggable;
  window.reachyHudPopout = {
    pop: function () { popoutHud(); },
    dock: function () { dockHud(); },
    toggle: function () { if (isPopout()) dockHud(); else popoutHud(); },
    isOn: isPopout,
  };
  window.reachyMainView = {
    get: readMainView,
    set: function (name) { placeMainView(writeMainView(name)); },
    toggle: toggleMainView,
    apply: applyMainView,
  };
  phoneViewport.addEventListener("change", applyMainView);
  applyMainView();
  bindSwapButtons();
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot, { once: true });
  } else {
    boot();
  }
})();
