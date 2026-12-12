import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const app = await readFile(new URL("../site_src/assets/app.js", import.meta.url), "utf8");
const home = await readFile(new URL("../site_src/index.html", import.meta.url), "utf8");

function extractFunction(name) {
  const start = app.indexOf(`function ${name}(`);
  assert.notEqual(start, -1, `${name} must exist`);
  const bodyStart = app.indexOf("{", app.indexOf(")", start));
  let depth = 0;
  for (let index = bodyStart; index < app.length; index += 1) {
    if (app[index] === "{") depth += 1;
    else if (app[index] === "}" && --depth === 0) return app.slice(start, index + 1);
  }
  throw new Error(`${name} body is incomplete`);
}

function control() {
  const listeners = new Map();
  return {
    hidden: false,
    disabled: false,
    isConnected: true,
    textContent: "",
    innerHTML: "",
    dataset: {},
    addEventListener(name, listener) { listeners.set(name, listener); },
    async click() { await listeners.get("click")?.(); },
  };
}

async function accessControls(source, { signedIn = true, canDownload = true, duration = "1", previewOnly = false } = {}) {
  const elements = new Map([
    "accountAccess", "openAccountPanel", "accountDownloadReport", "accountAccessHint",
    "accountAccessStatus", "externalDetailForm",
  ].map((id) => [id, control()]));
  const session = signedIn ? { token: "monthly-member", user: { id: "monthly-member" } } : null;
  let downloadCount = 0;
  const previews = [];
  const context = vm.createContext({
    HOT_REPORT_SOURCE: "hot",
    EXTERNAL_SOURCE: "external",
    document: {
      getElementById(id) { return elements.get(id) || null; },
      addEventListener() {},
    },
    isContactOnlyItem(item) { return ["authority", "report-a"].includes(item.source); },
    async waitForAuthSessionRefresh() {},
    loadAuthSession() { return session; },
    authSessionRequestKey() { return session?.token || ""; },
    authUserLabel() { return "monthly-member"; },
    isSuperSession() { return false; },
    async fetchReportAccess() {
      return {
        can_download: canDownload, effective_access: { active: true, duration_value: duration },
        preview_only: previewOnly, preview_report_id: previewOnly ? "1256239582803005440" : "",
      };
    },
    showExternalPreviewOnlyFallback(_target, _worker, _item, access) { previews.push(access.preview_report_id); },
    accountRightSummary() { return "全站报告下载权限"; },
    accessContactGuidanceHtml() { return "申请开通"; },
    setLineStatus(target, text) { target.textContent = text; },
    setLineHtmlStatus(target, html) { target.innerHTML = html; },
    requestKindForVisibleMessage() { return ""; },
    showAccountModal() {},
    async download() { downloadCount += 1; },
  });
  vm.runInContext(`${extractFunction("initReportAccessControls")};
    initReportAccessControls({ id: "hot:6cc4a2ac5d5b266e", source: ${JSON.stringify(source)}, required_plan: "3个月会员" }, "/api", ${JSON.stringify(source)}, download);
  `, context);
  await new Promise((resolve) => setImmediate(resolve));
  return { elements, previews, downloadCount: () => downloadCount };
}

test("legacy URLs and newly shared links use the membership label for each source", () => {
  const context = vm.createContext({
    URL,
    URLSearchParams,
    AUTHORITY_SOURCE: "authority",
    REPORT_A_SOURCE: "report-a",
    THINKTANK_SOURCE: "thinktank",
    HOT_REPORT_SOURCE: "hot",
    EXTERNAL_SOURCE: "external",
    publicBrandText(value) { return value; },
    window: { location: { href: "https://kcdesk.com/doc.html" } },
  });
  vm.runInContext(`${extractFunction("publicDocItem")}
    ${extractFunction("externalItemFromParams")}
    ${extractFunction("isMemberReport")}
    ${extractFunction("externalPageUrl")}
    globalThis.fromParams = externalItemFromParams;
    globalThis.buildUrl = externalPageUrl;
  `, context);
  for (const [source, id] of [["hot", "hot:6cc4a2ac5d5b266e"], ["authority", "foreign:123"], ["report-a", "report-a:123"]]) {
    const oldItem = { source, id, required_plan: "3个月会员", required_months: 3 };
    const expectedPlan = source === "hot" ? "有效全站会员" : "1个月及以上全站会员";
    const item = context.fromParams(new URLSearchParams(oldItem));
    assert.equal(item.required_plan, expectedPlan);
    const sharedUrl = new URL(context.buildUrl(oldItem, ""));
    assert.equal(sharedUrl.searchParams.get("required_plan"), expectedPlan);
    assert.equal(sharedUrl.searchParams.has("required_months"), false);
  }
  const hot = context.fromParams(new URLSearchParams({ id: "hot:a19bcc8cb00096bc", required_plan: "1个月及以上全站会员" }));
  assert.equal(hot.required_plan, "有效全站会员");
  assert.equal(hot.required_months, 0);
  const delivery = new URL(context.buildUrl(hot, "test-password"));
  assert.deepEqual([...delivery.searchParams.keys()].sort(), ["id", "password"]);
  const ordinary = context.fromParams(new URLSearchParams({ source: "external", id: "123456", required_plan: "annual" }));
  assert.equal(ordinary.required_plan, "annual");
});

