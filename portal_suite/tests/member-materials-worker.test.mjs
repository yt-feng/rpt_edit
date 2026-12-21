import assert from "node:assert/strict";
import { createHmac, randomUUID } from "node:crypto";
import test from "node:test";
import worker from "../../workers/portal-suite-worker/src/index.js";

const origin = "https://portal.example.invalid";
const owner = "materials-owner@example.invalid";
const secret = "materials-test-key";
const reader = { id: "reader-id", username: "reader", email: "reader@example.invalid" };
const author = { id: "author-id", username: "author", email: "author@example.invalid" };
const admin = { id: "super-id", username: "admin-a", email: "admin-a@users.portal.example.invalid" };
const operator = { id: "operator-id", username: "operator-a", email: "operator-a@users.portal.example.invalid" };

class MemoryR2 {
  rows = new Map();
  version = 0;
  seed(key, data) { this.rows.set(key, { value: JSON.stringify(data), etag: String(++this.version) }); }
  async get(key) {
    const row = this.rows.get(key);
    if (!row) return null;
    return { etag: row.etag, body: row.value, size: Buffer.byteLength(row.value),
      json: async () => JSON.parse(row.value), text: async () => row.value };
  }
  async put(key, value, { onlyIf } = {}) {
    const old = this.rows.get(key);
    if (onlyIf?.etagMatches && onlyIf.etagMatches !== old?.etag) return null;
    if (onlyIf?.etagDoesNotMatch === "*" && old) return null;
    const etag = String(++this.version);
    const body = value instanceof ReadableStream ? Buffer.from(await new Response(value).arrayBuffer()) : String(value);
    this.rows.set(key, { etag, value: body });
    return { etag, size: Buffer.byteLength(body) };
  }
  async list({ prefix = "" } = {}) {
    return { objects: [...this.rows.keys()].filter(key => key.startsWith(prefix)).sort().map(key => ({ key })), truncated: false };
  }
  async delete(key) { this.rows.delete(key); }
}

function token(user) {
  const now = Math.floor(Date.now() / 1000);
  const body = Buffer.from(JSON.stringify({ kind: "user", sub: user.id, username: user.username, email: user.email,
    session_epoch: "", iat: now, exp: now + 3600 })).toString("base64url");
  return body + "." + createHmac("sha256", secret).update("portal:account-token:v1:" + body).digest("base64url");
}

function fixture(t) {
  const bucket = new MemoryR2();
  const sent = [];
  const network = t.mock.method(globalThis, "fetch", async () => { throw new Error("Unexpected outbound request"); });
  t.after(() => assert.equal(network.mock.callCount(), 0));
  const env = { ACCOUNT_STORE_MODE: "r2", REPORT_BUCKET: bucket, PASSWORD_SECRET: secret, ALLOWED_ORIGIN: origin,
    OWNER_NOTIFICATION_EMAIL: owner, NEWSFEED_EMAIL_PROVIDER: "cloudflare",
    EMAIL: { async send(message) { sent.push(message); return { messageId: "test-message" }; } },
  };
  for (const user of [reader, author, admin, operator]) {
    for (const field of ["id", "username", "email"]) bucket.seed(`_account/users/${field}/${encodeURIComponent(user[field])}`, user);
  }
  function grant(user, kind = "access", values = {}) {
    bucket.seed(`_account/${kind}/${encodeURIComponent(user.email)}`, {
      id: "grant", email: user.email, access_mode: "all", plan: "annual", status: "active",
      lifetime: false, current_period_end: new Date(Date.now() + 86400000).toISOString(),
      duration_value: "6", download_limit: 0, download_count: 0, download_items: [],
      institutions: [], industries: [], page_ranges: [], ...values,
    });
  }
  async function call(path, user, data, file) {
    const waits = [];
    const headers = { Origin: origin };
    if (user) headers.Authorization = `Bearer ${token(user)}`;
    if (data) headers["Content-Type"] = "application/json";
    if (file) {
      headers["Content-Type"] = "application/octet-stream";
      headers["Content-Length"] = String(file.byteLength);
      headers["X-Material-Metadata"] = Buffer.from(JSON.stringify(data)).toString("base64url");
    }
    const request = new Request(origin + "/api/" + path, {
      headers, ...(data ? { method: "POST", body: file || JSON.stringify(data) } : {}),
    });
    const result = await worker.fetch(request, env, { waitUntil(promise) { waits.push(promise); } });
    await Promise.all(waits);
    const type = result.headers.get("content-type");
    if (type?.includes("text/html")) return { status: result.status, html: await result.text() };
    if (type?.includes("application/octet-stream")) return { status: result.status, bytes: Buffer.from(await result.arrayBuffer()) };
    return { status: result.status, data: await result.json() };
  }
  return { grant, call, sent };
}

