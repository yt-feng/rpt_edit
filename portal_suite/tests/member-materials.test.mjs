import assert from "node:assert/strict";
import test from "node:test";
import { handleMemberMaterials, hasMaterialHistory } from "../../workers/portal-suite-worker/src/member-materials.js";

const reader = { id: "r1", email: "r1@example.invalid", username: "reader" };
const other = { id: "r2", email: "r2@example.invalid", username: "other" };
const admin = { user: { id: "a1", username: "owner", email: "a1@example.invalid" }, admin: true };
const link = "https://shared.example.invalid/docs?item=01#part";
const form = (extra = {}) => ({ title: "行业数据", operation_id: crypto.randomUUID(), ...extra });

class Bucket {
  rows = new Map();
  version = 0;
  failBefore = "";
  failAfter = "";
  streams = 0;
  get files() { return [...this.rows.keys()].filter(k => k.includes("/attachments/")); }
  async get(key) {
    const row = this.rows.get(key);
    return row ? { ...row, text: async () => row.textValue } : null;
  }
  async put(key, body, { onlyIf, httpMetadata }) {
    if (this.failBefore && key.includes(this.failBefore)) {
      this.failBefore = "";
      throw new Error("write rejected");
    }
    const previous = this.rows.get(key);
    if (onlyIf.etagMatches && previous?.etag !== onlyIf.etagMatches) return null;
    if (onlyIf.etagDoesNotMatch === "*" && previous) return null;
    let size, textValue, buffer;
    if (typeof body === "string") {
      size = Buffer.byteLength(body);
      textValue = body;
    } else {
      assert.ok(body instanceof ReadableStream);
      this.streams++;
      size = 0;
      const chunks = [];
      for await (const chunk of body) {
        size += chunk.length;
        if (size <= 4096) chunks.push(chunk);
      }
      if (size <= 4096) buffer = Buffer.concat(chunks);
    }
    const etag = String(++this.version);
    this.rows.set(key, { size, etag, textValue, body: buffer, httpMetadata });
    if (this.failAfter && key.includes(this.failAfter)) {
      this.failAfter = "";
      throw new Error("lost successful write response");
    }
    return { size, etag };
  }
  async delete(key) { this.rows.delete(key); }
  async list({ prefix, limit, cursor }) {
    const all = [...this.rows.keys()].filter(key => key.startsWith(prefix) && (!cursor || key > cursor)).sort();
    return { truncated: all.length > limit, cursor: all[limit - 1],
      objects: all.slice(0, limit).map(key => ({ key })) };
  }
}

// Reuse one chunk. Boundary tests exercise a real stream without allocating 100 MB.
function stream(bytes) {
  const block = new Uint8Array(Math.min(bytes, 65_536)).fill(65);
  return new ReadableStream({ pull(controller) {
    if (!bytes) return controller.close();
    const chunk = block.subarray(0, bytes);
    controller.enqueue(chunk);
    bytes -= chunk.byteLength;
  } });
}

function fixture() {
  const bucket = new Bucket(), mail = [];
  const ctx = { user: reader, admin: false, eligible: true, bucket, notify: async item => mail.push(item),
    respond: (status, data) => Response.json(data, { status, headers: { "Cache-Control": "private, no-store" } }) };
  async function call(path, { data, who, bytes, declared = bytes, headers, method, api = true } = {}) {
    const file = bytes !== undefined;
    const request = new Request("https://portal.example.invalid" + (api ? "/api" : "") + "/member-materials/" + path, {
      method: method || (data ? "POST" : "GET"),
      headers: { ...(file ? { "Content-Type": "application/octet-stream",
        ...(declared === null ? {} : { "Content-Length": String(declared) }),
        "X-Material-Metadata": Buffer.from(JSON.stringify(data)).toString("base64url") } : data ? { "Content-Type": "application/json" } : {}), ...headers },
      body: file ? stream(bytes) : data ? JSON.stringify(data) : undefined,
      duplex: "half",
    });
    const response = await handleMemberMaterials(request, {}, { ...ctx, ...who });
    const body = response.headers.get("Content-Type")?.includes("json") ? await response.json() : await response.text();
    return { status: response.status, headers: response.headers, body };
  }
  const submit = (data, bytes, who) => call("submit", { data, bytes, who });
  const review = (id, extra, bytes) => call("review", { data: { id, decision: "gifted", ...extra }, bytes, who: admin });
  const mine = async who => (await call("mine", { who })).body;
  return { ctx, bucket, mail, call, submit, review, mine };
}

