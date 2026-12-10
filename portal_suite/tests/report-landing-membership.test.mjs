import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import { reportLandingMembership } from "../../workers/portal-suite-worker/src/report-landing-membership.js";

const id = "03560fbc5dc0295961ae652b";
const title = "UBS-Alibaba Group (BABA) 2QFY27 beat";
const flush = () => new Promise(resolve => setImmediate(resolve));

class Node {
  constructor(tag) {
    this.tag = tag;
    this.textContent = "";
    this.children = [];
    this.handlers = {};
    this.style = {};
    this.value = "";
  }
  append(...nodes) { nodes.forEach(node => { node.parentElement = this; this.children.push(node); }); }
  after(node) {
    node.parentElement = this.parentElement;
    this.parentElement.children.splice(this.parentElement.children.indexOf(this) + 1, 0, node);
  }
  setAttribute(key, value) { this[key] = value; }
  addEventListener(key, cb, options) { this.handlers[key] = { cb, once: options?.once }; }
  focus() { this.focused = true; }
  closest(tag) { return this.tag === tag ? this : this.parentElement?.closest(tag); }
  get isConnected() { return Boolean(this.closest("article")); }
  querySelector() { return this.children.find(node => node.tag === "summary"); }
  find(test) { return test(this) ? this : this.children.map(node => node.find(test)).find(Boolean); }
  async fire(key, details = {}) {
    const listener = this.handlers[key];
    if (!listener) return;
    if (listener.once) delete this.handlers[key];
    const event = { target: this, preventDefault() { this.prevented = true; }, ...details };
    await listener.cb(event);
    return event;
  }
  remove() { this.parentElement.children = this.parentElement.children.filter(child => child !== this); this.parentElement = null; }
}

function load({ lang = "zh-Hans", path = "/reports/" + id + ".html", referrer = "", browserLanguage = "en",
  account = null, access = false, http = 200, tab = new Map() } = {}) {
  let stored = account, observer, submitStatus = 202, duplicate = false;
  const events = [], calls = [];
  const body = new Node("article"), heading = new Node("h1"), summary = new Node("summary");
  body.append(heading, summary);
  heading.textContent = title;
  const document = new Node("document");
  document.documentElement = { lang };
  document.referrer = referrer;
  document.querySelector = key => key === "main article h1" ? heading : null;
  document.createElement = tag => new Node(tag);
  const window = new Node("window");
  const IntersectionObserver = class {
    constructor(cb) { this.cb = cb; observer = this; }
    observe() {}
    disconnect() { this.disconnected = true; }
  };
  Object.assign(window, { navigator: { language: browserLanguage }, IntersectionObserver, PortalSuiteAnalytics: { track: (type, payload) => events.push({ type, ...payload }) } });
  const location = new URL(path, "https://example.test");
  vm.runInNewContext(reportLandingMembership, {
    document, window, location, URL, IntersectionObserver,
    sessionStorage: { getItem: key => tab.get(key), setItem: (key, value) => tab.set(key, value) },
    localStorage: { getItem: () => JSON.stringify(stored) },
    fetch: async (url, options) => {
      calls.push({ url, options });
      if (url === "/api/entitlement") return Response.json({ user: { id: "u1" }, effective_access: { active: access } }, { status: http });
      assert.equal(url, "/api/membership/request");
      return Response.json({ ok: submitStatus === 202, deduplicated: duplicate }, { status: submitStatus });
    },
  });
  return {
    body, calls, events, document, window,
    field: name => body.find(node => node.name === name), byTag: tag => body.find(node => node.tag === tag),
    enterViewport() { if (observer && !observer.disconnected) observer.cb([{ isIntersecting: true }]); },
    setStatus(value, deduplicated = false) { submitStatus = value; duplicate = deduplicated; },
    setAccount(user) { stored = user; },
  };
}

test("a legacy search landing opens a real inline membership application and submits it only on demand", async () => {
  const h = load();
  const link = h.byTag("a");
  assert.equal(link.textContent, "申请加入会员");
  assert.equal(h.body.children[2].tag, "section");
  assert.equal(h.body.children[2].style.backgroundColor, "var(--bg)");
  assert.equal(link.href, "/report.html?id=" + id + "&request=membership");
  assert.equal((await link.fire("click", { ctrlKey: true })).prevented, undefined);
  assert.equal(h.byTag("form"), undefined);
  assert.equal(h.events.length, 0);
  h.enterViewport();
  h.enterViewport();
  assert.equal((await link.fire("click")).prevented, true);
  const form = h.byTag("form");
  assert.ok(form && h.field("requester_email").focused);
  assert.equal(h.calls.length, 0);
  h.field("requester_email").value = "reader@example.test";
  h.field("contact_channel").value = "telegram";
  h.field("contact_value").value = "directory.reader";
  h.field("note").value = "Please contact me";
  await form.fire("input"); await form.fire("input");
  h.setStatus(503);
  await form.fire("submit");
  assert.equal(h.byTag("button").disabled, false);
  assert.equal(h.field("contact_value").value, "directory.reader");
  h.setStatus(202);
  await form.fire("submit"); await form.fire("submit");
  assert.equal(h.calls.length, 2);
  assert.deepEqual(JSON.parse(h.calls[1].options.body), {
    request_kind: "membership", requester_email: "reader@example.test", contact_channel: "telegram",
    contact_value: "directory.reader", note: "Please contact me", report_id: id, report_title: title,
    page_path: "/reports/" + id + ".html", honeypot: "",
  });
  assert.equal(h.calls[1].options.headers.Authorization, undefined);
  assert.deepEqual(h.events.map(e => e.action), ["cta_impression", "cta_click", "form_impression", "form_open",
    "form_start", "form_submit", "form_error", "form_submit", "submitted"]);
  for (const e of h.events) {
    assert.equal(e.type, "membership_request"); assert.equal(e.placement, "report_landing");
    assert.equal(e.request_kind, "membership"); assert.equal(e.report_id, id);
    assert.doesNotMatch(JSON.stringify(e), /reader@example|directory\.reader|Please contact/);
  }
});

