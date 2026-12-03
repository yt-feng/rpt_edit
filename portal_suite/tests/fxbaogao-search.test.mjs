import assert from "node:assert/strict";
import test from "node:test";
import { createHash, createHmac } from "node:crypto";
import worker from "../../workers/portal-suite-worker/src/index.js";

const MEMBER = { id: "member-1", username: "member-reader", email: "member@example.invalid" };
const OTHER = { id: "other-2", username: "other-reader", email: "other@example.invalid" };
const ADMIN = { id: "admin-3", username: "admin-a", email: "admin-a@users.portal.example.invalid" };
const TEST_SECRET = "synthetic-f-report-account-secret";

function token(user) {
  const now = Math.floor(Date.now() / 1000);
  const claims = { kind: "user", sub: user.id, username: user.username, email: user.email, iat: now, exp: now + 600 };
  const body = Buffer.from(JSON.stringify(claims)).toString("base64url");
  const signature = createHmac("sha256", TEST_SECRET).update(`portal:account-token:v1:${body}`).digest("base64url");
  return `${body}.${signature}`;
}

function fixture() {
  const objects = new Map();
  for (const user of [MEMBER, OTHER, ADMIN]) {
    objects.set(`_account/users/username/${user.username}`, JSON.stringify(user));
  }
  return {
    AUTH_SECRET: TEST_SECRET, ACCOUNT_STORE_MODE: "r2", F_REPORT_PILOT_USERNAME: ADMIN.username,
    REPORT_BUCKET: {
      get: async (key) => objects.has(key) ? { text: async () => objects.get(key) } : null,
      put: async (key, value) => objects.set(key, value),
    },
  };
}

function call(path, env, bearer) {
  const headers = bearer ? { Authorization: `Bearer ${bearer}` } : {};
  return worker.fetch(new Request(`https://portal.example.test/api/${path}`, { headers }), env, {});
}

function search(query, page = 1, env = fixture(), bearer = token(MEMBER)) {
  const params = new URLSearchParams({ q: query, page: String(page) });
  return call(`fxbaogao/search?${params}`, env, bearer);
}

test("ordinary signed-in accounts can search and only see internal results, including from the cache", async (t) => {
  const upstream = t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(url, "https://api.fxbaogao.com/mofoun/report/searchReport/searchNoAuth");
    assert.equal(init.method, "POST");
    assert.equal(JSON.parse(init.body).keywords, "储能");
    return Response.json({ code: 0, data: { count: 10000, currPage: 1, dataList: [
      { docId: 5914581, title: "<em>储能</em>行业2027年度策略", orgName: "A&amp;B", pubTimeStr: "2026/11/23/", pdfPath: "private", paragraphObjs: [{ text: "raw" }] },
      { docId: 5914581, title: "duplicate" }, { docId: "../42", title: "invalid id" }, null,
    ] } });
  });
  const env = fixture();
  const first = await (await search(" 储能 ", 1, env)).json();
  assert.deepEqual(first.items, [{
    id: "5914581", title: "储能行业2027年度策略", institution: "A&B", date: "2026-11-23",
    url: "/doc.html?source=fxbaogao&id=5914581",
  }]);
  assert.equal(first.total, 1);
  assert.equal(first.has_more, false);
  const cached = await (await search("储能", 1, env, token(OTHER))).json();
  assert.equal(cached.cache_status, "fresh");
  assert.deepEqual(cached.items, first.items);
  for (const bearer of [null, "invalid"]) {
    const denied = await search("储能", 1, env, bearer);
    assert.equal(denied.status, 401);
    assert.equal((await denied.json()).items, undefined);
  }
  env.F_REPORT_PILOT_USERNAME = "";
  assert.equal((await search("储能", 1, env)).status, 200);
  assert.equal(upstream.mock.callCount(), 1);
});

test("empty queries and later guest pages never repeat page one", async (t) => {
  const upstream = t.mock.method(globalThis, "fetch");
  for (const [query, page] of [[" ", 1], ["AIGC", 2]]) {
    const data = await (await search(query, page)).json();
    assert.deepEqual(data, { items: [], total: 0, page, has_more: false });
  }
  assert.equal((await search("AIGC", "-2")).status, 400);
  assert.equal(upstream.mock.callCount(), 0);
});

test("previously cached external search links become internal links without a new lookup", async (t) => {
  const env = fixture();
  const upstream = t.mock.method(globalThis, "fetch");
  const digest = createHash("sha256").update("fxbaogao:1:储能").digest("hex");
  await env.REPORT_BUCKET.put(`_search-cache/fxbaogao/${digest}.json`, JSON.stringify({
    cached_at: new Date().toISOString(),
    payload: { page: 1, total: 1, items: [{ id: "5914581", title: "储能", date: "2026-11-23",
      url: "https://www.fxbaogao.com/detail/5914581", fileUrl: "https://third.example/file" }] },
  }));
  const result = await (await search("储能", 1, env)).json();
  assert.equal(result.cache_status, "fresh");
  assert.equal(result.items[0].url, "/doc.html?source=fxbaogao&id=5914581");
  assert.doesNotMatch(JSON.stringify(result), /https?:|fileUrl/);
  assert.equal(upstream.mock.callCount(), 0);
});

