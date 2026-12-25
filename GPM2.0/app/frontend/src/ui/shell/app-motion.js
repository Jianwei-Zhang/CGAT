import { areAppAnimationsEnabled } from "../../services/app-settings.js";

const ROUTE_ORDER = new Map([
  ["importer", 0],
  ["workspace", 0],
  ["assembly", 1],
]);

const ROUTE_EASING = "cubic-bezier(0.22, 1, 0.36, 1)";
const LAUNCH_LOGO_START_PX = 104;
const LAUNCH_LOGO_DURATION_MS = 660;
const LAUNCH_BACKDROP_DURATION_MS = 580;
const LAUNCH_SAFETY_TIMEOUT_MS = 950;

const activeAnimations = new WeakMap();
const navIndicatorBindings = new WeakMap();

export function prefersReducedMotion(win = globalThis.window || globalThis) {
  if (!areAppAnimationsEnabled()) return true;
  try {
    return win?.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches === true;
  } catch {
    return false;
  }
}

export function resolveRouteTransitionDirection(previousRoute, nextRoute) {
  const prevIndex = ROUTE_ORDER.get(String(previousRoute || ""));
  const nextIndex = ROUTE_ORDER.get(String(nextRoute || ""));
  if (prevIndex == null || nextIndex == null || prevIndex === nextIndex) {
    return 0;
  }
  return nextIndex > prevIndex ? 1 : -1;
}

function cancelNodeAnimation(node) {
  const previous = activeAnimations.get(node);
  if (!previous) return;
  activeAnimations.delete(node);
  try {
    previous.cancel?.();
  } catch {
    // ignore already-finished animations
  }
}

function runSingleAnimation(node, keyframes, options) {
  if (!node || typeof node.animate !== "function") return null;
  cancelNodeAnimation(node);
  let animation = null;
  try {
    animation = node.animate(keyframes, options);
  } catch {
    return null;
  }
  if (!animation) return null;
  activeAnimations.set(node, animation);
  const clear = () => {
    if (activeAnimations.get(node) === animation) {
      activeAnimations.delete(node);
    }
  };
  animation.addEventListener?.("finish", clear, { once: true });
  animation.addEventListener?.("cancel", clear, { once: true });
  if (typeof animation.addEventListener !== "function" && animation.finished?.finally) {
    animation.finished.finally(clear).catch?.(() => {});
  }
  return animation;
}

export function syncRouteNavIndicator(root, { animate = true } = {}) {
  const nav = root?.querySelector?.(".route-nav");
  const indicator = nav?.querySelector?.("[data-route-nav-indicator]");
  const activeButton = nav?.querySelector?.(".route-button.is-active");
  if (!nav || !indicator || !activeButton) return false;

  const width = Number(activeButton.offsetWidth || 0);
  const height = Number(activeButton.offsetHeight || 0);
  if (!(width > 0 && height > 0)) return false;

  const left = Number(activeButton.offsetLeft || 0);
  const top = Number(activeButton.offsetTop || 0);
  const view = nav.ownerDocument?.defaultView || globalThis.window || globalThis;
  const alreadyPositioned = Boolean(nav.classList?.contains?.("has-indicator"));
  const instant = !animate || !alreadyPositioned || prefersReducedMotion(view);

  if (instant) {
    nav.classList?.add?.("is-indicator-instant");
  } else {
    nav.classList?.remove?.("is-indicator-instant");
  }

  if (indicator.style) {
    indicator.style.width = `${width}px`;
    indicator.style.height = `${height}px`;
    indicator.style.transform = `translate3d(${left}px, ${top}px, 0)`;
  }
  nav.classList?.add?.("has-indicator");

  if (instant) {
    const release = () => nav.classList?.remove?.("is-indicator-instant");
    if (typeof view?.requestAnimationFrame === "function") {
      view.requestAnimationFrame(() => view.requestAnimationFrame(release));
    } else {
      release();
    }
  }
  return true;
}

export function bindRouteNavIndicator(root) {
  navIndicatorBindings.get(root)?.();
  const nav = root?.querySelector?.(".route-nav");
  if (!nav) return () => {};
  const view = nav.ownerDocument?.defaultView || globalThis.window || globalThis;
  const resync = () => syncRouteNavIndicator(root, { animate: false });

  let observer = null;
  if (typeof view?.ResizeObserver === "function") {
    observer = new view.ResizeObserver(resync);
    observer.observe(nav);
    for (const button of nav.querySelectorAll?.(".route-button") || []) {
      observer.observe(button);
    }
  }
  const onResize = () => resync();
  view?.addEventListener?.("resize", onResize);
  const fonts = nav.ownerDocument?.fonts;
  fonts?.addEventListener?.("loadingdone", onResize);

  const dispose = () => {
    observer?.disconnect?.();
    view?.removeEventListener?.("resize", onResize);
    fonts?.removeEventListener?.("loadingdone", onResize);
    if (navIndicatorBindings.get(root) === dispose) {
      navIndicatorBindings.delete(root);
    }
  };
  navIndicatorBindings.set(root, dispose);
  resync();
  return dispose;
}

