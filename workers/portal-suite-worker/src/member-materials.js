// The account bucket is private. Only a committed record can authorize a download.
const ROOT = "_account/member-materials-v1";
const LIMIT = 100_000_000;
const LINK_ALTERNATIVE = "可改用百度网盘、Google Drive 或 Dropbox 等网盘链接。";
const PAGE = 20;
const MAX_JSON = 32_768;
const JSON_META = { contentType: "application/json; charset=utf-8", cacheControl: "private, no-store" };
const BLOB_META = { contentType: "application/octet-stream", cacheControl: "private, no-store" };
const UUID = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/iu;
const ID = /^\d{13}-[a-f0-9]{32}$/u;
const dateInBeijing = () => new Date(Date.now() + 8 * 3600_000).toISOString().slice(0, 10);
const recordKey = id => `${ROOT}/records/${id}`;
const historyPrefix = owner => `${ROOT}/mine/${owner}/`;
const usageKey = (owner, day) => `${ROOT}/daily/${owner}/${day}`;
const makeId = () => `${9999999999999 - Date.now()}-${crypto.randomUUID().replaceAll("-", "")}`;
const attachmentKey = (id, name) => `${ROOT}/attachments/${id}/${name}`;

class MaterialError extends Error {
  constructor(status, code, detail) {
    super(detail);
    this.status = status;
    this.code = code;
  }
}
function fail(status, code, detail) { throw new MaterialError(status, code, detail); }
function invalid(detail = "请检查投稿信息。") { fail(400, "INVALID_MATERIAL", detail); }
function missing() { fail(404, "NOT_FOUND", "没有找到这份资料。"); }
function busy() { fail(409, "BUSY", "操作进行中，请稍后重试。"); }
function checkedId(value) {
  if (typeof value !== "string" || !ID.test(value)) invalid("资料编号无效。");
  return value;
}

async function digest(value) {
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value));
  return Array.from(new Uint8Array(bytes), byte => byte.toString(16).padStart(2, "0")).join("");
}

export async function hasMaterialHistory(bucket, user) {
  if (!user?.id) return false;
  const prefix = historyPrefix(await digest(String(user.id)));
  const page = await bucket.list({ prefix, limit: 1 });
  return page.objects.some(({ key }) => key.startsWith(prefix) && ID.test(key.slice(prefix.length)));
}

async function read(bucket, key) {
  const obj = await bucket.get(key);
  if (!obj) return null;
  if (!obj.etag || obj.size > 2_097_152) throw new Error("Invalid material metadata");
  const row = JSON.parse(await obj.text());
  if (!row || typeof row !== "object" || Array.isArray(row)) throw new Error("Invalid material record");
  return { row, etag: obj.etag };
}

// A conditional write can succeed even when R2's reply is lost. Read back the
// unique receipt before deciding whether to refund bytes or discard an object.
async function write(bucket, key, row, previous = null) {
  const next = { ...row, revision: crypto.randomUUID() };
  const onlyIf = previous ? { etagMatches: previous.etag } : { etagDoesNotMatch: "*" };
  try {
    const stored = await bucket.put(key, JSON.stringify(next), { onlyIf, httpMetadata: JSON_META });
    return stored ? { row: next, etag: stored.etag } : null;
  } catch (error) {
    const observed = await read(bucket, key);
    if (observed?.row.revision === next.revision) return observed;
    throw error;
  }
}

async function readJson(request) {
  if (!request.body) invalid();
  if (Number(request.headers.get("Content-Length")) > MAX_JSON) fail(413, "METADATA_SIZE", "填写的信息过长。");
  const reader = request.body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let size = 0, content = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > MAX_JSON) fail(413, "METADATA_SIZE", "填写的信息过长。");
      content += decoder.decode(value, { stream: true });
    }
    return JSON.parse(content + decoder.decode());
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

async function input(request, allowFile = true) {
  const type = (request.headers.get("Content-Type") || "").split(";")[0].trim().toLowerCase();
  let bytes = 0, data;
  try {
    if (type === "application/octet-stream" && allowFile) {
      const length = request.headers.get("Content-Length");
      if (!length || !/^\d+$/u.test(length)) fail(411, "LENGTH_REQUIRED", "上传文件需要明确文件大小。");
      bytes = Number(length);
      if (bytes >= LIMIT) fail(413, "FILE_TOO_LARGE", "单个文件必须小于 100 MB。" + LINK_ALTERNATIVE);
      if (!bytes || !request.body) invalid("请上传非空文件。");
      const header = request.headers.get("X-Material-Metadata") || "";
      if (header.length > MAX_JSON || !/^[\w-]+={0,2}$/u.test(header)) invalid();
      const raw = atob(header.replaceAll("-", "+").replaceAll("_", "/"));
      data = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(Uint8Array.from(raw, ch => ch.charCodeAt(0))));
    } else if (type === "application/json") {
      data = await readJson(request);
    } else {
      fail(415, "CONTENT_TYPE", "不支持的提交格式。");
    }
  } catch (error) {
    if (error instanceof MaterialError) throw error;
    invalid("提交信息格式无效。");
  }
  if (!data || typeof data !== "object" || Array.isArray(data)) invalid();
  return { data, bytes };
}

