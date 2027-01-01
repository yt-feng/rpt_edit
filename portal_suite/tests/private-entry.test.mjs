import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { runInNewContext } from "node:vm";

const source = readFileSync(new URL("../site_src/assets/private-entry.js", import.meta.url), "utf8");
const admin = { token: "sample", user: { id: "1", role: "super" } };

async function open(session, response) {
  let redirects = 0, requests = 0, parsed = 0;
  await runInNewContext(source, {
    location: { pathname: "/activity.html", replace(path) { assert.equal(path, "/"); redirects++; } },
    document: { documentElement: { replaceChildren() {} } },
    localStorage: { getItem() { return JSON.stringify(session); } },
    async fetch(path, options) {
      requests++;
      assert.equal(path, "/activity.html");
      assert.equal(options.headers.Authorization, "Bearer sample");
      assert.equal(options.credentials, "omit");
      assert.equal(options.cache, "no-store");
      assert.equal(options.mode, "same-origin");
      assert.equal(options.redirect, "error");
      if (!response) throw new Error("offline");
      return response;
    },
    DOMParser: class { parseFromString() { parsed++; } },
  });
  return { redirects, requests, parsed };
}

test("no private request for ordinary sessions", async () => {
  for (const session of [null, {}, { ...admin, token: "" }, { ...admin, user: { id: "2", role: "user" } }]) {
    assert.deepEqual(await open(session), { redirects: 1, requests: 0, parsed: 0 });
  }
});

test("no private markup on failed checks or an unmarked success", async () => {
  for (const reply of [null, new Response("", { status: 404 }), new Response("public fallback")]) {
    assert.deepEqual(await open(admin, reply), { redirects: 1, requests: 1, parsed: 0 });
  }
});
