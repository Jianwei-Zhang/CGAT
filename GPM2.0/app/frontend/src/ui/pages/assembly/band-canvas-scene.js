export const TRACK_BAND_CANVAS_BOUND = Symbol("trackBandCanvasBound");
const MAX_REGISTERED_SCENES = 24;
const registeredScenes = new Map();
const parsedScenes = new WeakMap();
let nextRegisteredSceneId = 0;

export function registerBandCanvasScene(scene) {
  if (!scene || typeof scene !== "object") return "";
  const id = String(++nextRegisteredSceneId);
  registeredScenes.set(id, scene);
  while (registeredScenes.size > MAX_REGISTERED_SCENES) {
    const oldest = registeredScenes.keys().next().value;
    registeredScenes.delete(oldest);
  }
  return id;
}

export function resolveRegisteredSceneId(sceneNode) {
  return String(
    sceneNode?.dataset?.trackBandCanvasSceneId
      ?? sceneNode?.getAttribute?.("data-track-band-canvas-scene-id")
      ?? "",
  ).trim();
}

export function readTrackBandCanvasScene(layer) {
  const boundScene = layer?.[TRACK_BAND_CANVAS_BOUND]?.paintedScene;
  const sceneNode = layer?.querySelector?.("[data-track-band-canvas-scene]");
  const registeredId = resolveRegisteredSceneId(sceneNode);
  if (registeredId && registeredScenes.has(registeredId)) {
    return registeredScenes.get(registeredId);
  }
  if (boundScene && registeredId && layer[TRACK_BAND_CANVAS_BOUND].registeredId === registeredId) {
    return boundScene;
  }
  // Local worker scripts are replaced with the layout, never patched. Avoid
  // walking their (potentially multi-megabyte) text on every pointer move.
  if (boundScene?.kind?.startsWith("subview-") && !registeredId) return boundScene;
  if (!sceneNode) {
    return boundScene || null;
  }
  // Share worker geometry with the hit index. Main's hide action can replace
  // the JSON in-place, so invalidate on changes to the script contents.
  const text = sceneNode.textContent || "";
  const cached = parsedScenes.get(sceneNode);
  if (cached?.text === text) return cached.scene;
  try {
    const scene = JSON.parse(String(text).trim() || "null");
    parsedScenes.set(sceneNode, { text, scene });
    return scene;
  } catch {
    return null;
  }
}

export function takeRegisteredScene(layer, id) {
  const scene = readTrackBandCanvasScene(layer);
  if (scene) registeredScenes.delete(id);
  return scene;
}