function field(value = "", limit, required = false) {
  if (typeof value !== "string") invalid();
  const text = value.trim();
  if ((required && !text) || text.length > limit || /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f\uD800-\uDFFF]/u.test(text)) invalid();
  return text;
}

function material(data, bytes, required = true) {
  const link = field(data.link, 2048);
  const filename = field(data.filename, 255);
  if (Boolean(filename) !== Boolean(bytes) || (Number(Boolean(link)) + Number(Boolean(filename))) !== Number(required)) {
    invalid(required ? "请提供一个网盘链接或上传一个文件。" : "未通过的投稿不能附带赠品。");
  }
  if (filename && (/[\r\n\t/\\\u202a-\u202e\u2066-\u2069]/u.test(filename) || /^\.+$/u.test(filename))) invalid("文件名无效。");
  if (link) {
    let url;
    try { url = new URL(link); } catch { invalid("请输入有效的 HTTPS 网盘链接。"); }
    if (!/^https:\/\/[^/\\]/iu.test(link) || url.protocol !== "https:" || !url.hostname || url.username || url.password || /[\s\\]/u.test(link)) {
      invalid("请输入有效的 HTTPS 网盘链接。");
    }
  }
  return { link, filename, bytes };
}

function item(record) {
  const { id, title, description, link, filename, bytes, status, created_at, username, email, reviewed_at, note, gift, notification_status } = record;
  return { id, title, description, link, filename, bytes, status, created_at, username, email, reviewed_at, note,
    gift: { link: gift.link, filename: gift.filename, bytes: gift.bytes }, notification_status };
}

function daily(snapshot) {
  if (!snapshot) return { used: 0, holds: {} };
  const { used, holds } = snapshot.row;
  if (!Number.isSafeInteger(used) || used < 0 || used > LIMIT || !holds || typeof holds !== "object" || Array.isArray(holds)) {
    throw new Error("Invalid daily quota");
  }
  return { used, holds };
}

// The total includes in-flight uploads. A receipt belongs to exactly one attempt,
// so a failed writer cannot refund another request or unwind a committed upload.
async function quota(bucket, key, id, attempt, bytes, action) {
  for (let i = 0; i < 8; i++) {
    const current = await read(bucket, key);
    const state = daily(current);
    const held = state.holds[id];
    if (action === "reserve") {
      if (held === attempt) return;
      if (held) busy();
      if (state.used + bytes > LIMIT) fail(429, "DAILY_LIMIT", "今日上传剩余额度不足，北京时间零点重置。" + LINK_ALTERNATIVE);
      state.used += bytes;
      state.holds[id] = attempt;
    } else {
      if (held !== attempt) return;
      delete state.holds[id];
      if (action === "refund") state.used -= bytes;
    }
    try {
      if (await write(bucket, key, state, current)) return;
    } catch (error) {
      // A following quota update may already have replaced the write receipt.
      // Retry against the per-attempt hold, never the stale total.
      if (i >= 2) throw error;
    }
  }
  busy();
}

async function upload(request, bucket, key, bytes) {
  // Preserve the original fixed-length request stream for R2 and backpressure.
  // R2 returns the actual number of bytes stored, even for a streaming upload.
  const stored = await bucket.put(key, request.body, { httpMetadata: BLOB_META, onlyIf: { etagDoesNotMatch: "*" } });
  if (!stored) busy();
  if (stored.size !== bytes) invalid("文件大小与上传声明不一致，请重新上传。");
}

async function notifyOnce(bucket, snapshot, notify) {
  const record = snapshot.row;
  if (!["pending", "failed"].includes(record.notification_status)) return record;
  const key = recordKey(record.id);
  const claim = await write(bucket, key, { ...record, notification_status: "sending" }, snapshot);
  if (!claim) return (await read(bucket, key)).row;
  let notification_status = "sent";
  try { await notify(item(claim.row)); } catch { notification_status = "failed"; }
  let active = claim;
  // A simultaneous review must survive the notification result.
  for (let i = 0; i < 4; i++) {
    if (active.row.notification_status !== "sending") return active.row;
    const updated = await write(bucket, key, { ...active.row, notification_status }, active).catch(() => null);
    if (updated) return updated.row;
    active = await read(bucket, key);
  }
  return active.row;
}