function submission() {
  return {
    operation_id: randomUUID(), title: "电力行业资料汇编",
    description: "编制说明\n" + "本材料对比了发电量、电力需求和新增装机容量。".repeat(20) + "\n附录包含原始口径。",
    link: "https://drive.google.com/file/d/materials-fixture/view",
  };
}

test("the public contribution page exposes no private account or review data", async t => {
  const { call, sent } = fixture(t);
  const page = await call("member-materials");
  assert.equal(page.status, 200);
  assert.match(page.html, /<html\b/i);
  assert.equal(page.html.includes(owner), false);
  assert.equal((await call("member-materials/mine")).status, 401);
  assert.equal((await call("member-materials/reviews")).status, 401);
  assert.equal((await call("member-materials/submit", null, submission())).status, 401);
  assert.equal((await call("account/ai-research-credits")).status, 401);
  assert.equal(sent.length, 0);
});

for (const [name, allowed, ...grants] of [
  ["free reader", false],
  ["three months even with a longer expiry", false, ["access", { duration_value: "3", current_period_end: "2099-01-01T00:00:00Z" }]],
  ["quarterly plan in an annual entitlement row", false, ["entitlements", { source_plan_code: "NOVA-Q" }]],
  ["two concurrent quarters", false, ["access", { duration_value: "3" }], ["entitlements", { source_plan_code: "NOVA-Q" }]],
  ["expired grant", false, ["access", { current_period_end: "2020-01-01T00:00:00Z" }]],
  ["expired subscription", false, ["entitlements", { current_period_end: "2020-01-01T00:00:00Z" }]],
  ["revoked grant", false, ["access", { status: "inactive", access_mode: "none" }]],
  ["filtered year", false, ["access", { access_mode: "filters", institutions: ["Example"], duration_value: "12" }]],
  ["trial subscription", false, ["entitlements", { status: "trialing" }]],
  ["three-day plan", false, ["entitlements", { source_plan_code: "NOVA-3D" }]],
  ["trial grant", false, ["access", { duration_value: "trial_3d", download_limit: 10 }]],
  ["short grant and concurrent trial", false, ["access", { duration_value: "1" }], ["entitlements", { status: "trialing" }]],
  ["exactly six months with a day left", true, ["access"]],
  ["historical nine-month grant", true, ["access", { duration_value: "9" }]],
  ["historical eighteen-month grant", true, ["access", { duration_value: "18" }]],
  ["annual subscription with a day left", true, ["entitlements"]],
  ["lifetime", true, ["access", { lifetime: true, duration_value: "lifetime", current_period_end: null }]],
  ["six months with a concurrent trial", true, ["access"], ["vid2ppt_trial", { duration_value: "trial_3d", download_limit: 10 }]],
]) {
  test(`account entry, usage and submission agree for ${name}`, async t => {
    const { grant, call, sent } = fixture(t);
    for (const [kind, values] of grants) grant(reader, kind, values);
    const credits = await call("account/ai-research-credits", reader);
    assert.equal(credits.status, 200);
    assert.equal(credits.data.can_submit_materials, allowed);
    assert.equal(credits.data.can_review_materials, false);
    const mine = await call("member-materials/mine", reader);
    assert.equal(mine.status, 200);
    assert.equal(mine.data.eligible, allowed);
    assert.equal(mine.data.admin, false);
    assert.deepEqual(mine.data.items, []);
    assert.equal(mine.data.used_bytes, 0);
    if (allowed) assert.equal(mine.data.remaining_bytes, 100_000_000);
    const submitted = await call("member-materials/submit", reader, submission());
    assert.equal(submitted.status, allowed ? 200 : 403, JSON.stringify(submitted.data));
    assert.equal(sent.length, allowed ? 1 : 0);
    if (!allowed) assert.deepEqual((await call("member-materials/mine", reader)).data.items, []);
  });
}

