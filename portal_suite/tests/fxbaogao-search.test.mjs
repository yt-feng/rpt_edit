import assert from "node:assert/strict";
import test from "node:test";
import worker from "../../workers/portal-suite-worker/src/index.js";

function search(query, page = 1, env = {}) {
  const params = new URLSearchParams({ q: query, page: String(page) });
  return worker.fetch(new Request(`https://portal.example.test/api/fxbaogao/search?${params}`), env, {});
}

test("guest search returns canonical report metadata and caches only displayable rows", async (t) => {
  const upstream = t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(url, "https://api.fxbaogao.com/mofoun/report/searchReport/searchNoAuth");
    assert.equal(init.method, "POST");
    assert.equal(JSON.parse(init.body).keywords, "储能");
    return Response.json({ code: 0, data: { count: 10000, currPage: 1, dataList: [
      { docId: 5914581, title: "<em>储能</em>行业2027年度策略", orgName: "A&amp;B", pubTimeStr: "2026/11/23/", pdfPath: "private", paragraphObjs: [{ text: "raw" }] },
      { docId: 5914581, title: "duplicate" }, { docId: "../42", title: "invalid id" }, null,
    ] } });
  });
  const objects = new Map();
  const env = { REPORT_BUCKET: {
    get: async (key) => objects.has(key) ? { text: async () => objects.get(key) } : null,
    put: async (key, value) => objects.set(key, value),
  } };
  const first = await (await search(" 储能 ", 1, env)).json();
  assert.deepEqual(first.items, [{
    id: "5914581", title: "储能行业2027年度策略", institution: "A&B", date: "2026-11-23",
    url: "https://www.fxbaogao.com/detail/5914581",
  }]);
  assert.equal(first.total, 1);
  assert.equal(first.has_more, false);
  assert.equal((await (await search("储能", 1, env)).json()).cache_status, "fresh");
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
