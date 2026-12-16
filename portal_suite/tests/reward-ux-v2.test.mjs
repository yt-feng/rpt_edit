import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";
import { dailyCheckinClient } from "../../workers/portal-suite-worker/src/daily-checkin-client.js";

const appPath = new URL("../site_src/assets/app.js", import.meta.url);
const stylesPath = new URL("../site_src/assets/styles.css", import.meta.url);
const analyticsPath = new URL("../site_src/assets/analytics.js", import.meta.url);

function extractNamedFunction(source, name) {
  const marker = `async function ${name}`;
  const start = source.indexOf(marker);
  assert.notEqual(start, -1, `${name} is missing`);
  const signatureEnd = source.indexOf(") {", start);
  assert.notEqual(signatureEnd, -1, `${name} has no function body`);
  const bodyStart = signatureEnd + 2;
  let depth = 0;
  for (let index = bodyStart; index < source.length; index += 1) {
    if (source[index] === "{") depth += 1;
    if (source[index] !== "}") continue;
    depth -= 1;
    if (depth === 0) return source.slice(start, index + 1);
  }
  throw new Error(`${name} has no closing brace`);
}

async function accessFetchHelper(fakeFetch) {
  const source = await readFile(appPath, "utf8");
  const declaration = extractNamedFunction(source, "fetchAccessRequest");
  return Function("fetch", "window", "AbortController", `${declaration}; return fetchAccessRequest;`)(
    fakeFetch,
    { setTimeout, clearTimeout },
    AbortController
  );
}

test("shared app has a lazy capability hook and no bundled check-in controls, requests or tracking", async () => {
  const [source, styles, analytics] = await Promise.all(
    [appPath, stylesPath, analyticsPath].map((file) => readFile(file, "utf8"))
  );
  assert.match(source, /openAccount.textContent = session \? "查看账号"/);
  assert.match(source, /id="accountAiCreditsRefresh"[\s\S]*?data-research-entry="account_goal"/u);
  assert.doesNotMatch(source, /签到|可用积分|报告券|daily-goal-button|data-auth-open=.checkin|accountReward|rewardReportActions|credits_available|points_report_cost|claimReward|portal-reward-change|\/rewards|current_streak|checked_in_today/iu);
  assert.doesNotMatch(styles, /account-rewards|daily-goal|reward-journey|reward-success-pop|portal-reward-pop/u);
  assert.doesNotMatch(analytics, /reward_checkin|reward_claim/u);
});

test("report access request rejects a fetch that never resolves and exposes a retryable timeout", async () => {
  const fetchAccessRequest = await accessFetchHelper(() => new Promise(() => {}));
  await assert.rejects(
    fetchAccessRequest("/entitlement", {}, "下载权限核验超时，请重试。", 10),
    (error) => error.name === "AccessTimeoutError" && error.message === "下载权限核验超时，请重试。"
  );
});

test("report access request normalizes AbortError into the same retryable timeout message", async () => {
  const fetchAccessRequest = await accessFetchHelper(() => Promise.reject(Object.assign(new Error("aborted"), { name: "AbortError" })));
  await assert.rejects(
    fetchAccessRequest("/entitlement", {}, "下载权限核验超时，请重试。", 10),
    (error) => error.name === "AccessTimeoutError" && error.message === "下载权限核验超时，请重试。"
  );
});

const app = await readFile(appPath, "utf8");
const install = app.slice(app.indexOf("  function initDailyCheckin("), app.indexOf("  function initAccountGate("));
const auth = app.slice(app.indexOf("  function loadAuthSession("), app.indexOf("  function fReportToken("));
const script = await dailyCheckinClient({ method: "GET" }).text();
const tick = () => new Promise((resolve) => setImmediate(resolve));
const account = (daily_checkin = true, token = "token") => ({ token, user: { id: "member", features: { daily_checkin } } });

function harness(lang = "zh-Hans") {
  function node(tag) {
    const listeners = new Map();
    return {
      tag, children: [], style: {}, classList: { add() {}, remove() {} },
      setAttribute(name, value) { this[name] = value; },
      addEventListener(type, callback) { listeners.set(type, callback); },
      dispatchEvent(event) { return listeners.get(event.type)?.(event); },
      click() { return this.dispatchEvent({ type: "click" }); },
      append(child) { child.isConnected = true; child.parent = this; this.children.push(child); },
      insertBefore(child) { this.append(child); },
      remove() { this.isConnected = false; this.parent.children = this.parent.children.filter((entry) => entry !== this); },
      replaceChildren() { this.children = []; },
    };
  }
  const window = node(), actions = node(), requests = [], intervals = new Set();
  let summary = null, stored = JSON.stringify(account()), observe, deadline;
  const find = (host, id) => !host ? null : host.id === id ? host :
    host.children.map((item) => find(item, id)).find(Boolean);
  const document = {
    ...node(), head: node(), body: node(), documentElement: { lang }, createElement: node,
    querySelector: () => actions,
    getElementById: (id) => id === "accountSummary" ? summary : find(summary, id),
  };
  const context = vm.createContext({
    window, document, AUTH_SESSION_KEY: "session", AbortController,
    CustomEvent: class { constructor(type) { this.type = type; } },
    MutationObserver: class { constructor(fn) { observe = fn; } observe() {} disconnect() {} },
    localStorage: { getItem: () => stored, setItem: (_, value) => { stored = value; }, removeItem: () => { stored = null; } },
    setTimeout(fn, ms) { assert.equal(ms, 18000); deadline = fn; return fn; },
    clearTimeout() { deadline = null; },
    setInterval(fn) { intervals.add(fn); return fn; }, clearInterval(fn) { intervals.delete(fn); },
    showAccountModal() { summary = node(); },
    fetch(url, options) { return new Promise(resolve => requests.push({ url, options, resolve })); },
  });
  vm.runInContext(auth + install + '\ninitDailyCheckin("/api");', context);
  const scripts = () => document.head.children.filter(row => row.tag === "script");
  return {
    actions, requests, intervals, scripts, verify: context.saveAuthSession, logout: context.clearAuthSession,
    get: document.getElementById, expire: () => deadline(),
    load() { vm.runInContext(script, context); scripts().at(-1).onload(); },
    storage(session) { stored = JSON.stringify(session); window.dispatchEvent({ type: "storage", key: "session" }); },
    show(hidden) { summary.hidden = hidden; observe(); },
    async reply(index, data, status = 200) {
      requests[index].resolve(Response.json(data, { status }));
      await tick();
    },
  };
}

