import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const script = await readFile(new URL("../site_src/assets/home-mode.js", import.meta.url), "utf8");
const app = await readFile(new URL("../site_src/assets/app.js", import.meta.url), "utf8");
const home = await readFile(new URL("../site_src/index.html", import.meta.url), "utf8");
const researchTitle = home.match(/<title>([^<]+)<\/title>/)[1];
const catalogTitle = "KC桌面 | 中文金融研报检索与报告索引";
const SESSION = "portal_auth_session", CACHE = "portal_home_access_v1";
const member = { user: { id: "member-12" }, token: "member-session" };
const free = { user: { id: "reader-29" }, token: "free-session" };
const now = Date.parse("2026-12-10T02:00:00Z");
const future = new Date(now + 6 * 60 * 60 * 1000).toISOString();
const flush = () => new Promise(resolve => setImmediate(resolve));
const access = (mode = "all", end = future) => ({ active: true, access_mode: mode, lifetime: end === null, current_period_end: end });
const denied = { active: false, access_mode: "none", lifetime: false };

function browser({ pathname = "/", account, receipt, title = researchTitle, memberTitle } = {}) {
  const storage = new Map(), pending = [], timers = new Map();
  const win = new EventTarget(), doc = new EventTarget();
  let clock = now, serial = 0, reloads = 0;
  if (account) storage.set(SESSION, JSON.stringify(account));
  if (receipt) storage.set(CACHE, JSON.stringify(receipt));
  doc.documentElement = { dataset: {} };
  doc.title = title;
  doc.currentScript = { dataset: { catalogTitle: memberTitle } };
  Object.assign(win, { location: { href: new URL(pathname, "https://portal.example.invalid/").href, reload() { reloads++; } },
    setTimeout(fn, delay) { timers.set(++serial, { at: clock + delay, fn }); return serial; }, clearTimeout(id) { timers.delete(id); } });
  vm.runInNewContext(script, {
    window: win, document: doc, URL, AbortController,
    Date: class extends Date { static now() { return clock; } },
    localStorage: { getItem: k => storage.get(k) || null, setItem: (k, v) => storage.set(k, v) },
    fetch(url, options) { return new Promise((resolve, reject) => {
      options.signal.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")), { once: true });
      pending.push({ url, options, resolve, reject });
    }); },
  });
  return { win, doc, storage, pending, mode: () => doc.documentElement.dataset.homeMode, reloads: () => reloads,
    start: () => win.PortalHomeMode?.start(), async reply(data, index = 0, status = 200) {
      pending[index].resolve(Response.json(data, { status })); await flush();
    }, advance(ms) {
      clock += ms;
      for (const [id, t] of [...timers]) if (t.at <= clock) { timers.delete(id); t.fn(); }
    }, account(value, event = "portal-auth-change") {
      if (value) storage.set(SESSION, JSON.stringify(value)); else storage.delete(SESSION);
      if (event === "storage") win.dispatchEvent(Object.assign(new Event("storage"), { key: SESSION }));
      else doc.dispatchEvent(new Event(event));
    } };
}

test("anonymous root is immediately research, search and membership URLs retain their original boot", async () => {
  const b = browser({ pathname: "/?utm_source=example" });
  assert.equal(b.mode(), "research"); assert.equal(await b.start(), "research"); assert.equal(b.pending.length, 0);
  assert.match(researchTitle, /AI 研究/); assert.equal(b.doc.title, researchTitle);
  for (const pathname of ["/?q=AI", "/?request=membership", "/?view=catalog", "/#admin-user-search=alice", "/index.html#hotReportsSection"]) {
    const page = browser({ pathname }); assert.equal(page.mode(), "catalog"); assert.equal(page.win.PortalHomeMode, undefined);
    assert.equal(page.doc.title, catalogTitle);
  }
  for (const pathname of ["/report.html?id=123", "/reports/123.html", "/doc.html", "/research.html", "/ko/", "/zh-Hant/", "/zh-Hant/index.html", "/zh-Hant/?q=AI"]) {
    const page = browser({ pathname }); assert.equal(page.mode(), undefined); assert.equal(page.pending.length, 0);
  }
  assert.match(app, /if \(mode === "catalog"\) return initIndex\(\)/);
  assert.match(app, /await initResearch\(\);[\s\S]{0,450}guest\.startGuestResearch\(\)/);
});

