import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const app = await readFile(new URL("../site_src/assets/app.js", import.meta.url), "utf8");
const research = await readFile(new URL("../site_src/research.html", import.meta.url), "utf8");
const home = await readFile(new URL("../site_src/index.html", import.meta.url), "utf8");

function functionSource(name) {
  const asyncStart = app.indexOf(`  async function ${name}(`);
  const start = asyncStart >= 0 ? asyncStart : app.indexOf(`  function ${name}(`);
  const next = app.indexOf("\n  }", start);
  assert.ok(start >= 0 && next > start);
  return app.slice(start, next + 4);
}

test("research and article startup initialize account controls without catalog requests or duplicate article views", async () => {
  for (const page of ["research", "blog-article", "course-full"]) {
    const calls = [];
    const context = vm.createContext({
      page, managedHome: null,
      initAccountGate: (url) => calls.push(["account", url]),
      initNewsfeedNav: () => calls.push(["navigation"]),
      trackEvent: (_url, type, data) => calls.push([type, data.page]),
      initIndex: () => { throw new Error("unexpected catalog initialization"); },
      fetch: () => { throw new Error("unexpected catalog request"); },
    });
    const bootSource = app.slice(app.indexOf("  const boot ="), app.indexOf("  boot().catch"));
    vm.runInContext(`${functionSource("initResearch")}\n${functionSource("initContentAccount")}\n${bootSource}\nthis.bootPromise = boot();`, context);
    await context.bootPromise;
    assert.deepEqual(calls.filter(([kind]) => kind === "account"), [["account", "/api"]]);
    assert.deepEqual(calls.filter(([kind]) => kind === "page_view"), page === "research" ? [["page_view", "research"]] : []);
  }
});

function eventElement(attributes = {}) {
  const listeners = new Map();
  return {
    hidden: false, value: "", validity: { valid: true }, style: {}, dataset: {},
    addEventListener(type, listener) {
      const callbacks = listeners.get(type) || [];
      callbacks.push(listener);
      listeners.set(type, callbacks);
    },
    emit(type, event = {}) { return Promise.all((listeners.get(type) || []).map((callback) => callback(event))); },
    hasAttribute(name) { return Object.hasOwn(attributes, name); },
    getAttribute(name) { return attributes[name] ?? null; },
    setAttribute(name, value) { attributes[name] = value; },
    removeAttribute(name) { delete attributes[name]; },
    insertBefore() {}, remove() {}, focus() {},
    querySelectorAll() { return []; },
    classList: { add() {}, remove() {}, toggle() {} },
  };
}

test("the top bar only adds registration and never adds a check-in entry after login", () => {
  const document = eventElement();
  const entries = [];
  let session = null;
  document.createElement = () => eventElement();
  document.querySelector = () => ({ querySelector: () => null, append: (button) => entries.push(button) });
  document.querySelectorAll = (selector) => entries.filter((button) => button.hasAttribute(selector.slice(1, -1)));
  const init = vm.runInNewContext(`(${functionSource("initJourneyEntrypoints")})`, {
    document, page: "index", loadAuthSession: () => session,
  });
  init("/api");
  assert.deepEqual(entries.map((button) => button.getAttribute("data-auth-open")), ["register"]);
  assert.equal(entries[0].hidden, false);
  session = { token: "member" };
  document.emit("portal-auth-change");
  assert.equal(entries[0].hidden, true);
  assert.equal(entries.length, 1);
});

test("article research navigation inserted at DOMContentLoaded receives one visible entry impression", () => {
  const document = eventElement();
  const signup = eventElement({ "data-auth-open": "register", "data-auth-placement": "navigation", "data-guest-only": "" });
  const account = eventElement({ "data-auth-open": "login", "data-auth-placement": "navigation", "data-member-only": "" });
  const entries = [signup, account];
  document.querySelector = () => ({ querySelector: () => signup });
  document.querySelectorAll = (selector) => entries.filter((element) => (
    selector === "[data-guest-only]" ? element.hasAttribute("data-guest-only") :
    selector === "[data-member-only]" ? element.hasAttribute("data-member-only") : true
  ));
  const observed = new Set();
  const events = [];
  let onIntersection;
  const init = vm.runInNewContext(`(${functionSource("initJourneyEntrypoints")})`, {
    document, page: "blog-article", loadAuthSession: () => null,
    trackEvent: (_url, type, payload) => events.push({ type, ...payload }),
    IntersectionObserver: class {
      constructor(callback) { onIntersection = callback; }
      observe(element) { observed.add(element); }
    },
  });
  init("/api");
  const navigation = eventElement({ "data-research-entry": "navigation" });
  entries.push(navigation);
  assert.equal(observed.has(navigation), false);
  document.emit("DOMContentLoaded");
  assert.equal(observed.has(navigation), true);
  assert.equal(account.hidden, true);
  onIntersection([{ target: navigation, isIntersecting: true, intersectionRatio: 0.2 }]);
  assert.equal(events.length, 0, "rendering or partial visibility must not count as exposure");
  onIntersection([{ target: navigation, isIntersecting: true, intersectionRatio: 0.7 }]);
  document.emit("portal-auth-change");
  onIntersection([{ target: navigation, isIntersecting: true, intersectionRatio: 1 }]);
  assert.deepEqual(events.map(({ type, action, placement }) => ({ type, action, placement })), [
    { type: "report_chat_interaction", action: "entry_impression", placement: "navigation" },
  ]);
});

