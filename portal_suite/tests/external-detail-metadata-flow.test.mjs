import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const appPath = new URL("../site_src/assets/app.js", import.meta.url);
const appSource = await readFile(appPath, "utf8");

function extractFunction(source, name) {
  const marker = `function ${name}(`;
  const start = source.indexOf(marker);
  assert.notEqual(start, -1, `${name} must exist`);
  const bodyStart = source.indexOf("{", source.indexOf(")", start));
  let depth = 0;
  for (let index = bodyStart; index < source.length; index += 1) {
    if (source[index] === "{") depth += 1;
    else if (source[index] === "}") {
      depth -= 1;
      if (depth === 0) return source.slice(start, index + 1);
    }
  }
  throw new Error(`${name} body is incomplete`);
}

function extractAsyncFunction(source, name) {
  const extracted = extractFunction(source, name);
  return `async ${extracted}`;
}

function control(value = "") {
  const listeners = new Map();
  return {
    value,
    disabled: false,
    readOnly: false,
    textContent: "",
    className: "",
    addEventListener(type, listener) { listeners.set(type, listener); },
    focus() {},
    async submit() {
      const listener = listeners.get("submit");
      assert.ok(listener, "report request submit listener must be installed");
      await listener({ preventDefault() {} });
    },
  };
}

function createRuntime(apiItem, options = {}) {
  const storage = new Map();
  const calls = [];
  const elements = new Map([
    ["reportRequestForm", control()],
    ["reportRequesterEmail", control("reader@example.com")],
    ["reportRequestWebsite", control()],
    ["reportRequestSubmit", control("申请获取报告")],
    ["reportRequestStatus", control()],
  ]);
  const context = vm.createContext({
    URL,
    URLSearchParams,
    DOC_ITEM_CACHE_KEY: "portal_doc_item_cache_v2",
    LEGACY_SOURCE_WORDS: [["report", "ify"], ["nash", "ai"]],
    LEGACY_SOURCE_DOMAIN_WORDS: [
      ["report", "ify", "cn"],
      ["nash", "ai", "cn"],
      ["hi", "bor", "com", "cn"],
    ],
    LEGACY_CONTACT_WORDS: [
      ["macro", "gate"],
      ["support", "contact"],
      ["portal", "suite"],
      ["portal", "娱乐"],
      ["kc", "desk", "notes"],
      ["two", "tigers"],
    ],
    EXTERNAL_SOURCE: "external",
    AUTHORITY_SOURCE: "authority",
    REPORT_A_SOURCE: "report-a",
    THINKTANK_SOURCE: "thinktank",
    HOT_REPORT_SOURCE: "hot",
    CONTACT_EMAIL: "support@portal.example.invalid",
    window: { location: { href: "https://portal.example.invalid/", search: "", hash: "" } },
    localStorage: {
      getItem(key) { return storage.has(key) ? storage.get(key) : null; },
      setItem(key, value) { storage.set(key, String(value)); },
    },
    document: { getElementById(id) { return elements.get(id) || null; } },
    isAuthorityItem(item) { return item && item.source === "authority"; },
    isReportAItem(item) { return item && item.source === "report-a"; },
    isHotReportItem(item) { return item && item.source === "hot"; },
    isThinkTankItem(item) { return item && item.source === "thinktank"; },
    isContactOnlyItem(item) { return item && ["authority", "report-a"].includes(item.source); },
    validDocId(item) {
      return item && (/^report-a:[A-Za-z0-9_-]{1,180}$/u.test(item.id)
        || /^(?:foreign|foreign-rt):[0-9]{1,25}$/u.test(item.id));
    },
    loadAuthSession() { return null; },
    authHeaders() { return { Authorization: "Bearer member" }; },
    currentAnalyticsPath() { return "/doc.html"; },
    analyticsReportPayload() { return {}; },
    trackEvent() {},
    async fetch(url, init = {}) {
      calls.push({ url: String(url), init });
      if (String(url).includes("/report-request")) {
        return {
          ok: true,
          status: 200,
          async json() { return { ok: true, detail: "申请已提交。", deduplicated: false }; },
        };
      }
      return {
        ok: options.contactItemOk !== false,
        status: options.contactItemOk === false ? 404 : 200,
        async json() { return { item: { ...apiItem } }; },
      };
    },
  });
  vm.runInContext(`
    ${extractFunction(appSource, "legacyBrandPattern")}
    ${extractFunction(appSource, "publicBrandInput")}
    ${extractFunction(appSource, "publicBrandText")}
    ${extractFunction(appSource, "publicDocItem")}
    ${extractFunction(appSource, "publicSearchItem")}
    ${extractFunction(appSource, "isMemberReport")}
    ${extractFunction(appSource, "readerHeaders")}
    ${extractFunction(appSource, "hasMeaningfulDocTitle")}
    ${extractFunction(appSource, "mergeDocItemMetadata")}
    ${extractFunction(appSource, "reportRequestTitle")}
    ${extractFunction(appSource, "docItemCacheKey")}
    ${extractFunction(appSource, "readDocItemCache")}
    ${extractFunction(appSource, "writeDocItemCache")}
    ${extractFunction(appSource, "rememberDocItem")}
    ${extractFunction(appSource, "cachedDocItem")}
    ${extractFunction(appSource, "externalPageUrl")}
    ${extractFunction(appSource, "externalItemFromParams")}
    ${extractAsyncFunction(appSource, "fetchDocDetailItem")}
    ${extractFunction(appSource, "initReportRequest")}
    globalThis.runtime = {
      remember: rememberDocItem,
      cached: cachedDocItem,
      buildUrl: externalPageUrl,
      fromParams: externalItemFromParams,
      fetchDetail: fetchDocDetailItem,
      initRequest: initReportRequest,
      requestTitle: reportRequestTitle,
      sanitizeText: publicBrandText,
      sanitizeSearchItem: publicSearchItem,
    };
  `, context);
  return { calls, context, elements, runtime: context.runtime };
}

