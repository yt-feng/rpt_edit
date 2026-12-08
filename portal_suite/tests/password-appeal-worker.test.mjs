import assert from "node:assert/strict";
import test from "node:test";
import worker from "../../workers/portal-suite-worker/src/index.js";

const origin = "https://portal.example.invalid";
const itemPrefix = "_password-appeals/v1/items/";
const payload = { account: "Member.123", contact_email: "Reply@Example.net", message: "我忘记了密码。", honeypot: "" };

function fixture(t, { failFirst = false } = {}) {
  const rows = new Map(), sent = [], reads = [];
  let version = 0;
  const bucket = {
    async get(key) {
      reads.push(key);
      const row = rows.get(key);
      return row ? { etag: row.etag, text: async () => row.body } : null;
    },
    async put(key, body, { onlyIf = {}, httpMetadata } = {}) {
      const prior = rows.get(key);
      if (onlyIf.etagDoesNotMatch === "*" && prior) return null;
      if (onlyIf.etagMatches && prior?.etag !== onlyIf.etagMatches) return null;
      const row = { body, etag: String(++version), httpMetadata };
      rows.set(key, row);
      return { etag: row.etag };
    },
  };
  const env = {
    REPORT_BUCKET: bucket, ACCOUNT_STORE_MODE: "r2", MASTER_KEY: "test-only-key", ALLOWED_ORIGIN: origin,
    NEWSFEED_EMAIL_PROVIDER: "brevo", BREVO_API_KEY: "test-only", BREVO_SENDER_EMAIL: "owner-notices@example.invalid",
    OWNER_NOTIFICATION_EMAIL: "owner@example.net",
  };
  const items = () => [...rows].filter(([key]) => key.startsWith(itemPrefix)).map(([, row]) => JSON.parse(row.body));
  t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(String(url), "https://api.brevo.com/v3/smtp/email");
    assert.ok(items().some(item => item.status === "pending"), "save before notifying");
    sent.push(JSON.parse(init.body));
    return failFirst && sent.length === 1
      ? Response.json({ message: "private provider failure" }, { status: 503 })
      : Response.json({ messageId: "test-only-id" }, { status: 201 });
  });
  async function submit(changes = {}, headers = {}, raw) {
    const request = new Request(`${origin}/api/account/password-appeal`, {
      method: "POST", headers: { Origin: origin, "Content-Type": "application/json", "CF-Connecting-IP": "192.0.2.9", ...headers },
      body: raw ?? JSON.stringify({ ...payload, ...changes }),
    });
    const response = await worker.fetch(request, env, {});
    assert.match(response.headers.get("Cache-Control"), /private, no-store/u);
    return { status: response.status, body: await response.json() };
  }
  return { env, sent, rows, reads, items, submit };
}

test("anonymous password appeals notify only the owner and never look up or mutate a user", async t => {
  const { submit, sent, items, rows, reads } = fixture(t);
  const result = await submit({
    message: "帮助 <script>bad()</script>", to: "attacker@example.net", subject: "spoof", password: "do-not-store",
    confirm_reset: true,
  }, { Authorization: "Bearer expired" });
  assert.equal(result.status, 202);
  assert.equal(result.body.ok, true);
  assert.doesNotMatch(JSON.stringify(result.body), /reply@|member\.123|owner@|test-only|do-not-store/iu);
  assert.equal(sent.length, 1);
  const [email] = sent;
  assert.deepEqual(email.to, [{ email: "owner@example.net" }]);
  assert.deepEqual(email.tags, ["password-appeal"]);
  assert.match(email.subject, /忘记密码申诉/u);
  assert.match(email.textContent, /联系邮箱：reply@example\.net/u);
  assert.match(email.textContent, /核实身份/u);
  assert.ok(email.htmlContent.includes('href="https://kcdesk.com/#admin-user-search=member.123"'));
  assert.match(email.htmlContent, /&lt;script&gt;/u);
  assert.doesNotMatch(email.htmlContent, /<script>|attacker|spoof|do-not-store|123456/u);
  assert.equal(items()[0].status, "sent");
  assert.equal(items()[0].account, "member.123");
  assert.doesNotMatch(JSON.stringify(items()), /do-not-store|confirm_reset|attacker|spoof/u);
  for (const key of [...reads, ...rows.keys()]) {
    assert.match(key, /^_(?:password-appeals\/v1\/items|report-requests\/v1\/rate\/appeal-(?:ip|contact|account))\/[a-f0-9]{64}\.json$/u);
    assert.equal(rows.get(key).httpMetadata.cacheControl, "private, no-store");
  }
});

test("email appeals use a fixed admin URL, the default owner mailbox, and the same public response", async t => {
  const { env, submit, sent } = fixture(t);
  env.OWNER_NOTIFICATION_EMAIL = "invalid, recipient@example.net";
  const byEmail = await submit({ account: "Reader+Tag@Example.net", message: "" });
  assert.equal(byEmail.status, 202);
  assert.deepEqual(sent[0].to, [{ email: "info@kcdesk.com" }]);
  assert.match(sent[0].htmlContent, /#admin-user-search=reader%2Btag%40example\.net/u);
  assert.deepEqual(await submit({ account: "unknown-user" }), byEmail);
});

test("origin, payload and honeypot checks run before any delivery or persistence", async t => {
  const { submit, sent, rows } = fixture(t);
  assert.equal((await submit({}, { Origin: "https://untrusted.example.invalid" })).status, 403);
  assert.equal((await submit({}, { "Content-Type": "text/plain" })).status, 415);
  assert.equal((await submit({}, {}, "invalid")).status, 400);
  assert.equal((await submit({}, {}, "[]")).status, 400);
  for (const changes of [
    { account: "" }, { account: "ab" }, { account: ["abc"] }, { account: "a b" }, { account: "a".repeat(255) },
    { contact_email: "invalid" }, { contact_email: "a@b.net,cc@b.net" }, { contact_email: "redacted@users.example.invalid" },
    { contact_email: "abc@users.portal.example.invalid" }, { message: "x".repeat(501) }, { message: {} },
  ]) assert.equal((await submit(changes)).status, 400);
  assert.equal((await submit({ message: "中".repeat(3000) })).status, 413);
  assert.equal((await submit({ honeypot: "robot" })).status, 202);
  assert.equal(sent.length, 0);
  assert.equal(rows.size, 0);
});

test("concurrent submissions and normalized duplicates produce a single notification", async t => {
  const { submit, sent, items } = fixture(t);
  const [a, b] = await Promise.all([submit(), submit()]);
  assert.equal(a.status, 202);
  assert.deepEqual(a, b);
  assert.deepEqual(await submit({ account: " @member.123 ", contact_email: "reply@example.net" }), a);
  assert.equal(sent.length, 1);
  assert.equal(items().length, 1);
});

test("mail failure is saved and retryable without leaking provider details", async t => {
  const { submit, items, sent } = fixture(t, { failFirst: true });
  const failed = await submit();
  assert.equal(failed.status, 502);
  assert.doesNotMatch(JSON.stringify(failed), /private provider failure|owner@/u);
  assert.equal(items()[0].status, "failed");
  assert.equal((await submit()).status, 202);
  assert.equal(items()[0].status, "sent");
  assert.equal(items()[0].attempt_count, 2);
  assert.equal(sent.length, 2);
});

test("rotating the contact email does not bypass the per-account limit", async t => {
  const { submit, sent } = fixture(t);
  for (let i = 0; i < 6; i++) assert.equal((await submit({ contact_email: `contact${i}@example.net` })).status, 202);
  assert.equal((await submit()).status, 429);
  assert.equal(sent.length, 6);
});
