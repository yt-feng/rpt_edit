import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import { reportLandingMembership } from "../../workers/portal-suite-worker/src/report-landing-membership.js";
import { journeyAnalyticsPayload } from "../../workers/portal-suite-worker/src/journey-analytics.js";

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
    if (node.parentElement) node.remove();
    node.parentElement = this.parentElement;
    this.parentElement.children.splice(this.parentElement.children.indexOf(this) + 1, 0, node);
  }
  before(node) {
    if (node.parentElement) node.remove();
    node.parentElement = this.parentElement;
    this.parentElement.children.splice(this.parentElement.children.indexOf(this), 0, node);
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }
  setAttribute(key, value) { this[key] = value; }
  addEventListener(key, cb, options) { this.handlers[key] = { cb, once: options?.once }; }
  removeEventListener(key, cb) { if (this.handlers[key]?.cb === cb) delete this.handlers[key]; }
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
  arrival, priorTrial = false, bodyId = id,
  account = null, access = false, http = 200, tab = new Map(), detail = "", visitor = "", persist = true } = {}) {
  let stored = account, observer, submitStatus = 202, duplicate = false;
  const events = [], calls = [];
  const body = new Node("article"), heading = new Node("h1"), summary = new Node("summary");
  body.append(heading, summary);
  heading.textContent = title;
  const document = new Node("document");
  document.documentElement = { lang };
  document.body = { dataset: { reportId: bodyId, page: "seo-report" } };
  summary.textContent = "示例研究报告，收录日期为2026-01-09，32页。";
  document.referrer = referrer;
  const original = new Node("a");
  original.href = detail;
  document.querySelector = key => key === "main article h1" ? heading
    : detail && key === 'main article a.primary-link[data-detail-entry="1"]' && (!arrival || priorTrial) ? original
    : detail && key === 'main article p > a.primary-link[href]' ? original : null;
  document.createElement = tag => new Node(tag);
  const window = new Node("window");
  const IntersectionObserver = class {
    constructor(cb) { this.cb = cb; observer = this; }
    observe() {}
    disconnect() { this.disconnected = true; }
  };
  Object.assign(window, { navigator: { language: browserLanguage }, IntersectionObserver, PortalSuiteAnalytics: { track: (type, payload) => events.push({ type, ...payload }) } });
  window.PortalSuiteAnalytics.visitorId = () => visitor;
  if (arrival) window.PortalSuiteAnalytics.currentSession = () => arrival;
  const location = new URL(path, "https://example.test");
  vm.runInNewContext(reportLandingMembership, {
    document, window, location, URL, IntersectionObserver,
    sessionStorage: { getItem: key => tab.get(key), setItem: (key, value) => tab.set(key, value) },
    localStorage: { getItem: key => key === "portal_visitor_id" ? (persist ? visitor : null)
      : key === "portal_analytics_first_seen" ? arrival?.first_seen_at : stored === null ? null : JSON.stringify(stored) },
    fetch: async (url, options) => {
      calls.push({ url, options });
      if (url === "/api/entitlement") return Response.json({ user: { id: "u1" }, effective_access: { active: access } }, { status: http });
      assert.equal(url, "/api/membership/request");
      return Response.json({ ok: submitStatus === 202, deduplicated: duplicate }, { status: submitStatus });
    },
  });
  return {
    body, calls, events, document, window, original, location,
    field: name => body.find(node => node.name === name), byTag: tag => body.find(node => node.tag === tag),
    enterViewport() { if (observer && !observer.disconnected) observer.cb([{ isIntersecting: true }]); },
    setStatus(value, deduplicated = false) { submitStatus = value; duplicate = deduplicated; },
    setAccount(user) { stored = user; },
  };
}

const detail = "../report.html?id=" + id + "&available=1&title=An+edition";
const first = "00000000-0000-4000-8000-000000000004";
const second = "00000000-0000-4000-8000-00000000000c";

const arrival = { landing_path: "/reports/" + id + ".html", is_returning: false, first_seen_at: "2026-01-09T12:00:00Z" };
const listing = { detail: detail + "&page_count=32&date_folder=260109&bank_name=示例研究", visitor: first, arrival };
const openDetails = n => n.textContent === "查看研报详情与下载方式";

test("a first visit can verify the edition, open the same record or directly apply", async () => {
  for (const priorTrial of [false, true]) {
    const h = load({ ...listing, priorTrial });
    const section = h.body.children[1];
    assert.equal(section.className, "membership-request-card");
    assert.equal(h.body.children[2].tag, "summary");
    const link = section.find(openDetails);
    assert.equal(link.href, new URL(listing.detail, h.location.href).href);
    assert.ok(section.find(n => n.textContent.includes("32 页") && n.textContent.includes("2026-01-09 收录")));
    assert.ok(section.find(n => n.textContent.includes("无需登录") && n.textContent.includes("权限")));
    assert.equal(h.calls.length, 0);
    assert.equal((await link.fire("click", { metaKey: true })).prevented, undefined);
    assert.equal((await h.original.fire("click")).prevented, undefined);
    assert.deepEqual(h.events.map(e => e.action), ["choice_render", "choice_click", "original_click"]);
    for (const data of h.events) {
      const event = journeyAnalyticsPayload({ type: data.type, data: { ...data, report_id: id, email: "hidden" } });
      assert.equal(event.data.placement, "report_choice");
      assert.equal(event.data.action, data.action);
      assert.ok(!JSON.stringify(event).includes(id) && !JSON.stringify(event).includes("hidden"));
    }
    const apply = section.find(n => n.href?.includes("request=membership"));
    assert.equal((await apply.fire("click")).prevented, true);
    assert.ok(h.byTag("form") && h.field("requester_email").focused);
    assert.equal(h.field("website").style.width, "1px");
    assert.equal(h.field("website").tabIndex, -1);
    assert.equal(h.calls.length, 0);
    h.setAccount({ token: "signed-in", user: { id: "u1" } });
    await h.window.fire("storage", { key: "portal_auth_session" }); await flush();
    assert.equal(h.body.find(openDetails), undefined);
    assert.equal(h.original.handlers.click, undefined);
    assert.equal(h.calls.length, 1);
  }
});