test("public metadata sanitizer removes legacy platform labels without altering the HIBOR rate name", () => {
  const { runtime } = createRuntime({});
  const legacyReportSource = ["report", "ify"].join("");
  const legacyContact = ["macro", "gate"].join("");
  const legacyDomain = [["hi", "bor"].join(""), "com", "cn"].join(".");
  assert.equal(runtime.sanitizeText(`${legacyReportSource}: Global Markets`), "Global Markets");
  assert.equal(runtime.sanitizeText(`${legacyContact} / Research Desk`), "Research Desk");
  assert.equal(runtime.sanitizeText(`mirror ${legacyDomain}`), "mirror");
  assert.equal(runtime.sanitizeText(`From ${legacyDomain} · Rates Outlook`), "Rates Outlook");
  assert.equal(runtime.sanitizeText("HIBOR rates outlook"), "HIBOR rates outlook");
  assert.equal(runtime.sanitizeText(["nash", "\u200b", "ai", ": Cloud Outlook"].join("")), "Cloud Outlook");
  assert.equal(runtime.sanitizeText("Ｎａｓｈ ＡＩ：Cloud Outlook"), "Cloud Outlook");

  const sanitized = runtime.sanitizeSearchItem({
    title: `${legacyReportSource} Technology Outlook`,
    institution: "",
    channel_name: legacyReportSource,
  }, "external");
  assert.equal(sanitized.title, "Technology Outlook");
  assert.equal(sanitized.institution, "");
  assert.equal(Object.hasOwn(sanitized, "channel_name"), false);
});