test("stale Hot Report first-page and detail caches discard duration metadata", () => {
  const item = { id: "hot:a19bcc8cb00096bc", source: "hot", title: "AI infrastructure", required_months: 1, required_plan: "1个月及以上全站会员" };
  const context = vm.createContext({
    HOT_REPORT_SOURCE: "hot", PUBLIC_BRAND: "KC桌面",
    HOT_REPORT_FIRST_PAGE_CACHE_VERSION: 1, HOT_REPORT_FIRST_PAGE_CACHE_TTL_MS: 86400000,
    HOT_REPORT_FIRST_PAGE_CACHE_MAX_ITEMS: 24, publicBrandText: (value) => value,
    readDocItemCache: () => ({ ["hot:" + item.id]: { saved_at: Date.now(), item } }),
  });
  for (const name of ["isMemberReport", "publicDocItem", "docItemCacheKey", "cachedDocItem", "normalizeHotReportFirstPageCache"]) {
    vm.runInContext(extractFunction(name), context);
  }
  const page = context.normalizeHotReportFirstPageCache({ version: 1, saved_at: Date.now(), page: { items: [item] } });
  for (const cached of [page.items[0], context.cachedDocItem(item)]) {
    assert.equal(cached.required_plan, "有效全站会员");
    assert.equal(cached.required_months, 0);
    assert.equal(cached.title, item.title);
  }
});

for (const source of ["hot", "authority", "report-a"]) {
  test(`${source} monthly full-site grant exposes account download despite legacy URL metadata`, async () => {
    const runtime = await accessControls(source);
    assert.equal(runtime.elements.get("accountDownloadReport").hidden, false);
    assert.equal(runtime.elements.get("externalDetailForm").hidden, true);
    assert.match(runtime.elements.get("accountAccessHint").textContent, /已开通此报告下载权限/u);
    await runtime.elements.get("accountDownloadReport").click();
    assert.equal(runtime.downloadCount(), 1);
  });
}

test("Hot Reports follow the live access decision without a client duration check", async () => {
  for (const duration of ["3", ""]) {
    const member = await accessControls("hot", { duration });
    assert.equal(member.elements.get("accountDownloadReport").hidden, false);
    await member.elements.get("accountDownloadReport").click();
    assert.equal(member.downloadCount(), 1);
  }
  const preview = await accessControls("hot", { duration: "3", canDownload: false, previewOnly: true });
  assert.equal(preview.elements.get("accountDownloadReport").hidden, true);
  assert.match(preview.elements.get("accountAccessHint").textContent, /1页预览/u);
  assert.deepEqual(preview.previews, ["1256239582803005440"]);
  const direct = await accessControls("external", { duration: "3" });
  assert.equal(direct.elements.get("accountDownloadReport").hidden, true);
  assert.match(direct.elements.get("accountAccessHint").textContent, /1页预览/u);
});

test("only contact sources keep the one-month minimum in signed-out and denied prompts", async () => {
  for (const source of ["hot", "report-a", "authority"]) {
    const signedOut = await accessControls(source, { signedIn: false });
    const denied = await accessControls(source, { canDownload: false });
    assert.equal(signedOut.elements.get("accountDownloadReport").hidden, true);
    assert.equal(denied.elements.get("accountDownloadReport").hidden, true);
    for (const prompt of [signedOut.elements.get("accountAccessHint").innerHTML, denied.elements.get("accountAccessStatus").innerHTML]) {
      if (source === "hot") {
        assert.match(prompt, /有效全站会员/u);
        assert.doesNotMatch(prompt, /个月|个 月/u);
      } else {
        assert.match(prompt, /有效的 1 个月及以上全站会员/u);
      }
    }
  }
});

test("updated application corrects legacy home markup during initialization", () => {
  const hint = { textContent: "精选近期热门 PDF；3个月及以上会员可下载全文。" };
  const update = vm.runInNewContext(`(${extractFunction("updateHotReportMembershipHint")})`);
  update({ querySelector(selector) { assert.equal(selector, ".external-hint"); return hint; } });
  assert.equal(hint.textContent, "精选近期热门 PDF。有效全站会员可下载全文。");
  assert.ok(home.includes(hint.textContent));
  assert.match(extractFunction("hotReportRow"), /有效全站会员/u);
  assert.match(app, /isHotReportItem\(item\)\) detailFields.push\(field\("全文权限", "有效全站会员"\)\)/u);
  assert.doesNotThrow(() => update(null));
  assert.match(app, /const hotReportsSection = document\.getElementById\("hotReportsSection"\);\s+updateHotReportMembershipHint\(hotReportsSection\)/u);
});
