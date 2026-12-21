import assert from "node:assert/strict";
import { test } from "node:test";
import vm from "node:vm";
import { memberMaterialsPage } from "../../workers/portal-suite-worker/src/member-materials-page.js";

const makePage = (query = "") => memberMaterialsPage(new Request("https://portal.example.invalid/api/member-materials" + query));
const html = await makePage().text();
const script = new vm.Script(html.match(/<script nonce="[^"]+">([\s\S]*?)<\/script>/)[1]);
const settle = () => new Promise(resolve => setImmediate(resolve));
const id = "8243545145233-e880ee2c234540408ad1b249a3e3cb39";
const item = { id, title: "用电趋势", description: "逐月统计", filename: "材料.pdf", bytes: 1536,
  notification_status: "sent", status: "pending", created_at: "2026-12-21T17:00:00Z", username: "reader", email: "reader@example.invalid" };
const mine = { eligible: true, admin: false, used_bytes: 0, remaining_bytes: 100000000, day: "2026-12-22", items: [] };
const data = (body, status = 200) => Response.json({ ok: status === 200, ...body }, { status });
const metadata = request => JSON.parse(Buffer.from(request.headers["X-Material-Metadata"], "base64url").toString("utf8"));

// Run the actual inline program with a minimal event-driven DOM and pending API responses.
class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.listeners = {};
    this.attributes = {};
    this.text = this.value = "";
    this.files = [];
    this.disabled = this.hidden = false;
  }
  set textContent(value) { this.text = value; this.children = []; }
  get textContent() { return this.text + this.children.map(node => node.textContent).join(""); }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  emit(name, fields = {}) { return this.listeners[name]?.({ preventDefault() {}, ...fields }); }
  click() { return this.emit("click"); }
  append(...nodes) {
    for (const node of nodes) {
      node.parent = this;
      this.children.push(node);
      if (node.tag === "option" && !this.value) this.value = node.value;
    }
  }
  replaceChildren(...nodes) { this.children = []; this.text = ""; this.append(...nodes); }
  replaceWith(...nodes) {
    const parent = this.parent;
    parent.children.splice(parent.children.indexOf(this), 1, ...nodes);
    for (const node of nodes) node.parent = parent;
  }
  remove() { this.replaceWith(); }
  visible() { return this.hidden ? [] : [this, ...this.children.flatMap(node => node.visible())]; }
}

function harness({ token = "author", search = "", confirm = true } = {}) {
  const root = new Element("div");
  const calls = [], downloads = [], prompts = [];
  const document = new Element("document");
  document.body = new Element("body");
  document.getElementById = name => name === "workspace" ? root : null;
  document.createElement = tag => {
    const node = new Element(tag);
    if (tag === "a") node.click = () => downloads.push(node.download);
    return node;
  };
  const window = new Element("window");
  window.confirm = text => { prompts.push(text); return confirm; };
  const context = {
    localStorage: { getItem(key) {
      assert.equal(key, "portal_auth_session");
      return token ? JSON.stringify({ token, user: { id: "user", admin: true } }) : null;
    } },
    document, window, location: { search }, URL, URLSearchParams, AbortController, crypto, TextEncoder, btoa,
    setTimeout(fn) { fn(); },
    fetch(path, init) {
      return new Promise(resolve => calls.push({ path, ...init, resolve }));
    },
  };
  script.runInNewContext(context);
  const get = fn => root.visible().find(fn);
  const text = value => get(n => n.text === value);
  const control = name => get(n => n.name === name);
  return {
    calls, downloads, prompts, root, document, window, get, text, control,
    async reply(response) { calls.at(-1).resolve(response); await settle(); },
    switchTo(value) { token = value; window.emit("storage", { key: "portal_auth_session" }); },
    choose(name, value) { const node = control(name); node.value = value; node.emit("change"); },
    submit() { get(n => n.tag === "form").emit("submit"); },
  };
}