test("exact Report A result keeps its real title across params, stale cache, blank detail data, compact URL, and request POST", async () => {
  const id = "report-a:7272f7466fea33f5ca7e66afc23a0a90";
  const title = "申港证券-电子行业研究周报：MLCC开启新一轮涨价，关注订单溢出和国产替代-260802";
  const liveBlankItem = {
    id,
    source: "report-a",
    title: "",
    institution: "",
    date: "",
    filename: "",
    size_bytes: 0,
    available: false,
    availability: "contact_only",
    request_token: "",
  };
  const { calls, elements, runtime } = createRuntime(liveBlankItem);
  const searchItem = {
    id,
    source: "report-a",
    title,
    institution: "申港证券",
    date: "2026-08-06",
    category: "行业分析",
    author: "王伟",
    page_count: 10,
    request_token: "signed-report-a-target",
  };

  runtime.remember(searchItem);
  runtime.remember(liveBlankItem);
  assert.equal(runtime.cached(searchItem).title, title, "a blank response must not erase a cached search title");

  const resultUrl = new URL(runtime.buildUrl(searchItem, ""));
  assert.equal(resultUrl.searchParams.get("title"), title);
  const pageItem = runtime.fromParams(resultUrl.searchParams);
  const detailItem = await runtime.fetchDetail("/api", pageItem);
  assert.equal(detailItem.title, title);
  assert.equal(detailItem.institution, "申港证券");
  assert.equal(detailItem.date, "2026-08-06");
  assert.equal(detailItem.author, "王伟");
  assert.equal(detailItem.page_count, "10");
  assert.equal(detailItem.request_token, "signed-report-a-target");

  const compactUrl = new URL(runtime.buildUrl(detailItem, "", { compact: true }));
  assert.equal(compactUrl.searchParams.get("id"), id);
  assert.equal(compactUrl.searchParams.get("source"), "report-a");
  assert.equal(compactUrl.searchParams.get("title"), title);
  assert.equal(compactUrl.searchParams.get("institution"), "申港证券");
  assert.equal(compactUrl.searchParams.has("rt"), false, "verified compact URLs must not expose request proof");

  runtime.initRequest("/api", detailItem);
  await elements.get("reportRequestForm").submit();
  const requestCall = calls.find((call) => call.url === "/api/report-request");
  assert.ok(requestCall, "clicking the request button must issue the real POST");
  const body = JSON.parse(requestCall.init.body);
  assert.equal(body.report_id, id);
  assert.equal(body.title, title);
  assert.equal(body.institution, "申港证券");
  assert.equal(body.request_token, "signed-report-a-target");
  assert.match(elements.get("reportRequestStatus").className, /\bok\b/u);
});

test("legacy source branding is removed from API, cache, and shareable detail URLs", async () => {
  const legacySource = ["nash", "ai"].join("");
  const cleanTitle = "AI Infrastructure and Enterprise Adoption Outlook";
  const item = {
    id: "foreign:260827001",
    source: "authority",
    title: `${legacySource}: ${cleanTitle}`,
    institution: legacySource,
    date: "2026-08-27",
    kind: "foreign",
    kind_label: "普通外文",
    page_count: 18,
    request_token: "signed-legacy-source-target",
  };
  const { runtime } = createRuntime({
    id: item.id,
    source: "authority",
    title: "Report",
    institution: "",
    date: "",
    page_count: "",
    availability: "contact_only",
  });

  runtime.remember(item);
  runtime.remember({ ...item, title: "", institution: "", date: "", page_count: "" });
  const pageItem = runtime.fromParams(new URL(runtime.buildUrl(item, "")).searchParams);
  const detailItem = await runtime.fetchDetail("/api", pageItem);
  assert.equal(detailItem.title, cleanTitle);
  assert.equal(detailItem.institution || "", "");
  assert.equal(detailItem.date, "2026-08-27");
  assert.equal(detailItem.page_count, "18");

  const canonical = new URL(runtime.buildUrl(detailItem, "", { compact: true }));
  assert.equal(canonical.searchParams.get("title"), cleanTitle);
  assert.equal(canonical.searchParams.has("institution"), false);
  assert.equal(canonical.searchParams.get("date"), "2026-08-27");
  assert.equal(canonical.searchParams.get("page_count"), "18");
});

test("an id-only contact page self-heals canonical metadata and proof before sending the application", async () => {
  const id = "report-a:7272f7466fea33f5ca7e66afc23a0a90";
  const title = "申港证券-电子行业研究周报：MLCC开启新一轮涨价，关注订单溢出和国产替代-260802";
  const { calls, elements, runtime } = createRuntime({
    id,
    source: "report-a",
    title,
    institution: "申港证券",
    date: "2026-08-06",
    request_token: "fresh-id-only-target",
    availability: "contact_only",
  });
  const idOnlyItem = runtime.fromParams(new URLSearchParams({ id }));
  runtime.initRequest("/api", idOnlyItem);
  await elements.get("reportRequestForm").submit();

  assert.equal(calls.filter((call) => call.url === "/api/report-request").length, 1);
  const request = calls.find((call) => call.url === "/api/report-request");
  const body = JSON.parse(request.init.body);
  assert.equal(body.title, title);
  assert.equal(body.report_id, id);
  assert.equal(body.institution, "申港证券");
  assert.equal(body.request_token, "fresh-id-only-target");
  assert.match(elements.get("reportRequestStatus").className, /\bok\b/u);
  assert.equal(elements.get("reportRequestSubmit").textContent, "申请已提交");
});