test("private routes enforce role, method, identity and the two supported URL prefixes", async () => {
  const { bucket, call, submit, mail } = fixture();
  for (const path of ["mine", "reviews", "gift", "file"]) {
    assert.equal((await call(path, { who: { user: null } })).status, 401);
  }
  assert.equal((await submit(form({ link }), undefined, { eligible: false })).status, 403);
  assert.equal((await call("reviews")).status, 403);
  assert.equal((await call("review", { data: {} })).status, 403);
  assert.equal((await call("file?id=invalid")).status, 403);
  assert.equal((await call("gift?id=invalid")).status, 400);
  assert.equal((await call("submit")).status, 405);
  assert.equal((await call("mine", { api: false })).status, 200);
  assert.equal((await call("mine/subpath")).status, 404);
  assert.equal(bucket.rows.size, 0);
  assert.equal(mail.length, 0);
});

test("strict metadata, HTTPS links, UTF-8 and file lengths are validated before saving", async () => {
  const { call, submit, bucket, mail } = fixture();
  for (const extra of [{ link: "" }, { link: "http://insecure.invalid" }, { link: "https://secret@site.invalid" },
    { link: "https://example.invalid/a b" }, { link: "mailto:admin@example.invalid" }, { title: " ", link }, { operation_id: "bad", link },
    { link, title: "a".repeat(121) }, { link, description: "b".repeat(2001) }, { link, filename: "x" },
    { link, title: "x\ny" }, { link, title: "\uD800" }, { link: "https://example.invalid/" + "x".repeat(2048) }]) {
    assert.equal((await submit(form(extra))).status, 400);
  }
  for (const filename of ["", "../x", "x\\y", "a\r\nb", "a\u202Eb", ".", "a".repeat(256)]) {
    assert.equal((await submit(form({ filename }), 1)).status, 400);
  }
  const data = form({ filename: "表格.xlsx" });
  assert.equal((await submit(data, 0)).status, 400);
  assert.equal((await submit({ ...data, link }, 1)).status, 400);
  assert.equal((await call("submit", { data, bytes: 1, declared: null })).status, 411);
  assert.equal((await call("submit", { data, bytes: 1, declared: 100_000_000 })).status, 413);
  assert.equal((await call("submit", { data, bytes: 1, headers: { "X-Material-Metadata": "++" } })).status, 400);
  assert.equal((await call("submit", { data, headers: { "Content-Type": "text/plain" } })).status, 415);
  assert.equal((await submit(form({ description: "x".repeat(40_000), link }))).status, 413);
  assert.equal(bucket.rows.size, 0);
  assert.equal(mail.length, 0);
  assert.equal((await submit(form({ link, title: "表".repeat(120), description: "字".repeat(2000) }))).status, 200);
});

test("concurrent link retries are idempotent per owner, without exposing storage keys or spending quota", async () => {
  const { call, submit, mine, mail } = fixture();
  const data = form({ link, description: "统计表" });
  const results = await Promise.all([submit(data), submit(data), submit(data)]);
  assert.deepEqual(results.map(row => row.status), [200, 200, 200]);
  const { id } = results[0].body.item;
  assert.ok(results.every(row => row.body.item.id === id));
  assert.equal(mail.length, 1);
  assert.equal(mail[0].description, data.description);
  assert.equal(mail[0].link, link);
  assert.equal((await submit({ ...data, title: "新标题" })).status, 409);
  assert.equal((await submit(data)).body.deduplicated, true);
  assert.equal(mail.length, 1);
  assert.deepEqual((await mine({ user: other })).items, []);
  assert.notEqual((await submit(data, undefined, { user: other })).body.item.id, id);
  const minePage = await mine({ eligible: false });
  assert.equal(minePage.used_bytes, 0);
  assert.equal(minePage.items.length, 1);
  assert.equal(minePage.items[0].notification_status, "sent");
  assert.equal(JSON.stringify(minePage).includes("_account/"), false);
  assert.equal((await call("file?id=" + id, { who: admin })).status, 404);
});