test("private standalone page uses fresh nonces, no indexing, and never interpolates a review query", async () => {
  const page = makePage("?review=private-id");
  const csp = page.headers.get("Content-Security-Policy");
  assert.match(csp, /frame-ancestors 'none'/);
  assert.match(csp, /connect-src 'self'/);
  assert.doesNotMatch(csp, /unsafe-inline|unsafe-eval/);
  assert.notEqual(csp, makePage().headers.get("Content-Security-Policy"));
  assert.equal(page.headers.get("Referrer-Policy"), "no-referrer");
  assert.match(page.headers.get("Cache-Control"), /private, no-store/);
  assert.match(page.headers.get("X-Robots-Tag"), /noindex/);
  assert.equal(html.match(/<script nonce="([^"]+)"/)[1], html.match(/<style nonce="([^"]+)"/)[1]);
  assert.doesNotMatch(html, /innerHTML|<script src|localStorage\.setItem/);
  const rendered = await page.text();
  assert.doesNotMatch(rendered, /private-id/);
  assert.ok(csp.includes("nonce-" + rendered.match(/<script nonce="([^"]+)"/)[1]));
  assert.match(html, /同等质量/);
});

test("no token or expired session shows sign-in without reading reviews", async () => {
  const h = harness({ token: "", search: "?review=all" });
  assert.equal(h.calls.length, 0);
  assert.equal(h.text("回首页登录").href, "/");
  h.switchTo("expired");
  await h.reply(data({}, 401));
  assert.equal(h.calls.length, 1);
  assert.ok(h.text("请先登录"));
});

test("non-eligible readers can page through their own records and claim gifts, never upload or review", async () => {
  const h = harness({ search: "?review=all" });
  assert.equal(h.calls[0].path, "/api/member-materials/mine");
  assert.equal(h.calls[0].headers.Authorization, "Bearer author");
  assert.equal(h.calls[0].cache, "no-store");
  assert.equal(h.calls[0].redirect, "error");
  await h.reply(data({ ...mine, eligible: false, next_cursor: "a+/=", items: [{
    ...item, status: "gifted", note: "谢谢", gift: { filename: "回赠.pdf", bytes: 42 },
  }] }));
  assert.equal(h.control("file"), undefined);
  assert.equal(h.text("站长审核"), undefined);
  assert.equal(h.text("下载投稿原件"), undefined);
  assert.match(h.root.textContent, /谢谢/);
  const download = h.text("下载回赠资料").click();
  assert.equal(h.calls.at(-1).path, "/api/member-materials/gift?id=" + id);
  await h.reply(new Response(new Blob(["gift"])));
  await download;
  assert.deepEqual(h.downloads, ["回赠.pdf"]);
  h.text("加载更多").click();
  assert.equal(h.calls.at(-1).path, "/api/member-materials/mine?cursor=a%2B%2F%3D");
  await h.reply(data({ ...mine, eligible: false, items: [
    { ...item, id: "second", status: "gifted", gift: { link: "https://example.invalid/gift" } },
    { ...item, id: "third", status: "declined", note: "请补上来源" },
  ] }));
  assert.ok(h.text("请补上来源"));
  assert.equal(h.text("领取回赠 · example.invalid ↗").rel, "noopener noreferrer");
  assert.ok(h.text("下载回赠资料"));
  assert.equal(h.text("加载更多"), undefined);
});

test("binary submissions use the File body and UTF-8 metadata, reject oversized uploads and preserve retry IDs", async () => {
  const h = harness();
  await h.reply(data(mine));
  h.control("title").value = "投资报告";
  h.control("description").value = "含图表\n附录";
  const file = { name: "年度资料.pdf", size: 100000000 };
  h.control("file").files = [file];
  h.submit();
  assert.equal(h.calls.length, 1);
  assert.match(h.root.textContent, /百度网盘、Google Drive 或 Dropbox/);
  file.size--;
  h.submit();
  h.submit();
  assert.equal(h.calls.length, 2);
  const upload = h.calls[1];
  assert.equal(upload.path, "/api/member-materials/submit");
  assert.equal(upload.body, file);
  assert.equal(upload.method, "POST");
  assert.equal(upload.headers["Content-Type"], "application/octet-stream");
  assert.equal(upload.headers["Content-Length"], undefined);
  assert.match(upload.headers["X-Material-Metadata"], /^[A-Za-z0-9_-]+$/);
  const { operation_id, ...record } = metadata(upload);
  assert.match(operation_id, /^[0-9a-f-]{36}$/);
  assert.deepEqual(record, { filename: file.name, title: "投资报告", description: "含图表\n附录" });
  await h.reply(data({ detail: "稍后重试" }, 503));
  h.submit();
  assert.equal(metadata(h.calls.at(-1)).operation_id, operation_id);
  await h.reply(data({ item, deduplicated: true }));
  assert.equal(h.calls.at(-1).path, "/api/member-materials/mine");
  await h.reply(data({ ...mine, items: [item] }));
  assert.match(h.root.textContent, /无需重复提交/);
  assert.ok(h.text(item.title));
});

test("daily limit leaves HTTPS links available, rejects embedded credentials and omits stale files", async () => {
  const h = harness();
  await h.reply(data({ ...mine, used_bytes: 99999990, remaining_bytes: 10 }));
  h.control("title").value = "图集";
  h.control("file").files = [{ name: "图集.ppt", size: 11 }];
  h.submit();
  assert.match(h.root.textContent, /超出当天剩余/);
  h.choose("mode", "link");
  for (const invalid of ["http://example.invalid", "https://name:pass@example.invalid", "javascript:alert(0)"]) {
    h.control("link").value = invalid;
    h.submit();
  }
  assert.equal(h.calls.length, 1);
  h.control("link").value = "https://example.invalid/share";
  h.submit();
  assert.equal(h.calls.at(-1).headers["Content-Type"], "application/json");
  const { operation_id, ...payload } = JSON.parse(h.calls.at(-1).body);
  assert.ok(operation_id);
  assert.deepEqual(payload, { title: "图集", description: "", link: "https://example.invalid/share" });
});

test("exact review opens the selected submission, downloads originals, and confirms a single private file gift", async () => {
  const h = harness({ search: "?review=" + id, token: "admin" });
  await h.reply(data({ ...mine, admin: true }));
  assert.equal(h.calls.at(-1).path, "/api/member-materials/reviews?id=" + id);
  await h.reply(data({ items: [item, { ...item, title: "unrelated", id: "other" }] }));
  assert.equal(h.text("unrelated"), undefined);
  assert.equal(h.get(n => n.tag === "details").open, true);
  const download = h.text("下载投稿原件").click();
  assert.equal(h.calls.at(-1).path, "/api/member-materials/file?id=" + id);
  await h.reply(new Response(new Blob(["original"])));
  await download;
  assert.deepEqual(h.downloads, [item.filename]);
  const gift = { name: "私赠.pdf", size: 2500 };
  h.control("file").files = [gift];
  h.control("note").value = "感谢分享";
  h.submit();
  assert.match(h.prompts[0], /reader@example.invalid/);
  assert.equal(h.calls.at(-1).path, "/api/member-materials/review");
  assert.equal(h.calls.at(-1).headers.Authorization, "Bearer admin");
  assert.deepEqual(metadata(h.calls.at(-1)), { id, decision: "gifted", note: "感谢分享", filename: gift.name });
  await h.reply(data({ item: { ...item, status: "gifted", gift: { filename: gift.name, bytes: gift.size } } }));
  assert.ok(h.text("已回赠"));
  assert.equal(h.control("decision"), undefined);
  assert.equal(h.text("下载回赠资料"), undefined);
});

test("review list pages, retries failed owner notification and never attaches a gift when declining", async () => {
  const h = harness({ search: "?review=all" });
  await h.reply(data({ ...mine, admin: true }));
  assert.equal(h.calls[1].path, "/api/member-materials/reviews");
  await h.reply(data({ items: [{ ...item, notification_status: "failed" }], next_cursor: "q+1" }));
  h.text("重新通知站长").click();
  assert.equal(h.calls.at(-1).path, "/api/member-materials/retry-notification");
  assert.deepEqual(JSON.parse(h.calls.at(-1).body), { id });
  await h.reply(data({ item }));
  assert.equal(h.text("重新通知站长"), undefined);
  h.text("加载更多").click();
  assert.equal(h.calls.at(-1).path, "/api/member-materials/reviews?cursor=q%2B1");
  await h.reply(data({ items: [] }));
  h.choose("mode", "link");
  h.control("link").value = "https://example.invalid/private";
  h.choose("decision", "declined");
  h.control("note").value = "文件不完整";
  h.submit();
  assert.deepEqual(JSON.parse(h.calls.at(-1).body), { id, decision: "declined", note: "文件不完整" });
  await h.reply(data({ item: { ...item, status: "declined", note: "文件不完整" } }));
  assert.ok(h.text("已退回"));
  assert.ok(h.text("文件不完整"));
});

test("cancelled approval sends nothing and a confirmed HTTPS gift sends no file", async () => {
  for (const confirm of [false, true]) {
    const h = harness({ search: "?review=all", confirm });
    await h.reply(data({ ...mine, admin: true }));
    await h.reply(data({ items: [item] }));
    h.choose("mode", "link");
    h.control("link").value = "https://example.invalid/share";
    h.submit();
    assert.equal(h.prompts.length, 1);
    assert.equal(h.calls.length, confirm ? 3 : 2);
    if (confirm) assert.deepEqual(JSON.parse(h.calls.at(-1).body), { id, decision: "gifted", note: "", link: "https://example.invalid/share" });
  }
});

test("switching accounts clears private records immediately, prevents late downloads and ignores stale list responses", async () => {
  const h = harness();
  await h.reply(data({ ...mine, items: [{ ...item, status: "gifted", gift: { filename: "旧账号.pdf", bytes: 20 } }] }));
  h.text("下载回赠资料").click();
  const pending = h.calls.at(-1);
  h.switchTo("second");
  assert.equal(pending.signal.aborted, true);
  assert.doesNotMatch(h.root.textContent, /旧账号/);
  pending.resolve(new Response(new Blob(["stale"])));
  const other = h.calls.at(-1);
  h.switchTo("third");
  assert.equal(h.calls.at(-1).headers.Authorization, "Bearer third");
  await h.reply(data({ ...mine, eligible: false }));
  other.resolve(data({ ...mine, admin: true, items: [item] }));
  await settle();
  assert.equal(h.text(item.title), undefined);
  assert.equal(h.text("站长审核"), undefined);
  assert.deepEqual(h.downloads, []);
  h.switchTo("");
  assert.ok(h.text("请先登录"));
});