test("a failed canonical lookup says the application was not sent and never fakes a successful POST", async () => {
  const id = "report-a:7272f7466fea33f5ca7e66afc23a0a90";
  const { calls, elements, runtime } = createRuntime({ id, source: "report-a" }, { contactItemOk: false });
  const idOnlyItem = runtime.fromParams(new URLSearchParams({ id }));
  runtime.initRequest("/api", idOnlyItem);
  await elements.get("reportRequestForm").submit();

  assert.equal(calls.filter((call) => call.url === "/api/report-request").length, 0);
  assert.match(elements.get("reportRequestStatus").textContent, /本次申请尚未发送/u);
  assert.match(elements.get("reportRequestStatus").className, /\berror\b/u);
  assert.equal(elements.get("reportRequestSubmit").disabled, false);
});

const fReportModule = await readFile(new URL("../site_src/assets/fxbaogao-search.js", import.meta.url), "utf8");

function fReportRuntime(item, {
  token = "member", account = { email: "reader@example.com" }, delayDetail = false, originalUrl, ...options
} = {}) {
  const h = createRuntime(item, options);
  const panel = { innerHTML: "", replaceChildren() { this.innerHTML = ""; } };
  h.elements.set("externalDetail", panel);
  h.elements.set("reportRequestNote", control(" 请提供完整图表 "));
  h.context.window.location.search = "?source=fxbaogao&id=123&title=Untrusted&institution=Untrusted";
  h.context.document.title = "报告线索 | KC桌面";
  h.context.window.addEventListener = () => {};
  let notify;
  let release;
  let requestStarted;
  const requested = new Promise((resolve) => { requestStarted = resolve; });
  const baseFetch = h.context.fetch;
  h.context.fetch = async (url, options) => {
    if (delayDetail && url.includes("/fxbaogao/detail")) {
      requestStarted();
      await new Promise((resolve) => { release = resolve; });
    }
    const response = await baseFetch(url, options);
    if (!url.includes("/fxbaogao/detail") || originalUrl === undefined) return response;
    const link = typeof originalUrl === "function" ? originalUrl(options.headers.Authorization) : originalUrl;
    return { ...response, async json() { return { ...await response.json(), original_url: link }; } };
  };
  Object.assign(h.context, {
    AbortController,
    loadOptionalJson: async () => ({}),
    workerBaseUrl: () => "/api",
    initAccountGate() {}, initAdminGate() {}, initNewsfeedNav() {},
    loadAuthSession: () => token ? { token, user: account } : null,
    fReportToken: () => token || "",
    watchFReportSession(_url, fn) { notify = fn; },
    waitForAuthSessionRefresh: async () => {},
  });
  const start = appSource.indexOf("  async function initExternalDetail()");
  const end = appSource.indexOf("    let item = externalItemFromParams", start);
  const entry = appSource.slice(start, end).replace('import("/assets/fxbaogao-search.js?v=fxbaogao-1")', "Promise.resolve(detailModule)");
  vm.runInContext(`
    ${fReportModule.replaceAll("export ", "")}
    ${extractFunction(appSource, "escapeHtml")}
    ${extractFunction(appSource, "field")}
    ${extractFunction(appSource, "formatSize")}
    ${extractFunction(appSource, "reportRequestMarkup")}
    const detailModule = { initFReportDetail };
    ${entry}
      throw new Error("Private links must not enter public metadata hydration");
    }
  `, h.context);
  return { ...h, panel, open: () => h.context.initExternalDetail(), requested, finish: () => release(),
    signOut() { token = null; return notify(); },
    switchAccount(nextToken) { token = nextToken; return notify(); },
  };
}