test("English guests see AI and paid accounts retain their original commentary collection", async () => {
  const title = "AI Research", memberTitle = "English commentary | KC Commentary";
  const opts = { pathname: "/en/", title, memberTitle };
  const anon = browser(opts);
  assert.equal(await anon.start(), "research"); assert.equal(anon.doc.title, title);
  for (const query of ["?view=commentary", "?q=AI", "?type=blog"]) {
    const explicit = browser({ ...opts, pathname: "/en/" + query });
    assert.equal(explicit.mode(), "catalog"); assert.equal(explicit.doc.title, memberTitle);
  }
  const paid = browser({ ...opts, account: member }); const first = paid.start();
  await paid.reply({ user: member.user, effective_access: access(), effective_access_kind: "entitlement" });
  assert.equal(await first, "catalog"); assert.equal(paid.doc.title, memberTitle);
  assert.equal(paid.storage.get(SESSION), JSON.stringify(member));
});

test("existing annual, admin, filtered, trial and revoked rights follow the Worker's effective grant", async () => {
  const cases = [
    [access(), "entitlement", true, "catalog"], [access("all", null), "role", true, "catalog"],
    [access("filters"), "admin", false, "catalog"], [access(), "trial", true, "research"],
    [denied, "admin", false, "research"], [access("all", new Date(now - 1).toISOString()), "admin", true, "research"],
  ];
  for (const [effective, kind, download, view] of cases) {
    const b = browser({ account: member });
    assert.equal(b.mode(), "pending");
    const selected = b.start();
    assert.equal(b.pending[0].url, "/api/entitlement");
    assert.equal(b.pending[0].options.headers.Authorization, "Bearer member-session");
    // A superseded annual entitlement or report-specific can_download flag is
    // independent of today's effective membership (notably filtered grants).
    await b.reply({ user: member.user, entitlement: { active: true, plan: "annual" }, effective_access_kind: kind,
      effective_access: effective, can_download: download });
    assert.equal(await selected, view); assert.equal(b.mode(), view); assert.equal(b.reloads(), 0);
    assert.equal(b.doc.title, view === "catalog" ? catalogTitle : researchTitle);
    assert.equal(b.storage.get(SESSION), JSON.stringify(member));
  }
});

test("failures preserve a verified member; a different user cannot inherit its cache", async () => {
  const receipt = { owner: member.user.id, mode: "catalog", end: null, verified: now - 1000 };
  const b = browser({ receipt, account: member });
  assert.equal(b.mode(), "pending"); const first = b.start();
  await b.reply({}, 0, 503); assert.equal(await first, "catalog");
  assert.equal(b.storage.get(SESSION), JSON.stringify(member));
  b.advance(15_000);
  await b.reply({ user: member.user, effective_access: { active: false, source: "error" }, effective_access_kind: "error" }, 1);
  assert.equal(b.mode(), "catalog");
  const other = browser({ receipt, account: free });
  assert.equal(other.mode(), "pending"); await other.reply({}, 0, 503); assert.equal(other.mode(), "catalog");
  // No decision about the second owner was cached based on the first owner.
  assert.deepEqual(JSON.parse(other.storage.get(CACHE)), receipt);
  const invalid = browser({ receipt, account: member });
  const initial = invalid.start(); await invalid.reply({}, 0, 401);
  assert.equal(await initial, "research"); assert.equal(invalid.reloads(), 0);
});

test("grant expiry, same-session upgrade and cross-tab account changes recheck without logging anyone out", async () => {
  const b = browser({ account: free }); const boot = b.start();
  await b.reply({ user: free.user, effective_access: denied }); assert.equal(await boot, "research");
  b.advance(60_000);
  await b.reply({ user: free.user, effective_access: access("filters"), effective_access_kind: "admin" }, 1);
  assert.equal(b.mode(), "catalog"); assert.equal(b.reloads(), 1);
  assert.equal(b.doc.title, catalogTitle);
  const end = now + 3200;
  const paid = browser({ account: member });
  await paid.reply({ user: member.user, effective_access: access("all", new Date(end).toISOString()), effective_access_kind: "entitlement" });
  assert.equal(await paid.start(), "catalog"); paid.advance(3201); assert.equal(paid.mode(), "pending");
  await paid.reply({ user: member.user, effective_access: denied }, 1);
  assert.equal(paid.mode(), "research"); assert.equal(paid.storage.get(SESSION), JSON.stringify(member));
  assert.equal(paid.doc.title, researchTitle);
  const race = browser({ account: member }); const chosen = race.start();
  race.account(free, "storage"); await race.reply({ user: free.user, effective_access: denied }, 1);
  await race.reply({ user: member.user, effective_access: access() }, 0);
  assert.equal(await chosen, "research"); assert.equal(race.storage.get(SESSION), JSON.stringify(free));
  assert.equal(JSON.parse(race.storage.get(CACHE)).owner, free.user.id);
});