test("client is executable and never redeems reports or posts analytics", async () => {
  const response = dailyCheckinClient({ method: "HEAD" });
  assert.match(response.headers.get("content-type"), /javascript/u);
  assert.match(response.headers.get("cache-control"), /no-store/u);
  assert.equal(await response.text(), "");
  new vm.Script(script);
  assert.doesNotMatch(script, /rewards\/claim|reward_checkin|reward_claim|trackEvent/u);
  assert.match(app, /initJourneyEntrypoints\(workerUrl\);\s+initDailyCheckin\(workerUrl\);/u);
});

test("stale or unverified local capability and non-boolean opt-ins load no script or account data", () => {
  const h = harness();
  h.storage(account());
  for (const setting of [false, null, 1, "true"]) {
    h.verify(account(setting));
    h.storage(account());
  }
  h.verify({ token: "token", user: { id: "member" } });
  assert.equal(h.scripts().length, 0);
  assert.equal(h.actions.children.length, 0);
  assert.equal(h.requests.length, 0);
  h.verify(account());
  h.verify(account());
  assert.deepEqual(h.scripts().map(row => row.src), ["/api/daily-checkin.js"]);
  h.storage(account(true, "unverified"));
  h.load();
  assert.equal(h.actions.children.length, 0);
  h.verify(account());
  assert.equal(h.actions.children.length, 1);
  h.verify(account(false));
  assert.equal(h.actions.children.length, 0);
  assert.equal(h.requests.length, 0);
});

test("verified entry opens a localized account panel and allows exactly one POST per check-in", async () => {
  for (const [lang, title] of [["zh-Hans", "每日签到"], ["zh-Hant", "每日簽到"], ["en", "Daily check-in"], ["ja", "毎日チェックイン"], ["ko", "매일 출석 체크"], ["ar", "تسجيل الحضور اليومي"]]) {
    const h = harness(lang);
    h.verify(account());
    h.load();
    assert.equal(h.actions.children[0].textContent, title);
    assert.equal(h.requests.length, 0);
    h.actions.children[0].click();
    const button = h.get("accountRewardCheckin");
    button.click();
    assert.equal(h.requests.length, 1);
    await h.reply(0, { checked_in_today: false, points: 60, current_streak: 6 });
    assert.equal(button.disabled, false);
    button.click();
    button.click();
    assert.equal(h.intervals.size, 1);
    assert.deepEqual(h.requests.map(({ url, options }) => [url, options.method, options.headers.Authorization]), [
      ["/api/rewards", "GET", "Bearer token"], ["/api/rewards", "POST", "Bearer token"],
    ]);
    await h.reply(1, { checked_in_today: true, points: 70, current_streak: 7 });
    assert.equal(h.get("accountRewardPoints").textContent, "70");
    assert.equal(h.get("accountRewardStreak").textContent, "7");
    assert.equal(h.get("accountRewardJourney").children.filter(day => day.className === "is-complete").length, 7);
    assert.equal(button.disabled, true);
    assert.equal(h.intervals.size, 0);
    button.click();
    assert.equal(h.requests.length, 2);
    h.logout();
    assert.equal(h.actions.children.length, 0);
    assert.equal(h.get("accountRewards"), undefined);
  }
});

test("timeout offers a retry and server retirement immediately removes existing controls", async () => {
  const h = harness("en");
  h.verify(account());
  h.load();
  h.actions.children[0].click();
  h.expire();
  await tick();
  assert.ok(h.requests[0].options.signal.aborted);
  assert.match(h.get("accountRewardStatus").textContent, /timed out/u);
  h.get("accountRewardCheckin").click();
  assert.equal(h.requests[1].options.method, "GET");
  await h.reply(1, {}, 410);
  assert.equal(h.actions.children.length, 0);
  assert.equal(h.get("accountRewards"), undefined);
});

test("hiding the form or switching sessions aborts in-flight work and prevents stale writes", async () => {
  const h = harness();
  h.verify(account());
  h.load();
  h.actions.children[0].click();
  h.show(true);
  assert.ok(h.requests[0].options.signal.aborted);
  h.show(false);
  await h.reply(1, { checked_in_today: false, current_streak: 2, points: 20 });
  await h.reply(0, { checked_in_today: true, current_streak: 9, points: 90 });
  assert.equal(h.get("accountRewardPoints").textContent, "20");
  const button = h.get("accountRewardCheckin");
  button.click();
  h.storage(account(true, "unverified"));
  assert.ok(h.requests[2].options.signal.aborted);
  assert.equal(h.intervals.size, 0);
  assert.equal(h.actions.children.length, 0);
  button.click();
  await h.reply(2, { checked_in_today: true, current_streak: 3, points: 30 });
  assert.equal(h.get("accountRewards"), undefined);
  assert.equal(h.requests.length, 3);
});
