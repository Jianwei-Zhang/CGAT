import test from "node:test";
import assert from "node:assert/strict";
import { nextDragIntent } from "../drag-gesture-intent.js";

test("pending keeps click slop, rejects diagonal ambiguity, and locks only clear horizontal motion", () => {
  for (const flags of [{ outside: true }, { hasDropDestination: true }]) {
    assert.equal(nextDragIntent("pending", { dx: -2, dy: 3, ...flags }), "pending");
    assert.equal(nextDragIntent("pending", { dx: 0, dy: 4, ...flags }), "lifted");
  }
  for (const [dx, dy] of [[11, 0], [12, 10], [0, -19], [-20, 22], [30, -30]]) {
    assert.equal(nextDragIntent("pending", { dx, dy }), "pending");
  }
  assert.equal(nextDragIntent("pending", { dx: -12, dy: 9 }), "horizontal");
  assert.equal(nextDragIntent("pending", { dx: 13, dy: -10 }), "horizontal");
  assert.equal(nextDragIntent("pending", { dx: -17, dy: -20 }), "lifted");
  assert.equal(nextDragIntent("pending", { dx: 20, dy: 23 }), "lifted");
});

test("horizontal lock resists wobble even when reversing direction, but yields to breakout or explicit destinations", () => {
  let intent = nextDragIntent("pending", { dx: 16, dy: 2 });
  for (const dy of [-30, 25, -25, 30, 43, -43]) {
    intent = nextDragIntent(intent, { dx: 0, dy });
    assert.equal(intent, "horizontal");
  }
  for (const flags of [{ outside: true }, { hasDropDestination: true }, { dy: -44 }, { dy: 44 }]) {
    assert.equal(nextDragIntent(intent, { dx: 300, dy: 0, ...flags }), "lifted");
  }
});

test("transfer stays lifted, while graph re-entry uses hysteresis below the lift threshold", () => {
  const near = { dx: 10, dy: -4 };
  assert.equal(nextDragIntent("lifted", near), "lifted");
  for (const flags of [{ outside: true }, { hasDropDestination: true }, { dy: 20 }]) {
    assert.equal(nextDragIntent("lifted", { ...near, allowReentry: true, ...flags }), "lifted");
  }
  assert.equal(nextDragIntent("lifted", { ...near, allowReentry: true }), "pending");
});