async function finishSubmission(bucket, owner, saved, notify, deduplicated) {
  const { id } = saved.row;
  if (saved.row.owner !== owner) missing();
  // Only committed submissions have a history entry. An idempotent retry
  // repairs a missing locator if storage failed between these two writes.
  await write(bucket, historyPrefix(owner) + id, { id });
  const result = await notifyOnce(bucket, saved, notify).catch(() => saved.row);
  return { item: item(result), deduplicated };
}

async function publishSubmission(request, ctx, owner) {
  const { bucket, user, notify } = ctx;
  const { data, bytes } = await input(request);
  if (typeof data.operation_id !== "string" || !UUID.test(data.operation_id)) invalid("请求编号无效。");
  const title = field(data.title, 120, true);
  if (/[\r\n\t]/u.test(title)) invalid("标题不能包含换行。");
  const content = { title, description: field(data.description, 2000), ...material(data, bytes) };
  const fingerprint = await digest(JSON.stringify(content));
  const operation = `${ROOT}/operations/${owner}/${data.operation_id.toLowerCase()}`;
  const claim = await write(bucket, operation, { id: makeId(), fingerprint }) || await read(bucket, operation);
  if (claim.row.fingerprint !== fingerprint) fail(409, "OPERATION_CONFLICT", "提交信息已更改，请使用新的请求编号。");
  const id = checkedId(claim.row.id);
  const key = recordKey(id);
  const existing = await read(bucket, key);
  if (existing) return finishSubmission(bucket, owner, existing, notify, true);

  const attempt = crypto.randomUUID();
  const quotaKey = usageKey(owner, dateInBeijing());
  const file = bytes ? attachmentKey(id, attempt) : "";
  const record = { id, owner, username: user.username, email: user.email, ...content, file,
    status: "pending", created_at: new Date().toISOString(), reviewed_at: "", note: "",
    gift: { link: "", bytes: 0, filename: "" }, notification_status: "pending" };
  let saved, committed = false, uncertain = false;
  if (bytes) await quota(bucket, quotaKey, id, attempt, bytes, "reserve");
  try {
    if (bytes) await upload(request, bucket, file, bytes);
    try {
      saved = await write(bucket, key, record);
    } catch (error) {
      uncertain = true;
      saved = await read(bucket, key);
      uncertain = false;
      if (!saved) throw error;
    }
    if (saved && saved.row.file === file) committed = true;
  } finally {
    if (bytes && !uncertain) {
      if (!committed) await bucket.delete(file).catch(() => {});
      await quota(bucket, quotaKey, id, attempt, bytes, committed ? "commit" : "refund");
    }
  }
  if (!saved) saved = await read(bucket, key);
  return finishSubmission(bucket, owner, saved, notify, !committed);
}

async function review(request, bucket) {
  const { data, bytes } = await input(request);
  const id = checkedId(data.id);
  const decision = data.decision;
  if (!["gifted", "declined"].includes(decision)) invalid("请选择审核结果。");
  const note = field(data.note, 1000);
  const gift = material(data, bytes, decision === "gifted");
  const key = recordKey(id);
  let current = await read(bucket, key);
  if (!current) missing();
  const attempt = crypto.randomUUID();
  const file = bytes ? attachmentKey(id, attempt) : "";
  let committed = false, uncertain = false, uploaded = false;
  try {
    for (let i = 0; i < 6; i++) {
      if (current.row.status !== "pending") fail(409, "ALREADY_REVIEWED", "这份投稿已审核。");
      if (bytes && !uploaded) {
        uploaded = true;
        await upload(request, bucket, file, bytes);
      }
      const result = { ...current.row, status: decision, note, reviewed_at: new Date().toISOString(),
        gift: { ...gift, file }, review_id: attempt };
      let saved;
      try {
        saved = await write(bucket, key, result, current);
      } catch (error) {
        uncertain = true;
        saved = await read(bucket, key);
        uncertain = false;
        if (saved?.row.review_id !== attempt) throw error;
      }
      if (saved) {
        committed = true;
        return item(saved.row);
      }
      current = await read(bucket, key);
    }
    busy();
  } finally {
    if (uploaded && !committed && !uncertain) await bucket.delete(file).catch(() => {});
  }
}

