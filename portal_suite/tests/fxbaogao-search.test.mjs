import assert from "node:assert/strict";
import test from "node:test";
import { createHmac } from "node:crypto";
import worker from "../../workers/portal-suite-worker/src/index.js";

const PILOT = { id: "pilot-1", username: "pilot-reader", email: "pilot@example.invalid" };
const OTHER = { id: "other-2", username: "other-reader", email: "other@example.invalid" };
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
  for (const user of [PILOT, OTHER]) {
    objects.set(`_account/users/username/${user.username}`, JSON.stringify(user));
  }
  return {
    AUTH_SECRET: TEST_SECRET, ACCOUNT_STORE_MODE: "r2", F_REPORT_PILOT_USERNAME: PILOT.username,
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

function search(query, page = 1, env = fixture(), bearer = token(PILOT)) {
  const params = new URLSearchParams({ q: query, page: String(page) });
  return call(`fxbaogao/search?${params}`, env, bearer);
}

test("the pilot searches public report metadata and unauthorized callers cannot read its cached result", async (t) => {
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
    url: "https://www.fxbaogao.com/detail/5914581",
  }]);
  assert.equal(first.total, 1);
  assert.equal(first.has_more, false);
  assert.equal((await (await search("储能", 1, env)).json()).cache_status, "fresh");
  for (const [bearer, expected] of [[null, 401], ["invalid", 401], [token(OTHER), 403]]) {
    const denied = await search("储能", 1, env, bearer);
    assert.equal(denied.status, expected);
    assert.equal((await denied.json()).items, undefined);
  }
  env.F_REPORT_PILOT_USERNAME = "";
  assert.equal((await search("储能", 1, env)).status, 403);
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

test("only the enabled pilot's verified session advertises the private search", async () => {
  const env = fixture();
  for (const user of [PILOT, OTHER]) {
    const response = await call("auth", env, token(user));
    assert.equal(response.status, 200);
    const account = (await response.json()).user;
    assert.equal(account.features?.f_report_search === true, user === PILOT);
  }
  await env.REPORT_BUCKET.put(`_account/user-state/id/${PILOT.id}`, JSON.stringify({ user_id: PILOT.id, email: PILOT.email, disabled: true }));
  assert.equal((await search("", 1, env)).status, 403);
});
