import test from "node:test";
import assert from "node:assert/strict";

import { bindBandCanvasRuntime, paintBandCanvasScene, adoptBandCanvasRaster, createBandZoomPreview } from "../band-canvas-runtime.js";
import { resolveAlignmentBandStyle, resolveDarkAlignmentBandStyle } from "../alignment-band-style.js";

function createClassList() {
  const values = new Set();
  return {
    add(value) {
      values.add(value);
    },
    remove(value) {
      values.delete(value);
    },
    contains(value) {
      return values.has(value);
    },
  };
}

function createCanvasLayer({ context = null, sceneOverrides = {} } = {}) {
  const scrollNode = {
    classList: createClassList(),
  };
  const sceneNode = {
    textContent: JSON.stringify({
      version: 1,
      kind: "subview-ctg",
      width: 200,
      height: 80,
      viewBoxMinX: 0,
      clipRect: null,
      bands: [
        {
          tone: "primary",
          points: [
            [10, 20],
            [60, 20],
            [70, 60],
            [20, 60],
          ],
        },
      ],
      ...sceneOverrides,
    }),
  };
  const canvas = {
    style: {},
    getContext() {
      return context;
    },
  };
  const layer = {
    style: {},
    parentElement: scrollNode,
    querySelector(selector) {
      if (selector === "[data-track-band-canvas='1']") {
        return canvas;
      }
      if (selector === "[data-track-band-canvas-scene]") {
        return sceneNode;
      }
      return null;
    },
  };
  const host = {
    querySelectorAll(selector) {
      return selector === "[data-track-band-canvas-layer='1']" ? [layer] : [];
    },
  };
  return { host, scrollNode, layer, canvas, sceneNode };
}

function createContextRecorder() {
  const calls = [];
  return {
    calls,
    setTransform(...args) {
      calls.push(["setTransform", ...args]);
    },
    clearRect(...args) {
      calls.push(["clearRect", ...args]);
    },
    beginPath() {
      calls.push(["beginPath"]);
    },
    moveTo(...args) {
      calls.push(["moveTo", ...args]);
    },
    lineTo(...args) {
      calls.push(["lineTo", ...args]);
    },
    closePath() {
      calls.push(["closePath"]);
    },
    fill() {
      calls.push(["fill"]);
    },
    stroke() {
      calls.push(["stroke"]);
    },
  };
}

test("canvas draws translucent identity fills low-to-high with stable equal-quality ties", () => {
  const originalRequest = globalThis.requestAnimationFrame;
  const originalCancel = globalThis.cancelAnimationFrame;
  globalThis.requestAnimationFrame = (callback) => { callback(0); return 1; };
  globalThis.cancelAnimationFrame = () => {};
  try {
    const paints = [];
    const context = createContextRecorder();
    context.fill = function () { paints.push(this.fillStyle); };
    const points = [[10, 20], [60, 20], [70, 60], [20, 60]];
    const { host } = createCanvasLayer({ context, sceneOverrides: { bands: [
      { identityPct: 100, tone: "primary", points },
      { identityPct: 85, tone: "primary", points },
      { identityPct: null, tone: "primary", points },
      { identityPct: 85, tone: "companion", points },
      { identityPct: 0, tone: "primary", points },
    ] } });
    bindBandCanvasRuntime(host);
    assert.deepEqual(paints, [
      resolveAlignmentBandStyle("primary", null).fill,
      resolveAlignmentBandStyle("primary", 0).fill,
      resolveAlignmentBandStyle("primary", 85).fill,
      resolveAlignmentBandStyle("companion", 85).fill,
      resolveAlignmentBandStyle("primary", 100).fill,
    ]);
    paints.forEach((fill) => assert.match(fill, /^rgba\(\d+, \d+, \d+, 0\.62\)$/, "constant alpha reveals covered bands"));
  } finally {
    globalThis.requestAnimationFrame = originalRequest;
    globalThis.cancelAnimationFrame = originalCancel;
  }
});

test("band canvas repaints with the dark band ramp when the mounted theme changes", () => {
  const originalRequest = globalThis.requestAnimationFrame;
  const originalCancel = globalThis.cancelAnimationFrame;
  const originalDocument = globalThis.document;
  globalThis.requestAnimationFrame = (callback) => { callback(0); return 1; };
  globalThis.cancelAnimationFrame = () => {};
  globalThis.document = { documentElement: { dataset: { theme: "light" } } };
  try {
    const paints = [];
    const context = createContextRecorder();
    context.fill = function () { paints.push(this.fillStyle); };
    const { host } = createCanvasLayer({ context });

    bindBandCanvasRuntime(host);
    assert.deepEqual(paints, [resolveAlignmentBandStyle("primary", null).fill]);

    // Same scene text, different theme: the memo must not skip the repaint.
    globalThis.document.documentElement.dataset.theme = "dark";
    bindBandCanvasRuntime(host);
    assert.equal(paints.length, 2);
    assert.equal(paints[1], resolveDarkAlignmentBandStyle("primary", null).fill);

    // Unchanged theme and scene stay memoized.
    bindBandCanvasRuntime(host);
    assert.equal(paints.length, 2);
  } finally {
    globalThis.requestAnimationFrame = originalRequest;
    globalThis.cancelAnimationFrame = originalCancel;
    if (originalDocument === undefined) delete globalThis.document;
    else globalThis.document = originalDocument;
  }
});