test("the owner receives the complete submission and a review link, and only super can access the queue", async t => {
  const { grant, call, sent } = fixture(t);
  grant(author);
  grant(reader);
  const form = submission();
  const result = await call("member-materials/submit", author, form);
  assert.equal(result.status, 200, JSON.stringify(result.data));
  const id = result.data.item.id;
  assert.ok(id);
  assert.equal(sent.length, 1);
  const mail = sent[0];
  const reviewUrl = origin + "/api/member-materials?review=" + id;
  assert.equal(mail.to, owner);
  assert.ok(mail.subject.includes(form.title));
  for (const value of [form.title, form.description, form.link, author.email, reviewUrl]) {
    assert.ok(mail.text.includes(value), "missing owner email text: " + value.slice(0, 35));
  }
  assert.ok(mail.html.includes(`href="${reviewUrl}"`));
  assert.ok(mail.html.includes(form.description));
  assert.ok(mail.html.includes(form.link));
  assert.equal(JSON.stringify(result.data).includes(owner), false);
  const mine = await call("member-materials/mine", author);
  assert.deepEqual(mine.data.items.map(item => item.id), [id]);
  assert.equal(mine.data.used_bytes, 0);
  assert.deepEqual((await call("member-materials/mine", reader)).data.items, []);
  const decision = { id, decision: "gifted", link: "https://www.dropbox.com/s/example/gift.pdf" };
  for (const user of [author, reader, operator]) {
    assert.equal((await call("account/ai-research-credits", user)).data.can_review_materials, false);
    assert.equal((await call("member-materials/reviews", user)).status, 403);
    assert.equal((await call("member-materials/review", user, decision)).status, 403);
  }
  assert.equal((await call("account/ai-research-credits", admin)).data.can_review_materials, true);
  assert.equal((await call("member-materials/mine", admin)).data.admin, true);
  const reviews = await call("member-materials/reviews", admin);
  assert.equal(reviews.status, 200);
  assert.deepEqual(reviews.data.items.map(item => item.id), [id]);
  assert.equal(reviews.data.items[0].description, form.description);
  assert.equal(reviews.data.items[0].link, form.link);
  assert.equal((await call("member-materials/review", admin, decision)).status, 200);
  assert.equal((await call("member-materials/mine", author)).data.items[0].gift.link, decision.link);
  assert.deepEqual((await call("member-materials/mine", reader)).data.items, []);
  const page = await call("member-materials?review=" + id);
  assert.equal(page.status, 200);
  assert.equal(page.html.includes(form.link), false);
  assert.equal(page.html.includes(form.description), false);
  assert.equal(page.html.includes(decision.link), false);
});

test("file submissions notify the owner once and require current eligibility on every upload", async t => {
  const { grant, call, sent } = fixture(t);
  grant(author);
  const file = Buffer.alloc(1_230_000);
  const form = { ...submission(), link: "", filename: "资料汇编.pdf" };
  const first = await call("member-materials/submit", author, form, file);
  assert.equal(first.status, 200, JSON.stringify(first.data));
  assert.equal(first.data.item.notification_status, "sent");
  const retry = await call("member-materials/submit", author, form, file);
  assert.equal(retry.status, 200);
  assert.equal(retry.data.item.id, first.data.item.id);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].to, owner);
  for (const value of [form.title, form.description, form.filename, "1.23 MB", "/api/member-materials?review=" + first.data.item.id]) {
    assert.ok(sent[0].text.includes(value));
  }
  assert.doesNotMatch(sent[0].text, /_account|attachments\//);
  const filePath = "member-materials/file?id=" + first.data.item.id;
  assert.equal((await call(filePath)).status, 401);
  assert.equal((await call(filePath, operator)).status, 403);
  assert.deepEqual((await call(filePath, admin)).bytes, file);
  const mine = await call("member-materials/mine", author);
  assert.equal(mine.data.used_bytes, file.byteLength);
  assert.equal(mine.data.remaining_bytes, 100_000_000 - file.byteLength);
  grant(author, "access", { duration_value: "3" });
  const downgraded = await call("account/ai-research-credits", author);
  assert.equal(downgraded.data.can_submit_materials, false);
  assert.equal(downgraded.data.has_material_history, true);
  assert.equal((await call("account/ai-research-credits", reader)).data.has_material_history, false);
  const denied = await call("member-materials/submit", author, { ...form, operation_id: randomUUID() }, file);
  assert.equal(denied.status, 403);
  assert.equal(sent.length, 1);
  assert.equal((await call("member-materials/mine", author)).data.used_bytes, file.byteLength);
});
