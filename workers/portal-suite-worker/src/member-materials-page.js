// This private workspace has no third-party scripts, analytics or server-rendered account data.
export function memberMaterialsPage(request) {
  const nonce = crypto.randomUUID().replace(/-/g, "");
  const html = `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>会员资料投稿 · KC桌面</title>
  <link rel="icon" href="/assets/app-mark.svg">
  <style nonce="${nonce}">${styles}</style>
</head>
<body>
  <header><div class="wrap row">
    <a class="brand" href="/"><img width="30" height="30" src="/assets/app-mark.svg" alt="">KC桌面</a>
    <a href="/">返回首页 ↗</a>
  </div></header>
  <main class="wrap">
    <div class="intro">
      <div>
        <h1>会员资料投稿</h1>
        <p>把值得一读的资料分享给站长。优质投稿通过审核后，站长会私下回赠一份同等质量的资料。你可以在这里查看进度、领取回赠。</p>
      </div>
      <svg viewBox="0 0 176 116" width="176" height="116" aria-hidden="true" fill="none">
        <rect x="27" y="20" width="77" height="86" rx="8" fill="#d9e8de" transform="rotate(-12 65 63)"/>
        <g transform="rotate(8 109 58)">
          <rect x="61" y="6" width="83" height="99" rx="8" fill="#fffefa" stroke="#8bb2a0" stroke-width="1.5"/>
          <path d="M78 29h34M78 41h49M78 53h40" stroke="#166452" stroke-width="4" stroke-linecap="round"/>
          <path d="M77 84l12-12 9 6 17-16" stroke="#b67d38" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>
        </g>
        <circle cx="137" cy="84" r="23" fill="#116251"/>
        <path d="M127 84l7 7 13-15" stroke="white" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>
      </svg>
    </div>
    <div id="workspace"><p role="status">正在读取账号…</p></div>
    <noscript>请启用 JavaScript，再登录账号查看投稿与回赠。</noscript>
  </main>
  <script nonce="${nonce}">${client}</script>
</body>
</html>`;
  return new Response(request.method === "HEAD" ? null : html, {
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "private, no-store",
      "X-Robots-Tag": "noindex, nofollow, noarchive",
      "Referrer-Policy": "no-referrer",
      "Content-Security-Policy": `default-src 'none'; script-src 'nonce-${nonce}'; style-src 'nonce-${nonce}'; img-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`,
      "X-Content-Type-Options": "nosniff",
      "X-Frame-Options": "DENY",
    },
  });
}