test("file uploads stream up to the exact daily ceiling and reset at Beijing midnight", async t => {
  let now = Date.parse("2026-12-21T15:59:59Z");
  t.mock.method(Date, "now", () => now);
  const { submit, mine, bucket } = fixture();
  const data = form({ filename: "big.bin" });
  assert.equal((await submit(data, 99_999_999)).status, 200);
  assert.equal((await submit(data, 99_999_999)).body.deduplicated, true);
  assert.equal((await mine()).remaining_bytes, 1);
  assert.equal((await submit(form({ filename: "plus" }), 1)).status, 200);
  assert.equal((await submit(form({ filename: "over" }), 1)).status, 429);
  assert.equal((await submit(form({ link }))).status, 200);
  assert.equal(bucket.streams, 2);
  assert.equal((await mine()).day, "2026-12-21");
  assert.equal((await mine()).used_bytes, 100_000_000);
  assert.equal((await mine({ user: other })).remaining_bytes, 100_000_000);
  now += 1000;
  const reset = await mine();
  assert.equal(reset.day, "2026-12-22");
  assert.equal(reset.used_bytes, 0);
  assert.equal(reset.items.length, 3);
});

test("concurrent unequal operations never overdraw quota", async () => {
  const { submit, mine, bucket } = fixture();
  const uploads = await Promise.all([1, 2].map(n => submit(form({ filename: n + ".csv" }), 60_000_000)));
  assert.deepEqual(uploads.map(row => row.status).sort(), [200, 429]);
  assert.equal((await mine()).used_bytes, 60_000_000);
  assert.equal(bucket.files.length, 1);
  assert.equal(bucket.streams, 1);
});

test("failed uploads, rejected record writes and length mismatches restore quota and remove the private file", async () => {
  for (const [failure, declared, expected] of [["/attachments/", 5, 503], ["/records/", 5, 503], ["", 4, 400], ["", 6, 400]]) {
    const { bucket, call, submit, mine, mail } = fixture();
    bucket.failBefore = failure;
    const data = form({ filename: "profile.bin" });
    assert.equal((await call("submit", { data, bytes: 5, declared })).status, expected);
    assert.equal((await mine()).used_bytes, 0);
    assert.equal(await hasMaterialHistory(bucket, reader), false);
    assert.deepEqual((await mine()).items, []);
    assert.equal(mail.length, 0);
    assert.equal(bucket.files.length, 0);
    assert.equal((await submit(form({ filename: "retry.bin" }), 5)).status, 200);
    assert.equal((await mine()).used_bytes, 5);
  }
});

test("lost storage responses do not double-credit a committed submission", async () => {
  for (const failure of ["/daily/", "/records/", "/operations/"]) {
    const { bucket, submit, mine, mail } = fixture();
    bucket.failAfter = failure;
    const data = form({ filename: "data.bin" });
    assert.equal((await submit(data, 5)).status, 200);
    assert.equal((await submit(data, 5)).body.deduplicated, true);
    assert.equal((await mine()).used_bytes, 5);
    assert.equal(bucket.files.length, 1);
    assert.equal(mail.length, 1);
  }
});

test("history hint lists one account-scoped locator and never reads records", async t => {
  const { bucket, submit } = fixture();
  await submit(form({ link }));
  const list = t.mock.method(bucket, "list");
  t.mock.method(bucket, "get", () => assert.fail("unexpected metadata read"));
  assert.equal(await hasMaterialHistory(bucket, reader), true);
  assert.equal(await hasMaterialHistory(bucket, other), false);
  assert.equal(await hasMaterialHistory(bucket, null), false);
  assert.equal(list.mock.callCount(), 2);
  for (const { arguments: [options] } of list.mock.calls) {
    assert.equal(options.limit, 1);
    assert.match(options.prefix, /\/mine\/[a-f0-9]{64}\/$/u);
  }
});

test("a failed locator is repaired by retrying the original operation without uploading twice", async () => {
  const { bucket, submit, mine, mail } = fixture();
  const data = form({ filename: "raw.bin" });
  bucket.failBefore = "/mine/";
  assert.equal((await submit(data, 42)).status, 503);
  assert.equal((await submit(data, 42)).body.deduplicated, true);
  assert.equal((await mine()).used_bytes, 42);
  assert.equal(bucket.streams, 1);
  assert.equal(mail.length, 1);
  assert.equal(await hasMaterialHistory(bucket, reader), true);
});

