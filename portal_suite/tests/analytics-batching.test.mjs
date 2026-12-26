import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";
import worker from "../../workers/portal-suite-worker/src/index.js";

const clientSource = await readFile(new URL("../site_src/assets/analytics.js", import.meta.url), "utf8");
const tick = () => new Promise((resolve) => setImmediate(resolve));

function browser({ configPromise, fetchResult } = {}) {
  const calls = [];
  const values = new Map();
  const listeners = new Map();
  const window = {
    document: {
      readyState: "complete",
      body: { dataset: { page: "index", analyticsAuto: "manual" } },
      referrer: "",
      addEventListener(name, fn) { listeners.set(name, fn); },
    },
    addEventListener(name, fn) { listeners.set(name, fn); },
    location: { pathname: "/", search: "", origin: "https://portal.example.invalid" },
    localStorage: {
      getItem(key) { return values.get(key) || null; },
      setItem(key, value) { values.set(key, String(value)); },
    },
    navigator: { language: "zh-CN", userAgent: "test-browser" },
    async fetch(url, init = {}) {
      calls.push({ url, ...init });
      if (url === "/data/config.json") {
        if (configPromise) await configPromise;
        return { ok: true, json: async () => ({ worker_base_url: "/api" }) };
      }
      return fetchResult ? fetchResult() : { ok: true };
    },
  };
  vm.runInNewContext(clientSource, { window, URL, URLSearchParams, TextEncoder });
  return {
    window, calls, values, listeners,
    track: window.PortalSuiteAnalytics.track,
    posts: () => calls.filter((call) => call.method === "POST"),
  };
}

function storedEvents(value) {
  return value.schema === "portal-analytics-batch-v1" ? value.events : [value];
}

function events(call) {
  const body = JSON.parse(call.body);
  return body.events || [body];
}

test("membership funnel events survive client batching and Worker ingestion without form contents", async () => {
  const client = browser();
  const actions = ["cta_impression", "cta_click", "form_impression", "form_open", "form_start", "form_submit", "submitted", "deduplicated", "form_error", "form_abandon"];
  for (const action of actions) {
    const payload = client.window.PortalSuiteAnalytics.membershipRequestPayload(action, {}, {
      placement: "report_landing", request_kind: "membership", report_id: "a".repeat(24), report_title: "private-contact",
    });
    assert.equal(payload?.action, action);
    assert.equal(payload?.placement, "report_landing");
    assert.equal(payload?.report_title, undefined);
  }
  const outcomes = await Promise.all(actions.map((action, index) => client.track("membership_request", {
    action, request_kind: "membership", measurement_version: "membership-v1",
    placement: "report_landing", status: "guest", error: "validation_email",
    journey_sequence: index + 1,
    requester_email: "private-form@example.invalid", contact_value: "private-contact",
    note: "private-note", query: "private-note", report_title: "private-contact",
    target: "private-contact", contact_channel: "private-contact",
  })));
  assert.ok(outcomes.every(Boolean), "the common client must accept membership events");
  const writes = new Map();
  for (const post of client.posts()) {
    const response = await worker.fetch(new Request("https://worker.test/analytics", {
      method: "POST", headers: { "Content-Type": "application/json", Origin: "https://portal.example.invalid" }, body: post.body,
    }), {
      ALLOWED_ORIGIN: "https://portal.example.invalid",
      REPORT_BUCKET: { async put(key, value) { writes.set(key, JSON.parse(value)); } },
    });
    assert.equal(response.status, 204, "the Worker must accept the same public event contract");
  }
  const archived = [...writes].filter(([key]) => key.startsWith("_analytics/events/")).flatMap(([, value]) => storedEvents(value));
  assert.deepEqual(archived.map((row) => row.action).sort(), [...actions].sort());
  assert.ok(archived.every((row) => row.request_kind === "membership" && row.measurement_version === "membership-v1" && row.session_id));
  assert.ok(archived.every((row) => row.placement === "report_landing"));
  assert.ok(archived.every((row) => row.journey_sequence === actions.indexOf(row.action) + 1));
  assert.doesNotMatch(JSON.stringify(archived), /private-form|private-contact|private-note/);
});

