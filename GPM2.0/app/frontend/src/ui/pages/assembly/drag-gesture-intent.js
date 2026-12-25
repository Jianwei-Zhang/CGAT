// Distances are CSS pixels from pointerdown, not per-event deltas. The position
// controller may preview small moves before a horizontal lock is established.
export const DRAG_START_PX = 4;

export function nextDragIntent(intent, { dx, dy, outside = false, hasDropDestination = false, allowReentry = false }) {
  const x = Math.abs(dx), y = Math.abs(dy);
  if (intent === "lifted") {
    // Use hysteresis below the 20px lift threshold. Transfers own the pointer
    // until release; only the graph can put its delete ghost back on the bar.
    return allowReentry && !outside && !hasDropDestination && y < 16 ? "pending" : "lifted";
  }
  if (intent === "pending" && Math.hypot(x, y) < DRAG_START_PX) return "pending";
  if (outside || hasDropDestination) return "lifted";
  if (intent === "horizontal") return y >= 44 ? "lifted" : "horizontal";
  if (y >= 20 && y >= x * 1.15) return "lifted";
  return x >= 12 && x >= y * 1.3 ? "horizontal" : "pending";
}
