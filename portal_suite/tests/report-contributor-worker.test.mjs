import assert from "node:assert/strict";
import { createHash, createHmac } from "node:crypto";
import test from "node:test";
import { allocateContributorSlot } from "../../workers/portal-suite-worker/src/report-contributor.js";
import worker from "../../workers/portal-suite-worker/src/index.js";

class Bucket {
  data = new Map();
  version = 0;

  async get(key) {
    const row = this.data.get(key);
    return row ? { etag: row.etag, text: async () => row.body } : null;
  }

  async head(key) { return this.get(key); }

  async put(key, body, { onlyIf = {} } = {}) {
    const current = this.data.get(key);
    if (current && onlyIf.etagDoesNotMatch === "*") return null;
    if (onlyIf.etagMatches && current?.etag !== onlyIf.etagMatches) return null;
    const row = { etag: String(++this.version), body };
    this.data.set(key, row);
    return row;
  }
}

test("conditional assignments converge across concurrent readers, forced collisions and retries", async () => {
  const bucket = new Bucket();
  const keys = [];
  for (let i = 0; keys.length < 6; i++) {
    const key = `external:${i}`;
    if (createHash("sha256").update(key).digest()[0] % 32 === 4) keys.push(key);
  }
  const allocate = (key) => allocateContributorSlot(bucket, key, 500, 100000);
  const requests = [...keys, ...keys, ...keys];
  const slots = await Promise.all(requests.map(allocate));
  const unique = slots.slice(0, keys.length);
  assert.equal(new Set(unique).size, keys.length);
  assert.ok(unique.every(slot => slot > 500 && slot <= 100000));
  assert.deepEqual(slots, [...unique, ...unique, ...unique]);
  assert.equal(bucket.version, 6);
  const fresh = new Bucket();
  fresh.data = new Map(bucket.data);
  assert.deepEqual(await Promise.all(keys.map(k => allocateContributorSlot(fresh, k, 500, 100000))), unique);
});

test("a lost write acknowledgement recovers the sole committed assignment", async () => {
  const bucket = new Bucket();
  const put = bucket.put.bind(bucket);
  let calls = 0;
  bucket.put = async (...args) => {
    calls++;
    await put(...args);
    throw new Error("response lost after commit");
  };
  const allocate = () => allocateContributorSlot(bucket, "one-report", 100, 100000);
  const first = await allocate();
  assert.equal(await allocate(), first);
  assert.equal(calls, 1);
});

test("all remaining slots are usable, including overflow; capacity never recycles an earlier profile", async () => {
  const bucket = new Bucket();
  const slots = new Set();
  const allocate = key => allocateContributorSlot(bucket, key, 99965, 100000);
  for (let i = 0; i < 35; i++) slots.add(await allocate(`report-${i}`));
  assert.equal(slots.size, 35);
  assert.equal(Math.min(...slots), 99966);
  assert.equal(Math.max(...slots), 100000);
  await assert.rejects(allocate("one-more"), { code: "contributor_pool_exhausted" });
  const version = bucket.version;
  for (let i = 0; i < 35; i++) assert.ok(slots.delete(await allocate(`report-${i}`)));
  assert.equal(bucket.version, version);
});

function setup() {
  const bucket = new Bucket();
  return { REPORT_BUCKET: bucket, CATALOG_URL: "https://example.invalid/catalog.json", MASTER_KEY: "test-master", ACCOUNT_STORE_MODE: "r2" };
}

function get(env, source, id, headers = {}) {
  const url = new URL("https://example.invalid/api/report-contributor");
  url.search = new URLSearchParams({ source, report_id: id });
  return worker.fetch(new Request(url, { headers }), env, {});
}

test("canonical report and its Hot archive have one profile; manual Hot posts are distinct", async () => {
  const env = setup(), bucket = env.REPORT_BUCKET, id = "a".repeat(24);
  const hot = "b".repeat(16), manual = "c".repeat(16);
  await bucket.put("edge-static/runtime-data/catalog.json", JSON.stringify({ items: [{ id, title: "Market structure", bank_name: "Example" }] }));
  for (const [slug, source, origin] of [[hot, "catalog", id], [manual, "manual", `hot:${manual}`]]) {
    await bucket.put(`_hot-reports/items/${slug}.json`, JSON.stringify({ id: `hot:${slug}`, title: "Market structure", origin_source: source, origin_report_id: origin }));
    await bucket.put(`_hot-reports/pdfs/${slug}.pdf`, "pdf");
  }
  const catalog = await get(env, "catalog", id);
  assert.equal(catalog.status, 200);
  const profile = (await catalog.json()).contributor;
  assert.ok(profile.name && profile.id && profile.avatar);
  assert.deepEqual((await (await get(env, "hot", `hot:${hot}`)).json()).contributor, profile);
  assert.notEqual((await (await get(env, "hot", `hot:${manual}`)).json()).contributor.id, profile.id);
});