test("membership ingestion rejects arbitrary labels and keeps other analytics semantics", async () => {
  const writes = [];
  const response = await worker.fetch(new Request("https://worker.test/analytics", {
    method: "POST", headers: { "Content-Type": "application/json", Origin: "https://portal.example.invalid" },
    body: JSON.stringify({ events: [
      { type: "membership_request", visitor_id: "visitor", session_id: "session", path: "/?token=secret", query: "private-note", data: {
        action: "private-note", request_kind: "private-note", measurement_version: "private-note",
        placement: "private-note", status: "private-note", error: "private-note", query: "private-note",
      } },
      { type: "search", data: { query: "research", action: "search" } },
    ] }),
  }), {
    ALLOWED_ORIGIN: "https://portal.example.invalid",
    REPORT_BUCKET: { async put(key, value) { if (key.startsWith("_analytics/events/")) writes.push(...storedEvents(JSON.parse(value))); } },
  });
  assert.equal(response.status, 204);
  const form = writes.find((row) => row.type === "membership_request");
  for (const key of ["action", "request_kind", "measurement_version", "placement", "status", "error", "query"]) assert.equal(form[key], "");
  assert.equal(form.path, "/");
  assert.doesNotMatch(JSON.stringify(form), /private-note|secret/);
  assert.equal(writes.find((row) => row.type === "search").query, "research");
});

test("report landing sequence only accepts bounded integers for membership events on the enabled placement", async () => {
  const base = { action: "form_open", measurement_version: "membership-v1", placement: "report_landing", request_kind: "membership" };
  const invalid = [
    ...[0, -1, 1.5, "4", 1_000_001, true].map(journey_sequence => ({ ...base, journey_sequence })),
    { ...base, journey_sequence: 4, request_kind: "access" }, { ...base, journey_sequence: 4, placement: "account" },
    { ...base, journey_sequence: 4, measurement_version: "unknown" },
  ];
  const writes = [];
  const response = await worker.fetch(new Request("https://worker.test/analytics", {
    method: "POST", headers: { "Content-Type": "application/json", Origin: "https://portal.example.invalid" },
    body: JSON.stringify({ events: invalid.map(data => ({ type: "membership_request", visitor_id: "visitor", session_id: "session", data })) }),
  }), { ALLOWED_ORIGIN: "https://portal.example.invalid",
    REPORT_BUCKET: { async put(key, value) { if (key.startsWith("_analytics/events/")) writes.push(...storedEvents(JSON.parse(value))); } } });
  assert.equal(response.status, 204);
  assert.equal(writes.length, invalid.length);
  assert.ok(writes.every(row => !Object.hasOwn(row, "journey_sequence")));
});

test("12 popular impressions use one POST and preserve each event's attribution", async () => {
  const client = browser();
  const outcomes = await Promise.all(Array.from({ length: 12 }, (_, index) => client.track(
    "report_chat_interaction", { action: "popular_impression", question_hash: `question-${index}`, item_count: 12 },
  )));
  assert.ok(outcomes.every(Boolean));
  assert.equal(client.posts().length, 1);
  const sent = events(client.posts()[0]);
  assert.equal(sent.length, 12);
  assert.deepEqual(sent.map((item) => item.data.question_hash), Array.from({ length: 12 }, (_, i) => `question-${i}`));
  assert.equal(new Set(sent.map((item) => item.session_id)).size, 1);
  assert.ok(sent.every((item) => item.visitor_id && item.client_ts && item.path === "/"));
});

test("batching obeys both event-count and UTF-8 body limits without dropping accepted events", async () => {
  const client = browser();
  assert.ok((await Promise.all(Array.from({ length: 45 }, (_, i) => client.track("search", { query: `query-${i}` })))).every(Boolean));
  assert.deepEqual(client.posts().map((call) => events(call).length), [20, 20, 5]);

  const unicode = browser();
  const outcomes = await Promise.all(Array.from({ length: 8 }, () => unicode.track("search", { query: "研究".repeat(500) })));
  assert.ok(outcomes.every(Boolean));
  assert.ok(unicode.posts().length > 1, "byte-size limit must split batches before the 20-event limit");
  assert.equal(unicode.posts().flatMap(events).length, 8);
  assert.ok(unicode.posts().every((call) => new TextEncoder().encode(call.body).byteLength <= 24 * 1024));
});