test("switching from login to registration records each form start once per modal", async () => {
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, eventElement());
    return elements.get(id);
  };
  const events = [];
  const showAccount = vm.runInNewContext(`(${functionSource("showAccountModal")})`, {
    page: "research",
    document: { body: { insertAdjacentHTML() {} }, getElementById: get, addEventListener() {} },
    window: { alert() {}, clearInterval, setInterval },
    trackEvent: (_url, _type, payload) => events.push({ ...payload }),
    accountModalMarkup: () => "", loadAuthSession: () => null,
    membershipRequestDraftState: () => ({ items: new Map() }), membershipRequestKind: () => "membership",
    initLazyAccountServices: () => ({ close() {}, refresh() {} }),
    loadAccountCaptcha: () => Promise.resolve("captcha"),
    registrationNoticeText: () => "账号提示", localizedContactText: (value) => String(value || ""),
  });
  await showAccount("/api", { mode: "login", placement: "research_limit" });
  get("accountAuthForm").emit("input");
  get("accountAuthForm").emit("input");
  get("accountModeToggle").emit("click");
  get("accountAuthForm").emit("input");
  get("accountAuthForm").emit("input");
  get("accountModeToggle").emit("click");
  get("accountAuthForm").emit("input");
  assert.deepEqual(events.filter(({ action }) => action === "form_start"), [
    { action: "form_start", placement: "research_limit", status: "login" },
    { action: "form_start", placement: "research_limit", status: "register" },
  ]);
  get("accountClose").emit("click");
  assert.deepEqual(events.filter(({ action }) => action === "form_abandon"), [
    { action: "form_abandon", placement: "research_limit", status: "login" },
  ]);
});

test("captcha HTML errors show a readable retry message and a successful retry clears it", async () => {
  const image = eventElement({ src: "expired-captcha" });
  const refresh = eventElement();
  const status = eventElement();
  const warnings = [];
  let attempts = 0;
  const loadCaptcha = vm.runInNewContext(`(${functionSource("loadAccountCaptcha")})`, {
    document: { getElementById: (id) => id === "accountCaptchaImage" ? image : refresh },
    console: { warn: (...args) => warnings.push(args) },
    fetch: async () => {
      attempts += 1;
      assert.equal(refresh.disabled, true);
      return attempts === 1
        ? { ok: false, json: async () => { throw new SyntaxError("Unexpected token '<', not valid JSON"); } }
        : { ok: true, json: async () => ({ image: "data:image/svg+xml,test", token: "fresh-token" }) };
    },
  });
  assert.equal(await loadCaptcha("/api", status), "");
  assert.equal(status.textContent, "验证码暂时无法加载，请重试。");
  assert.equal(status.className, "status-line error");
  assert.equal(image.getAttribute("src"), null);
  assert.equal(refresh.disabled, false);
  assert.equal(warnings.length, 1);
  assert.match(warnings[0][1].message, /Unexpected token/u);
  assert.equal(await loadCaptcha("/api", status), "fresh-token");
  assert.equal(image.src, "data:image/svg+xml,test");
  assert.equal(status.textContent, "");
  assert.equal(status.className, "status-line");
  assert.equal(refresh.disabled, false);
});