test("failed notifications keep the submission, and an authorized concurrent retry sends exactly once", async () => {
  const { call, ctx, submit, mine, mail } = fixture();
  const data = form({ link });
  const submitted = await submit(data, undefined, { notify: async () => { throw new Error("mail disabled"); } });
  assert.equal(submitted.status, 200);
  const { id, notification_status } = submitted.body.item;
  assert.equal(notification_status, "failed");
  assert.equal((await mine()).items.length, 1);
  const retry = who => call("retry-notification", { data: { id }, who });
  assert.equal((await retry({ user: other })).status, 404);
  assert.equal(mail.length, 0);
  const sent = ctx.notify;
  ctx.notify = async item => {
    await sent(item);
    // A transient failure to persist notification_status must not trigger
    // a second outbound message.
    ctx.bucket.failBefore = "/records/";
  };
  const retries = await Promise.all([retry(admin), retry({ eligible: false }), retry(admin)]);
  assert.ok(retries.every(row => row.status === 200));
  assert.equal((await mine()).items[0].notification_status, "sent");
  assert.equal((await submit(data)).body.item.notification_status, "sent");
  assert.equal((await retry(admin)).body.item.notification_status, "sent");
  assert.equal(mail.length, 1);
});

test("a simultaneous review survives notification completion", async () => {
  const { submit, review, mine } = fixture();
  const submitted = await submit(form({ link }), undefined, {
    notify: async item => {
      const result = await review(item.id, { decision: "declined", note: "已有同版" });
      assert.equal(result.status, 200);
    },
  });
  assert.equal(submitted.body.item.notification_status, "sent");
  assert.equal(submitted.body.item.status, "declined");
  assert.equal((await mine()).items[0].note, "已有同版");
});

