import assert from "node:assert/strict";
import test from "node:test";
import worker from "../../workers/portal-suite-worker/src/index.js";
import retired from "../../workers/portal-suite-worker/src/retired-report-ids.json" with { type: "json" };

const objectKey = "_analytics/keyword-opportunities/latest.json";
const report = hex => `/reports/${hex.repeat(24)}.html`;
const date = offset => new Date(Date.now() + 8 * 3600_000 + offset * 86_400_000).toISOString().slice(0, 10);
const row = (key, path, extra = {}) => ({ key, landing_path: path, signal_sessions: 3, public_reports: 1,
  keyword: "private user phrase", question: "private user text", email: "reader@example.invalid", ...extra });
const snapshot = (rows, extra) => ({ schema: "portal-keyword-opportunities-v1", complete: true,
  start_date: date(-6), end_date: date(0), days_with_events: 7, opportunities: rows, ...extra });
function fixture(data, { fail = false } = {}) {
  const reads = [];
  const bucket = { async get(key) {
    reads.push(key); assert.equal(key, objectKey);
    if (fail) throw Error("unavailable");
    if (data === null) return null;
    const raw = typeof data === "string" ? data : JSON.stringify(data);
    return { size: Buffer.byteLength(raw), text: async () => raw };
  } };
  return { reads, request: (opts, query = "") => worker.fetch(new Request("https://kcdesk.com/api/research-examples" + query, opts),
    { REPORT_BUCKET: bucket }, { waitUntil() {} }) };
}

test("public API returns at most two distinct curated pairs in source order and keeps aggregate fields private", async () => {
  const f = fixture(snapshot([
    row("subject:hbm", report("a"), { signal_sessions: 2 }), row("company:yutong-bus", report("d")),
    row("company:yutong-bus", report("c")), row("subject:gpu", report("d")), row("company:songcheng-performance", report("e")),
    row("subject:gold", report("f")),
  ]));
  const [guest, account] = await Promise.all([f.request(), f.request({ headers: { Authorization: "Bearer ignored" } }, "?q=private-query")]);
  assert.equal(guest.status, 200);
  assert.equal(guest.headers.get("Cache-Control"), "public, max-age=300");
  const body = await guest.json();
  assert.deepEqual(await account.json(), body);
  assert.deepEqual(Object.keys(body), ["examples"]);
  assert.deepEqual(body.examples.map(e => e.path), [report("d"), report("e")]);
  for (const [i, term] of ["宇通", "宋城"].entries()) {
    assert.deepEqual(Object.keys(body.examples[i]).sort(), ["label", "path", "question"]);
    assert.ok(body.examples[i].label.includes(term) && body.examples[i].question.includes(term));
  }
  assert.doesNotMatch(JSON.stringify(body), /private|reader@|signal_sessions|public_reports|landing_path/u);
  assert.deepEqual(f.reads, [objectKey]);
});

test("reports, topic and institution indices are constrained to reviewed canonical paths", async () => {
  const rejected = ["//elsewhere.invalid/x", "https://kcdesk.com/reports/", "/report.html?id=x", "/reports/institutions/goldman-sachs/",
    "/reports/topics/unreviewed/", report("d") + "?q=private", report("d") + "#fragment", report("d") + "\n", `/reports/${retired[0]}.html`];
  const f = fixture(snapshot([
    ...rejected.map(path => row("subject:hbm", path)), row("__proto__", report("d")),
    row("subject:hbm", report("d"), { signal_sessions: "3" }), row("subject:gpu", report("d"), { public_reports: 0 }),
    row("topic:tech-ai-semis", "/reports/topics/macro-fx-rates/"),
    row("topic:tech-ai-semis", "/reports/topics/tech-ai-semis/"),
    row("institution:goldman-sachs", "/reports/institutions/goldman-sachs/"),
  ]));
  assert.deepEqual((await (await f.request()).json()).examples.map(e => e.path),
    ["/reports/topics/tech-ai-semis/", "/reports/institutions/goldman-sachs/"]);
});

test("missing, incomplete, invalid, future and older than 28 days all yield an empty public result", async () => {
  const rows = [row("subject:gold", report("a"))];
  const invalid = [null, "invalid json", snapshot(rows, { schema: "old" }), snapshot(rows, { complete: false }),
    snapshot(rows, { days_with_events: 6 }), snapshot(rows, { start_date: date(-35), end_date: date(-29) }),
    snapshot(rows, { start_date: date(-5), end_date: date(1) }), snapshot(rows, { end_date: "2026-02-31" })];
  for (const data of invalid) {
    const response = await fixture(data).request();
    assert.equal(response.status, 200); assert.deepEqual(await response.json(), { examples: [] });
  }
  assert.deepEqual(await (await fixture(null, { fail: true }).request()).json(), { examples: [] });
  const boundary = fixture(snapshot(rows, { start_date: date(-34), end_date: date(-28) }));
  assert.equal((await (await boundary.request()).json()).examples[0].path, report("a"));
});