const styles = `
*{box-sizing:border-box}
:root{--ink:#18322c;--sub:#526b61;--edge:#d4e1d9;--green:#116351;--mist:#eaf4ee;--warm:#f8f0dc}
body{margin:0;color:var(--ink);background:#f6f8f5;font:15px/1.65 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
.wrap{width:min(1080px,100% - 40px);margin:auto}
header{background:white;border-bottom:1px solid var(--edge);font-size:14px}
header .wrap{min-height:66px}
.row,.actions,.brand{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.row{justify-content:space-between}
.brand{color:var(--ink);font-weight:700;font-size:18px;text-decoration:none}
.brand img{border-radius:8px}
main{padding-bottom:60px}
h1,h2,h3,p{margin:0;overflow-wrap:anywhere}
.intro{display:flex;align-items:center;justify-content:space-between;gap:24px;padding:34px 0 30px}
.intro p{font-size:16px;max-width:42em;color:var(--sub);margin-top:9px}
.intro svg{flex:none;margin-right:3%}
h1{font-size:clamp(27px,4vw,36px);letter-spacing:-.025em;line-height:1.3}
h2{font-size:20px}
h3{font-size:16px}
a{color:var(--green);text-underline-offset:4px;overflow-wrap:anywhere}
button,input,textarea,select{font:inherit;color:inherit}
input,textarea,select{padding:10px 12px;width:100%;min-width:0;border:1px solid #b8cbc0;border-radius:9px;background:#fff}
textarea{resize:vertical;display:block}
input[type=file]{background:#f6faf7;border-style:dashed;font-size:14px}
input::file-selector-button{font:inherit;cursor:pointer;color:var(--green);background:white;border:1px solid var(--edge);padding:6px 12px;border-radius:6px;margin-right:10px}
label{display:grid;gap:6px;font-weight:600;font-size:14px;min-width:0}
label :is(input,textarea,select){font-weight:400;font-size:16px}
button,.button{display:inline-flex;align-items:center;justify-content:center;gap:4px;min-height:40px;border-radius:9px;border:1px solid var(--edge);background:white;padding:8px 15px;font-weight:600;font-size:14px;color:var(--green);text-decoration:none;cursor:pointer;overflow-wrap:anywhere}
button:disabled{opacity:.65;cursor:wait}
button:not(:disabled):hover,.button:hover{background:var(--mist)}
.primary,[aria-pressed=true]{background:var(--green);color:white;border-color:var(--green)}
.primary:not(:disabled):hover,button[aria-pressed=true]:hover{background:#0d493f}
:focus-visible{outline:3px solid #bd771e;outline-offset:3px}
[hidden],.notice:empty{display:none!important}
.layout{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.14fr);align-items:start;gap:22px}
.panel{padding:clamp(16px,2.4vw,28px);background:white;border:1px solid var(--edge);border-radius:18px;box-shadow:0 3px 10px #102b2110;min-width:0}
.stack{display:grid;gap:16px;grid-template-columns:minmax(0,1fr)}
fieldset{min-width:0;margin:0;border:0;padding:0}
.hint,.meta,.notice,small{font-size:14px;line-height:1.6;color:var(--sub);overflow-wrap:anywhere}
.notice{color:var(--green)}
.error{color:#993522}
.quota,.gift,.empty{background:var(--mist);padding:15px 16px;border-radius:12px}
.quota strong,.gift h3{color:var(--green)}
progress{display:block;accent-color:var(--green);width:100%;height:8px;margin:8px auto}
.empty{padding:26px;background:#f5f7f4;color:var(--sub);text-align:center}
.item{border-top:1px solid var(--edge);padding-top:16px;min-width:0}
summary{cursor:pointer;list-style:none;display:grid;gap:6px}
summary::-webkit-details-marker{display:none}
summary .row{flex-wrap:nowrap;align-items:baseline}
summary strong{font-size:16px;min-width:0;overflow-wrap:anywhere}
summary .meta::after{content:"展开详情 ＋";float:right;color:var(--green)}
details[open] summary .meta::after{content:"收起 －"}
.pill{border-radius:20px;font-size:13px;white-space:nowrap;padding:3px 10px;flex:none;background:#eff1ed;color:#4a5e54}
.pending{background:var(--warm);color:#80520d}
.gifted{background:var(--mist);color:var(--green)}
.body{padding-top:14px;gap:12px}
.body p{white-space:pre-wrap}
.body form{background:#f6f8f5;padding:16px;border-radius:12px}
.gift{margin-bottom:4px;align-items:start;justify-items:start;gap:8px}
.section-head{margin-bottom:4px}
@media(max-width:760px){
  .layout{grid-template-columns:minmax(0,1fr)}
  .wrap{width:calc(100% - 28px)}
  .intro{padding:24px 2px}
  .intro p{font-size:15px}
  .intro svg{display:none}
  button,.button{min-height:44px}
  .body form{padding:12px}
}
`;