test("band canvas marks the track scroll ready only after a successful draw", () => {
  const originalRequestAnimationFrame = globalThis.requestAnimationFrame;
  const originalCancelAnimationFrame = globalThis.cancelAnimationFrame;
  const originalDevicePixelRatio = globalThis.devicePixelRatio;
  globalThis.requestAnimationFrame = (callback) => {
    callback(0);
    return 1;
  };
  globalThis.cancelAnimationFrame = () => {};
  globalThis.devicePixelRatio = 1;
  try {
    const context = createContextRecorder();
    const { host, scrollNode } = createCanvasLayer({ context });

    bindBandCanvasRuntime(host);

    assert.equal(scrollNode.classList.contains("is-track-band-canvas-ready"), true);
    assert.ok(context.calls.some((call) => call[0] === "fill"));
  } finally {
    globalThis.requestAnimationFrame = originalRequestAnimationFrame;
    globalThis.cancelAnimationFrame = originalCancelAnimationFrame;
    globalThis.devicePixelRatio = originalDevicePixelRatio;
  }
});

test("band canvas keeps svg proxy bands visible when canvas drawing cannot start", () => {
  const originalRequestAnimationFrame = globalThis.requestAnimationFrame;
  const originalCancelAnimationFrame = globalThis.cancelAnimationFrame;
  globalThis.requestAnimationFrame = (callback) => {
    callback(0);
    return 1;
  };
  globalThis.cancelAnimationFrame = () => {};
  try {
    const { host, scrollNode } = createCanvasLayer({ context: null });

    bindBandCanvasRuntime(host);

    assert.equal(scrollNode.classList.contains("is-track-band-canvas-ready"), false);
  } finally {
    globalThis.requestAnimationFrame = originalRequestAnimationFrame;
    globalThis.cancelAnimationFrame = originalCancelAnimationFrame;
  }
});

test("band canvas keeps svg proxy bands visible when the requested bitmap is too large", () => {
  const originalRequestAnimationFrame = globalThis.requestAnimationFrame;
  const originalCancelAnimationFrame = globalThis.cancelAnimationFrame;
  const originalDevicePixelRatio = globalThis.devicePixelRatio;
  globalThis.requestAnimationFrame = (callback) => {
    callback(0);
    return 1;
  };
  globalThis.cancelAnimationFrame = () => {};
  globalThis.devicePixelRatio = 1;
  try {
    const context = createContextRecorder();
    const { host, scrollNode } = createCanvasLayer({
      context,
      sceneOverrides: {
        width: 40000,
        height: 80,
      },
    });

    bindBandCanvasRuntime(host);

    assert.equal(scrollNode.classList.contains("is-track-band-canvas-ready"), false);
    assert.equal(context.calls.some((call) => call[0] === "fill"), false);
  } finally {
    globalThis.requestAnimationFrame = originalRequestAnimationFrame;
    globalThis.cancelAnimationFrame = originalCancelAnimationFrame;
    globalThis.devicePixelRatio = originalDevicePixelRatio;
  }
});


test("detached template Canvas is ready synchronously with the live document theme and is not painted twice on bind", () => {
  const previous = globalThis.document;
  const context = createContextRecorder(), fills = [];
  context.fill = function () { fills.push(this.fillStyle); };
  const f = createCanvasLayer({ context });
  f.layer.ownerDocument = { documentElement: null };
  globalThis.document = { documentElement: { dataset: { theme: "dark" } } };
  try {
    bindBandCanvasRuntime(f.host, { synchronous: true });
    assert.equal(f.scrollNode.classList.contains("is-track-band-canvas-ready"), true);
    assert.deepEqual(fills, [resolveDarkAlignmentBandStyle("primary", null).fill]);
    assert.equal(f.layer.style.overflow, "hidden");
    assert.equal(f.canvas.style.transform, "translateX(-2px)");
    bindBandCanvasRuntime(f.host);
    assert.equal(fills.length, 1);
  } finally { globalThis.document = previous; }
});

test("synchronous detached Canvas failure retains the full SVG fallback", () => {
  const context = createContextRecorder(); context.fill = () => { throw new Error("lost context"); };
  const f = createCanvasLayer({ context });
  assert.doesNotThrow(() => bindBandCanvasRuntime(f.host, { synchronous: true }));
  assert.equal(f.scrollNode.classList.contains("is-track-band-canvas-ready"), false);
});

test("unbounded offscreen extents never enlarge the viewport backing bitmap", () => {
  const context = createContextRecorder();
  const f = createCanvasLayer({ context, sceneOverrides: { bands: [{ points: [[-900000,20], [10,20], [200,60], [900000,60]] }] } });
  bindBandCanvasRuntime(f.host, { synchronous: true });
  assert.equal(f.canvas.style.width, "200px");
  assert.equal(f.canvas.style.transform, "translateX(0px)");
  assert.equal(context.calls.filter(call => call[0] === "fill").length, 1);
});


