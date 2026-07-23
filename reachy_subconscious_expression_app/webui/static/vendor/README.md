# WebUI vendor — third-party JS

Frozen copies of the libraries needed by the WebUI base layout (HTMX + Alpine)
and by `static/robot_3d.js` (the Operating Mode → Puppet 3D widget, M41). No build step,
no `npm install` — every file here is fetched verbatim from a public CDN and
committed to the repo so the LAN-first robot works fully offline.

## Manifest

| Path                                                  | Source                                                                                            | Version | License        |
|-------------------------------------------------------|---------------------------------------------------------------------------------------------------|---------|----------------|
| `htmx.min.js`                                          | https://unpkg.com/htmx.org@1.9.12/dist/htmx.min.js                                                  | 1.9.12  | BSD 2-Clause   |
| `alpine.min.js`                                        | https://unpkg.com/alpinejs@3.13.5/dist/cdn.min.js                                                   | 3.13.5  | MIT            |
| `three/three.module.min.js`                            | https://unpkg.com/three@0.181.0/build/three.module.min.js                                          | 0.181.0 | MIT            |
| `three/three.core.min.js`                              | https://unpkg.com/three@0.181.0/build/three.core.min.js                                            | 0.181.0 | MIT            |
| `three/examples/jsm/loaders/STLLoader.js`              | https://unpkg.com/three@0.181.0/examples/jsm/loaders/STLLoader.js                                   | 0.181.0 | MIT            |
| `three/examples/jsm/loaders/ColladaLoader.js`          | https://unpkg.com/three@0.181.0/examples/jsm/loaders/ColladaLoader.js                               | 0.181.0 | MIT            |
| `three/examples/jsm/loaders/TGALoader.js`              | https://unpkg.com/three@0.181.0/examples/jsm/loaders/TGALoader.js                                   | 0.181.0 | MIT            |
| `three/examples/jsm/controls/OrbitControls.js`         | https://unpkg.com/three@0.181.0/examples/jsm/controls/OrbitControls.js                              | 0.181.0 | MIT            |
| `urdf-loader/URDFLoader.js`                            | https://unpkg.com/urdf-loader@0.12.6/src/URDFLoader.js                                              | 0.12.6  | Apache-2.0     |
| `urdf-loader/URDFClasses.js`                           | https://unpkg.com/urdf-loader@0.12.6/src/URDFClasses.js                                             | 0.12.6  | Apache-2.0     |

## Top-level shims

`three.min.js`, `STLLoader.js`, and `urdf-loader.js` at this directory's root
are thin re-exports of the canonical paths above. They exist so the script
tags in `templates/glance.html` (Puppet 3D) can use short paths like
`/static/vendor/three.min.js` even though every library is now ESM-only.

## Why ESM, not UMD

Three.js dropped the UMD `build/three.min.js` bundle entirely in r161 (was
deprecated since r150). 0.181 only ships `build/three.module.min.js` (ESM).
`urdf-loader@0.12.6` is also ESM-only and uses bare imports like
`import * as THREE from 'three'`. The browser resolves these via an
`<script type="importmap">` declared in the page (see `glance.html`); no
bundler is involved.

## Refresh procedure

```sh
ver=0.181.0
curl -fsSL "https://unpkg.com/three@${ver}/build/three.module.min.js"        -o three/three.module.min.js
curl -fsSL "https://unpkg.com/three@${ver}/build/three.core.min.js"          -o three/three.core.min.js
curl -fsSL "https://unpkg.com/three@${ver}/examples/jsm/loaders/STLLoader.js" -o three/examples/jsm/loaders/STLLoader.js
curl -fsSL "https://unpkg.com/three@${ver}/examples/jsm/loaders/ColladaLoader.js" -o three/examples/jsm/loaders/ColladaLoader.js
curl -fsSL "https://unpkg.com/three@${ver}/examples/jsm/loaders/TGALoader.js"     -o three/examples/jsm/loaders/TGALoader.js
curl -fsSL "https://unpkg.com/three@${ver}/examples/jsm/controls/OrbitControls.js" -o three/examples/jsm/controls/OrbitControls.js

urdf=0.12.6
curl -fsSL "https://unpkg.com/urdf-loader@${urdf}/src/URDFLoader.js"   -o urdf-loader/URDFLoader.js
curl -fsSL "https://unpkg.com/urdf-loader@${urdf}/src/URDFClasses.js" -o urdf-loader/URDFClasses.js
```

No further processing required.

## Related: 3D robot assets

The URDF + 41 STL meshes loaded by `robot_3d.js` live in a sibling directory,
`static/robot-3d/`, not here — they're Apache-2.0 assets vendored from the
`reachy-mini-desktop-app` project rather than from a JS CDN. Attribution
metadata for those files is colocated with them:

- `../robot-3d/NOTICE`  — upstream source, URL, commit hash, copyright line
- `../robot-3d/LICENSE` — verbatim Apache License 2.0 text

If you refresh or replace those assets, update `NOTICE` accordingly.

