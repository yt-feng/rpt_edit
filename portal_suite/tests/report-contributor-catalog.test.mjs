import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import test from "node:test";
import {
  historicalContributorSlot, HISTORICAL_CONTRIBUTOR_COUNT,
} from "../../workers/portal-suite-worker/src/report-contributor-catalog.js";

test("the frozen public archive retains every original one-to-one slot", async () => {
  const source = await readFile(new URL("../../workers/portal-suite-worker/src/report-contributor-catalog.js", import.meta.url), "utf8");
  const rows = source.match(/[a-f0-9]{24}(?=\n|`)/g);
  assert.equal(HISTORICAL_CONTRIBUTOR_COUNT, 17876);
  assert.equal(rows.length, HISTORICAL_CONTRIBUTOR_COUNT);
  assert.equal(createHash("sha256").update(rows.join("\n")).digest("hex"),
    "271fb76324c130fdaa16622136d1b892f0cf5a67fd528e7d5852a6259d3c072b");
  rows.forEach((id, index) => assert.equal(historicalContributorSlot("catalog", id), index + 1));
  assert.equal(historicalContributorSlot("catalog", "0".repeat(24)), 0);
  assert.equal(historicalContributorSlot("external", rows[0]), 0);
});