test("a direct detail visit resolves the exact catalogue ID, returns metadata, and guards repeated visits", async (t) => {
  const env = fixture();
  const path = "fxbaogao/detail?id=5914581";
  const upstream = t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(url, "https://api.fxbaogao.com/mofoun/report/searchReport/searchNoAuth");
    assert.equal(JSON.parse(init.body).docId, "5914581");
    return Response.json({ code: 0, data: { count: 1, dataList: [{ docId: 5914581, title: "<em>储能</em>行业2027年度策略",
      orgName: "国金证券", pubTimeStr: "2026/11/23/", industryName: "电气设备", authors: ["-"], pageNum: 34,
      pdfPath: "https://upstream.invalid/file.pdf", fileUrl: "https://upstream.invalid/visible", paragraphObjs: [{ content: "raw" }],
    }] } });
  });
  const first = await call(path, env, token(MEMBER));
  assert.equal(first.status, 200);
  assert.match(first.headers.get("cache-control"), /no-store/);
  const expected = { id: "5914581", title: "储能行业2027年度策略", institution: "国金证券", date: "2026-11-23",
    industry: "电气设备", page_count: 34, size_bytes: null, authors: [], author: "", summary: "" };
  assert.deepEqual(await first.json(), { item: expected });
  assert.deepEqual(await (await call(path, env, token(OTHER))).json(), { item: expected });
  for (const bearer of [null, "invalid"]) {
    const denied = await call(path, env, bearer);
    assert.equal(denied.status, 401);
    assert.equal((await denied.json()).item, undefined);
  }
  assert.equal((await call("fxbaogao/detail?id=001", env, token(MEMBER))).status, 400);
  assert.equal(upstream.mock.callCount(), 1);
});

test("detail distinguishes missing metadata from upstream failure and ignores unrelated catalogue hits", async (t) => {
  let reply = { code: 0, data: { count: 0, dataList: null } };
  t.mock.method(globalThis, "fetch", async () => Response.json(reply));
  const detail = () => call("fxbaogao/detail?id=5914581", fixture(), token(MEMBER));
  assert.equal((await detail()).status, 404);
  reply = { code: 0, data: { dataList: [{ docId: 456, title: "Unrelated" }] } };
  assert.equal((await detail()).status, 404);
  reply = { code: 1, data: {} };
  assert.equal((await detail()).status, 503);
});

test("the canonical original link belongs only to the configured administrator's private detail response", async (t) => {
  const env = fixture();
  const detailPath = "fxbaogao/detail?id=5914581";
  const originalUrl = "https://www.fxbaogao.com/detail/5914581";
  const upstream = t.mock.method(globalThis, "fetch", async () => Response.json({
    code: 0, data: { count: 1, dataList: [{ docId: 5914581, title: "Report title" }] },
  }));
  const response = await call(detailPath, env, token(ADMIN));
  assert.equal(response.status, 200);
  assert.match(response.headers.get("cache-control"), /no-store/);
  const data = await response.json();
  assert.equal(data.original_url, originalUrl);
  assert.equal(data.item.original_url, undefined);

  const denied = await call(detailPath, env, null);
  assert.equal(denied.status, 401);
  assert.doesNotMatch(await denied.text(), /original_url|fxbaogao\.com/);
  const ordinaryReader = await call(detailPath, env, token(MEMBER));
  assert.equal(ordinaryReader.status, 200);
  assert.deepEqual(await ordinaryReader.json(), { item: data.item });

  env.F_REPORT_PILOT_USERNAME = MEMBER.username;
  for (const user of [MEMBER, ADMIN]) {
    const otherSession = await call(detailPath, env, token(user));
    assert.equal(otherSession.status, 200);
    assert.deepEqual(await otherSession.json(), { item: data.item });
  }
  assert.equal(upstream.mock.callCount(), 1, "the same cached metadata never contains the administrator's link");

  env.F_REPORT_PILOT_USERNAME = ADMIN.username;
  const results = await (await search("Report title", 1, env, token(ADMIN))).json();
  assert.equal(results.items[0].url, "/doc.html?source=fxbaogao&id=5914581");
  assert.doesNotMatch(JSON.stringify(results), /original_url|fxbaogao\.com/);
});

test("a legitimate empty result is distinct from an upstream failure", async (t) => {
  let result = { code: 0, data: { count: 0, dataList: null } };
  t.mock.method(globalThis, "fetch", async () => Response.json(result));
  assert.equal((await (await search("none")).json()).cache_status, "refreshed");
  for (result of [{ code: 1, data: { dataList: [] } }, { code: 0, data: {} }, { code: 0, data: { count: 5, dataList: null } }]) {
    const response = await (await search("none")).json();
    assert.equal(response.cache_status, "miss");
    assert.deepEqual(response.items, []);
  }
});

test("verified sessions advertise F search and disabled accounts cannot use it", async () => {
  const env = fixture();
  for (const user of [MEMBER, OTHER, ADMIN]) {
    const response = await call("auth", env, token(user));
    assert.equal(response.status, 200);
    const account = (await response.json()).user;
    assert.equal(account.features?.f_report_search, true);
  }
  assert.equal((await call("auth", env, null)).status, 401);
  await env.REPORT_BUCKET.put(`_account/user-state/id/${MEMBER.id}`, JSON.stringify({ user_id: MEMBER.id, email: MEMBER.email, disabled: true }));
  assert.equal((await search("", 1, env)).status, 403);
});
