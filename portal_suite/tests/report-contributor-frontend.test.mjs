import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";
import { reportContributorClientResponse } from "../../workers/portal-suite-worker/src/report-contributor-client.js";

const asset = await reportContributorClientResponse({ method: "GET" }).text();
const profile = { id: "kc-c-000001", name: "林佳宁", avatar: "data:image/svg+xml,%3Csvg%2F%3E" };
const flush = () => new Promise((resolve) => setImmediate(resolve));

class Element {
  constructor(tag) {
    this.tag = tag;
    this.dataset = {};
    this.style = {};
    this.children = [];
    this.attributes = {};
    this.handlers = {};
  }
  append(...children) { this.children.push(...children); }
  after(row) { this.nextElementSibling = row; }
  setAttribute(key, value) { this.attributes[key] = value; }
  replaceChildren(...children) { this.children = children; }
  addEventListener(key, callback) { this.handlers[key] = callback; }
  remove() { this.removed = true; }
}

function render(path, page, { token, reportId, heading = true, form = false, fetcher, lang = "zh-Hans" } = {}) {
  const location = new URL(path, "https://portal.example.invalid/");
  const panel = {
    heading: heading ? new Element("h1") : null,
    form,
    querySelector(selector) { return selector === "h1" ? this.heading : this.form; },
  };
  const calls = [];
  let observe = null;
  const context = {
    window: {}, location, URL, URLSearchParams, AbortController, setTimeout, clearTimeout, document: {
      body: { dataset: { page, reportId } }, documentElement: { lang },
      createElement: (tag) => new Element(tag),
      querySelector: selector => selector === "main" ? panel : null,
      getElementById: () => panel,
    },
    localStorage: { getItem: () => JSON.stringify({ token }) },
    MutationObserver: class { constructor(cb) { observe = cb; } observe() {} },
    fetch: async (url, options) => {
      calls.push({ url: new URL(url, location.origin), options });
      return fetcher ? fetcher() : Response.json({ contributor: profile });
    },
  };
  vm.runInNewContext(asset, context);
  return { panel, calls, rerender() { observe?.(); } };
}

test("catalog, localized and extended static report pages request the same identity", async () => {
  const id = "a10bd75c6140e829ca590162";
  const routes = [
    ["/report.html?id=" + id, "report", {}],
    ["/ko/report.html?id=" + id, "report", { lang: "ko" }],
    ["/reports/" + id + ".html", "seo-report", { reportId: id }],
    ["/ar/reports/" + id + ".html", "seo-report", { reportId: id, lang: "ar" }],
    ["/fr/reports/" + id + ".html", "blog-article", { lang: "fr" }],
  ];
  for (const [path, page, options] of routes) {
    const { panel, calls, rerender } = render(path, page, options);
    await flush();
    const row = panel.heading.nextElementSibling;
    assert.equal(calls.length, 1);
    assert.deepEqual(Object.fromEntries(calls[0].url.searchParams), {source: "catalog", report_id: id});
    assert.equal(row.children.length, 3);
    assert.equal(row.children[0].textContent, "Contributor");
    assert.equal(row.children[1].src, profile.avatar);
    assert.equal(row.children[2].textContent, profile.name);
    if (page === "report") {
      panel.heading = new Element("h1");
      rerender();
      assert.equal(panel.heading.nextElementSibling, row);
      assert.equal(calls.length, 1);
    }
  }
});

test("aggregated and compact shares infer source, carrying only the report lookup fields", async () => {
  for (const [id, source] of [
    ["1234567", "external"], ["foreign-rt:720", "authority"], ["supplemental:" + "b".repeat(32), "authority"],
    ["report-a:test886", "report-a"], ["thinktank:test", "thinktank"], ["hot:" + "a".repeat(16), "hot"],
  ]) {
    const { calls } = render("/doc.html?id=" + id + "&password=private&rt=proof", "external");
    await flush();
    const params = calls[0].url.searchParams;
    assert.equal(params.get("source"), source);
    assert.equal(params.get("report_id"), id);
    assert.equal(params.get("password"), null);
    assert.equal(params.get("request_token"), null);
    assert.equal(calls[0].options.headers["X-Report-Target"], ["authority", "report-a"].includes(source) ? "proof" : undefined);
    assert.equal(calls[0].options.referrerPolicy, "no-referrer");
  }
});

test("F report waits for the signed-in detail view and sends the bearer only in headers", async () => {
  const { calls, panel, rerender } = render("/doc.html?source=fxbaogao&id=123456", "external", {token: "fixture"});
  assert.equal(calls.length, 0);
  panel.form = true;
  rerender();
  await flush();
  assert.equal(calls[0].url.searchParams.get("source"), "fxbaogao");
  assert.equal(calls[0].options.headers.Authorization, "Bearer fixture");
  assert.equal(calls[0].url.href.includes("fixture"), false);
});

test("unavailable report identities leave the original page usable and offer a retry", async () => {
  let success = false;
  const { calls, panel } = render("/report.html?id=catalog-a", "report", {
    fetcher: () => success ? Response.json({ contributor: profile }) : new Response(null, { status: 404 }),
  });
  await flush();
  const row = panel.heading.nextElementSibling;
  assert.equal(row.children[1].tag, "button");
  success = true;
  row.children[1].handlers.click();
  await flush();
  assert.equal(row.children[2].textContent, profile.name);
  assert.equal(calls.length, 2);
  for (const [url, page] of [["/reports/", "report-index"], ["/fr/blog/editorial.html", "blog-article"],
    ["/report.html?member=1&id=old", "report"]]) {
    assert.equal(render(url, page).calls.length, 0);
  }
});

test("report templates include the nonblocking client and the Worker serves GET and HEAD", async () => {
  for (const path of ["../site_src/report.html", "../site_src/doc.html", "../../scripts/build_portal_suite_site.py",
    "../../scripts/portal_extended_ui.py"]) {
    const source = await readFile(new URL(path, import.meta.url), "utf8");
    assert.match(source, /<script defer src="\/api\/report-contributor-client\.js\?v=1"><\/script>/);
  }
  const response = reportContributorClientResponse({method: "HEAD"});
  assert.match(response.headers.get("content-type"), /^text\/javascript/);
  assert.equal(await response.text(), "");
});