test("events queued around login and logout never share or change authorization", async () => {
  let resolveConfig;
  const client = browser({ configPromise: new Promise((resolve) => { resolveConfig = resolve; }) });
  const anonymous = client.track("page_view", { page: "index" });
  client.values.set("portal_auth_session", JSON.stringify({ token: "account-a" }));
  const loggedIn = client.track("account_auth", { action: "login" });
  client.values.delete("portal_auth_session");
  const loggedOut = client.track("account_auth", { action: "logout" });
  resolveConfig();
  assert.deepEqual(await Promise.all([anonymous, loggedIn, loggedOut]), [true, true, true]);
  assert.deepEqual(client.posts().map((call) => call.headers.Authorization), [undefined, "Bearer account-a", undefined]);
  assert.equal(await client.track("page_view", { page: "index" }), false, "batching must retain page-view deduplication");
});

test("pagehide and visibilitychange synchronously flush pending events once before config resolves", async () => {
  let resolveConfig;
  const client = browser({ configPromise: new Promise((resolve) => { resolveConfig = resolve; }) });
  const tracked = [client.track("search", { query: "one" }), client.track("search", { query: "two" })];
  await tick();
  assert.equal(client.posts().length, 0);
  client.listeners.get("pagehide")();
  assert.equal(client.posts().length, 1, "keepalive request must start before the lifecycle callback returns");
  assert.equal(client.posts()[0].keepalive, true);
  client.window.document.visibilityState = "hidden";
  client.listeners.get("visibilitychange")();
  resolveConfig();
  assert.deepEqual(await Promise.all(tracked), [true, true]);
  await tick();
  assert.equal(client.posts().length, 1, "the regular flush must not duplicate the lifecycle flush");
});

test("pending queue is bounded while config stalls and rejected page views can be attempted later", async () => {
  let resolveConfig;
  const client = browser({ configPromise: new Promise((resolve) => { resolveConfig = resolve; }) });
  const tracked = Array.from({ length: 200 }, () => client.track("search", { query: "x".repeat(400) }));
  assert.equal(await client.track("page_view", { page: "index" }), false);
  resolveConfig();
  const results = await Promise.all(tracked);
  const accepted = results.filter(Boolean).length;
  assert.ok(accepted > 0 && accepted <= 100);
  assert.equal(client.posts().flatMap(events).length, accepted);
  assert.equal(await client.track("page_view", { page: "index" }), true);
});

test("oversized events and non-success responses report failure without automatic retries", async () => {
  const client = browser({ fetchResult: () => ({ ok: false }) });
  assert.equal(await client.track("search", { query: "界".repeat(9000) }), false);
  assert.equal(client.posts().length, 0);
  assert.equal(await client.track("search", { query: "normal" }), false);
  await tick();
  assert.equal(client.posts().length, 1);
});

test("unsupported client audit events cannot poison a valid event batch", async () => {
  const client = browser();
  const outcomes = await Promise.all([
    client.track("search", { query: "valid" }),
    client.track("report_chat", { action: "submit" }),
    client.track("page_view", { page: "index" }),
  ]);
  assert.deepEqual(outcomes, [true, false, true]);
  assert.equal(client.posts().length, 1);
  assert.deepEqual(events(client.posts()[0]).map((event) => event.type), ["search", "page_view"]);
  const bucket = storage();
  assert.equal((await post(client.posts()[0].body, bucket)).status, 204);
  assert.equal(bucket.writes.size, 2);
});

test("client event allowlist stays aligned with the Worker's public ingestion contract", async () => {
  const workerSource = await readFile(new URL("../../workers/portal-suite-worker/src/index.js", import.meta.url), "utf8");
  const types = [...workerSource.match(/const PUBLIC_ANALYTICS_EVENT_TYPES = new Set\(\[([\s\S]*?)\]\);/u)[1].matchAll(/"([a-z_]+)"/gu)].map((match) => match[1]);
  const client = browser();
  const outcomes = await Promise.all(types.map((type) => client.track(type, { action: "test" })));
  assert.ok(outcomes.every(Boolean));
  assert.deepEqual(client.posts().flatMap(events).map((event) => event.type), types);
});