export function animateRouteTransition(host, previousRoute, nextRoute) {
  const direction = resolveRouteTransitionDirection(previousRoute, nextRoute);
  if (!host || !direction) return null;
  const view = host.ownerDocument?.defaultView || globalThis.window || globalThis;
  if (prefersReducedMotion(view)) return null;
  return runSingleAnimation(
    host,
    [
      { opacity: 0.01, transform: `translate3d(${14 * direction}px, 0, 0)` },
      { opacity: 1, transform: "translate3d(0, 0, 0)" },
    ],
    {
      duration: 220,
      easing: ROUTE_EASING,
      fill: "none",
    },
  );
}

export function animateAssemblyNavigationEnter(navigation) {
  if (!navigation) return null;
  const view = navigation.ownerDocument?.defaultView || globalThis.window || globalThis;
  if (prefersReducedMotion(view)) return null;
  return runSingleAnimation(
    navigation,
    [
      { opacity: 0, transform: "translate3d(-10px, 0, 0)" },
      { opacity: 1, transform: "translate3d(0, 0, 0)" },
    ],
    {
      duration: 220,
      easing: ROUTE_EASING,
      fill: "none",
    },
  );
}

export function playAppLaunchLogoIntro(
  root,
  {
    logoMarkup = "",
    doc = root?.ownerDocument || globalThis.document,
    win = doc?.defaultView || globalThis.window || globalThis,
  } = {},
) {
  if (!root || !doc?.body || !logoMarkup || prefersReducedMotion(win)) return null;
  const targetLogo = root.querySelector?.(".app-brand-logo");
  if (!targetLogo || typeof targetLogo.getBoundingClientRect !== "function") return null;

  const rect = targetLogo.getBoundingClientRect();
  const viewportWidth = Number(win?.innerWidth || 0);
  const viewportHeight = Number(win?.innerHeight || 0);
  if (!(rect?.width > 0 && rect?.height > 0 && viewportWidth > 0 && viewportHeight > 0)) {
    return null;
  }

  const overlay = doc.createElement("div");
  overlay.className = "app-launch-intro";
  overlay.setAttribute("aria-hidden", "true");
  const backdrop = doc.createElement("div");
  backdrop.className = "app-launch-intro-backdrop";
  const flyingLogo = doc.createElement("div");
  flyingLogo.className = "app-launch-intro-logo";
  flyingLogo.innerHTML = logoMarkup;
  overlay.appendChild(backdrop);
  overlay.appendChild(flyingLogo);

  if (typeof flyingLogo.animate !== "function" || typeof backdrop.animate !== "function") {
    return null;
  }

  const dx = (rect.left + rect.width / 2) - (viewportWidth / 2);
  const dy = (rect.top + rect.height / 2) - (viewportHeight / 2);
  const targetScale = rect.width / LAUNCH_LOGO_START_PX;

  targetLogo.classList?.add?.("is-launch-hidden");
  doc.body.appendChild(overlay);

  let finished = false;
  let safetyTimer = null;
  let logoAnim = null;
  let backdropAnim = null;

  const finish = () => {
    if (finished) return;
    finished = true;
    if (safetyTimer != null) {
      clearTimeout(safetyTimer);
      safetyTimer = null;
    }
    targetLogo.classList?.remove?.("is-launch-hidden");
    overlay.remove?.();
  };

  try {
    backdropAnim = backdrop.animate(
      [
        { opacity: 1, offset: 0 },
        { opacity: 1, offset: 0.4 },
        { opacity: 0, offset: 1, easing: ROUTE_EASING },
      ],
      {
        duration: LAUNCH_BACKDROP_DURATION_MS,
        fill: "forwards",
      },
    );
    logoAnim = flyingLogo.animate(
      [
        { opacity: 0, transform: "translate3d(0, 8px, 0) scale(0.84)", offset: 0, easing: ROUTE_EASING },
        { opacity: 1, transform: "translate3d(0, 0, 0) scale(1)", offset: 0.24 },
        { opacity: 1, transform: "translate3d(0, 0, 0) scale(1)", offset: 0.38, easing: ROUTE_EASING },
        {
          opacity: 1,
          transform: `translate3d(${dx.toFixed(2)}px, ${dy.toFixed(2)}px, 0) scale(${targetScale.toFixed(4)})`,
          offset: 1,
        },
      ],
      {
        duration: LAUNCH_LOGO_DURATION_MS,
        fill: "forwards",
      },
    );
  } catch {
    finish();
    return null;
  }

  if (typeof logoAnim?.addEventListener === "function") {
    logoAnim.addEventListener("finish", finish, { once: true });
    logoAnim.addEventListener("cancel", finish, { once: true });
  } else if (logoAnim?.finished?.finally) {
    logoAnim.finished.finally(finish).catch?.(() => {});
  } else {
    finish();
    return null;
  }

  safetyTimer = setTimeout(finish, LAUNCH_SAFETY_TIMEOUT_MS);

  return {
    finish: () => {
      try { logoAnim?.cancel?.(); } catch {}
      try { backdropAnim?.cancel?.(); } catch {}
      finish();
    },
    dx,
    dy,
    targetScale,
  };
}