test("shared painter supports OffscreenCanvas without a DOM/style object",()=>{
 const context=createContextRecorder(),canvas={getContext:()=>context};
 const result=paintBandCanvasScene(canvas,{width:100,height:80,viewBoxMinX:0,bands:[{identityPct:90,tone:"primary",points:[[0,20],[10,20],[30,60],[20,60]]}]},{theme:"dark",dpr:2});
 assert.equal(canvas.width,208);assert.equal(result.left,-2);assert.equal(result.width,104);
 assert.equal(context.fillStyle,resolveDarkAlignmentBandStyle("primary",90).fill);
});
for(const mismatch of [null,"theme","dpr","scene","dimensions"])test(`worker raster adoption validates exact scene and avoids repaint (${mismatch})`,()=>{
 const previousDpr=globalThis.devicePixelRatio;globalThis.devicePixelRatio=1;
 try {
 const context=createContextRecorder();let blits=0;context.drawImage=()=>blits++;
 const f=createCanvasLayer({context});f.layer.closest=()=>f.scrollNode;
 const raster={bitmap:{width:204,height:80},width:204,height:80,left:-2,scene:JSON.parse(f.sceneNode.textContent),sceneText:f.sceneNode.textContent,theme:"light",dpr:1};
 if(mismatch==="theme")raster.theme="dark";
 if(mismatch==="dpr")raster.dpr=2;
 if(mismatch==="scene")raster.sceneText+=" ";
 if(mismatch==="dimensions")raster.bitmap.width++;
 assert.equal(adoptBandCanvasRaster(f.layer,raster),!mismatch);
 assert.equal(blits,mismatch?0:1);
 if(!mismatch){bindBandCanvasRuntime(f.host,{synchronous:true});assert.equal(context.calls.filter(call=>call[0]==="fill").length,0);assert.equal(f.scrollNode.classList.contains("is-track-band-canvas-ready"),true);}
 }finally{globalThis.devicePixelRatio=previousDpr;}
});

test("deep Main canvas culls outside its overscan, repaints on scroll and binds the scroller only once", () => {
  const context = createContextRecorder();
  const bands = [0, 19750, 49900].map(x => ({ points: [[x, 5], [x + 20, 5], [x + 20, 65], [x, 65]] }));
  const { host, scrollNode, canvas } = createCanvasLayer({ context,
    sceneOverrides: { kind: "main-track", width: 50000, viewBoxMinX: -50, bands } });
  const listeners = [];
  Object.assign(scrollNode, { clientWidth: 1000, scrollLeft: 0, addEventListener(type, fn) {
    if (type === "scroll") listeners.push(fn);
  } });
  bindBandCanvasRuntime(host, { synchronous: true });
  bindBandCanvasRuntime(host, { synchronous: true });
  assert.equal(listeners.length, 1);
  const draws = () => context.calls.filter(call => call[0] === "moveTo").map(call => call[1]);
  assert.deepEqual(draws(), [66]);
  scrollNode.scrollLeft = 100; listeners[0]();
  assert.deepEqual(draws(), [66], "covered by the existing bitmap");
  scrollNode.scrollLeft = 19500; listeners[0]();
  assert.deepEqual(draws(), [66, 1050]);
  assert.equal(canvas.style.width, "2500px");
  assert.equal(canvas.style.left, "18750px");
  assert.equal(canvas.style.transform, "");
  scrollNode.scrollLeft = 49000; listeners[0](); listeners[0]();
  assert.deepEqual(draws(), [66, 1050, 1700]);
  assert.equal(listeners.length, 1);
});

test("zooming out past the window raster reveals additional bands without allocating the whole scene or damaging cancel", () => {
  const context = createContextRecorder();
  const { host, layer, scrollNode, canvas } = createCanvasLayer({ context,
    sceneOverrides: { kind: "main-track", width: 100000, bands: [{ points: [[5000, 5], [5020, 5], [5020, 65], [5000, 65]] }] } });
  Object.assign(scrollNode, { clientWidth: 1000, scrollLeft: 0, querySelector: () => layer });
  const extra = { style: {}, getContext: () => context, remove() { this.parentElement = null; } };
  layer.ownerDocument = { createElement: () => extra };
  layer.append = child => { child.parentElement = layer; };
  bindBandCanvasRuntime(host, { synchronous: true });
  const preview = createBandZoomPreview(scrollNode);
  preview.update(0.9, 0);
  assert.equal(extra.parentElement, undefined);
  preview.update(0.1, 0);
  assert.equal(extra.width, 2000);
  assert.equal(extra.parentElement, layer);
  assert.equal(canvas.style.visibility, "hidden");
  preview.update(0.11, 0);
  assert.equal(context.calls.filter(([name]) => name === "fill").length, 1);
  preview.restore();
  assert.equal(extra.parentElement, null);
  assert.notEqual(canvas.style.visibility, "hidden");
});