function storage() {
  const writes = new Map();
  const reads = [];
  const seeded = new Map();
  let active = 0;
  let peak = 0;
  return {
    writes, reads, seeded,
    get peak() { return peak; },
    async get(key) {
      reads.push(key);
      if (!seeded.has(key)) return null;
      return { json: async () => seeded.get(key), text: async () => JSON.stringify(seeded.get(key)) };
    },
    async put(key, value) {
      active += 1;
      peak = Math.max(peak, active);
      await tick();
      writes.set(key, JSON.parse(String(value)));
      active -= 1;
    },
  };
}

function post(body, bucket, { origin = "https://portal.example.invalid", headers = {} } = {}) {
  return worker.fetch(new Request("https://worker.test/analytics", {
    method: "POST",
    headers: { "content-type": "application/json", origin, "CF-Connecting-IP": "203.0.113.8", ...headers },
    body: typeof body === "string" ? body : JSON.stringify(body),
  }), { REPORT_BUCKET: bucket, ACCOUNT_STORE_MODE: "r2", MASTER_KEY: "analytics-test-secret", ALLOWED_ORIGIN: "https://portal.example.invalid" });
}

test("batch endpoint preserves sanitized event IDs in packets of up to ten with identical mirrors", async () => {
  const bucket = storage();
  const response = await post({ events: Array.from({ length: 12 }, (_, i) => ({
    type: "report_chat_interaction", visitor_id: "visitor-a", session_id: "session-a", path: "/?private=1",
    data: { action: "popular_impression", question_hash: `question-${i}`, query: "private question" },
  })) }, bucket);
  assert.equal(response.status, 204);
  assert.equal(bucket.writes.size, 4);
  const packs = [...bucket.writes].filter(([key]) => key.startsWith("_analytics/events/"));
  assert.deepEqual(packs.map(([, packet]) => packet.events.length).sort((a,b) => a-b), [2, 10]);
  for (const [key, packet] of packs) {
    assert.deepEqual(packet, bucket.writes.get(key.replace("_analytics/", "_analytics_backup/")));
    assert.ok(packet.events.every(event => event.date === packet.events[0].date));
  }
  const primary = [...bucket.writes].filter(([key]) => key.startsWith("_analytics/events/")).flatMap(([, value]) => storedEvents(value));
  assert.equal(new Set(primary.map((item) => item.id)).size, 12);
  assert.deepEqual(new Set(primary.map((item) => item.question_hash)), new Set(Array.from({ length: 12 }, (_, i) => `question-${i}`)));
  assert.ok(primary.every((event) => event.query === "" && event.path === "/" && event.user === null));
  assert.equal(new Set(primary.map((event) => event.visitor_id)).size, 1);
  assert.notEqual(primary[0].visitor_id, "visitor-a");
  assert.ok(bucket.peak <= 8, "at most four events (two objects each) are written concurrently");
});

test("batch identity is resolved once from the signed request and ignores forged event users", async () => {
  const bucket = storage();
  const user = { id: "user-batch", username: "batch-user", email: "batch@example.invalid", role: "member" };
  bucket.seeded.set("_account/users/username/batch-user", user);
  const now = Math.floor(Date.now() / 1000);
  const body = Buffer.from(JSON.stringify({ kind: "user", sub: user.id, username: user.username, email: user.email, iat: now, exp: now + 3600 })).toString("base64url");
  const signature = createHmac("sha256", "analytics-test-secret").update(`portal:account-token:v1:${body}`).digest("base64url");
  const response = await post({ events: Array.from({ length: 12 }, () => ({
    type: "page_view", user: { id: "forged", role: "super" }, data: { page: "index", user: { id: "forged" } },
  })) }, bucket, { headers: { Authorization: `Bearer ${body}.${signature}` } });
  assert.equal(response.status, 204);
  assert.equal(bucket.reads.filter((key) => key === "_account/users/username/batch-user").length, 1);
  assert.ok([...bucket.writes.values()].flatMap(storedEvents).every((event) => event.user && event.user.id === user.id));
});