test("ordinary signed-in accounts can apply; entitled, unverified and changing sessions have no prompt", async () => {
  const account = { token: "test-session", user: { id: "u1", email: "reader@example.test" } };
  const h = load({ account, lang: "ko", path: "/ko/reports/" + id + ".html" }); await flush();
  assert.equal(h.calls[0].url, "/api/entitlement");
  assert.equal(h.byTag("a").href, "/ko/report.html?id=" + id + "&request=membership");
  await h.byTag("a").fire("click");
  assert.equal(h.field("requester_email").readOnly, true);
  h.setStatus(202, true);
  await h.byTag("form").fire("submit");
  assert.equal(h.calls[1].options.headers.Authorization, "Bearer test-session");
  assert.equal(h.events.at(-1).action, "deduplicated");
  for (const config of [{ access: true }, { http: 503 }, { account: { ...account, user: { id: "other" } } }]) {
    const paused = load({ account, ...config }); await flush();
    assert.equal(paused.byTag("section"), undefined);
    assert.equal(paused.events.length, 0);
  }
  h.setAccount({ token: "unknown", user: { id: "other" } });
  await h.window.fire("storage", { key: "portal_auth_session" }); await flush();
  assert.equal(h.byTag("section"), undefined);
});

test("localized static report routes retain their report target and other pages skip initialization", () => {
  for (const [lang, label] of [["zh-Hant", "申請加入會員"], ["fr", "Demander une adhésion"], ["es", "Solicitar membresía"], ["uk", "Apply for membership"]]) {
    const h = load({ lang, path: "/" + lang + "/reports/" + id + ".html" });
    assert.equal(h.byTag("a").textContent, label);
    assert.equal(h.byTag("a").href, "/report.html?id=" + id + "&request=membership");
  }
  for (const path of ["/reports/institutions/ubs/", "/reports/", "/fr/blog/story.html", "/report.html?id=" + id]) {
    const h = load({ path }); assert.equal(h.byTag("section"), undefined); assert.equal(h.calls.length, 0);
  }
});

test("fast activation and autofill preserve event order even before the viewport observer responds", async () => {
  const tab = new Map(), h = load({ tab });
  const click = h.byTag("a").fire("click");
  const input = h.byTag("form").fire("input");
  h.enterViewport();
  await Promise.all([click, input]);
  assert.deepEqual(h.events.map(e => e.action), ["cta_impression", "cta_click", "form_impression", "form_open", "form_start"]);
  assert.deepEqual(h.events.map(e => e.journey_sequence), [1, 2, 3, 4, 5]);
  const reloaded = load({ tab });
  reloaded.enterViewport();
  assert.equal(reloaded.events[0].journey_sequence, 6);
  for (const blockedTab of [null, new Map([["portal_report_membership_sequence", "1000000"]])]) {
    const noSequence = load({ tab: blockedTab });
    await noSequence.byTag("a").fire("click");
    assert.equal(noSequence.events[0].journey_sequence, undefined);
    assert.ok(noSequence.byTag("form"));
  }
});

test("the shared report follows an explicit same-site locale; direct visits retain the document language", () => {
  for (const [settings, expected] of [
    [{ referrer: "https://example.test/zh-Hant/reports/", browserLanguage: "fr" }, "申請加入會員"],
    [{ referrer: "https://example.test/es/" }, "Solicitar membresía"],
    [{ referrer: "https://other.test/fr/" }, "申请加入会员"],
    [{ lang: "fr", browserLanguage: "es" }, "Demander une adhésion"],
    [{ lang: "bg" }, "Кандидатствайте за членство"],
    [{ lang: "", browserLanguage: "bg-BG" }, "Кандидатствайте за членство"],
    [{ lang: "ko", path: "/ko/reports/" + id + ".html", referrer: "https://example.test/fr/" }, "회원 가입 신청"],
  ]) {
    assert.equal(load(settings).byTag("a").textContent, expected);
  }
});
