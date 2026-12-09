import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";

const state = { release_id: "old", tree_sha256: "before" };
const publication = {
  release: state.release_id,
  tree: state.tree_sha256,
  files: {
    "/terms.html": { text: "Current terms", headers: { "Content-Type": "text/html" } },
    "/llms.txt": { text: "Current index", headers: { "Content-Type": "text/plain" } },
  },
};
const module = (await readFile(new URL("index.mjs", import.meta.url), "utf8"))
  .replace("/*__TERMS_PUBLICATION__*/ null", JSON.stringify(publication));
const { default: worker } = await import("data:text/javascript;base64," + Buffer.from(module).toString("base64"));

function fixture(snapshot = state) {
  return {
    SITE_HOST: "fixture.invalid",
    ORIGIN: { fetch: async request => {
      if (new URL(request.url).pathname === "/.well-known/edge-state") return Response.json(snapshot);
      return new Response(request.method === "HEAD" ? null : "Origin");
    } },
  };
}
const at = (path, init) => new Request("https://fixture.invalid" + path, init);

test("only approved public paths use the updated files during the current rebuild", async () => {
  const env = fixture();
  for (const [path, text] of [["/terms.html?ref=footer", "Current terms"], ["/llms.txt", "Current index"]]) {
    const body = await worker.fetch(at(path), env);
    assert.equal(await body.text(), text);
    assert.equal(body.headers.get("Cache-Control"), "no-store");
    const head = await worker.fetch(at(path, { method: "HEAD" }), env);
    assert.equal(head.headers.get("Content-Type"), body.headers.get("Content-Type"));
    assert.equal(await head.text(), "");
  }
  assert.equal(await (await worker.fetch(at("/account.html"), env)).text(), "Origin");
  assert.equal(await (await worker.fetch(at("/terms.html", { method: "POST" }), env)).text(), "Origin");
  assert.equal((await worker.fetch(new Request("https://preview.invalid/terms.html"), env)).status, 404);
});

test("the exact active release is required before serving the staged version", async () => {
  for (const env of [fixture({ release_id: "new", tree_sha256: "before" }), fixture({ release_id: "old", tree_sha256: "other" })]) {
    assert.equal(await (await worker.fetch(at("/terms.html"), env)).text(), "Origin");
  }
});