test("GPU, gold, memory and HBM each have their own public copy; no mutation route reads the snapshot", async () => {
  for (const [key, label] of [["subject:gpu", "GPU"], ["subject:gold", "黄金"], ["subject:memory", "存储芯片"], ["subject:hbm", "HBM"]]) {
    const f = fixture(snapshot([row(key, report("f"))]));
    const item = (await (await f.request()).json()).examples[0];
    assert.ok(item.label.includes(label)); assert.ok(item.question.endsWith("。"));
  }
  const f = fixture(null);
  for (const method of ["POST", "DELETE"]) {
    const response = await f.request({ method }); assert.equal(response.status, 405); assert.equal(response.headers.get("Allow"), "GET");
  }
  assert.deepEqual(f.reads, []);
});

const privacy = { raw_queries_included: false, account_identifiers_included: false };
function discovery(overrides = {}) {
  return { kind: "catalog_company", provenance: "public_catalog_title", name: "Private label must never be used",
    keyword: "private visitor text", ticker: "QLYS.US", signal_sessions: 5, public_reports: 2,
    landing_path: report("d"), verified_paths: [report("d"), report("e")], ...overrides };
}

test("newly discovered company becomes a public research prompt from a canonical ticker and two verified reports", async () => {
  const curated = [row("subject:hbm", report("d")), row("subject:memory", report("b"))];
  const f = fixture(snapshot(curated, { privacy, discovered_entities: [discovery()] }));
  const body = await (await f.request()).json();
  assert.equal(body.examples.length, 2);
  assert.ok(body.examples[0].label.includes("HBM"));
  const example = body.examples[1];
  assert.deepEqual(Object.keys(example).sort(), ["label", "path", "question"]);
  assert.equal(example.path, report("e"), "the second public evidence path avoids repeating the first curated example");
  assert.ok(example.label.includes("QLYS.US") && example.question.includes("QLYS.US"));
  assert.doesNotMatch(JSON.stringify(body), /private|signal_sessions|provenance|public_reports|verified_paths|user text/iu);
  assert.deepEqual(f.reads, [objectKey]);
  for (const ticker of ["BRK.B.US", "9903.HK", "12345.HK", "6515.TW", "7203.JP", "600000.SH", "000001.SZ", "005930.KS", "247540.KQ"]) {
    const result = await (await fixture(snapshot([], { privacy, discovered_entities: [discovery({ ticker })] })).request()).json();
    assert.ok(result.examples[0].question.includes(ticker));
  }
});

test("discovery fails closed on missing provenance, insufficient independent evidence or unsupported identifiers", async () => {
  const invalid = [
    { kind: "keyword" }, { provenance: "visitor_search" }, { ticker: "Company Name" }, { ticker: " reader.US" },
    { ticker: "QUERYS.US" }, { ticker: "QLYS" }, { ticker: "QLYS.US\n" }, { ticker: "A1.US" }, { ticker: "0123.TW?q=user" }, { ticker: "0000.HK" }, { ticker: "01234.HK" }, { ticker: "000123.SH" }, { ticker: "900001.SZ" },
    { signal_sessions: 4 }, { signal_sessions: "5" }, { public_reports: 1 }, { public_reports: "2" },
    { verified_paths: [] }, { verified_paths: [report("d"), report("d")] }, { landing_path: report("a") },
    { verified_paths: [report("d"), "/reports/topics/metals-mining/"] }, { verified_paths: [report("d"), `/reports/${retired[0]}.html`] },
    { verified_paths: [report("d"), "https://example.invalid/"] },
  ];
  const curated = [row("subject:hbm", report("a")), row("subject:memory", report("b"))];
  const expected = await (await fixture(snapshot(curated)).request()).json();
  let f = fixture(snapshot(curated, { privacy, discovered_entities: invalid.map(discovery) }));
  assert.deepEqual(await (await f.request()).json(), expected);
  for (const mask of [undefined, { ...privacy, raw_queries_included: true }, { ...privacy, account_identifiers_included: true }]) {
    f = fixture(snapshot(curated, { privacy: mask, discovered_entities: [discovery()] }));
    assert.deepEqual(await (await f.request()).json(), expected);
  }
  f = fixture(snapshot(curated, { privacy, complete: false, discovered_entities: [discovery()] }));
  assert.deepEqual(await (await f.request()).json(), { examples: [] });
});
