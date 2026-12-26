// Render one pinned, public homepage through the reviewed Worker. The input is
// data only. No service, network, credentials or writable storage are provided.
import { readFileSync } from "node:fs";
import worker from "../workers/edge-static-host/src/index.js";

const url = new URL(process.argv[2]);
if (url.protocol !== "https:" || url.href !== url.origin + url.pathname ||
    !["/", "/en/", "/it/", "/de/", "/fr/"].includes(url.pathname)) {
  throw new Error("Unexpected homepage route");
}
globalThis.fetch = () => { throw new Error("Offline replay cannot fetch"); };
const page = readFileSync(0);
const prefix = "edge-static/slots/a/";
const response = await worker.fetch(new Request(url), {
  STATIC_PREFIX: prefix,
  STATIC_RELEASE: "0".repeat(32),
  STATIC_BUCKET: {
    async get(key) {
      if (key !== prefix + url.pathname.slice(1) + "index.html") throw new Error("Unexpected static read");
      return { body: page, size: page.byteLength, writeHttpMetadata(h) { h.set("content-type", "text/html"); } };
    },
  },
});
if (response.status !== 200) throw new Error("Homepage projection failed");
process.stdout.write(Buffer.from(await response.arrayBuffer()));
