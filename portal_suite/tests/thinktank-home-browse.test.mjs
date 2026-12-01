import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { setImmediate } from "node:timers/promises";
import vm from "node:vm";

const source = await readFile(new URL("../site_src/assets/app.js", import.meta.url), "utf8");
const fxbaogaoModule = await readFile(new URL("../site_src/assets/fxbaogao-search.js", import.meta.url), "utf8");
const remoteStart = source.indexOf("    const externalUrl = workerUrl;");
const remoteEnd = source.indexOf("    let searchIndexPrunedText = false;", remoteStart);
const inputStart = source.indexOf("    let localSearchTimer = 0;");
const inputEnd = source.indexOf('    pageSize.addEventListener("change"', inputStart);
assert.ok(remoteStart > 0 && remoteEnd > remoteStart && inputStart > 0 && inputEnd > inputStart);

function functionSource(name) {
  const start = source.indexOf(`  function ${name}(`);
  const end = source.indexOf("\n  }", start);
  assert.ok(start >= 0 && end > start, `${name} must exist`);
  return source.slice(start, end + 4);
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function control(value = "") {
  const listeners = new Map();
  return {
    value,
    hidden: true,
    textContent: "",
    innerHTML: "",
    className: "",
    style: {},
    classList: { add() {} },
    setAttribute() {},
    addEventListener(name, listener) { listeners.set(name, [...listeners.get(name) || [], listener]); },
    removeEventListener(name, listener) { listeners.set(name, (listeners.get(name) || []).filter((entry) => entry !== listener)); },
    emit(name, event = {}) { return Promise.all((listeners.get(name) || []).map((listener) => listener(event))); },
    focus() {},
  };
}

const pilotSession = { token: "pilot-token", user: { id: "pilot", features: { f_report_search: true } } };
const otherSession = { token: "other-token", user: { id: "other", username: "twotigers", role: "super" } };

function home({ query = "", scope = "all", ignoreAbort = false, session, verified = true } = {}) {
  const elements = new Map();
  const element = (id) => {
    if (!elements.has(id)) elements.set(id, control());
    return elements.get(id);
  };
  const insertions = [];
  element("authoritySection").insertAdjacentHTML = (position, markup) => {
    insertions.push({ position, markup });
    for (const match of markup.matchAll(/id="([^"]+)"/g)) element(match[1]);
  };
  const requests = [];
  const events = [];
  const storage = new Map();
  if (session) storage.set("session", JSON.stringify(session));
  const documentEvents = control();
  const windowEvents = control();
  const timers = new Map();
  let timerId = 0;
  let now = 0;
  const input = control();
  const scopeFilter = control(scope);
  const chartIndex = deferred();
  const counts = { catalog: 0, hot: 0, thinktank: 0, external: 0, reportA: 0, authority: 0 };
  const context = vm.createContext({
    AbortController,
    URLSearchParams,
    CustomEvent,
    AUTH_SESSION_KEY: "session",
    verifiedAuthUser: verified && session ? session.user : null,
    refreshAuthSession() {},
    input,
    scopeFilter,
    workerUrl: "https://portal.example.invalid/api",
    THINKTANK_SOURCE: "thinktank",
    EXTERNAL_SOURCE: "external",
    REPORT_A_SOURCE: "report-a",
    AUTHORITY_SOURCE: "authority",
    CONTENT_LOCALE: "zh-Hans",
    searchResultCounts: counts,
    fullCatalogReady: true,
    items: [],
    searchTextById: new Map(),
    searchSourceProgress: element("searchSourceProgress"),
    searchSourceProgressItems: element("searchSourceProgressItems"),
    searchSourceProgressSummary: element("searchSourceProgressSummary"),
    searchSourceProgressBar: element("searchSourceProgressBar"),
    results: control(),
    bankFilter: control(),
    industryFilter: control(),
    startDate: control(),
    endDate: control(),
    availabilityFilter: control(),
    pageRangeInputs: [],
    externalDateFilter: null,
    externalIncludeHtml: null,
    authorityInstitutionFilter: null,
    authorityDateFilter: null,
    authorityPageFilter: null,
    hotReportsResults: null,
    hotReportsPrev: null,
    hotReportsNext: null,
    hotReportsRetry: null,
    searchRecommendationsResults: null,
    chartSearchSection: control(),
    chartSearchStatus: control(),
    hotReportSearchTimer: 0,
    document: { addEventListener: documentEvents.addEventListener,
      dispatchEvent(event) { return documentEvents.emit(event.type, event); },
      getElementById(id) {
      return id.startsWith("fxbaogao") ? elements.get(id) || null : element(id);
    } },
    window: {
      addEventListener: windowEvents.addEventListener,
      location: { search: query ? `?q=${encodeURIComponent(query)}` : "" },
      localStorage: {
        getItem: (key) => storage.get(key) || null,
        setItem: (key, value) => storage.set(key, String(value)),
        removeItem: (key) => storage.delete(key),
      },
      setTimeout(fn, delay) { timers.set(++timerId, { fn, due: now + delay }); return timerId; },
      clearTimeout(id) { timers.delete(id); },
    },
    fetch(url, { signal, headers }) {
      const operation = deferred();
      const request = {
        url: new URL(url), signal, headers,
        reply(data, status = 200) {
          operation.resolve({ ok: status < 400, status, json: async () => data });
        },
      };
      if (!ignoreAbort) signal.addEventListener("abort", () => {
        const error = new Error("aborted");
        error.name = "AbortError";
        operation.reject(error);
      });
      requests.push(request);
      return operation.promise;
    },
    trackEvent(worker, name, payload) { events.push({ name, ...payload }); },
    publicMessageText: (text) => String(text || ""),
    localizedServiceMessage: (text) => String(text || ""),
    publicSearchItem: (item, source) => ({ ...item, source }),
    thinkTankRow: (item) => `<a class="thinktank-row" data-id="${item.id}">${item.title}</a>`,
    externalSearchView: (items) => ({ items }),
    authoritySearchView: (items) => items,
    embeddedSearchRequestUrl: (base, path, query) => `${base}/${path}?q=${encodeURIComponent(query)}`,
    renderSearchRecommendations() {},
    startCatalogForUserIntent() {},
    render() {},
    renderHotReports() {},
    updateCatalogReadiness() {},
    scheduleHotReportSearch() {},
    captureEarlyInput() {},
    ensureChartSearchIndex: () => chartIndex.promise,
  });
  context.localStorage = context.window.localStorage;
  element("authoritySection").ownerDocument = context.document;
  // Execute the production request pipeline, actual initial scheduling, and
  // actual input/scope listeners; only unrelated catalog rendering is stubbed.
  vm.runInContext(`
    ${source.slice(source.indexOf("  const LAST_SEARCH_KEY ="), source.indexOf("  const HOT_REPORT_FIRST_PAGE_CACHE_KEY ="))}
    ${functionSource("loadAuthSession")}
    ${functionSource("saveAuthSession")}
    ${functionSource("clearAuthSession")}
    ${functionSource("authHeaders")}
    ${functionSource("escapeHtml")}
    ${fxbaogaoModule.replace("export function mountFxbaogao", "function mountFxbaogao")}
    ${functionSource("hotReportLocalStorage")}
    ${functionSource("searchResumeLocale")}
    ${functionSource("readLastSearch")}
    ${functionSource("initSearchResume")}
    let searchResume = null;
    const fxbaogaoExports = { mountFxbaogao };
    ${source.slice(remoteStart, remoteEnd).replace('import("/assets/fxbaogao-search.js?v=fxbaogao-1")', "Promise.resolve(fxbaogaoExports)")}
    ${source.slice(inputStart, inputEnd)}
    globalThis.sourceStates = remoteSourceStates;
  `, context);
  return {
    element, insertions, requests, events, counts, input, scopeFilter, chartIndex,
    states: context.sourceStates,
    signIn: context.saveAuthSession,
    signOut: context.clearAuthSession,
    changeTabSession(session) {
      if (session) storage.set("session", JSON.stringify(session));
      else storage.delete("session");
      return windowEvents.emit("storage", { key: "session" });
    },
    enter(value) { input.value = value; input.emit("input"); },
    tick(ms) {
      now += ms;
      for (const [id, timer] of [...timers]) {
        if (timer.due <= now && timers.delete(id)) timer.fn();
      }
    },
    thinktank(query = "") {
      return requests.filter((request) => request.url.pathname.endsWith("/thinktank/search")
        && request.url.searchParams.get("q") === query).at(-1);
    },
  };
}

const latest = { id: "thinktank:crs-R49338", title: "Latest CRS report" };

test("a blank home immediately requests and displays CRS reports without search accounting", async () => {
  const h = home();
  assert.equal(h.requests.length, 1, "browsing only fetches the think-tank feed");
  assert.equal(h.element("thinkTankSection").hidden, false);
  assert.match(h.element("thinkTankResults").innerHTML, /正在加载美国国会研究处/);
  h.thinktank().reply({ items: [latest], cache_status: "live" });
  await setImmediate();
  assert.match(h.element("thinkTankResults").innerHTML, /Latest CRS report/);
  assert.equal(h.element("thinkTankCount").textContent, "最新 1 条");
  assert.equal(h.counts.thinktank, 0);
  assert.equal(h.states.size, 0);
  assert.equal(h.element("searchSourceProgress").hidden, true);
  assert.equal(h.events.length, 0);
});

test("typing searches all sources and clearing restores latest reports", async () => {
  const h = home();
  h.thinktank().reply({ items: [latest] });
  await setImmediate();
  h.enter("energy");
  h.tick(480);
  await setImmediate();
  assert.deepEqual(h.requests.filter((request) => request.url.searchParams.get("q") === "energy")
    .map((request) => request.url.pathname).sort(), [
    "/api/authority/search", "/api/external/search", "/api/report-a/search", "/api/thinktank/search",
  ]);
  h.thinktank("energy").reply({ items: [{ id: "thinktank:energy", title: "Energy results" }] });
  await setImmediate();
  assert.match(h.element("thinkTankResults").innerHTML, /Energy results/);
  assert.equal(h.counts.thinktank, 1);
  assert.equal(h.events.filter((event) => event.source === "thinktank" && event.query === "energy").length, 1);
  h.enter("   ");
  h.thinktank().reply({ items: [latest] });
  await setImmediate();
  assert.match(h.element("thinkTankResults").innerHTML, /Latest CRS report/);
  assert.equal(h.counts.thinktank, 0);
  assert.equal(h.element("searchSourceProgress").hidden, true);
  assert.equal(h.events.some((event) => !event.query), false);
});

test("a late recommendation response cannot overwrite a query result", async () => {
  const h = home({ ignoreAbort: true });
  const oldFeed = h.thinktank();
  h.enter("energy");
  assert.equal(oldFeed.signal.aborted, true);
  h.tick(480);
  h.thinktank("energy").reply({ items: [{ id: "thinktank:energy", title: "Energy results" }] });
  await setImmediate();
  oldFeed.reply({ items: [latest] });
  await setImmediate();
  assert.match(h.element("thinkTankResults").innerHTML, /Energy results/);
  assert.doesNotMatch(h.element("thinkTankResults").innerHTML, /Latest CRS/);
  assert.equal(h.counts.thinktank, 1);
});

test("a late query response cannot replace the feed after clearing", async () => {
  const h = home({ query: "energy", ignoreAbort: true });
  assert.equal(h.requests.length, 0, "an initial query must skip the recommendation request");
  h.tick(480);
  const oldQuery = h.thinktank("energy");
  h.enter("");
  h.thinktank().reply({ items: [latest] });
  await setImmediate();
  oldQuery.reply({ items: [{ id: "thinktank:energy", title: "Outdated search" }] });
  await setImmediate();
  assert.match(h.element("thinkTankResults").innerHTML, /Latest CRS report/);
  assert.equal(h.counts.thinktank, 0);
  assert.equal(h.states.size, 0);
  assert.equal(h.events.length, 0);
});

test("charts hide and cancel recommendations before the chart index completes; leaving charts restores them", async () => {
  const h = home({ ignoreAbort: true });
  const oldFeed = h.thinktank();
  h.scopeFilter.value = "charts";
  const changed = h.scopeFilter.emit("change");
  assert.equal(oldFeed.signal.aborted, true);
  assert.equal(h.element("thinkTankSection").hidden, true);
  oldFeed.reply({ items: [latest] });
  await setImmediate();
  assert.equal(h.element("thinkTankResults").innerHTML, "");
  assert.equal(h.element("thinkTankSection").hidden, true);
  h.chartIndex.resolve();
  await changed;
  h.scopeFilter.value = "all";
  await h.scopeFilter.emit("change");
  assert.equal(h.requests.length, 2);
  h.thinktank().reply({ items: [latest] });
  await setImmediate();
  assert.equal(h.element("thinkTankSection").hidden, false);
  assert.match(h.element("thinkTankResults").innerHTML, /Latest CRS report/);
  assert.equal(home({ scope: "charts" }).requests.length, 0);
});

test("empty, failed, stale and partial feed responses retain distinct visible states", async () => {
  for (const data of [
    { items: [], cache_status: "miss" },
    { items: [], partial_sources: ["crs"] },
    { items: [], warning: "RSS is temporarily unavailable" },
  ]) {
    const h = home();
    h.thinktank().reply(data);
    await setImmediate();
    assert.equal(h.element("thinkTankResults").innerHTML, "");
    assert.match(h.element("thinkTankStatus").className, /error/);
    assert.ok(h.element("thinkTankStatus").textContent);
    assert.equal(h.counts.thinktank, 0);
    assert.equal(h.states.size, 0);
  }
  const stale = home();
  stale.thinktank().reply({ items: [latest], cache_status: "stale", warning: "Showing previously fetched reports" });
  await setImmediate();
  assert.match(stale.element("thinkTankResults").innerHTML, /Latest CRS report/);
  assert.match(stale.element("thinkTankStatus").textContent, /previously fetched/);
  const empty = home();
  empty.thinktank().reply({ items: [], cache_status: "live" });
  await setImmediate();
  assert.match(empty.element("thinkTankResults").innerHTML, /暂无最新报告/);
  assert.doesNotMatch(empty.element("thinkTankStatus").className, /error/);
});

test("recommendation timeouts settle visibly without producing search failure counts", async () => {
  const h = home();
  h.tick(18_000);
  await setImmediate();
  assert.equal(h.thinktank().signal.aborted, true);
  assert.equal(h.element("thinkTankSection").hidden, false);
  assert.equal(h.element("thinkTankResults").innerHTML, "");
  assert.match(h.element("thinkTankStatus").textContent, /最新报告暂时无法加载/);
  assert.equal(h.counts.thinktank, 0);
  assert.equal(h.states.size, 0);
  assert.equal(h.events.length, 0);
});

test("an unavailable source returned with HTTP 200 is a search error, while an HTTP feed error stays outside search accounting", async () => {
  const search = home({ query: "energy" });
  search.tick(480);
  search.thinktank("energy").reply({ items: [], cache_status: "miss" });
  await setImmediate();
  assert.equal(search.counts.thinktank, "error");
  assert.equal(search.states.get("thinktank"), "error");
  assert.match(search.element("thinkTankStatus").textContent, /暂时不可用/);
  assert.equal(search.element("thinkTankResults").innerHTML, "");

  const browse = home();
  browse.thinktank().reply({}, 503);
  await setImmediate();
  assert.match(browse.element("thinkTankStatus").textContent, /最新报告暂时无法加载/);
  assert.equal(browse.counts.thinktank, 0);
  assert.equal(browse.events.length, 0);
  assert.equal(browse.states.size, 0);
});

test("FXBaogao mounts above authority and returns public report links for a shared search URL", async () => {
  const query = "算力 & AI";
  const h = home({ query, session: pilotSession });
  assert.equal(h.insertions.length, 0, "blank homes and initial catalog loading should not need the new module");
  h.tick(480);
  await setImmediate();
  assert.equal(h.insertions.length, 1);
  assert.equal(h.insertions[0].position, "beforebegin");
  assert.match(h.insertions[0].markup, /<h2 id="fxbaogaoTitle">F 报告<\/h2>/);
  const request = h.requests.find(({ url }) => url.pathname === "/api/fxbaogao/search");
  assert.equal(request.url.searchParams.get("q"), query);
  assert.equal(request.headers.Authorization, "Bearer pilot-token");
  assert.equal(h.element("fxbaogaoSection").hidden, false);
  assert.equal(h.element("fxbaogaoStatus").textContent, "正在搜索 F 报告…");
  assert.match(h.element("searchSourceProgressItems").innerHTML, />F 报告 搜索中</);
  assert.match(h.insertions[0].markup, /在 F 报告中继续检索/);
  request.reply({
    total: 274,
    cache_status: "stale",
    items: [
      { title: "<算力>", org: "A&B", date: "2026-12-01", url: "https://www.fxbaogao.com/detail/123" },
      { title: "行业观察", institution: "发现报告", url: "https://www.fxbaogao.com/detail/456" },
      { title: "Unexpected URL", url: "https://www.fxbaogao.com.example.org/detail/999" },
    ],
  });
  await setImmediate();
  assert.equal(h.counts.fxbaogao, 2);
  assert.equal(h.element("fxbaogaoCount").textContent, "2 条");
  assert.match(h.element("fxbaogaoResults").innerHTML, /href="https:\/\/www\.fxbaogao\.com\/detail\/123" target="_blank" rel="noopener noreferrer"/);
  assert.match(h.element("fxbaogaoResults").innerHTML, /&lt;算力&gt;/);
  assert.match(h.element("fxbaogaoResults").innerHTML, /A&amp;B · 2026-12-01/);
  assert.match(h.element("fxbaogaoResults").innerHTML, /class="related-meta">F 报告</);
  assert.doesNotMatch(h.element("fxbaogaoResults").innerHTML, /发现报告|Unexpected URL/);
  assert.match(h.element("fxbaogaoStatus").textContent, /缓存/);
  const more = new URL(h.element("fxbaogaoMore").href);
  assert.equal(more.origin + more.pathname, "https://www.fxbaogao.com/rp");
  assert.equal(more.searchParams.get("keywords"), query);
});

test("FXBaogao ignores obsolete results and distinguishes empty hits from an unavailable source", async () => {
  const h = home({ query: "old", ignoreAbort: true, session: pilotSession });
  const currentRequest = () => h.requests.filter(({ url }) => url.pathname === "/api/fxbaogao/search").at(-1);
  h.tick(480);
  await setImmediate();
  const oldRequest = currentRequest();
  h.enter("new");
  h.tick(480);
  await setImmediate();
  currentRequest().reply({ items: [] });
  await setImmediate();
  oldRequest.reply({ items: [{ title: "outdated", url: "https://www.fxbaogao.com/detail/123" }] });
  await setImmediate();
  assert.equal(h.counts.fxbaogao, 0);
  assert.match(h.element("fxbaogaoResults").innerHTML, /暂无匹配结果/);
  assert.doesNotMatch(h.element("fxbaogaoResults").innerHTML, /outdated/);
  h.enter("offline");
  h.tick(480);
  await setImmediate();
  currentRequest().reply({ cache_status: "miss", items: [] });
  await setImmediate();
  assert.equal(h.counts.fxbaogao, "error");
  assert.match(h.element("fxbaogaoStatus").textContent, /暂不可用/);
  assert.equal(h.element("fxbaogaoResults").innerHTML, "");
  h.enter("");
  assert.equal(h.element("fxbaogaoSection").hidden, true);
  assert.equal(Object.hasOwn(h.counts, "fxbaogao"), false);
  assert.equal(h.element("fxbaogaoResults").innerHTML, "");
});

test("F Reports is absent for guests, ordinary accounts and an unverified local capability", async () => {
  for (const identity of [{}, { session: otherSession }, { session: pilotSession, verified: false }]) {
    const h = home({ query: "energy", ...identity });
    h.tick(480);
    await setImmediate();
    assert.ok(h.thinktank("energy"));
    assert.equal(h.requests.some(({ url }) => url.pathname === "/api/fxbaogao/search"), false);
    assert.equal(h.insertions.length, 0);
    assert.equal(h.states.has("fxbaogao"), false);
    assert.equal(Object.hasOwn(h.counts, "fxbaogao"), false);
    assert.doesNotMatch(h.element("searchSourceProgressItems").innerHTML, /F 报告/);
  }
});

test("F Reports follows verified sign-in and clears immediately across logout or account switches", async () => {
  for (const change of [
    (h) => h.signOut(),
    (h) => h.signIn(otherSession),
    (h) => h.changeTabSession(otherSession),
  ]) {
    const h = home({ query: "energy", ignoreAbort: true });
    h.signIn(pilotSession);
    h.tick(480);
    await setImmediate();
    const request = h.requests.find(({ url }) => url.pathname === "/api/fxbaogao/search");
    assert.equal(request.headers.Authorization, "Bearer pilot-token");
    await change(h);
    assert.equal(request.signal.aborted, true);
    request.reply({ items: [{ title: "Private result", url: "https://www.fxbaogao.com/detail/123" }] });
    await setImmediate();
    assert.equal(h.element("fxbaogaoSection").hidden, true);
    assert.equal(h.element("fxbaogaoResults").innerHTML, "");
    assert.equal(h.states.has("fxbaogao"), false);
    assert.equal(Object.hasOwn(h.counts, "fxbaogao"), false);
    assert.doesNotMatch(h.element("searchSourceProgressItems").innerHTML, /F 报告/);
  }
});

test("denial from the Worker hides F Reports without a public error chip", async () => {
  for (const status of [401, 403]) {
    const h = home({ query: "energy", session: pilotSession });
    h.tick(480);
    await setImmediate();
    h.requests.find(({ url }) => url.pathname === "/api/fxbaogao/search").reply({}, status);
    await setImmediate();
    assert.equal(h.element("fxbaogaoSection").hidden, true);
    assert.equal(h.states.has("fxbaogao"), false);
    assert.equal(Object.hasOwn(h.counts, "fxbaogao"), false);
    assert.doesNotMatch(h.element("searchSourceProgressItems").innerHTML, /F 报告/);
  }
});