test("batch validation rejects all malformed, oversized, unsupported and foreign requests before writes", async () => {
  for (const body of [
    { events: [] }, { events: {} }, { events: [null] }, { events: [[{ type: "page_view" }]] },
    { events: [{ type: "page_view" }, { type: "report_chat" }] },
    { events: [{ type: "page_view", events: [{ type: "page_view" }] }] },
    { events: Array.from({ length: 21 }, () => ({ type: "page_view" })) },
  ]) {
    const bucket = storage();
    assert.equal((await post(body, bucket)).status, 400);
    assert.equal(bucket.writes.size, 0);
    assert.equal(bucket.reads.length, 0);
  }
  const bucket = storage();
  assert.equal((await post({ events: [{ type: "page_view" }] }, bucket, { origin: "https://foreign.invalid" })).status, 403);
  assert.equal((await post({ events: [{ type: "search", data: { query: "界".repeat(9000) } }] }, bucket)).status, 413);
  assert.equal((await post("{}", bucket, { headers: { "Content-Length": String(24 * 1024 + 1) } })).status, 413);
  assert.equal(bucket.writes.size, 0);
});

test("single-event clients remain compatible and invalid authorization cannot inject an identity", async () => {
  const bucket = storage();
  const response = await post({ type: "page_view", visitor_id: "visitor-single", data: { page: "privacy" }, user: { id: "forged" } }, bucket, {
    headers: { Authorization: "Bearer invalid" },
  });
  assert.equal(response.status, 204);
  assert.equal(bucket.writes.size, 2);
  const [event] = bucket.writes.values();
  assert.equal(event.type, "page_view");
  assert.equal(event.page, "privacy");
  assert.equal(event.user, null);
});


test("journey events survive browser batching and private course/form fields never reach storage", async () => {
  const client = browser();
  const samples = [
    { placement: "course_full", action: "request_result", status: "deduplicated", deduplicated: true, acknowledgement_status: "unknown" },
    { placement: "feedback", action: "result", status: "success", acknowledgement_status: "provider_accepted" },
    { placement: "report_discussion", action: "comment_result", status: "success", report_id: "public-report-1" },
    { placement: "english_commentary", action: "read_error", status: "denied", error: "auth", report_id: "20261001-aaaaaaaaaaaaaaaa" },
  ];
  assert.ok((await Promise.all(samples.map(data => client.track("journey_interaction", {
    measurement_version: "journey-v1", ...data,
    email: "PRIVATE-email", message: "PRIVATE-message", report_title: "PRIVATE-filename", material_id: "PRIVATE-material",
    query: "PRIVATE-search", target: "PRIVATE-folder", directory_item_id: "PRIVATE-course-id",
  })))).every(Boolean));
  const saved = [];
  for (const post of client.posts()) {
    const res = await worker.fetch(new Request("https://worker.test/analytics", {
      method: "POST", headers: { "Content-Type": "application/json", Origin: "https://portal.example.invalid" }, body: post.body,
    }), { ALLOWED_ORIGIN: "https://portal.example.invalid", REPORT_BUCKET: { async put(key, value) { if (key.startsWith("_analytics/events/")) saved.push(...storedEvents(JSON.parse(value))); } } });
    assert.equal(res.status, 204);
  }
  assert.equal(saved.length, 4);
  for (const sample of samples) {
    const found = saved.find(event => event.placement === sample.placement);
    for (const [key, value] of Object.entries(sample)) assert.equal(found[key], value);
    assert.equal(found.measurement_version, "journey-v1"); assert.ok(found.session_id);
    assert.equal(found.duration_ms, null); assert.equal(found.result_count, null);
  }
  assert.doesNotMatch(JSON.stringify(saved), /PRIVATE-/);
});

