import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const app = await readFile(new URL("../site_src/assets/app.js", import.meta.url), "utf8");
const services = await readFile(new URL("../site_src/assets/account-services.js", import.meta.url), "utf8");
function source(name) {
  const start = app.search(new RegExp(`\\n  (?:async )?function ${name}\\(`, "u"));
  assert.ok(start >= 0, name);
  return app.slice(start, app.indexOf("\n  }", start) + 4);
}

async function setup(mode = "login") {
  const nodes = new Map(), requests = [], events = [];
  const get = (id) => nodes.get(id);
  function insertAdjacentHTML(_position, markup) {
    for (const [, attrs, id] of markup.matchAll(/<\w+\b([^>]*\bid="([^"]+)"[^>]*)>/gu)) {
      const listeners = new Map();
      nodes.set(id, {
        attrs, isConnected: true, value: "", disabled: false, hidden: /\shidden(?:\s|$)/u.test(attrs),
        classList: { toggle() {} }, dataset: {}, insertAdjacentHTML,
        addEventListener(type, fn) { listeners.set(type, fn); },
        emit(type) { return listeners.get(type)({ preventDefault() {} }); },
        querySelector(selector) { return get(selector.slice(1)); },
        focus() { document.activeElement = this; },
        remove() { this.isConnected = false; nodes.delete(id); },
        setAttribute() {}, insertBefore() {},
      });
    }
  }
  const document = { body: { insertAdjacentHTML }, getElementById: get, addEventListener() {} };
  const ctx = vm.createContext({
    document, window: {}, page: "index", AbortController, setTimeout, clearTimeout,
    loadAuthSession: () => null, loadAccountCaptcha: async () => "captcha",
    initLazyAccountServices: () => ({ refresh() {}, close() {} }),
    membershipRequestDraftState: () => ({ items: new Map() }), membershipRequestKind: () => "membership",
    membershipRequestCopy: () => ({ title: "会员申请" }), membershipReportContext: () => ({}),
    registrationNoticeText: () => "", accessContactGuidanceHtml: () => "", journeyPageUrl: () => "",
    escapeHtml: String, authUserLabel: () => "", localizedContactText: String,
    trackEvent: (_worker, type, payload) => events.push({ type, ...payload }),
    fetch: (url, options) => new Promise(resolve => requests.push({ url, options, resolve })),
  });
  vm.runInContext(services, ctx);
  vm.runInContext(["accountModalMarkup", "loadAccountServices", "showAccountModal"].map(source).join("\n"), ctx);
  await ctx.showAccountModal("/api", { mode });
  return { get, requests, events, document, open: () => get("accountForgot").emit("click") };
}

test("forgot password is a guest login action and returns to the existing login dialog", async () => {
  const { get, document, open, requests } = await setup("register");
  assert.equal(get("accountForgot").hidden, true);
  await get("accountModeToggle").emit("click");
  assert.equal(get("accountForgot").hidden, false);
  get("accountUsername").value = "reader@example.org";
  get("accountPassword").value = "old-password";
  await open();
  assert.equal(get("accountPassword").value, "");
  assert.equal(get("accountAuthForm").hidden, true);
  assert.equal(get("membershipRequestCard").hidden, true);
  assert.equal(get("accountModalTitle").textContent, "找回密码");
  assert.equal(get("passwordAppealAccount").value, "reader@example.org");
  assert.equal(get("passwordAppealEmail").value, "reader@example.org");
  assert.match(get("passwordAppealEmail").attrs, /type="email".*required/u);
  assert.match(get("passwordAppealMessage").attrs, /maxlength="500"/u);
  await get("passwordAppealBack").emit("click");
  assert.equal(get("accountModalTitle").textContent, "登录 KC桌面");
  assert.equal(get("accountAuthForm").hidden, false);
  assert.equal(get("membershipRequestCard").hidden, false);
  assert.equal(document.activeElement, get("accountForgot"));
  assert.equal(requests.length, 0);
});

test("one anonymous appeal per submission, with no login secrets or personal details in analytics", async () => {
  const { get, open, requests, events } = await setup();
  get("accountUsername").value = " @member123 ";
  get("accountCaptchaAnswer").value = "test-captcha-answer";
  get("accountPassword").value = "test-old-password";
  await open();
  get("passwordAppealEmail").value = "reply@example.org";
  get("passwordAppealMessage").value = " private-note ";
  const send = () => get("passwordAppealForm").emit("submit");
  const first = send();
  await send();
  assert.equal(requests.length, 1);
  assert.equal(get("passwordAppealSubmit").disabled, true);
  const { url, options, resolve } = requests[0];
  assert.equal(url, "/api/account/password-appeal");
  assert.equal(options.method, "POST");
  assert.equal(options.headers.Authorization, undefined);
  assert.deepEqual(JSON.parse(options.body), {
    account: "member123", contact_email: "reply@example.org", message: "private-note", honeypot: "",
  });
  resolve(Response.json({ ok: true }, { status: 202 }));
  await first;
  assert.equal(get("passwordAppealForm").hidden, true);
  assert.match(get("passwordAppealStatus").textContent, /申诉已提交/u);
  assert.doesNotMatch(JSON.stringify(events), /reply@|member123|private-note|test-old-password|test-captcha-answer/u);
  await send();
  assert.equal(requests.length, 1);
});

test("placeholder identities are not copied, invalid submissions stay local and failed delivery allows retry", async () => {
  const { get, open, requests } = await setup();
  get("accountUsername").value = "redacted@users.example.invalid";
  await open();
  assert.equal(get("passwordAppealAccount").value, "");
  assert.equal(get("passwordAppealEmail").value, "");
  const send = () => get("passwordAppealForm").emit("submit");
  get("passwordAppealAccount").value = "xx";
  get("passwordAppealEmail").value = "reader@example.org";
  await send();
  assert.equal(requests.length, 0);
  get("passwordAppealAccount").value = "reader";
  get("passwordAppealEmail").value = "reader@users.portal.example.invalid";
  await send();
  assert.equal(requests.length, 0);
  get("passwordAppealEmail").value = "reader@example.org";
  const pending = send();
  requests[0].resolve(Response.json({ ok: false, detail: "申诉已保存，但通知暂未发出，请稍后重试。" }, { status: 502 }));
  await pending;
  assert.match(get("passwordAppealStatus").textContent, /通知暂未发出/u);
  assert.equal(get("passwordAppealSubmit").disabled, false);
  assert.equal(get("passwordAppealAccount").value, "reader");
  assert.equal(get("passwordAppealEmail").readOnly, false);
  const retry = send();
  requests[1].resolve(Response.json({ ok: true }, { status: 202 }));
  await retry;
  assert.match(get("passwordAppealStatus").textContent, /申诉已提交/u);
});