test("only the administrator can read originals, and only the submitting user can read a gift after expiry", async () => {
  const { submit, call, review, mine, bucket } = fixture();
  const data = form({ filename: "研究 (1).csv" });
  const { id } = (await submit(data, 5)).body.item;
  const expired = { eligible: false };
  const get = (kind, who) => call(kind + "?id=" + id, { who });
  assert.equal((await get("file", expired)).status, 403);
  assert.equal((await get("gift", expired)).status, 404);
  const original = await get("file", admin);
  assert.equal(original.status, 200);
  assert.equal(original.body, "AAAAA");
  assert.match(original.headers.get("Content-Disposition"), /filename\*=UTF-8''%E7%A0%94%E7%A9%B6%20%281%29.csv/u);
  assert.equal(original.headers.get("Content-Type"), "application/octet-stream");
  assert.equal(original.headers.get("X-Content-Type-Options"), "nosniff");
  assert.match(original.headers.get("Content-Security-Policy"), /sandbox/u);
  assert.match(original.headers.get("Cache-Control"), /private, no-store/u);
  assert.equal(original.headers.get("Content-Length"), "5");
  const reviewed = await review(id, { filename: "资料.pdf", note: "谢谢" }, 7);
  assert.equal(reviewed.status, 200);
  assert.deepEqual(reviewed.body.item.gift, { filename: "资料.pdf", bytes: 7, link: "" });
  assert.equal(JSON.stringify(reviewed.body).includes("_account/"), false);
  assert.equal((await get("gift", expired)).body, "AAAAAAA");
  assert.equal((await get("gift", admin)).status, 404);
  assert.equal((await get("gift", { user: other })).status, 404);
  assert.equal((await mine(expired)).items[0].status, "gifted");
  assert.equal((await mine(expired)).used_bytes, 5);
  assert.equal((await review(id, { decision: "declined" })).status, 409);
  assert.equal(bucket.files.length, 2);
  for (const key of bucket.files) {
    assert.match(key, /^_account\/member-materials-v1\/attachments\//u);
    assert.equal(bucket.rows.get(key).httpMetadata.cacheControl, "private, no-store");
    assert.equal(key.includes(data.filename), false);
  }
});

test("reviews enforce one private gift for acceptance or no gift for decline", async () => {
  const { submit, call, review, mine } = fixture();
  const { id } = (await submit(form({ link }))).body.item;
  for (const fields of [{}, { decision: "maybe" }, { decision: "declined", link }, { link: "ftp://invalid" },
    { note: "x".repeat(1001), link }, { filename: "no-bytes", link }]) {
    assert.equal((await review(id, fields)).status, 400);
  }
  assert.equal((await review(id, { link, filename: "also" }, 3)).status, 400);
  assert.equal((await review(id, { link: link + "-gift", note: "x".repeat(1000) })).status, 200);
  const gift = (await mine({ eligible: false })).items[0];
  assert.equal(gift.gift.link, link + "-gift");
  assert.equal(gift.note.length, 1000);
  assert.equal((await call("gift?id=" + id)).status, 404);
  const second = (await submit(form({ link }))).body.item.id;
  const declined = await review(second, { decision: "declined", note: "请补充来源。" });
  assert.equal(declined.body.item.status, "declined");
  assert.equal(declined.body.item.note, "请补充来源。");
  assert.equal((await review(second, { link })).status, 409);
});

test("competing review uploads preserve exactly one attachment and clean up failed attempts", async () => {
  const { submit, call, review, bucket } = fixture();
  const { id } = (await submit(form({ link }))).body.item;
  bucket.failBefore = "/records/";
  assert.equal((await review(id, { filename: "lost.pdf" }, 6)).status, 503);
  assert.equal(bucket.files.length, 0);
  const outcomes = await Promise.all([review(id, { filename: "a.pdf" }, 3), review(id, { filename: "b.pdf" }, 8)]);
  assert.deepEqual(outcomes.map(r => r.status).sort(), [200, 409]);
  const accepted = outcomes.find(r => r.status === 200).body.item;
  assert.equal(bucket.files.length, 1);
  const file = await call("gift?id=" + id);
  assert.equal(file.body.length, accepted.gift.bytes);
  assert.equal(bucket.files.length, 1);
});

test("private lists paginate independently and the owner can find a single submission by its id", async () => {
  const { submit, call } = fixture();
  for (let i = 0; i < 21; i++) await submit(form({ link }));
  const otherId = (await submit(form({ link }), undefined, { user: other })).body.item.id;
  for (const [path, who, expected] of [["mine", {}, 21], ["reviews", admin, 22]]) {
    const first = (await call(path, { who })).body;
    assert.equal(first.items.length, 20);
    assert.ok(first.next_cursor);
    const second = (await call(path + "?cursor=" + encodeURIComponent(first.next_cursor), { who })).body;
    const ids = new Set([...first.items, ...second.items].map(r => r.id));
    assert.equal(ids.size, expected);
    assert.equal(ids.has(otherId), path === "reviews");
    assert.equal(second.next_cursor, "");
  }
  const one = await call("reviews?id=" + otherId, { who: admin });
  assert.deepEqual(one.body.items.map(r => r.id), [otherId]);
  assert.equal(one.body.next_cursor, "");
});

test("over-limit messages offer links and a rejected reservation performs no cleanup writes", async t => {
  const { submit, call, bucket } = fixture();
  const large = await call("submit", { data: form({ filename: "bulk" }), bytes: 1, declared: 100_000_000 });
  assert.equal(large.status, 413);
  assert.match(large.body.detail, /可改用百度网盘、Google Drive 或 Dropbox 等网盘链接/u);
  assert.equal((await submit(form({ filename: "accepted" }), 1)).status, 200);
  assert.equal((await submit(form({ filename: "accepted2" }), 2)).status, 200);
  const reads = t.mock.method(bucket, "get");
  const writes = t.mock.method(bucket, "put");
  const deletes = t.mock.method(bucket, "delete");
  const excess = await call("submit", { data: form({ filename: "excess" }), bytes: 1, declared: 99_999_999 });
  assert.equal(excess.status, 429);
  assert.match(excess.body.detail, /可改用百度网盘、Google Drive 或 Dropbox 等网盘链接/u);
  const quotaCalls = calls => calls.filter(row => row.arguments[0].includes("/daily/"));
  assert.equal(quotaCalls(reads.mock.calls).length, 1);
  assert.equal(quotaCalls(writes.mock.calls).length, 0);
  assert.equal(deletes.mock.callCount(), 0);
});

test("a duplicate file request cannot steal or refund another attempt's reservation", async t => {
  const { bucket, mine, submit, mail } = fixture();
  const data = form({ filename: "held.txt" });
  const original = bucket.put.bind(bucket);
  let markStarted, finish;
  const started = new Promise(resolve => { markStarted = resolve; });
  const release = new Promise(resolve => { finish = resolve; });
  t.mock.method(bucket, "put", async (key, body, options) => {
    if (key.includes("/attachments/")) {
      markStarted();
      await release;
    }
    return original(key, body, options);
  });
  const first = submit(data, 100);
  await started;
  try {
    assert.equal((await submit(data, 100)).status, 409);
    assert.equal((await mine()).used_bytes, 100);
  } finally {
    finish();
  }
  assert.equal((await first).status, 200);
  assert.equal((await submit(data, 100)).body.deduplicated, true);
  assert.equal((await mine()).used_bytes, 100);
  assert.equal(bucket.files.length, 1);
  assert.equal(mail.length, 1);
});