test("concurrent comparison keeps the unaltered application and link, including on recent records", async () => {
  for (const priorTrial of [false, true]) {
    const h = load({ ...listing, priorTrial, visitor: second });
    assert.equal(h.body.children[1].tag, "summary");
    assert.equal(h.body.find(openDetails), undefined);
    assert.ok(h.byTag("a").href.endsWith("request=membership"));
    await h.original.fire("click");
    assert.deepEqual(h.events.map(e => e.action), ["current_render", "original_click"]);
  }
});

test("do not enroll returning visitors, internal navigation, accounts or unverified editions", async () => {
  const account = { token: "signed-in", user: { id: "u1" } };
  for (const options of [
    { account }, { account, access: true }, { account, http: 503 }, { account: {} }, { persist: false },
    { arrival: { ...arrival, is_returning: true } }, { arrival: { ...arrival, is_returning: undefined } },
    { arrival: { ...arrival, landing_path: "/" } }, { referrer: load().location.href },
    { path: arrival.landing_path + "?request=membership" }, { path: arrival.landing_path + "?member=1" },
    { lang: "zh-Hant" }, { bodyId: "invalid" }, { detail: "" }, { detail: detail + "&pdf_archived=1" },
    { detail: detail + "&available=0" }, { detail: detail + "&request=membership" },
    { detail: detail.replace(id, "a".repeat(24)) }, { detail: detail.replace("available=1", "available=0") },
    { detail: "https://other.invalid/report.html?id=" + id + "&available=1" },
  ]) {
    const h = load({ ...listing, ...options }); await flush();
    assert.equal(h.body.find(openDetails), undefined);
    assert.equal(h.original.handlers.click, undefined);
    assert.ok(!h.events.some(e => e.placement === "report_choice"));
  }
});

test("a new guest may use the identical native detail URL without displacing membership", async () => {
  const h = load({ detail, visitor: first });
  const shortcut = h.body.find(n => n.textContent === "先看报告详情");
  assert.equal(shortcut.href, new URL(detail, h.location.href).href);
  assert.equal((await shortcut.fire("click")).prevented, undefined);
  assert.equal((await h.original.fire("click")).prevented, undefined);
  assert.equal(h.calls.length, 0);
  assert.deepEqual(h.events.map(e => e.action), ["shortcut_render", "shortcut_click", "standard_click"]);
  for (const data of h.events) {
    assert.equal(data.type, "journey_interaction");
    const event = journeyAnalyticsPayload({ type: data.type, data: { ...data, email: "hidden", report_id: id } });
    assert.equal(event.data.action, data.action);
    assert.equal(event.data.placement, "report_entry");
    assert.equal(JSON.stringify(event).includes("hidden"), false);
    assert.equal(JSON.stringify(event).includes(id), false);
  }
  const member = h.body.find(n => n.href?.includes("request=membership"));
  await member.fire("click");
  assert.ok(h.byTag("form"));
  assert.equal(h.calls.length, 0);
  h.setAccount({ token: "signed-in", user: { id: "u1" } });
  await h.window.fire("storage", { key: "portal_auth_session" }); await flush();
  assert.equal(h.body.find(n => n.textContent === "先看报告详情"), undefined);
  assert.equal(h.original.handlers.click, undefined);
  assert.equal(h.calls.length, 1);
  assert.equal(h.calls[0].url, "/api/entitlement");
});

test("existing placement stays native and no new exposure is recorded for other pages or accounts", async () => {
  const control = load({ detail, visitor: second });
  assert.ok(control.byTag("a").href.endsWith("request=membership"));
  await control.original.fire("click");
  assert.deepEqual(control.events.map(e => e.action), ["standard_render", "standard_click"]);
  const account = { token: "current", user: { id: "u1" } };
  for (const options of [
    { account, access: true }, { account }, { account, http: 503 }, { account: {} },
    { detail: "" }, { detail: detail + "&request=membership" }, { detail: detail + "&id=a" },
    { detail: detail.replace(id, "a".repeat(24)) }, { detail: detail.replace("available=1", "available=0") },
    { detail: "https://other.invalid/report.html?id=" + id + "&available=1" },
    { visitor: "unsupported" }, { persist: false }, { path: "/ko/reports/" + id + ".html" },
  ]) {
    const h = load({ detail, visitor: first, ...options }); await flush();
    assert.equal(h.body.find(n => n.textContent === "先看报告详情"), undefined);
    assert.equal(h.original.handlers.click, undefined);
    assert.equal(h.events.length, 0);
  }
});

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