test("gates reject missing, placeholder, retired and signed-out F records before assigning any slot", async (t) => {
  const env = setup(), bucket = env.REPORT_BUCKET;
  const id = "e".repeat(24);
  await bucket.put("edge-static/runtime-data/catalog.json", JSON.stringify({ items: [{ id, title: "Retired", bank_name: "Jefferies" }] }));
  t.mock.method(globalThis, "fetch", async () => new Response(null, { status: 401 }));
  assert.equal((await get(env, "catalog", id)).status, 410);
  assert.equal((await get(env, "catalog", "f".repeat(24))).status, 404);
  assert.equal((await get(env, "external", "12345678")).status, 404);
  assert.equal((await get(env, "REPORT-A", "report-a:12345")).status, 400);
  assert.equal((await get(env, "random", "123456")).status, 400);
  assert.equal((await get(env, "fxbaogao", "123456")).status, 401);
  assert.deepEqual([...bucket.data.keys()].filter(k => k.startsWith("_report-contributors/")), []);
});

test("external search mirror and a verified contact search token can independently prove indexed reports", async (t) => {
  const env = setup(), bucket = env.REPORT_BUCKET;
  env.AUTH_SECRET = "test-signing-key";
  t.mock.method(globalThis, "fetch", async () => new Response(null, { status: 403 }));
  await bucket.put("_search-mirror/external/latest.json", JSON.stringify({items:[{id:"678901", title:"Market structure"}]}));
  const mirror = await get(env, "external", "678901");
  assert.equal(mirror.status, 200);
  const expected = await mirror.json();
  bucket.data.delete("_search-mirror/external/latest.json");
  assert.deepEqual(await (await get(env, "external", "678901")).json(), expected);
  assert.equal((await get(env, "external", "678905")).status, 404);
  const id = "foreign:12345";
  const target = { id, source: "authority", title: "Economic outlook", institution: "Example" };
  const token = await worker.__reportRequestTest.createContactReportTargetToken(env, "authority", id, target);
  assert.ok(token);
  assert.equal((await get(env, "authority", id, { "X-Report-Target": token })).status, 200);
  assert.equal((await get(env, "authority", "foreign:54321", { "X-Report-Target": token })).status, 404);
});


test("F report bylines keep their access check after assigning a slot or losing upstream", async (t) => {
  const env = setup(), bucket = env.REPORT_BUCKET;
  env.AUTH_SECRET = "unit-test-key";
  const user = {id: "user-1", username: "reader", email: "reader@example.invalid"};
  await bucket.put("_account/users/username/reader", JSON.stringify(user));
  const now = Math.floor(Date.now() / 1000);
  const claims = {kind: "user", sub: user.id, username: user.username, email: user.email, iat: now, exp: now + 600};
  const body = Buffer.from(JSON.stringify(claims)).toString("base64url");
  const signature = createHmac("sha256", env.AUTH_SECRET).update(`portal:account-token:v1:${body}`).digest("base64url");
  const lookup = () => worker.fetch(new Request("https://example.invalid/api/report-contributor?source=fxbaogao&report_id=7654321", {
    headers: { Authorization: `Bearer ${body}.${signature}` },
  }), env, {});
  let offline = false;
  t.mock.method(globalThis, "fetch", async () => {
    if (offline) throw new Error("upstream unavailable");
    return Response.json({ code: 0, data: { dataList: [{docId: 7654321, title: "Markets", orgName: "Example"}] } });
  });
  const first = await lookup();
  assert.equal(first.status, 200);
  const expected = await first.json();
  for (const key of bucket.data.keys()) if (key.startsWith("_search-cache/")) bucket.data.delete(key);
  offline = true;
  assert.deepEqual(await (await lookup()).json(), expected);
  assert.equal((await get(env, "fxbaogao", "7654321")).status, 401);
  const read = bucket.get.bind(bucket);
  bucket.get = async key => {
    if (key.startsWith("_account/")) throw new Error("account verification unavailable");
    return read(key);
  };
  const denied = await lookup();
  assert.ok(denied.status >= 400);
  assert.equal((await denied.json()).contributor, undefined);
});

test("legacy think tank slug and canonical filename hash use the same contributor", async (t) => {
  const env = setup();
  const row = {title: "A market report", local_filename: "report_abc123.pdf", pdf_url: "https://example.invalid/report.pdf", institution_en: "Example", date: "261209"};
  env.GH_REPO = "example/repo";
  t.mock.method(globalThis, "fetch", async () => Response.json({ content: Buffer.from(JSON.stringify(row)).toString("base64") }));
  const first = await get(env, "thinktank", "thinktank:abc123");
  assert.equal(first.status, 200);
  const response = await get(env, "thinktank", "thinktank:report_abc123");
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), await first.json());
});
