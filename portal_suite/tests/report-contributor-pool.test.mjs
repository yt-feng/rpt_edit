import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";
import {
  REPORT_CONTRIBUTOR_COUNT, reportContributorProfile,
} from "../../workers/portal-suite-worker/src/report-contributor-pool.js";

test("all 100,000 v1 aliases have distinct IDs, human-readable names and visible grid patterns", () => {
  assert.equal(REPORT_CONTRIBUTOR_COUNT, 100_000);
  const names = new Set(), ids = new Set(), patterns = new Set();
  const catalogue = createHash("sha256");
  for (let slot = 1; slot <= REPORT_CONTRIBUTOR_COUNT; slot++) {
    const { id, name, avatar } = reportContributorProfile(slot);
    assert.match(id, /^kc-c-\d{6}$/u);
    assert.match(name, /^(?:\p{Script=Han}{3}|[A-Z][a-z]+ [A-Z][a-z]+)$/u);
    assert.match(avatar, /^data:image\/svg\+xml,/u);
    const svg = decodeURIComponent(avatar.slice(avatar.indexOf(",") + 1));
    const cells = [...svg.matchAll(/M([1-6]) ([1-6])h1v1h-1z/gu)];
    assert.ok(cells.length >= 2 && cells.length % 2 === 0);
    // Compare actual pixels independently of palette, encoding and path order.
    let pattern = 0n;
    for (const [, x, y] of cells) pattern |= 1n << BigInt((Number(y) - 1) * 6 + Number(x) - 1);
    names.add(name); ids.add(id); patterns.add(pattern);
    catalogue.update(`${id}\0${name}\0${avatar}\n`);
  }
  assert.equal(names.size, REPORT_CONTRIBUTOR_COUNT);
  assert.equal(ids.size, REPORT_CONTRIBUTOR_COUNT);
  assert.equal(patterns.size, REPORT_CONTRIBUTOR_COUNT);
  // A vocabulary edit could silently rename thousands of previously bound reports.
  assert.equal(catalogue.digest("hex"), "d4aff0093e9ef2d289661f0b2ef1a3b978fcfb6abc954fe80fddc2c1b5a4da95");
});

test("lookup rejects missing, coerced and out-of-range slots", () => {
  for (const slot of [undefined, null, 0, -1, 2.5, Infinity, NaN, "45", 100_001]) {
    assert.throws(() => reportContributorProfile(slot), RangeError);
  }
});