test("journey normalization cannot bypass allowlists and client cannot forge email provider audit", async () => {
  const saved = [];
  const env = { ALLOWED_ORIGIN: "https://portal.example.invalid", REPORT_BUCKET: { async put(key, value) { if (key.startsWith("_analytics/events/")) saved.push(...storedEvents(JSON.parse(value))); } } };
  const send = payload => worker.fetch(new Request("https://worker.test/analytics", {
    method: "POST", headers: { "Content-Type": "application/json", Origin: "https://portal.example.invalid" }, body: JSON.stringify(payload),
  }), env);
  for (const type of [{ type: " JOURNEY_INTERACTION " }, {}]) {
    assert.equal((await send({ ...type, path: "/course-full.html?password=PRIVATE-password", query: "PRIVATE-query", data: {
      type: "journey_interaction", placement: "course_full", action: "PRIVATE-label", status: "PRIVATE-label", error: "PRIVATE-error",
      report_id: "PRIVATE-course-id", source: "PRIVATE-label", request_kind: "PRIVATE-label", measurement_version: "PRIVATE-label",
      duration_ms: -1, result_count: "PRIVATE-label", count: NaN, body: "PRIVATE-body",
    } })).status, 204);
  }
  assert.equal(saved.length, 2);
  for (const event of saved) {
    assert.equal(event.type, "journey_interaction"); assert.equal(event.path, "/course-full.html");
    for (const field of ["action", "status", "error", "report_id", "source", "request_kind", "measurement_version", "query"]) assert.equal(event[field], "");
    for (const field of ["duration_ms", "result_count", "count"]) assert.equal(event[field], null);
  }
  assert.doesNotMatch(JSON.stringify(saved), /PRIVATE-/);
  assert.equal((await send({ type: "form_confirmation", data: { action: "provider_result", status: "provider_accepted" } })).status, 400);
  assert.equal(saved.length, 2);
});

test("registration keeps coarse first entry and recent guide independently from the signup session", async () => {
  const bucket = storage();
  const origin = "https://portal.example.invalid";
  const user = { id: "test-member", username: "member", email: "member@example.invalid", role: "member" };
  bucket.seeded.set("_account/users/username/member", user);
  const now = Math.floor(Date.now() / 1000);
  const body = Buffer.from(JSON.stringify({ kind: "user", sub: user.id, username: user.username, email: user.email, iat: now, exp: now + 900 })).toString("base64url");
  const sig = createHmac("sha256", "analytics-test-secret").update("portal:account-token:v1:" + body).digest("base64url");
  const send = async (payload, cookie = "", auth = false) => worker.fetch(new Request(origin + "/api/analytics", {
    method: "POST", headers: {
      "content-type": "application/json", origin, cookie, ...(auth ? { Authorization: "Bearer " + body + "." + sig } : {}),
    }, body: JSON.stringify(payload),
  }), { REPORT_BUCKET: bucket, ACCOUNT_STORE_MODE: "r2", MASTER_KEY: "analytics-test-secret", ALLOWED_ORIGIN: origin });
  const first = {
    path: "/reports/recent/", type: "page_view", data: { session_id: "first", is_returning: false,
      first_seen_at: new Date().toISOString(), landing_path: "/reports/recent/?private", referrer: "https://chatgpt.com/secret" },
  };
  const viewed = await send(first);
  assert.equal(viewed.status, 204);
  const cookies = viewed.headers.getSetCookie();
  assert.equal(cookies.length, 2);
  for (const value of cookies) {
    assert.match(value, /Path=\/api\/analytics; Secure; HttpOnly; SameSite=Lax/);
    assert.doesNotMatch(value, /private|secret|test-member/);
  }
  const initial = cookies.map((c) => c.split(";")[0]).join("; ");
  const opened = await send({ ...first, type: "report_open", data: { ...first.data, source: "hot",
    action: "recent_guide_open", report_id: "hot:0123456789abcdef" } }, initial);
  const stored = cookies[0].split(";")[0] + "; " + opened.headers.get("set-cookie").split(";")[0];
  const returned = await send(first, stored);
  assert.equal(returned.headers.getSetCookie().length, 1);
  assert.match(returned.headers.get("set-cookie"), /portal_recent_v1=seen.*Max-Age=604800/);
  const repeated = await send({ ...first, type: "report_open", data: { ...first.data, source: "hot",
    action: "recent_guide_open", report_id: "hot:0123456789abcdef" } }, stored);
  assert.match(repeated.headers.get("set-cookie"), /portal_guide_v1=hot:0123456789abcdef.*Max-Age=604800/);
  const hot = await send({ ...first, path: "/doc.html", type: "report_open",
    data: { ...first.data, source: "hot", report_id: "hot:aaaaaaaaaaaaaaaa" } }, stored);
  assert.equal(hot.headers.getSetCookie().length, 1);
  assert.match(hot.headers.get("set-cookie"), /portal_hot_v1=hot:aaaaaaaaaaaaaaaa/);
  const generic = hot.headers.get("set-cookie").split(";")[0];
  const signup = { type: "account_auth", path: "/doc.html", data: {
    action: "register", status: "success", first_touch_source: "forged", session_id: "second", is_returning: true,
    referrer: "https://www.bing.com/", landing_path: "/doc.html",
  } };
  const signed = await send(signup, stored + "; " + generic, true);
  assert.equal(signed.headers.has("set-cookie"), false);
  const last = () => [...bucket.writes.values()].at(-1);
  assert.equal(last().first_touch_source, "chatgpt");
  assert.equal(last().first_touch_landing, "recent");
  assert.equal(last().hot_touch, "guide_link");
  assert.equal(last().hot_touch_id, "hot:0123456789abcdef");
  assert.equal(last().referrer_host, "www.bing.com");
  await send(signup, generic, true);
  assert.equal(last().hot_touch, "hot_report");
  assert.equal(last().hot_touch_id, "hot:aaaaaaaaaaaaaaaa");
  await send(signup, "__Secure-portal_entry_v1=bogus.home; __Secure-portal_recent_v1=guide_link.private", true);
  assert.equal(last().first_touch_source, "unknown");
  assert.equal(last().hot_touch_id, "");
  await send(signup, stored, false);
  assert.equal(last().first_touch_source, undefined);
  await send({events: [first, signup, { ...first, type: "report_open", data: { ...first.data, source: "hot", report_id: "hot:0123456789abcdef" } }]}, "", true);
  const sameBatch = [...bucket.writes.values()].flatMap(storedEvents).filter((e) => e.type === "account_auth").at(-1);
  assert.equal(sameBatch.hot_touch, "recent_page");
  const arrival = { ...first, path: "/reports/latest/", data: { ...first.data, landing_path: "/reports/latest/" } };
  const readArchive = { ...arrival, type: "report_open", data: { ...arrival.data, action: "latest_archive_open",
    source: "catalog", report_id: "a".repeat(24) } };
  const latest = await send({events: [arrival, readArchive]});
  assert.ok(latest.headers.getSetCookie().some((c) => c.includes("chatgpt.latest")));
  assert.ok(latest.headers.getSetCookie().some((c) => c.includes("portal_latest_v1=archive;")));
  assert.doesNotMatch(latest.headers.get("set-cookie"), /aaaaaaaaaaaaaaaaaaaaaaaa/);
  await send(signup, latest.headers.getSetCookie().map((c) => c.split(";")[0]).join("; "), true);
  assert.equal(last().first_touch_landing, "latest");
  assert.equal(last().latest_touch, "archive");
  assert.equal(last().hot_touch, "none");
  await send(signup, "__Secure-portal_latest_v1=secret", true);
  assert.equal(last().latest_touch, "none");
});