test("free registration, check-in, a single purchase, and a three-day trial never select member home", async () => {
  const trial = { ...access(), duration_value: "trial_3d", source_plan_code: "NOVA-3D" };
  for (const payload of [
    { effective_access: denied, entitlement: { active: false, plan: "free" } },
    { effective_access: denied, can_download: true, purchase: { status: "active" } },
    { effective_access: denied, reward_access_matched: true, reward_grant: { status: "active" } },
    { effective_access: trial, effective_access_kind: "trial", trial_access_matched: true },
    { effective_access: trial, effective_access_components: [{ kind: "admin", access: trial }] },
  ]) {
    const b = browser({ account: free }); const first = b.start();
    await b.reply({ user: free.user, ...payload }); assert.equal(await first, "research");
  }
  const b = browser({ account: member });
  const paidEnd = new Date(now + 6 * 60_000).toISOString();
  const first = b.start();
  await b.reply({ user: member.user, effective_access: trial, effective_access_kind: "trial", effective_access_components: [
    { kind: "trial", access: trial }, { kind: "admin", access: access("filters", paidEnd) },
  ] });
  assert.equal(await first, "catalog"); assert.equal(JSON.parse(b.storage.get(CACHE)).end, Date.parse(paidEnd));
});

test("a recent downgrade or upgrade in another browser cannot flash the last verified homepage", async () => {
  for (const [previous, current, effective, kind] of [["catalog", "research", denied, "admin"], ["research", "catalog", access(), "admin"]]) {
    const b = browser({ receipt: { owner: member.user.id, verified: now - 1, end: null, mode: previous }, account: member });
    assert.equal(b.mode(), "pending"); const first = b.start();
    await b.reply({ user: member.user, effective_access: effective, effective_access_kind: kind });
    assert.equal(await first, current); assert.equal(b.reloads(), 0);
  }
  const anon = browser(); await anon.start(); anon.advance(3600_000); anon.win.dispatchEvent(new Event("focus"));
  assert.equal(anon.pending.length, 0);
});

test("app.js boots only the chosen root workspace and keeps the native form if its lazy module fails", async () => {
  const start = app.indexOf("  async function initManagedHome()");
  const end = app.indexOf("\n  const boot =", start);
  assert.ok(start > 0 && end > start);
  const dispatch = app.slice(start, end);
  const moduleUrl = '"/assets/guest-research-home.js?v=home-v1"';
  assert.ok(dispatch.includes(`import(${moduleUrl})`), "full builds and UI hotfixes fingerprint this URL using the child module contents");
  const load = new Function("managedHome", "initIndex", "initResearch", "initEnglishCommentaryAccount", "page", "asset",
    `return (${dispatch.replace(moduleUrl, "asset")})();`);
  const guestModule = "data:text/javascript,export let starts=0;export function startGuestResearch(){starts++}";
  const guest = await import(guestModule);
  const calls = [];
  const boot = (mode, asset = guestModule, page = "index") => load({ start: async () => mode },
    async () => calls.push("catalog"), async () => calls.push("research"), async () => calls.push("english-account"), page, asset);
  await boot("catalog"); assert.deepEqual(calls.splice(0), ["catalog"]); assert.equal(guest.starts, 0);
  await boot("research"); assert.deepEqual(calls.splice(0), ["research"]); assert.equal(guest.starts, 1);
  await boot("research", "data:text/javascript,throw new Error('asset unavailable')");
  assert.deepEqual(calls.splice(0), ["research"]); assert.equal(guest.starts, 1);
  await boot("catalog", guestModule, "english-commentary");
  assert.deepEqual(calls.splice(0), ["english-account"]); assert.equal(guest.starts, 1);
  await boot("research", guestModule, "english-commentary");
  assert.deepEqual(calls, ["english-account"]); assert.equal(guest.starts, 2);
});