async function list(bucket, url, owner = "") {
  if (!owner && url.searchParams.has("id")) {
    const current = await read(bucket, recordKey(checkedId(url.searchParams.get("id"))));
    return { items: current ? [item(current.row)] : [], next_cursor: "" };
  }
  const prefix = owner ? historyPrefix(owner) : `${ROOT}/records/`;
  const cursor = url.searchParams.get("cursor") || "";
  if (cursor.length > 4096) invalid("无效的分页标记。");
  const result = await bucket.list({ prefix, limit: PAGE, ...(cursor ? { cursor } : {}) });
  const rows = await Promise.all(result.objects.map(async ({ key }) => {
    if (!key.startsWith(prefix)) return null;
    const id = key.slice(prefix.length);
    if (!ID.test(id)) return null;
    const current = await read(bucket, recordKey(id));
    if (!current || current.row.id !== id || (owner && current.row.owner !== owner)) return null;
    return item(current.row);
  }));
  return { items: rows.filter(Boolean), next_cursor: result.truncated ? result.cursor : "" };
}

async function download(bucket, id, owner, isGift, respond) {
  const current = await read(bucket, recordKey(id));
  if (!current || (isGift && (current.row.owner !== owner || current.row.status !== "gifted"))) missing();
  const { filename, bytes, file } = isGift ? current.row.gift : current.row;
  if (!filename || !file || !file.startsWith(attachmentKey(id, "")) || !bytes) missing();
  const blob = await bucket.get(file);
  if (!blob || blob.size !== bytes) missing();
  const fallback = filename.replace(/[^A-Za-z0-9_. -]/gu, "_");
  const encoded = encodeURIComponent(filename).replace(/['()*]/gu, ch => "%" + ch.charCodeAt(0).toString(16).toUpperCase());
  const headers = new Headers(respond(200, {}).headers);
  headers.set("Content-Type", "application/octet-stream");
  headers.set("Content-Length", String(bytes));
  headers.set("Content-Disposition", `attachment; filename="${fallback}"; filename*=UTF-8''${encoded}`);
  headers.set("Cache-Control", "private, no-store, max-age=0");
  headers.set("Content-Security-Policy", "default-src 'none'; sandbox");
  headers.set("X-Content-Type-Options", "nosniff");
  headers.set("Referrer-Policy", "no-referrer");
  return new Response(blob.body, { headers });
}

export async function handleMemberMaterials(request, env, ctx) {
  const { user, eligible, admin, bucket, notify, respond } = ctx;
  try {
    if (!user?.id) fail(401, "AUTH_REQUIRED", "请先登录。");
    const url = new URL(request.url);
    const action = /^\/(?:api\/)?member-materials\/([a-z-]+)$/u.exec(url.pathname)?.[1];
    if (!["mine", "submit", "reviews", "file", "review", "gift", "retry-notification"].includes(action)) missing();
    const post = ["submit", "review", "retry-notification"].includes(action);
    if (request.method !== (post ? "POST" : "GET")) fail(405, "METHOD_NOT_ALLOWED", "请求方式不正确。");
    if (["reviews", "review", "file"].includes(action) && !admin) fail(403, "ADMIN_REQUIRED", "仅站长可审核投稿。");
    if (action === "submit" && !eligible) fail(403, "MEMBERSHIP_REQUIRED", "当前账号没有投稿权限。");
    const owner = await digest(String(user.id));
    const success = body => respond(200, { ok: true, ...body });
    if (action === "mine") {
      const day = dateInBeijing();
      const [page, usage] = await Promise.all([list(bucket, url, owner), read(bucket, usageKey(owner, day))]);
      const used_bytes = daily(usage).used;
      return success({ eligible: Boolean(eligible), admin: Boolean(admin), used_bytes, remaining_bytes: LIMIT - used_bytes, day, ...page });
    }
    if (action === "submit") return success(await publishSubmission(request, ctx, owner));
    if (action === "reviews") return success(await list(bucket, url));
    if (action === "review") return success({ item: await review(request, bucket) });
    if (action === "retry-notification") {
      const { data } = await input(request, false);
      const current = await read(bucket, recordKey(checkedId(data.id)));
      if (!current || (!admin && current.row.owner !== owner)) missing();
      return success({ item: item(await notifyOnce(bucket, current, notify)) });
    }
    return await download(bucket, checkedId(url.searchParams.get("id")), owner, action === "gift", respond);
  } catch (error) {
    if (error instanceof MaterialError) return respond(error.status, { ok: false, code: error.code, detail: error.message });
    return respond(503, { ok: false, code: "MATERIAL_STORAGE", detail: "资料服务暂时不可用，请稍后重试。" });
  }
}