test("anonymous automated page loads do not read identity or store passive events", async () => {
  const events = [
    { type: "page_view" },
    { type: "report_open", data: { action: "detail_load_ready" } },
    { type: "report_chat_interaction", data: { action: "entry_impression" } },
    { type: "account_auth", data: { action: "cta_impression" } },
  ];
  for (const ua of ["Lightpanda/1.0", "Mozilla/5.0 (compatible; meta-webindexer/1.1)", "Googlebot/2.1", "OAI-SearchBot/1.0"]) {
    const bucket = storage();
    const headers = { "User-Agent": ua };
    const response = await post({ events }, bucket, { headers });
    assert.equal(response.status, 204);
    assert.equal(response.headers.has("set-cookie"), false);
    assert.equal(bucket.writes.size, 0);
    assert.deepEqual(bucket.reads, []);
    assert.equal((await post({ events: [...events, { type: "report_chat" }] }, bucket, { headers })).status, 400);
    assert.equal((await post({ events }, bucket, { headers, origin: "https://foreign.invalid" })).status, 403);
  }
});

test("verified crawlers skip passive events only, human visits and conversions survive", async () => {
  const bucket = storage();
  const req = new Request("https://worker.test/analytics", { method: "POST",
    headers: { Origin: "https://portal.example.invalid", "Content-Type": "application/json" },
    body: JSON.stringify({ events: [
      { type: "page_view" },
      { type: "account_auth", data: { action: "register", status: "success" } },
      { type: "account_auth", data: { action: "cta_click" } },
      { type: "download_success" },
      { type: "report_open", data: { action: "detail_load_ready", status: "error" } },
      { type: "report_chat_interaction", data: { action: "entry_click" } },
    ] }) });
  Object.defineProperty(req, "cf", { value: { botManagement: { verifiedBot: true } } });
  const res = await worker.fetch(req, { REPORT_BUCKET: bucket, ALLOWED_ORIGIN: "https://portal.example.invalid" });
  assert.equal(res.status, 204);
  const [primary, mirror] = bucket.writes.values();
  assert.deepEqual(primary, mirror);
  assert.deepEqual(primary.events.map(e => e.type), ["account_auth","account_auth","download_success","report_open","report_chat_interaction"]);
  const ordinary = storage();
  await post({ type: "page_view", data: { bot_hint: "likely_bot" } }, ordinary, { headers: { "User-Agent": "Mozilla/5.0" } });
  assert.equal(ordinary.writes.size, 2, "a client field alone cannot suppress storage");
});

