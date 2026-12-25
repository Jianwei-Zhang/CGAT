import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import {
  animateAssemblyNavigationEnter,
  animateRouteTransition,
  playAppLaunchLogoIntro,
  resolveRouteTransitionDirection,
  syncRouteNavIndicator,
} from "../app-motion.js";
import { renderAppBrandLogo } from "../app-shell.js";
import { renderSettingsContent } from "../app-settings-panel.js";
import { DEFAULT_APP_SETTINGS, setAppSettings } from "../../../services/app-settings.js";

function createClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...names) => names.forEach((n) => set.add(n)),
    remove: (...names) => names.forEach((n) => set.delete(n)),
    contains: (name) => set.has(name),
    toggle: (name, force) => (force === undefined ? (set.has(name) ? (set.delete(name), false) : (set.add(name), true)) : (force ? (set.add(name), true) : (set.delete(name), false))),
  };
}

function createFakeElement(tag = "div", extras = {}) {
  const listeners = new Map();
  const children = [];
  const attrs = {};
  const el = {
    tagName: tag.toUpperCase(),
    className: "",
    innerHTML: "",
    style: {},
    children,
    classList: createClassList(),
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => attrs[k] ?? null,
    appendChild(child) {
      children.push(child);
      child.parentNode = el;
      return child;
    },
    remove() {
      const parent = el.parentNode;
      if (!parent) return;
      const idx = parent.children.indexOf(el);
      if (idx >= 0) parent.children.splice(idx, 1);
      el.parentNode = null;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    emit(type) {
      for (const fn of [...(listeners.get(type) || [])]) fn();
    },
    ...extras,
  };
  return el;
}

test("resolveRouteTransitionDirection distinguishes forward, backward, and same-route transitions", () => {
  assert.equal(resolveRouteTransitionDirection("importer", "assembly"), 1);
  assert.equal(resolveRouteTransitionDirection("assembly", "importer"), -1);
  assert.equal(resolveRouteTransitionDirection("importer", "importer"), 0);
  assert.equal(resolveRouteTransitionDirection("", "importer"), 0);
});

test("syncRouteNavIndicator positions sliding pill cleanly and switches from instant mount to animated slide", () => {
  const indicator = { style: {} };
  const homeBtn = { offsetLeft: 3, offsetTop: 3, offsetWidth: 58, offsetHeight: 28 };
  const asmBtn = { offsetLeft: 64, offsetTop: 3, offsetWidth: 58, offsetHeight: 28 };
  let active = homeBtn;
  const rafQueue = [];
  const view = {
    matchMedia: () => ({ matches: false }),
    requestAnimationFrame: (fn) => { rafQueue.push(fn); return rafQueue.length; },
  };
  const nav = {
    classList: createClassList(),
    ownerDocument: { defaultView: view },
    querySelector(sel) {
      if (sel === "[data-route-nav-indicator]") return indicator;
      if (sel === ".route-button.is-active") return active;
      return null;
    },
  };
  const root = { querySelector: (sel) => (sel === ".route-nav" ? nav : null) };

  // Initial placement is instant (no slide from 0,0)
  assert.equal(syncRouteNavIndicator(root, { animate: true }), true);
  assert.equal(nav.classList.contains("has-indicator"), true);
  assert.equal(nav.classList.contains("is-indicator-instant"), true);
  assert.equal(indicator.style.transform, "translate3d(3px, 3px, 0)");
  assert.equal(indicator.style.width, "58px");
  while (rafQueue.length) rafQueue.shift()();
  assert.equal(nav.classList.contains("is-indicator-instant"), false);

  // Subsequent route switch animates smoothly to Assembly button
  active = asmBtn;
  assert.equal(syncRouteNavIndicator(root, { animate: true }), true);
  assert.equal(nav.classList.contains("is-indicator-instant"), false);
  assert.equal(indicator.style.transform, "translate3d(64px, 3px, 0)");
});

test("animateRouteTransition and animateAssemblyNavigationEnter slide directionally and respect reduced motion", () => {
  const calls = [];
  let reduced = false;
  const makeHost = () => ({
    ownerDocument: { defaultView: { matchMedia: () => ({ matches: reduced }) } },
    animate(keyframes, options) {
      const anim = {
        keyframes,
        options,
        cancelled: false,
        cancel() { this.cancelled = true; },
        addEventListener() {},
      };
      calls.push(anim);
      return anim;
    },
  });

  const host = makeHost();
  const forward = animateRouteTransition(host, "importer", "assembly");
  assert.ok(forward);
  assert.equal(forward.keyframes[0].transform, "translate3d(14px, 0, 0)");

  // Rapid reverse switch cancels the previous animation cleanly
  const backward = animateRouteTransition(host, "assembly", "importer");
  assert.equal(forward.cancelled, true);
  assert.equal(backward.keyframes[0].transform, "translate3d(-14px, 0, 0)");

  const navAnim = animateAssemblyNavigationEnter(makeHost());
  assert.ok(navAnim);
  assert.equal(navAnim.keyframes[0].transform, "translate3d(-10px, 0, 0)");

  reduced = true;
  assert.equal(animateRouteTransition(host, "importer", "assembly"), null);
  assert.equal(animateAssemblyNavigationEnter(makeHost()), null);
});

test("playAppLaunchLogoIntro computes center-to-top-left FLIP flight, hides target logo during flight, and cleans up on finish", () => {
  const body = createFakeElement("body");
  const animations = [];
  const doc = {
    body,
    defaultView: {
      innerWidth: 1200,
      innerHeight: 800,
      matchMedia: () => ({ matches: false }),
    },
    createElement(tag) {
      const el = createFakeElement(tag, {
        animate(keyframes, options) {
          const anim = {
            target: el,
            keyframes,
            options,
            listeners: new Map(),
            cancelled: false,
            cancel() { this.cancelled = true; },
            addEventListener(type, fn) {
              if (!this.listeners.has(type)) this.listeners.set(type, new Set());
              this.listeners.get(type).add(fn);
            },
            emit(type) {
              for (const fn of [...(this.listeners.get(type) || [])]) fn();
            },
          };
          animations.push(anim);
          return anim;
        },
      });
      return el;
    },
  };
  const targetLogo = createFakeElement("svg", {
    getBoundingClientRect: () => ({ left: 10, top: 8, width: 28, height: 28 }),
  });
  const root = {
    ownerDocument: doc,
    querySelector: (sel) => (sel === ".app-brand-logo" ? targetLogo : null),
  };

  const handle = playAppLaunchLogoIntro(root, { logoMarkup: renderAppBrandLogo(), doc, win: doc.defaultView });
  assert.ok(handle);
  assert.equal(targetLogo.classList.contains("is-launch-hidden"), true);
  assert.equal(body.children.length, 1);
  assert.equal(body.children[0].className, "app-launch-intro");
  // Center (600, 400) -> target center (24, 22): dx = -576, dy = -378, scale = 28 / 104
  assert.equal(handle.dx, -576);
  assert.equal(handle.dy, -378);
  assert.ok(Math.abs(handle.targetScale - 28 / 104) < 1e-6);
  assert.equal(animations.length, 2);

  // Finishing logo animation restores target logo and removes overlay cleanly
  animations[1].emit("finish");
  assert.equal(targetLogo.classList.contains("is-launch-hidden"), false);
  assert.equal(body.children.length, 0);

  // Reduced motion skips launch overlay completely
  doc.defaultView.matchMedia = () => ({ matches: true });
  assert.equal(playAppLaunchLogoIntro(root, { logoMarkup: renderAppBrandLogo(), doc, win: doc.defaultView }), null);
  assert.equal(body.children.length, 0);
});

test("shell stylesheet defines sliding route indicator and launch logo intro rules", () => {
  const shellCss = readFileSync(new URL("../../../styles/shell.css", import.meta.url), "utf8");
  const baseCss = readFileSync(new URL("../../../styles/base.css", import.meta.url), "utf8");
  assert.match(shellCss, /\.route-nav-indicator\s*\{[^}]*transition:\s*transform 240ms/);
  assert.match(shellCss, /\.app-launch-intro\s*\{[^}]*position:\s*fixed;[^}]*inset:\s*0;[^}]*pointer-events:\s*none;/);
  assert.match(shellCss, /\.app-brand-logo\.is-launch-hidden\s*\{[^}]*opacity:\s*0;/);
  assert.match(baseCss, /:root\[data-animations="off"\] \*/);
});

test("settings animations toggle defaults on and disables route and launch animations when turned off", () => {
  const zhHtml = renderSettingsContent("zh", DEFAULT_APP_SETTINGS, "appearance");
  assert.match(zhHtml, /id="settings-animations"[^>]*name="animations"[^>]*checked/);
  const enOffHtml = renderSettingsContent("en", { ...DEFAULT_APP_SETTINGS, animations: false }, "appearance");
  assert.match(enOffHtml, /id="settings-animations"[^>]*name="animations"/);
  assert.doesNotMatch(enOffHtml, /id="settings-animations"[^>]*checked/);

  try {
    setAppSettings({ ...DEFAULT_APP_SETTINGS, animations: false }, { persist: false, animateTheme: false });
    const host = {
      ownerDocument: { defaultView: { matchMedia: () => ({ matches: false }) } },
      animate() { throw new Error("should not animate when animations setting is off"); },
    };
    assert.equal(animateRouteTransition(host, "importer", "assembly"), null);
    assert.equal(animateAssemblyNavigationEnter(host), null);
  } finally {
    setAppSettings(DEFAULT_APP_SETTINGS, { persist: false, animateTheme: false });
  }
});