const client = String.raw`(() => {
  "use strict";
  const root = document.getElementById("workspace");
  const key = "portal_auth_session";
  const limit = 100000000;
  const alternative = "可改用百度网盘、Google Drive 或 Dropbox 的 HTTPS 分享链接，链接不占上传额度。";
  const reviewId = new URLSearchParams(location.search).get("review") || "";
  const clock = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  let active;

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text) node.textContent = text;
    return node;
  }
  function button(text, fn, cls) {
    const node = el("button", cls, text);
    node.type = "button";
    node.addEventListener("click", fn);
    return node;
  }
  function link(text, href, cls) {
    const a = el("a", cls, text);
    a.href = href;
    return a;
  }
  function status() {
    const node = el("p", "notice");
    node.setAttribute("role", "status");
    return node;
  }
  function tell(node, text, error = false) {
    node.textContent = text;
    node.className = error ? "notice error" : "notice";
  }
  function time(value) {
    const date = Date.parse(value);
    return Number.isFinite(date) ? clock.format(date) : "";
  }
  function size(bytes) {
    return bytes >= 1000000 ? (Math.floor(bytes / 10000) / 100) + " MB" : bytes.toLocaleString("zh-CN") + " 字节";
  }
  function shareUrl(value) {
    if (typeof value !== "string" || value.length > 2048 || !/^https:\/\/[^/\\]/i.test(value) || /[\s\\]/u.test(value)) return null;
    try {
      const u = new URL(value);
      return u.protocol === "https:" && !u.username && !u.password ? u : null;
    } catch { return null; }
  }
  function share(value, label) {
    const url = shareUrl(value);
    if (!url) return el("p", "error", "分享链接格式异常。");
    const a = link(label + " · " + url.hostname + " ↗", url.href, "button");
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    return a;
  }
  function sessionToken() {
    try {
      const session = JSON.parse(localStorage.getItem(key));
      return typeof session?.token === "string" ? session.token.trim() : "";
    } catch { return ""; }
  }
  function reset() {
    active?.controller.abort();
    active = null;
    root.replaceChildren();
  }
  function signIn() {
    reset();
    const card = el("section", "panel stack");
    card.append(el("h2", "", "请先登录"), el("p", "hint", "回首页登录后，再打开此页面查看投稿与回赠。"), link("回首页登录", "/", "button primary"));
    root.append(card);
  }
  function refreshSession() {
    if (sessionToken() !== active?.token) start();
  }
  window.addEventListener("storage", e => { if (!e.key || e.key === key) refreshSession(); });
  document.addEventListener("portal-auth-change", refreshSession);
  window.addEventListener("focus", refreshSession);
  window.addEventListener("pagehide", reset);
  window.addEventListener("pageshow", e => { if (e.persisted) start(); });

  async function start(success = "") {
    reset();
    const token = sessionToken();
    if (!token) return signIn();
    const session = { token, controller: new AbortController() };
    active = session;
    const current = () => active === session && token === sessionToken();
    const loading = status();
    tell(loading, "正在读取投稿记录…");
    if (success) {
      const saved = status();
      tell(saved, success);
      root.append(saved);
    }
    root.append(loading);
    let remaining;
    async function api(path, metadata, file, download = false) {
      if (!current()) throw new Error("登录账号已切换。");
      const headers = { Authorization: "Bearer " + token };
      const init = { headers, cache: "no-store", credentials: "omit", redirect: "error", signal: session.controller.signal };
      if (metadata) {
        init.method = "POST";
        const json = JSON.stringify(metadata);
        if (file) {
          headers["Content-Type"] = "application/octet-stream";
          headers["X-Material-Metadata"] = btoa(String.fromCharCode(...new TextEncoder().encode(json)))
            .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
          init.body = file;
        } else {
          headers["Content-Type"] = "application/json";
          init.body = json;
        }
      }
      const response = await fetch("/api/member-materials/" + path, init);
      if (current() && response.status === 401) signIn();
      const data = download && response.ok ? await response.blob() : await response.json().catch(() => null);
      if (!current()) throw new Error("登录状态已变化。");
      if (!response.ok || !data || data.ok === false) {
        const help = file && [413, 429].includes(response.status) && !data?.detail?.includes("网盘") ? alternative : "";
        throw new Error((data?.detail || "操作未完成，请稍后重试。") + help);
      }
      return data;
    }
    function message(error) {
      return error instanceof TypeError ? "网络请求未完成，请稍后重试。" : error.message;
    }
    function downloadButton(item, gift) {
      const name = gift ? item.gift.filename : item.filename;
      const action = button(gift ? "下载回赠资料" : "下载投稿原件", async () => {
        if (!current() || action.disabled) return;
        action.disabled = true;
        tell(progress, "正在下载…");
        try {
          const file = await api((gift ? "gift" : "file") + "?id=" + encodeURIComponent(item.id), null, null, true);
          if (!current()) return;
          const url = URL.createObjectURL(file);
          const a = link("", url);
          a.download = name;
          document.body.append(a);
          a.click();
          a.remove();
          setTimeout(() => URL.revokeObjectURL(url), 60000);
          tell(progress, "文件已交给浏览器保存。");
        } catch (e) { tell(progress, message(e), true); }
        finally { action.disabled = false; }
      });
      const progress = status();
      const line = el("div", "actions");
      line.append(action, progress);
      return line;
    }
    function formFor(item, done) {
      const review = Boolean(item);
      const form = el("form");
      form.autocomplete = "off";
      const fields = el("fieldset", "stack");
      const progress = status();
      form.append(fields);
      function field(name, label, tag, props = {}) {
        const wrap = el("label", "", label);
        const control = el(tag);
        Object.assign(control, { name }, props);
        wrap.append(control);
        fields.append(wrap);
        return { wrap, control };
      }
      function choice(name, label, options) {
        const pair = field(name, label, "select");
        for (const [value, text] of options) {
          const option = el("option", "", text);
          option.value = value;
          pair.control.append(option);
        }
        return pair;
      }
      let title, description, decision, note;
      if (review) {
        fields.append(el("h3", "", "审核这份投稿"));
        decision = choice("decision", "审核结果", [["gifted", "通过并回赠一份资料"], ["declined", "退回投稿"]]).control;
        note = field("note", "给投稿人的留言（选填）", "textarea", {
          rows: 3, maxLength: 1000, placeholder: "可写回赠说明、网盘提取码或退回原因",
        }).control;
      } else {
        title = field("title", "资料标题", "input", { required: true, maxLength: 120, placeholder: "例如，全球半导体行业年度回顾" }).control;
        description = field("description", "资料说明（选填）", "textarea", {
          maxLength: 2000, rows: 4, placeholder: "介绍资料的出处、时间和价值。网盘提取码也可以写在这里。",
        }).control;
      }
      const mode = choice("mode", review ? "回赠方式" : "投稿方式", [["file", "上传一个文件"], ["link", "提供网盘链接"]]);
      const file = field("file", review ? "回赠文件" : "投稿文件", "input", { type: "file" });
      const url = field("link", review ? "回赠链接" : "网盘链接", "input", { type: "url", maxLength: 2048, placeholder: "https://…" });
      const help = el("p", "hint");
      const submit = el("button", "primary");
      submit.type = "submit";
      fields.append(help, submit, progress);
      let operation;
      function update() {
        const decline = decision?.value === "declined";
        const viaLink = mode.control.value === "link";
        mode.wrap.hidden = help.hidden = decline;
        file.wrap.hidden = file.control.disabled = decline || viaLink;
        url.wrap.hidden = url.control.disabled = decline || !viaLink;
        file.control.required = !file.control.disabled;
        url.control.required = !url.control.disabled;
        submit.textContent = !review ? "提交给站长" : decline ? "确认退回" : "通过并回赠";
        help.textContent = viaLink ? "请确认对方能够打开链接，并在上面注明提取码（如有）。" : "单个文件须小于 100 MB。" + alternative;
        const bytes = file.control.files?.[0]?.size;
        if (!file.control.disabled && bytes != null) {
          const invalid = fileProblem(file.control.files[0]);
          tell(progress, invalid || "已选文件 · " + size(bytes), !!invalid);
        } else tell(progress, "");
      }
      function fileProblem(input) {
        if (!input || !input.size) return "请选择一个非空文件。";
        if (input.size >= limit) return "单个文件须小于 100 MB。" + alternative;
        if (!review && input.size > remaining) return "已超出当天剩余上传额度。" + alternative;
        if (!input.name.trim() || input.name.length > 255 || /^\.+$/.test(input.name.trim()) || /[\/\\\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]/u.test(input.name)) return "请使用简短的文件名并去掉特殊控制字符。";
        return "";
      }
      if (!review && remaining === 0) mode.control.value = "link";
      decision?.addEventListener("change", update);
      mode.control.addEventListener("change", update);
      file.control.addEventListener("change", update);
      form.addEventListener("input", () => { operation = null; });
      update();
      form.addEventListener("submit", async event => {
        event.preventDefault();
        if (fields.disabled || !current()) return;
        const decline = decision?.value === "declined";
        const metadata = review
          ? { id: item.id, decision: decision.value, note: note.value.trim() }
          : { title: title.value.trim(), description: description.value.trim() };
        if (!review && !metadata.title) return tell(progress, "请填写资料标题。", true);
        let binary;
        if (!decline) {
          if (mode.control.value === "file") {
            binary = file.control.files[0];
            const problem = fileProblem(binary);
            if (problem) return tell(progress, problem, true);
            metadata.filename = binary.name;
          } else {
            metadata.link = url.control.value.trim();
            if (!shareUrl(metadata.link)) return tell(progress, "请填写有效的 HTTPS 分享链接，链接中不能包含登录凭据。", true);
          }
        }
        if (review) {
          const action = decline ? "退回这份投稿" : "将这份资料私下回赠给 " + (item.email || item.username || "投稿人");
          if (!window.confirm("确认" + action + "？审核结果提交后无法修改。")) return;
        } else {
          // Keep the operation ID for an unchanged retry when a response was lost.
          operation ||= crypto.randomUUID();
          metadata.operation_id = operation;
        }
        fields.disabled = true;
        tell(progress, binary ? "正在上传文件，请保持页面打开…" : "正在提交…");
        try {
          const result = await api(review ? "review" : "submit", metadata, binary);
          if (current()) done(result);
        } catch (e) {
          fields.disabled = false;
          tell(progress, message(e), true);
        }
      });
      return form;
    }
    function notification(item) {
      const box = el("div", "actions");
      const progress = status();
      const retry = button("重新通知站长", async () => {
        if (retry.disabled || !current()) return;
        retry.disabled = true;
        tell(progress, "正在补发通知…");
        try {
          const result = await api("retry-notification", { id: item.id });
          const state = result.item?.notification_status || result.notification_status;
          if (state === "failed") throw new Error("通知未送达，请稍后重试。");
          retry.remove();
          tell(progress, state === "sent" ? "已通知站长。" : "已请求补发，请稍后刷新查看结果。");
        } catch (e) {
          retry.disabled = false;
          tell(progress, message(e), true);
        }
      });
      const failed = item.notification_status === "failed";
      tell(progress, failed ? "投稿已保存，站长通知未送达。" : "投稿已保存，正在等待发送通知。", failed);
      box.append(progress, retry);
      return box;
    }
    function entry(item, review, expand) {
      const row = el("details", "item");
      row.open = expand || (!review && (item.status === "gifted" || item.notification_status === "failed"));
      const head = el("summary");
      const top = el("div", "row");
      const state = item.status === "gifted" ? "gifted" : item.status === "declined" ? "declined" : "pending";
      const label = state === "gifted" ? (review ? "已回赠" : "已收到回赠") : state === "declined" ? "已退回" : "待审核";
      top.append(el("strong", "", item.title), el("span", "pill " + state, label));
      head.append(top, el("div", "meta", time(item.created_at)));
      const body = el("div", "body stack");
      row.append(head, body);
      if (review) body.append(el("p", "hint", [item.username, item.email].filter(Boolean).join(" · ")));
      if (item.description) body.append(el("p", "", item.description));
      if (item.link) body.append(share(item.link, "打开投稿链接"));
      if (item.filename) {
        body.append(el("p", "hint", item.filename + " · " + size(item.bytes)));
        if (review) body.append(downloadButton(item, false));
      }
      if (state === "pending") {
        if (["pending", "failed"].includes(item.notification_status)) body.append(notification(item));
        else if (item.notification_status === "sent") body.append(el("small", "", "已通知站长。"));
        else if (item.notification_status) body.append(el("small", "", "正在通知站长…"));
        if (review) body.append(formFor(item, result => {
          const updated = entry(result.item, true, true);
          row.replaceWith(updated);
          const feedback = status();
          tell(feedback, result.item.status === "gifted" ? "回赠已发放，投稿人可在本人账号中领取。" : "已退回投稿。");
          updated.append(feedback);
        }));
      } else {
        const detail = el("div", "gift stack");
        detail.append(el("h3", "", state === "gifted" ? "站长回赠" : "退回说明"), el("small", "", time(item.reviewed_at)));
        if (item.note) detail.append(el("p", "", item.note));
        else if (state === "declined") detail.append(el("p", "hint", "站长未填写退回原因。"));
        if (!review && state === "gifted" && item.gift) {
          if (item.gift.link) detail.append(share(item.gift.link, "领取回赠"));
          if (item.gift.filename) detail.append(el("p", "", item.gift.filename + " · " + size(item.gift.bytes)), downloadButton(item, true));
        }
        body.append(detail);
      }
      return row;
    }
    function collection(review, first) {
      const panel = el("section", "panel stack");
      const heading = el("div", "row section-head");
      const progress = status();
      const list = el("div", "stack");
      const more = button("加载更多", () => load(cursor));
      more.hidden = true;
      const exact = review && reviewId && reviewId !== "all";
      const refresh = button("刷新", () => load(""));
      const actions = el("div", "actions");
      if (exact) actions.append(link("全部投稿", "?review=all", "button"));
      actions.append(refresh);
      heading.append(el("h2", "", review ? "站长审核" : "我的投稿与回赠"), actions);
      panel.append(heading, el("p", "hint", "点击标题展开详情，时间均为北京时间。"), progress, list, more);
      const seen = new Set();
      let cursor;
      async function load(after, initial) {
        if (!current() || refresh.disabled) return;
        more.disabled = refresh.disabled = true;
        tell(progress, "正在读取…");
        const query = exact ? "?id=" + encodeURIComponent(reviewId) : after ? "?cursor=" + encodeURIComponent(after) : "";
        try {
          const page = initial || await api((review ? "reviews" : "mine") + query);
          if (!current()) return;
          if (!after) {
            seen.clear();
            list.replaceChildren();
          }
          if (!review && !initial) {
            if (page.eligible !== first.eligible || page.admin !== first.admin) return start();
            updateQuota(page);
          }
          for (const item of page.items) {
            if (seen.has(item.id) || (exact && item.id !== reviewId)) continue;
            seen.add(item.id);
            list.append(entry(item, review, !!exact));
          }
          cursor = !exact && page.next_cursor;
          more.hidden = !cursor;
          if (!seen.size && !cursor) list.append(el("p", "empty", exact ? "没有找到这份投稿。" : review ? "暂无投稿。" : "暂无投稿。提交后可以在这里查看审核结果。"));
          tell(progress, "");
        } catch (e) { tell(progress, message(e), true); }
        finally { more.disabled = refresh.disabled = false; }
      }
      load("", first);
      return panel;
    }

    const quota = el("div", "quota");
    function updateQuota(page) {
      remaining = page.remaining_bytes;
      const meter = el("progress");
      meter.max = limit;
      meter.value = page.used_bytes;
      meter.setAttribute("aria-label", "今日已上传文件大小");
      quota.replaceChildren(
        el("strong", "", "今天还可上传 " + size(remaining)), meter,
        el("p", "hint", page.day + " · 已用 " + size(page.used_bytes) + " / 100 MB。每天北京时间零点重置。")
      );
    }
    try {
      const mine = await api("mine");
      if (!current()) return;
      const content = el("div", "stack");
      const minePanel = el("div", mine.eligible ? "layout" : "stack");
      if (mine.eligible) {
        updateQuota(mine);
        const submission = el("section", "panel stack");
        submission.append(el("h2", "", "分享一份资料"), quota, formFor(null, result => {
          start(result.deduplicated ? "已找到这份投稿，无需重复提交。" : "投稿已保存，请在“我的投稿与回赠”中查看进度。");
        }));
        minePanel.append(submission);
      } else {
        minePanel.append(el("p", "hint", "投稿需持有有效的全站报告权限，且单次授权期限至少 6 个月（含长期授权）。你仍可查看已有投稿和领取回赠。"));
      }
      minePanel.append(collection(false, mine));
      if (mine.admin) {
        const tabs = el("nav", "actions");
        tabs.setAttribute("aria-label", "资料管理");
        const showMine = button("我的投稿", () => show(false));
        const showReviews = button("站长审核", () => show(true));
        tabs.append(showMine, showReviews);
        content.append(tabs);
        let reviewPanel;
        function show(review) {
          if (review && !reviewPanel) {
            reviewPanel = collection(true);
            content.append(reviewPanel);
          }
          minePanel.hidden = review;
          if (reviewPanel) reviewPanel.hidden = !review;
          showMine.setAttribute("aria-pressed", String(!review));
          showReviews.setAttribute("aria-pressed", String(review));
        }
        show(Boolean(reviewId) && !success);
      } else if (reviewId) content.append(el("p", "notice error", "仅站长可以审核投稿。"));
      content.append(minePanel);
      loading.replaceWith(content);
    } catch (e) {
      if (!current()) return;
      tell(loading, message(e), true);
      root.append(button("重试", () => start(success)));
    }
  }
  start();
})();`;