test("deduplicate the same exposure in a paint, never separate placements, clicks or sessions", async () => {
  const bucket = storage();
  const event = (placement, action = "cta_impression", session_id = "one") =>
    ({ type: "account_auth", session_id, path: "/report.html", data: { placement, action } });
  await post({ events: [event("nav"), event("nav"), event("body"), event("nav", undefined, "two"),
    event("body", "cta_click"), event("body", "cta_click")] }, bucket);
  const [packet] = bucket.writes.values();
  assert.equal(packet.events.length, 5);
  assert.equal(packet.events.filter(x => x.action === "cta_click").length, 2);
  assert.equal(new Set(packet.events.map(x => x.id)).size, 5);
});

test("history reads every event across packet page boundaries, using mirror recovery", async () => {
  const secret = "history-fixture";
  const user = { id: "fixture-admin", username: "admin-a", email: "admin-a@users.portal.example.invalid" };
  const now = Math.floor(Date.now() / 1000);
  const body = Buffer.from(JSON.stringify({ kind: "user", sub: user.id, username: user.username,
    email: user.email, iat: now, exp: now + 3600 })).toString("base64url");
  const signature = createHmac("sha256", secret).update("portal:account-token:v1:" + body).digest("base64url");
  const stamp = "2026-11-01", primary = "_analytics/events/"+stamp+"/", backup = "_analytics_backup/events/"+stamp+"/";
  const row = id => ({ type: "page_view", date: stamp, id, ts: stamp+"T00:00:00Z", path: "/report.html" });
  const rows = new Map([
    ["_account/users/username/admin-a", user], [primary+"z.json", { schema: "portal-analytics-batch-v1", events: [{}] }],
    [backup+"z.json", { schema: "portal-analytics-batch-v1", events: ["a","b","c"].map(row) }],
    [primary+"y.json", row("d")],
  ]);
  const env = { ACCOUNT_STORE_MODE: "r2", MASTER_KEY: secret, REPORT_BUCKET: {
    async list({ prefix, delimiter }) {
      if (delimiter) return { objects: [], delimitedPrefixes: [prefix+stamp+"/"], truncated: false };
      return { objects: [...rows.keys()].filter(k => k.startsWith(prefix)).map(key => ({ key })), truncated: false };
    },
    async get(key) { return rows.has(key) ? { text: async () => JSON.stringify(rows.get(key)), json: async () => rows.get(key) } : null; },
    async put(key, value) { rows.set(key, JSON.parse(value)); },
  } };
  const request = async (suffix) => {
    const res = await worker.fetch(new Request("https://worker.test/account-admin/analytics-"+suffix, {
      headers: { Authorization: "Bearer "+body+"."+signature },
    }), env);
    assert.equal(res.status, 200);
    return res.json();
  };
  const a = await request("events?page_size=2");
  assert.deepEqual(a.events.map(x=>x.id), ["a","b"]);
  assert.equal(a.has_more, true);
  const b = await request("events?page_size=2&cursor="+encodeURIComponent(a.next_cursor));
  assert.deepEqual(b.events.map(x=>x.id), ["c","d"]);
  assert.equal(b.has_more, false);
});