test("the ordinary F report detail uses authorized metadata and only offers the download application", async () => {
  const h = fReportRuntime({
    id: "123", title: "储能<趋势>", institution: "发现报告", industry: "能源", authors: ["张三", "李四"],
    date: "2026-12-01", page_count: 14, size_bytes: 20480, summary: "<script>报告摘要",
    original_url: "https://www.fxbaogao.com/detail/123", pdf_url: "https://third.example/report.pdf",
  });
  await h.open();
  assert.equal(h.calls[0].url, "/api/fxbaogao/detail?id=123");
  assert.equal(h.calls[0].init.headers.Authorization, "Bearer member");
  assert.match(h.panel.innerHTML, /储能&lt;趋势&gt;/);
  assert.match(h.panel.innerHTML, /张三、李四/);
  assert.match(h.panel.innerHTML, /14 页/);
  assert.match(h.panel.innerHTML, /20 KB/);
  assert.match(h.panel.innerHTML, /&lt;script&gt;报告摘要/);
  assert.match(h.panel.innerHTML, /reportRequestForm/);
  assert.match(h.panel.innerHTML, /<textarea id="reportRequestNote"[^>]+maxlength="500"/);
  assert.doesNotMatch(h.panel.innerHTML, /Untrusted|发现报告|原始链接|www\.fxbaogao\.com|report\.pdf/);
  await h.elements.get("reportRequestForm").submit();
  assert.equal(h.calls[1].url, "/api/report-request");
  const body = JSON.parse(h.calls[1].init.body);
  assert.equal(body.source, "fxbaogao");
  assert.equal(body.note, "请提供完整图表");
  assert.equal(h.elements.get("reportRequestNote").readOnly, true);
  assert.equal(body.report_id, "123");
  assert.equal(body.requester_email, "reader@example.com");
  assert.match(h.elements.get("reportRequestStatus").textContent, /申请已提交/);
  await h.signOut();
  assert.doesNotMatch(h.panel.innerHTML, /reportRequestForm|储能|报告摘要/);
  assert.doesNotMatch(h.context.document.title, /储能/);
});

test("unavailable metadata is omitted and guest or superseded detail requests cannot reveal the report", async () => {
  const item = { id: "123", title: "资料标题" };
  const partial = fReportRuntime(item);
  await partial.open();
  assert.match(partial.panel.innerHTML, /资料标题/);
  assert.doesNotMatch(partial.panel.innerHTML, /页数|文件大小|摘要|作者|行业/);

  const guest = fReportRuntime(item, { token: null });
  await guest.open();
  assert.equal(guest.calls.length, 0);
  assert.match(guest.panel.innerHTML, /请先登录/);
  assert.doesNotMatch(guest.panel.innerHTML, /资料标题|F 报告|Untrusted|reportRequestForm/);

  const late = fReportRuntime(item, { delayDetail: true });
  const opening = late.open();
  await late.requested;
  await late.signOut();
  late.finish();
  await opening;
  assert.doesNotMatch(late.panel.innerHTML, /资料标题|reportRequestForm/);

  const missing = fReportRuntime(item, { contactItemOk: false });
  await missing.open();
  assert.match(missing.panel.innerHTML, /未找到报告/);
  assert.doesNotMatch(missing.panel.innerHTML, /reportRequestForm/);
});

test("the private F detail displays only the canonical original link supplied by the server", async () => {
  const item = { id: "123", title: "资料标题" };
  const originalUrl = "https://www.fxbaogao.com/detail/123";
  const admin = fReportRuntime(item, {
    originalUrl: (authorization) => authorization === "Bearer admin" ? originalUrl : undefined,
    token: "admin",
  });
  await admin.open();
  assert.match(admin.panel.innerHTML, /原始链接/);
  assert.match(admin.panel.innerHTML, /href="https:\/\/www\.fxbaogao\.com\/detail\/123" target="_blank" rel="noopener noreferrer"/);
  assert.match(admin.panel.innerHTML, /reportRequestForm/);

  const switched = admin.switchAccount("member");
  assert.doesNotMatch(admin.panel.innerHTML, /原始链接|fxbaogao\.com/);
  await switched;
  assert.match(admin.panel.innerHTML, /reportRequestForm/);
  assert.doesNotMatch(admin.panel.innerHTML, /原始链接|fxbaogao\.com/);

  for (const invalidUrl of [
    "https://third.example/detail/123?token=private", "https://www.fxbaogao.com/detail/456",
    "https://user:pass@third.example/detail/123", "javascript:alert(1)",
  ]) {
    const invalid = fReportRuntime(item, { originalUrl: invalidUrl });
    await invalid.open();
    assert.doesNotMatch(invalid.panel.innerHTML, /原始链接|externalAdminSource/);
  }
});

test("F report applications leave the reply email editable for accounts with a generated address", async () => {
  const legacy = fReportRuntime({ id: "123", title: "资料标题" }, {
    account: { email: "user@users.portal.example.invalid", email_is_generated: true },
  });
  await legacy.open();
  assert.match(legacy.panel.innerHTML, /name="requester_email"[^>]*value=""/);
  assert.doesNotMatch(legacy.panel.innerHTML, /用户邮箱|账号邮箱|users\.portal\.example\.invalid|readonly/);
});