test("invalid registration names preserve the solved captcha and valid names use the server normalization", async () => {
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, eventElement());
    return elements.get(id);
  };
  const requests = [];
  const events = [];
  let captchaLoads = 0;
  const showAccount = vm.runInNewContext(`(${functionSource("showAccountModal")})`, {
    page: "research",
    document: { body: { insertAdjacentHTML() {} }, getElementById: get, addEventListener() {} },
    window: { alert() {}, clearInterval, setInterval },
    trackEvent: (_url, _type, payload) => events.push({ ...payload }),
    accountModalMarkup: () => "", loadAuthSession: () => null,
    membershipRequestDraftState: () => ({ items: new Map() }), membershipRequestKind: () => "membership",
    initLazyAccountServices: () => ({ close() {}, refresh() {} }),
    loadAccountCaptcha: async () => { captchaLoads += 1; return "captcha"; },
    registrationNoticeText: () => "账号提示", localizedContactText: (value) => String(value || ""),
    fetch: async (_url, options) => {
      requests.push(JSON.parse(options.body));
      return { ok: false, json: async () => ({ detail: "测试：账号服务返回错误" }) };
    },
  });
  await showAccount("/api", { mode: "register", placement: "navigation" });
  get("accountUsername").value = "中文名字";
  await get("accountUsername").emit("input");
  assert.equal(get("accountUsername").getAttribute("aria-invalid"), "true");
  assert.match(get("accountUsernameHint").textContent, /拼音/u);
  assert.equal(requests.length, 0, "typing guidance must not send a request");
  get("accountEmail").value = "example@example.com";
  get("accountPassword").value = "sample-password";
  get("accountCaptchaAnswer").value = "solved";
  const initialCaptchaLoads = captchaLoads;
  await get("accountAuthForm").emit("submit", { preventDefault() {} });
  assert.equal(requests.length, 0, "format errors must be found before the authenticated request");
  assert.equal(captchaLoads, initialCaptchaLoads, "local validation must not invalidate the captcha");
  assert.equal(get("accountCaptchaAnswer").value, "solved");
  assert.equal(events.filter(({ action, status }) => action === "register" && status === "error").length, 1);
  get("accountUsername").value = " @Yourname_01 ";
  await get("accountUsername").emit("blur");
  assert.equal(get("accountUsername").value, "yourname_01");
  assert.equal(get("accountUsername").getAttribute("aria-invalid"), "false");
  await get("accountAuthForm").emit("submit", { preventDefault() {} });
  assert.equal(requests.length, 1);
  assert.equal(requests[0].username, "yourname_01");
  assert.equal(requests[0].captcha_answer, "solved");
  assert.equal(captchaLoads, initialCaptchaLoads + 1, "a sent request still refreshes a consumed captcha");
});

test("report-password mismatch gives recovery guidance without mislabelling every 401", () => {
  const message = vm.runInNewContext(`(${functionSource("downloadErrorMessage")})`, { localizedContactText: (value) => value });
  assert.match(message(401, "Password is incorrect.", {}), /重新打开收到的完整链接/u);
  assert.equal(message(401, "Session expired", {}), "Session expired");
  assert.equal(message(503, "temporarily unavailable", {}), "temporarily unavailable");
});

test("catalog navigation is preserved and only the guest homepage contains its native research composer", () => {
  assert.match(home, /href="\/" aria-current="page">报告检索<\/a>/u);
  assert.match(home, /href="research\.html" data-research-entry="navigation">AI 研究<\/a>/u);
  assert.match(home, /id="searchInput"/u);
  const guestBlock = home.match(/<!-- guest-research-home:start -->([\s\S]*?)<!-- guest-research-home:end -->/u)?.[1];
  assert.ok(guestBlock);
  assert.match(guestBlock, /<form[^>]+id="homeChatForm"[^>]+action="\/research\.html"[^>]+method="get"/u);
  assert.match(guestBlock, /<textarea name="q" id="homeChatInput" required minlength="2" maxlength="600"/u);
  assert.match(guestBlock, /<details[^>]+id="guestHomeDrawer">[\s\S]+href="\/\?view=catalog"[\s\S]+data-membership-request-open="membership"/u);
  assert.doesNotMatch(home.replace(guestBlock, ""), /id="homeChatForm"|id="homeReportChat"/u);
  assert.doesNotMatch(home, /<script[^>]+src="[^"]*report-(?:chat|research-export)\.js/u);
  assert.match(research, /data-page="research"/u);
  assert.match(research, /<label[^>]+for="homeChatInput"/u);
  assert.match(research, /id="homeChatInput"[^>]+maxlength="600"/u);
  assert.match(research, /data-research-prompt=/u);
  assert.doesNotMatch(research, /id="results"|catalog\.json/u);
});

test("research pages and account prompts distinguish free signup from active sitewide report access", async () => {
  for (const page of [home, research]) {
    assert.match(page, /data-research-access-note>[^<]*有效全站报告权限/u);
    assert.doesNotMatch(page, /可以先试用|使用账号研究额度/u);
  }
  const guest = await readFile(new URL("../site_src/assets/guest-research-home.js", import.meta.url), "utf8");
  const labels = vm.runInNewContext(guest.replace("export function startGuestResearch", "function startGuestResearch")
    + "\nguestAccountLabels");
  const notice = vm.runInNewContext(`(${functionSource("registrationNoticeText")})`);
  for (const mode of ["login", "register"]) {
    assert.match(notice(mode), /有效全站报告权限/u);
    assert.match(labels.get(notice(mode)), /active sitewide report access/u);
  }
  const success = vm.runInNewContext(`(${functionSource("registrationCompleteText")})()`);
  assert.match(success, /申请加入会员/u);
  assert.match(labels.get(success), /apply for membership/u);
});