test("a first-time timeout restores the old homepage without granting rights; retry distinguishes free and paid sessions", async () => {
  for (const [account, grant, expected] of [[member, access(), "catalog"], [free, denied, "research"]]) {
    const b = browser({ account });
    const boot = b.start(); assert.equal(b.mode(), "pending");
    b.advance(5000); await flush();
    assert.equal(await boot, "catalog"); assert.equal(b.mode(), "catalog");
    assert.equal(b.storage.has(CACHE), false); assert.equal(b.storage.get(SESSION), JSON.stringify(account));
    b.advance(15_000); assert.equal(b.pending.length, 2);
    await b.reply({ user: account.user, effective_access: grant, effective_access_kind: "admin" }, 1);
    assert.equal(b.mode(), expected); assert.equal(b.reloads(), expected === "catalog" ? 0 : 1);
    assert.equal(JSON.parse(b.storage.get(CACHE)).mode, expected);
  }
  const css = await readFile(new URL("../site_src/assets/guest-research-home.css", import.meta.url), "utf8");
  assert.match(css, /#guestResearchHome, #guestHomePending\s*\{\s*display:\s*none/);
  assert.match(css, /html:is\(\[data-home-mode="research"\], \[data-home-mode="pending"\]\) body\[data-page="index"\] > :is\(\.topbar, main\.shell, \.legal-footer, \.site-runtime-banner\) \{ display: none; \}/);
  assert.doesNotMatch(css, /\[data-home-mode="catalog"\][^{}]*\{[^}]*display:\s*none/u);
});

test("failed checks keep verified free and already expired accounts on research; explicit session denial wins", async () => {
  for (const cached of [{ mode: "research", end: null }, { mode: "catalog", end: now - 1 }]) {
    const b = browser({ account: member, receipt: { ...cached, owner: member.user.id, verified: now - 86400_000 } });
    const boot = b.start(); await b.reply({}, 0, 503);
    assert.equal(await boot, "research");
  }
  for (const status of [401, 403]) {
    const b = browser({ account: member }); const boot = b.start();
    await b.reply({}, 0, status); assert.equal(await boot, "research");
  }
});

test("one logical root visit retains the home counter across mode reloads and preserves ordinary refresh counting", () => {
  const ledger = new Map();
  const events = [];
  const trackFn = app.slice(app.indexOf("  function trackHomePageView("), app.indexOf("  async function initIndex()"));
  function visit(mode, navigation, initialOwner = "") {
    let owner = initialOwner;
    const win = new EventTarget();
    Object.assign(win, { PortalHomeMode: {}, sessionStorage: {
      getItem: key => ledger.get(key), removeItem: key => ledger.delete(key), setItem: (key, value) => ledger.set(key, value),
    }, performance: { getEntriesByType: () => [{ type: navigation }] } });
    const document = { documentElement: { dataset: { homeMode: mode } } };
    const run = new Function("window", "document", "trackEvent", "loadAuthSession", `${trackFn}; return trackHomePageView;`);
    run(win, document, (_url, type, payload) => events.push([type, payload]), () => owner ? { user: { id: owner } } : null)(mode);
    return (nextMode, nextOwner) => {
      document.documentElement.dataset.homeMode = nextMode;
      owner = nextOwner;
      win.dispatchEvent(new Event("pagehide"));
    };
  }
  const guest = visit("research", "navigate");
  assert.deepEqual(events, [["page_view", { page: "home", placement: "home_research" }]]);
  guest("catalog", "account-one");
  const member = visit("catalog", "reload", "account-one");
  assert.equal(events.length, 1);
  member("catalog", "account-two");
  const switched = visit("catalog", "reload", "account-two");
  assert.equal(events.length, 1, "same-surface account switch inside the same visit");
  switched("research", "");
  const signedOut = visit("research", "reload");
  assert.equal(events.length, 1);
  signedOut("research", ""); visit("research", "reload");
  assert.equal(events.length, 2, "a real visitor refresh is a new page view as before");
  visit("catalog", "navigate", "account-three");
  assert.deepEqual(events.at(-1), ["page_view", { page: "home", placement: "home_hero" }]);
  assert.equal(events.length, 3);
  const initIndexStart = app.indexOf("  async function initIndex()");
  assert.match(app.slice(initIndexStart, initIndexStart + 130), /trackHomePageView\("catalog"\)/);
  assert.match(app, /if \(page === "index"\) trackHomePageView\("research"\);\s*else trackEvent\(workerUrl, "page_view", \{ page: "research" \}\);/);
});
