# ADR 0001 — Open-swarm 3D robot avatar theme (look-only)

- **Status:** Proposed (feasibility). No runtime change in this repo.
- **Date:** 2026-09-04
- **Context:** Matthew wants `matthewhand/open-swarm` to offer a 3D rendered robot avatar theme inspired by this app’s dancing Reachy Mini view, plus body/head mix-and-match on the **same** animation system.
- **Evidence:** [`docs/qa/3d-avatar-open-swarm-review.md`](../qa/3d-avatar-open-swarm-review.md)

## Decision (recommended)

**Do not iframe this WebUI.** **Do not** treat `robot_3d.js` as a drop-in clip player.

Ship open-swarm theme work as:

1. A new Settings token next to `blobs` / `bland` (e.g. `reachy3d`), persisted with the existing `swarm_avatar_theme` / `swarm:set-avatar-theme` contract.
2. A **`MiniPose` player** (body yaw + head pos/quat + two antenna radians) that can be fed by baked `RecordedMove`-shaped JSON **or** a live `/ws/joints`-compatible stream.
3. A **single lazy WebGL canvas** on large chrome (chat header / speaking dock). Rail / stacked avatars stay 2D (`BlobAvatar` / SVG `RobotAvatar`).
4. Body/head combos as **skins** that implement an attach offset on that pose contract — not as retargeted skeletal clips.

Implementation belongs in **open-swarm**, not as a product rewrite here.

## Why this (not the alternatives)

| Alternative | Why not (for the product theme) |
|-------------|----------------------------------|
| Iframe Glance / Puppet | Requires this app’s backend, tokens, kiosk chrome, and a joint publisher. Extra document + WebGL hang risk in CI. Useful only as a LAN “live Mini” debug panel. |
| Port `robot_3d.js` unchanged | It **mirrors motors**. Without a robot (or a player), the mesh is static. Importmap paths and `#reachy-3d` IDs are Glance-specific. |
| R3F-first rewrite | open-swarm’s SPA is React, but this viewer is already a small ES module. R3F is optional later, not a prerequisite. |
| Swap STL heads on the stock URDF and replay dances | Dances are Python `AVAILABLE_MOVES`; emotions are Mini 4×4 trajectories. Stewart passives are unsolved. Attach height `0.177 m` and `head_frame` are baked in. |

## Consequences

- **Must bake or reimplement dances** for offline SPA use. Emotions are closer (HF JSON + 50 Hz `set_target_data`) but **licenses are not declared in this repo** — clear provenance before vendoring clips or `.ogg` sidecars.
- **Must re-vendor meshes** with the existing Apache-2.0 NOTICE (STLs are gitignored here). Prefer a simplified glTF for chat; 41 STLs are ~17 MB class.
- **Mix-and-match** starts at “Mini body + head shell that keeps antenna pivots”, then “non-Stewart body + same `MiniPose`”. Arms / jaws / morphs are a **new** animation channel.
- **CI:** follow this repo’s honesty — contract tests for pose math and theme wiring; do not assert WebGL pixels in headless Chromium.

## Out of scope here

Motors, Glance layout, `robot_3d.js` behaviour, and any open-swarm code change.
