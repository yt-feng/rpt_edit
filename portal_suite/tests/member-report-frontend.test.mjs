import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const app = await readFile(new URL("../site_src/assets/app.js", import.meta.url), "utf8");
const member = await readFile(new URL("../site_src/assets/member-reports.js", import.meta.url), "utf8");
const html = await readFile(new URL("../site_src/report.html", import.meta.url), "utf8");
const media = await readFile(new URL("../site_src/assets/site-runtime.js", import.meta.url), "utf8");

function code(name, src = app) {
  const marker = src.match(new RegExp("^  (?:async )?function " + name + "\\(", "m"));
  assert.ok(marker, name);
  return src.slice(marker.index, src.indexOf("\n  }", marker.index) + 4);
}

function context(fixture = {}) {
  let session = { user: { id: "active-member" }, token: "unit-test-only" };
  const calls = [];
  const ctx = vm.createContext({
    URL, URLSearchParams, window: { location: { href: "https://kcdesk.com/report.html" } },
    document: { body: { dataset: {} } }, EXTERNAL_SOURCE: "external",
    authHeaders: () => session ? { Authorization: "Bearer " + session.token } : {},
    loadAuthSession: () => session,
    publicDocItem: (row) => row, localStorage: { getItem: () => null, setItem: () => assert.fail("private row written to storage") },
    fetchRewardRequest: (...args) => {
      calls.push(args);
      return Promise.resolve({ status: 200, ok: true, json: async () => fixture });
    },
  });
  for (const name of ["isMemberReport", "readerHeaders", "readMemberReports", "reportPreviewItem", "rememberDocItem", "rememberReportPreview", "reportPageUrl", "externalPageUrl"]) {
    vm.runInContext(code(name, name === "readMemberReports" ? member : app), ctx);
  }
  return { ctx, calls, logout() { session = null; } };
}

test("member reports never enter public preview caches or metadata-bearing share links", () => {
  const { ctx } = context();
  for (const row of [
    { bank_code: "JEF" }, { org: "Jefferies International" },
    { title: "【富瑞】本周投资观察" }, { institution: "傑富瑞" },
    { filename: "2026_Jefferies-Report.pdf" }, { member_only: true },
  ]) {
    const item = { id: "private-id", title: "Internal note", ...row };
    assert.equal(ctx.isMemberReport(item), true);
    ctx.rememberDocItem(item);
    ctx.rememberReportPreview(item);
    assert.equal(ctx.reportPreviewItem(item), null);
    assert.equal(new URL(ctx.reportPageUrl(item.id, { preview: item })).search, "?id=private-id&member=1");
    assert.equal(new URL(ctx.externalPageUrl({ ...item, source: "report-a" }, "old-password")).search, "?id=private-id&source=report-a");
  }
  assert.equal(ctx.isMemberReport({ bank_name: "Citi", title: "Banks in focus: Jefferies earnings" }), false);
});

test("member catalog, detail and full-text require a current account on the same origin", async () => {
  const { ctx, calls, logout } = context({ items: [{ id: "abc" }], item: { id: "abc" } });
  assert.equal((await ctx.readMemberReports("https://elsewhere.invalid/api")).status, 401);
  assert.equal(calls.length, 0);
  assert.equal((await ctx.readMemberReports("/api")).items[0].member_only, true);
  assert.equal((await ctx.readMemberReports("/api", "abc")).item.id, "abc");
  assert.equal((await ctx.readMemberReports("/api", "other")).status, 404);
  assert.equal((await ctx.readMemberReports("/api", "", "credit + rates")).items[0].id, "abc");
  assert.deepEqual(calls.map(([url]) => url), ["/api/member/reports", "/api/member/reports?id=abc", "/api/member/reports?id=other", "/api/member/reports?scope=text&q=credit%20%2B%20rates"]);
  assert.ok(calls.every(([, init]) => init.cache === "no-store" && init.headers.Authorization === "Bearer unit-test-only"));
  const pending = ctx.readMemberReports("/api");
  logout();
  assert.equal((await pending).status, 401);
  assert.equal((await ctx.readMemberReports("/api", "abc")).status, 401);
  assert.equal(calls.length, 5);
});

test("the pre-bundle paint withholds old private title links", () => {
  const script = html.match(/<script id="reportPreviewBootstrap">([\s\S]*?)<\/script>/)[1];
  for (const suffix of ["bank_name=Jefferies", "bank_code=JEF", "title_zh=【富瑞】研究", "member=1"]) {
    const document = { title: "报告详情", getElementById: () => ({}), createElement: () => assert.fail("paint before membership check") };
    vm.runInNewContext(script, { document, URLSearchParams, window: { location: { search: "?id=old&title=old-title&" + suffix } } });
    assert.equal(document.title, "报告详情");
  }
});

test("charts send credentials only to the same-origin chart API and disregard stale member responses", async () => {
  let token = "unit", calls = 0;
  const ctx = vm.createContext({
    URL, window: { location: new URL("https://kcdesk.com/charts") },
    localStorage: { getItem: () => token && JSON.stringify({ token, user: { id: token } }) },
    fetch: async (_url, init) => {
      calls++;
      assert.equal(init.cache, "no-store");
      assert.equal(init.headers.Authorization, "Bearer unit");
      return { ok: true, json: async () => ({ items: [{ report_id: "r", member_only: true, image_id: "c" }], has_more: false }) };
    },
  });
  vm.runInContext(["chartAccount", "chartHeaders", "memberChartReports"].map((name) => code(name, media)).join("\n"), ctx);
  assert.equal(ctx.chartHeaders("https://foreign.invalid/api/charts/image").Authorization, undefined);
  assert.equal(ctx.chartHeaders("/data/chart_search_index.json").Authorization, undefined);
  assert.equal((await ctx.memberChartReports())[0].charts[0].image_id, "c");
  const pending = ctx.memberChartReports();
  token = "";
  assert.equal((await pending).length, 0);
  assert.equal((await ctx.memberChartReports()).length, 0);
  assert.equal(calls, 2);
});
