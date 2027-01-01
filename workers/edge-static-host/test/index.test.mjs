import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../..");
const { default: worker } = await import(path.join(root, "workers/edge-static-host/src/index.js"));

const PREFIX = "edge-static/slots/a/";
const RELEASE = "0123456789abcdef0123456789abcdef";
const TREE_SHA256 = "a".repeat(64);
const UPLOADED = new Date("2026-08-12T04:05:06.789Z");

class MemoryR2 {
  constructor() {
    this.rows = new Map();
  }

  seed(relative, body, options = {}) {
    this.rows.set(PREFIX + relative, {
      body: new TextEncoder().encode(body),
      contentType: options.contentType || "",
      etag: options.etag || `"${relative}-v1"`,
      uploaded: options.uploaded || UPLOADED,
    });
  }

  object(row, range = null) {
    const body = range
      ? row.body.slice(range.offset, range.offset + range.length)
      : row.body;
    return {
      body,
      size: row.body.byteLength,
      range,
      httpEtag: row.etag,
      uploaded: row.uploaded,
      writeHttpMetadata(headers) {
        if (row.contentType) headers.set("content-type", row.contentType);
        // The Worker must replace stale upload-time cache metadata.
        headers.set("cache-control", "public, max-age=0, must-revalidate");
      },
    };
  }

  async head(key) {
    const row = this.rows.get(key);
    return row ? this.object(row) : null;
  }

  async get(key, options = {}) {
    const row = this.rows.get(key);
    if (!row) return null;
    if (!options.range) return this.object(row);
    const start = Number(options.range.offset);
    const length = Number(options.range.length);
    if (!Number.isSafeInteger(start) || !Number.isSafeInteger(length)
      || start < 0 || start >= row.body.byteLength || length <= 0) {
      throw new RangeError("unsatisfiable range");
    }
    return this.object(row, { offset: start, length });
  }
}

function fixture() {
  const bucket = new MemoryR2();
  bucket.seed("index.html", "home", { contentType: "text/html; charset=utf-8", etag: '"home-v1"' });
  bucket.seed("cn/index.html", "reading-library", { contentType: "text/html; charset=utf-8" });
  bucket.seed("ko/index.html", "ko-home", { contentType: "text/html; charset=utf-8", etag: '"ko-home-v1"' });
  bucket.seed("ja/index.html", "ja-home", { contentType: "text/html; charset=utf-8", etag: '"ja-home-v1"' });
  bucket.seed("ar/index.html", "ar-home", { contentType: "text/html; charset=utf-8", etag: '"ar-home-v1"' });
  bucket.seed("reports/topics/artificial-intelligence/index.html", "root-ai-hub", { contentType: "text/html; charset=utf-8" });
  bucket.seed("ko/reports/topics/artificial-intelligence/index.html", "ko-ai-hub", { contentType: "text/html; charset=utf-8" });
  bucket.seed("ja/reports/institutions/nomura/index.html", "ja-nomura-hub", { contentType: "text/html; charset=utf-8" });
  bucket.seed("ar/reports/topics/markets/index.html", "ar-markets-hub", { contentType: "text/html; charset=utf-8" });
  bucket.seed("report.html", '<link rel="canonical" href="https://static.example.invalid/report.html">report-page', { contentType: "text/html; charset=utf-8" });
  bucket.seed("blog/page-2.html", '<link rel="canonical" href="https://static.example.invalid/blog/page-2.html">blog-page-2', { contentType: "text/html; charset=utf-8" });
  bucket.seed("ja/blog/page-2.html", '<link rel="canonical" href="https://static.example.invalid/ja/blog/page-2.html">ja-blog-page-2', { contentType: "text/html; charset=utf-8" });
  bucket.seed("download", "extensionless-file", { contentType: "application/octet-stream" });
  bucket.seed("assets/guide/index.html", "asset-guide", { contentType: "text/html; charset=utf-8" });
  bucket.seed("data/i18n/ar/catalog-titles.json", '{"locale":"ar","titles":{}}', { etag: '"ar-titles-v1"' });
  bucket.seed("sitemap-ja.xml", "<urlset></urlset>", { contentType: "application/xml", etag: '"ja-map-v1"' });
  bucket.seed("robots.txt", "User-agent: *\nAllow: /\n", { contentType: "text/plain; charset=utf-8", etag: '"robots-v1"' });
  bucket.seed("404.html", "missing", { contentType: "text/html; charset=utf-8", etag: '"missing-v1"' });
  bucket.seed("data/catalog.json", '{"items":[]}', { etag: '"catalog-v1"' });
  bucket.seed("data/catalog_preview.json", '{"items":[]}', { etag: '"catalog-preview-v1"' });
  bucket.seed("assets/app.js", "0123456789", { etag: '"app-v1"' });
  bucket.seed("assets/report-chat.js", "chat", { etag: '"chat-v1"' });
  bucket.seed("assets/styles.abcdef12.css", "body{}", { etag: '"css-v1"' });
  return {
    STATIC_PREFIX: PREFIX,
    STATIC_RELEASE: RELEASE,
    STATIC_TREE_SHA256: TREE_SHA256,
    STATIC_BUCKET: bucket,
  };
}

async function request(pathname, init = {}) {
  return worker.fetch(new Request(`https://static.example.invalid${pathname}`, init), fixture());
}

function privateRequest(env, path, headers = {}, method = "GET") {
  return worker.fetch(new Request("https://static.example.invalid" + path, { headers, method }), env);
}

function assertPrivate(response, status) {
  assert.equal(response.status, status);
  assert.match(response.headers.get("cache-control"), /private, no-store/);
  assert.match(response.headers.get("cache-control"), /\bno-transform\b/);
  assert.equal(response.headers.get("cloudflare-cdn-cache-control"), "no-store");
  assert.match(response.headers.get("x-robots-tag"), /noindex/);
  assert.match(response.headers.get("vary"), /Authorization/i);
  for (const name of ["etag", "last-modified", "content-range", "access-control-allow-origin"]) {
    assert.equal(response.headers.get(name), null);
  }
}

test("private documents never resolve a static object for visitors or release checks", async () => {
  const env = fixture();
  let reads = 0;
  env.STATIC_BUCKET.get = env.STATIC_BUCKET.head = () => { reads++; return null; };
  for (const path of ["/activity.html", "/activity", "/activity/", "/activity/index.html",
    "/%61ctivity%2Ehtml", "/en/activity.html", "/ja%2Factivity", "/activity.html?preview=1",
    "/.well-known/edge-release/" + RELEASE + "/activity.html", "/fr/activity.html/"]) {
    for (const method of ["GET", "HEAD"]) {
      const response = await privateRequest(env, path, { Range: "bytes=0-50", "If-None-Match": "*" }, method);
      assertPrivate(response, 404);
      assert.equal(await response.text(), "");
    }
  }
  const navigation = await privateRequest(env, "/activity.html", { "Sec-Fetch-Mode": "navigate" });
  assertPrivate(navigation, 404);
  const body = await navigation.text();
  assert.match(body, /src="\/assets\/private-entry\.js/);
  assert.doesNotMatch(body, /activity|admin|analytics|<table|<th|<form|<h1|<title/i);
  assert.equal(reads, 0);
});

test("only a verified, enabled super account may read a private document", async () => {
  const env = fixture();
  env.STATIC_BUCKET.seed("activity.html", "private table");
  const head = { Authorization: "Bearer sample", Cookie: "ignored", Range: "bytes=0-2", "If-None-Match": "*" };
  const user = { id: "1", role: "super", is_super: true, disabled: false };
  let checks = 0, reads = 0;
  const read = env.STATIC_BUCKET.get.bind(env.STATIC_BUCKET);
  env.STATIC_BUCKET.get = (...args) => { reads++; return read(...args); };
  for (const api of [null, () => { throw new Error("offline"); }, () => new Response("{}", { status: 401 }),
    () => new Response("not json"), () => Response.json({ user }, { status: 403 }),
    ...[{ role: "user", is_super: false }, { role: "operator" }, { disabled: true }, { disabled: null },
      { id: "" }, { is_super: false }].map((patch) => () => Response.json({ user: { ...user, ...patch } }))]) {
    env.API = { fetch: api };
    const response = await privateRequest(env, "/activity.html", head);
    assertPrivate(response, 404);
    assert.equal(await response.text(), "");
  }
  assert.equal(reads, 0);
  env.API = { async fetch(req) {
    checks++;
    assert.equal(req.url, "https://static.example.invalid/api/auth");
    assert.equal(req.method, "GET");
    assert.equal(req.redirect, "manual");
    assert.equal(req.headers.get("Authorization"), head.Authorization);
    for (const name of ["cookie", "range", "if-none-match"]) assert.equal(req.headers.has(name), false);
    return Response.json({ user, token: "discarded" });
  } };
  const accepted = await privateRequest(env, "/activity.html?source=ignored", head);
  assertPrivate(accepted, 200);
  assert.equal(accepted.headers.get("x-private-view"), "verified");
  assert.equal(await accepted.text(), "private table");
  const metadata = await privateRequest(env, "/activity", head, "HEAD");
  assertPrivate(metadata, 200);
  assert.equal(await metadata.text(), "");
  assertPrivate(await privateRequest(env, "/activity.html"), 404);
  assertPrivate(await privateRequest(env, "/.well-known/edge-release/" + RELEASE + "/activity.html", head), 404);
  assert.equal(checks, 2);
  assert.equal(reads, 1);
});

test("a redirect never grants access or forwards the session to a second URL", async () => {
  const env = fixture();
  let checked = 0;
  let reads = 0;
  env.STATIC_BUCKET.get = env.STATIC_BUCKET.head = () => { reads++; return null; };
  env.API = { async fetch(req) {
    assert.equal(req.redirect, "manual");
    checked++;
    return Response.redirect("https://other.example.invalid/", 302);
  } };
  const denied = await privateRequest(env, "/activity.html", { Authorization: "Bearer fixture" });
  assertPrivate(denied, 404);
  assert.equal(await denied.text(), "");
  assert.equal(denied.headers.get("location"), null);
  assert.equal(checked, 1);
  assert.equal(reads, 0);
});

test("HTML keeps browser freshness while the canonical gateway bypasses CDN storage", async () => {
  const response = await request("/");
  assert.equal(response.status, 200);
  assert.equal(await response.text(), "home");
  assert.equal(response.headers.get("cache-control"), "public, max-age=60");
  assert.equal(response.headers.get("cloudflare-cdn-cache-control"), "no-store");
  assert.doesNotMatch(response.headers.get("cache-control"), /s-maxage|stale-/i);
  assert.doesNotMatch(response.headers.get("cloudflare-cdn-cache-control"), /s-maxage/i);
  assert.equal(response.headers.get("etag"), '"home-v1"');
  assert.equal(response.headers.get("last-modified"), "Wed, 12 Aug 2026 04:05:06 GMT");
  assert.equal(response.headers.get("content-language"), "zh-Hans");
});

test("source library resolves once and keeps attribution on its canonical path", async () => {
  const env = fixture();
  for (const key of ["/cn", "/cn/index.html"]) {
    const res = await worker.fetch(new Request("https://static.example.invalid" + key + "?utm_source=test"), env);
    assert.equal(res.status, 301);
    assert.equal(res.headers.get("location"), "https://static.example.invalid/cn/?utm_source=test");
    const page = await worker.fetch(new Request(res.headers.get("location")), env);
    assert.equal(page.status, 200);
    assert.equal(page.headers.get("content-language"), "zh-Hans");
    assert.equal(await page.text(), "reading-library");
  }
});

test("legacy HTML paths and alias hosts redirect to one canonical URL", async () => {
  const env = fixture();
  env.CANONICAL_HOST = "static.example.invalid";
  const legacy = await worker.fetch(new Request("https://static.example.invalid/reports/index.html?q=ai"), env);
  assert.equal(legacy.status, 301);
  assert.equal(legacy.headers.get("location"), "https://static.example.invalid/reports/?q=ai");

  const alias = await worker.fetch(new Request("https://www.static.example.invalid/charts.html"), env);
  assert.equal(alias.status, 301);
  assert.equal(alias.headers.get("location"), "https://static.example.invalid/charts");
  assert.equal(alias.headers.get("cache-control"), "no-store");
  assert.equal(alias.headers.get("cloudflare-cdn-cache-control"), "no-store");

  const slash = await worker.fetch(new Request("https://static.example.invalid/reports/institutions/bernstein"), env);
  assert.equal(slash.status, 301);
  assert.equal(slash.headers.get("location"), "https://static.example.invalid/reports/institutions/bernstein/");
});

test("cached blog scripts can still import the versioned Excel module", async () => {
  for (const prefix of ["", "/ja"]) {
    const response = await request(`${prefix}/blog/assets/xlsx-export.js?v=53709b00`);
    assert.equal(response.status, 301);
    assert.equal(response.headers.get("location"), `https://static.example.invalid${prefix}/assets/xlsx-export.js?v=53709b00`);
  }
  assert.equal((await request("/blog/assets/unknown.js")).status, 404);
});

test("localized legacy paths use the root canonical rules and preserve queries", async () => {
  const env = fixture();
  env.CANONICAL_HOST = "static.example.invalid";
  const cases = [
    ["/ja?from=nav", "/ja/?from=nav", "ja"],
    ["/ar/index.html?from=nav", "/ar/?from=nav", "ar"],
    ["/ko/reports?q=ai", "/ko/reports/?q=ai", "ko"],
    ["/ja/blog/index.html?page=2", "/ja/blog/?page=2", "ja"],
    ["/ar/reports/institutions/bernstein?view=latest", "/ar/reports/institutions/bernstein/?view=latest", "ar"],
    ["/ko/charts.html?topic=macro", "/ko/charts?topic=macro", "ko"],
  ];

  for (const [source, target, language] of cases) {
    const response = await worker.fetch(new Request(`https://static.example.invalid${source}`), env);
    assert.equal(response.status, 301, source);
    assert.equal(response.headers.get("location"), `https://static.example.invalid${target}`, source);
    assert.equal(response.headers.get("content-language"), language, source);
  }

  for (const locale of ["ko", "ja", "ar"]) {
    const response = await worker.fetch(new Request(`https://static.example.invalid/${locale}/`), env);
    assert.equal(response.status, 200, locale);
    assert.equal(response.headers.get("location"), null, locale);
  }
});

test("localized deep hubs redirect to trailing-slash canonicals without changing Chinese routing", async () => {
  const env = fixture();
  env.CANONICAL_HOST = "static.example.invalid";
  const cases = [
    ["/ko/reports/topics/artificial-intelligence?source=ko", "/ko/reports/topics/artificial-intelligence/?source=ko", "ko", "ko-ai-hub"],
    ["/ja/reports/institutions/nomura?source=ja", "/ja/reports/institutions/nomura/?source=ja", "ja", "ja-nomura-hub"],
    ["/ar/reports/topics/markets?source=ar", "/ar/reports/topics/markets/?source=ar", "ar", "ar-markets-hub"],
  ];

  for (const [source, target, language, body] of cases) {
    const response = await worker.fetch(new Request(`https://static.example.invalid${source}`), env);
    assert.equal(response.status, 301, source);
    assert.equal(response.headers.get("location"), `https://static.example.invalid${target}`, source);
    assert.equal(response.headers.get("content-language"), language, source);

    const canonical = await worker.fetch(new Request(`https://static.example.invalid${target}`), env);
    assert.equal(canonical.status, 200, target);
    assert.equal(canonical.headers.get("location"), null, target);
    assert.equal(await canonical.text(), body, target);
  }

  const chineseExistingRoute = await worker.fetch(
    new Request("https://static.example.invalid/reports/topics/artificial-intelligence?source=root"),
    env,
  );
  assert.equal(chineseExistingRoute.status, 200);
  assert.equal(chineseExistingRoute.headers.get("location"), null);
  assert.equal(await chineseExistingRoute.text(), "root-ai-hub");
});

test("report and blog HTML canonicals remain extensionful without redirecting assets or files", async () => {
  const env = fixture();
  env.CANONICAL_HOST = "static.example.invalid";

  for (const [path, canonical, marker] of [
    ["/report.html?view=full", "https://static.example.invalid/report.html", "report-page"],
    ["/blog/page-2.html?source=archive", "https://static.example.invalid/blog/page-2.html", "blog-page-2"],
  ]) {
    const html = await worker.fetch(new Request(`https://static.example.invalid${path}`), env);
    assert.equal(html.status, 200, path);
    assert.equal(html.headers.get("location"), null, path);
    const body = await html.text();
    assert.match(body, new RegExp(`rel="canonical" href="${canonical}"`), path);
    assert.match(body, new RegExp(marker), path);
  }

  const explicitPrettyPath = await worker.fetch(new Request("https://static.example.invalid/charts.html?topic=macro"), env);
  assert.equal(explicitPrettyPath.status, 301);
  assert.equal(explicitPrettyPath.headers.get("location"), "https://static.example.invalid/charts?topic=macro");

  const deepIndexHtml = await worker.fetch(new Request("https://static.example.invalid/ja/reports/institutions/nomura/index.html?keep=1"), env);
  assert.equal(deepIndexHtml.status, 301);
  assert.equal(
    deepIndexHtml.headers.get("location"),
    "https://static.example.invalid/ja/reports/institutions/nomura/?keep=1",
  );

  const localizedExtensionlessBlog = await worker.fetch(
    new Request("https://static.example.invalid/ja/blog/page-2?keep=1"),
    env,
  );
  assert.equal(localizedExtensionlessBlog.status, 301);
  assert.equal(
    localizedExtensionlessBlog.headers.get("location"),
    "https://static.example.invalid/ja/blog/page-2.html?keep=1",
  );

  const chineseExtensionlessBlog = await worker.fetch(
    new Request("https://static.example.invalid/blog/page-2?keep=1"),
    env,
  );
  assert.equal(chineseExtensionlessBlog.status, 200);
  assert.equal(chineseExtensionlessBlog.headers.get("location"), null);
  assert.match(await chineseExtensionlessBlog.text(), /blog-page-2/);

  const file = await worker.fetch(new Request("https://static.example.invalid/download?keep=1"), env);
  assert.equal(file.status, 200);
  assert.equal(file.headers.get("location"), null);
  assert.equal(await file.text(), "extensionless-file");

  const asset = await worker.fetch(new Request("https://static.example.invalid/assets/guide?keep=1"), env);
  assert.equal(asset.status, 200);
  assert.equal(asset.headers.get("location"), null);
  assert.equal(await asset.text(), "asset-guide");
});

test("static responses advertise the language selected by their locale path", async () => {
  for (const [locale, body] of [["ko", "ko-home"], ["ja", "ja-home"], ["ar", "ar-home"]]) {
    const response = await request(`/${locale}/`);
    assert.equal(response.status, 200, locale);
    assert.equal(await response.text(), body, locale);
    assert.equal(response.headers.get("content-language"), locale, locale);
  }

  const termsEnv = fixture();
  termsEnv.STATIC_BUCKET.seed("terms.html", '<html lang="en">Terms of Service</html>', { contentType: "text/html" });
  termsEnv.STATIC_BUCKET.seed("ja/terms.html", '<html lang="ja">利用規約</html>', { contentType: "text/html" });
  for (const [page, language] of [["/terms.html", "en"], ["/ja/terms.html", "ja"], [`/.well-known/edge-release/${RELEASE}/terms.html`, "en"]]) {
    const res = await worker.fetch(new Request("https://static.example.invalid" + page), termsEnv);
    assert.equal(res.status, 200, page);
    assert.equal(res.headers.get("content-language"), language, page);
  }

  const docsEnv = fixture();
  docsEnv.STATIC_BUCKET.seed("developer-api-en.html", '<html lang="en">Content API</html>', { contentType: "text/html" });
  docsEnv.STATIC_BUCKET.seed("developer-api.html", '<html lang="zh-CN">开发者 API</html>', { contentType: "text/html" });
  for (const path of ["/developer-api-en.html", "/developer-api-en", `/.well-known/edge-release/${RELEASE}/developer-api-en.html`, "/developer-api.html"]) {
    const res = await worker.fetch(new Request("https://static.example.invalid" + path), docsEnv);
    assert.equal(res.status, 200, path);
    assert.equal(res.headers.get("content-language"), path === "/developer-api.html" ? "zh-Hans" : "en", path);
  }

  const localizedRelease = await request(
    "/.well-known/edge-release/0123456789abcdef0123456789abcdef/ja/index.html",
  );
  assert.equal(localizedRelease.status, 200);
  assert.equal(localizedRelease.headers.get("content-language"), "ja");

  const localizedMissing = await request("/ar/does-not-exist");
  assert.equal(localizedMissing.status, 404);
  assert.equal(localizedMissing.headers.get("content-language"), "ar");

  const arabicTitles = await request("/data/i18n/ar/catalog-titles.json");
  assert.equal(arabicTitles.status, 200);
  assert.equal(arabicTitles.headers.get("content-language"), "ar");

  const japaneseSitemap = await request("/sitemap-ja.xml");
  assert.equal(japaneseSitemap.status, 200);
  assert.equal(japaneseSitemap.headers.get("content-language"), "ja");
});

test("canonical host root path is served without redirect", async () => {
  const env = fixture();
  env.CANONICAL_HOST = "static.example.invalid";
  const response = await worker.fetch(new Request("https://static.example.invalid/"), env);
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("location"), null);
  assert.equal(await response.text(), "home");
});

test("catalog JSON keeps browser freshness without gateway CDN storage", async () => {
  const response = await request("/data/catalog.json");
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("cache-control"), "public, max-age=300");
  assert.equal(response.headers.get("cloudflare-cdn-cache-control"), "no-store");
  assert.equal(response.headers.get("content-type"), "application/json; charset=utf-8");
});

test("release-specific checks bypass stale edge caches and only expose the active release", async () => {
  const active = await request(
    "/.well-known/edge-release/0123456789abcdef0123456789abcdef/data/catalog.json",
  );
  assert.equal(active.status, 200);
  assert.equal(await active.text(), '{"items":[]}');
  assert.equal(active.headers.get("cache-control"), "no-store");
  assert.equal(active.headers.get("cloudflare-cdn-cache-control"), "no-store");

  const stale = await request(
    "/.well-known/edge-release/ffffffffffffffffffffffffffffffff/data/catalog.json",
  );
  assert.equal(stale.status, 404);
  assert.equal(await stale.text(), "Not Found");
  assert.equal(stale.headers.get("cache-control"), "no-store");
});

test("edge state exposes the independently versioned active slot without caching", async () => {
  const response = await request("/.well-known/edge-state");
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), {
    schema_version: 1,
    slot: "a",
    release_id: RELEASE,
    tree_sha256: TREE_SHA256,
  });
  assert.equal(response.headers.get("cache-control"), "no-store");
  assert.equal(response.headers.get("cloudflare-cdn-cache-control"), "no-store");
});

test("content-versioned assets are immutable while unversioned assets stay short-lived", async () => {
  const queryVersioned = await request("/assets/app.js?v=deadbeef");
  assert.equal(queryVersioned.headers.get("cache-control"), "public, max-age=31536000, immutable");
  assert.equal(queryVersioned.headers.get("cloudflare-cdn-cache-control"), "no-store");

  const filenameVersioned = await request("/assets/styles.abcdef12.css");
  assert.equal(filenameVersioned.headers.get("cache-control"), "public, max-age=31536000, immutable");

  const unversioned = await request("/assets/report-chat.js");
  assert.equal(unversioned.headers.get("cache-control"), "public, max-age=300");
  assert.equal(unversioned.headers.get("cloudflare-cdn-cache-control"), "no-store");

  const fakeVersion = await request("/assets/app.js?v=latest");
  assert.equal(fakeVersion.headers.get("cache-control"), "public, max-age=300");
  assert.equal(fakeVersion.headers.get("cloudflare-cdn-cache-control"), "no-store");
});

test("API service-binding responses pass through without static cache mutation", async () => {
  const upstream = new Response('{"ok":true}', {
    headers: {
      "cache-control": "private, no-store",
      "content-type": "application/json",
      "x-upstream": "preserved",
    },
  });
  const env = fixture();
  env.API = { fetch: async () => upstream };
  const response = await worker.fetch(new Request("https://static.example.invalid/api/session"), env);
  assert.equal(response, upstream);
  assert.equal(response.headers.get("cache-control"), "private, no-store");
  assert.equal(response.headers.get("cloudflare-cdn-cache-control"), null);
  assert.equal(response.headers.get("x-upstream"), "preserved");
});

test("shadow robots blocks crawling for GET and HEAD without reading the R2 representation", async () => {
  for (const method of ["GET", "HEAD"]) {
    const env = fixture();
    env.SHADOW_MODE = "true";
    env.STATIC_BUCKET.get = async () => { throw new Error("shadow robots must not read R2"); };
    env.STATIC_BUCKET.head = async () => { throw new Error("shadow robots must not read R2"); };
    const response = await worker.fetch(
      new Request("https://static.example.invalid/robots.txt", { method }),
      env,
    );
    assert.equal(response.status, 200, method);
    assert.equal(response.headers.get("x-robots-tag"), "noindex, nofollow, noarchive", method);
    assert.equal(response.headers.get("cache-control"), "no-store", method);
    assert.equal(response.headers.get("cloudflare-cdn-cache-control"), "no-store", method);
    assert.equal(response.headers.get("content-language"), "zh-Hans", method);
    assert.equal(response.headers.get("content-length"), "26", method);
    assert.equal(
      await response.text(),
      method === "HEAD" ? "" : "User-agent: *\nDisallow: /\n",
      method,
    );
  }
});

test("production robots remains the R2 object with no shadow crawl header", async () => {
  const response = await request("/robots.txt");
  assert.equal(response.status, 200);
  assert.equal(await response.text(), "User-agent: *\nAllow: /\n");
  assert.equal(response.headers.get("etag"), '"robots-v1"');
  assert.equal(response.headers.get("cache-control"), "public, max-age=300");
  assert.equal(response.headers.get("x-robots-tag"), null);
});

test("shadow mode protects static, redirect, API, and error responses", async () => {
  const env = fixture();
  env.SHADOW_MODE = "true";
  env.CANONICAL_HOST = "static.example.invalid";
  const upstream = new Response(new ReadableStream({
    start(controller) {
      controller.enqueue(new TextEncoder().encode("streamed "));
      controller.enqueue(new TextEncoder().encode("api"));
      controller.close();
    },
  }), {
    status: 202,
    statusText: "Accepted",
    headers: {
      "cache-control": "private, no-store",
      "content-type": "text/plain",
      "x-upstream": "preserved",
    },
  });
  env.API = { fetch: async () => upstream };

  const success = await worker.fetch(new Request("https://static.example.invalid/"), env);
  assert.equal(success.status, 200);
  assert.equal(await success.text(), "home");
  assert.equal(success.headers.get("x-robots-tag"), "noindex, nofollow, noarchive");
  assert.equal(success.headers.get("etag"), '"home-v1"');

  const redirect = await worker.fetch(
    new Request("https://static.example.invalid/reports/index.html?q=ai"),
    env,
  );
  assert.equal(redirect.status, 301);
  assert.equal(redirect.headers.get("location"), "https://static.example.invalid/reports/?q=ai");
  assert.equal(redirect.headers.get("x-robots-tag"), "noindex, nofollow, noarchive");

  const api = await worker.fetch(new Request("https://static.example.invalid/api/session"), env);
  assert.notEqual(api, upstream);
  assert.equal(api.status, 202);
  assert.equal(api.statusText, "Accepted");
  assert.equal(api.headers.get("cache-control"), "private, no-store");
  assert.equal(api.headers.get("x-upstream"), "preserved");
  assert.equal(api.headers.get("x-robots-tag"), "noindex, nofollow, noarchive");
  assert.equal(await api.text(), "streamed api");

  const missing = await worker.fetch(
    new Request("https://static.example.invalid/does-not-exist"),
    env,
  );
  assert.equal(missing.status, 404);
  assert.equal(await missing.text(), "missing");
  assert.equal(missing.headers.get("x-robots-tag"), "noindex, nofollow, noarchive");
});

test("If-None-Match supports wildcard, lists, and weak comparison", async () => {
  for (const value of ["*", '"other", W/"home-v1"']) {
    const response = await request("/", { headers: { "if-none-match": value } });
    assert.equal(response.status, 304);
    assert.equal(await response.text(), "");
    assert.equal(response.headers.get("etag"), '"home-v1"');
    assert.equal(response.headers.get("content-length"), null);
  }
});

test("If-None-Match takes precedence over If-Modified-Since", async () => {
  const response = await request("/", {
    headers: {
      "if-none-match": '"different"',
      "if-modified-since": "Wed, 12 Aug 2037 04:05:06 GMT",
    },
  });
  assert.equal(response.status, 200);
  assert.equal(await response.text(), "home");
});

test("If-Modified-Since uses HTTP second precision and ignores invalid dates", async () => {
  const unchanged = await request("/", {
    headers: { "if-modified-since": "Wed, 12 Aug 2026 04:05:06 GMT" },
  });
  assert.equal(unchanged.status, 304);

  const older = await request("/", {
    headers: { "if-modified-since": "Wed, 12 Aug 2026 04:05:05 GMT" },
  });
  assert.equal(older.status, 200);

  const invalid = await request("/", { headers: { "if-modified-since": "not-a-date" } });
  assert.equal(invalid.status, 200);
});

test("HEAD returns full metadata without a body and supports validators", async () => {
  const response = await request("/assets/app.js", { method: "HEAD", headers: { range: "bytes=2-4" } });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("content-length"), "10");
  assert.equal(response.headers.get("content-range"), null);
  assert.equal(await response.text(), "");

  const unchanged = await request("/assets/app.js", {
    method: "HEAD",
    headers: { "if-none-match": '"app-v1"' },
  });
  assert.equal(unchanged.status, 304);
  assert.equal(unchanged.headers.get("content-length"), null);
});

test("GET byte ranges retain 206 metadata and can short-circuit to 304", async () => {
  const response = await request("/assets/app.js", { headers: { range: "bytes=2-5" } });
  assert.equal(response.status, 206);
  assert.equal(await response.text(), "2345");
  assert.equal(response.headers.get("content-range"), "bytes 2-5/10");
  assert.equal(response.headers.get("content-length"), "4");
  assert.equal(response.headers.get("accept-ranges"), "bytes");

  const unchanged = await request("/assets/app.js", {
    headers: { range: "bytes=2-5", "if-none-match": '"app-v1"' },
  });
  assert.equal(unchanged.status, 304);
  assert.equal(unchanged.headers.get("content-range"), null);
  assert.equal(unchanged.headers.get("content-length"), null);
});

test("If-Range only returns 206 for a matching strong ETag", async () => {
  const matching = await request("/assets/app.js", {
    headers: { range: "bytes=2-5", "if-range": '"app-v1"' },
  });
  assert.equal(matching.status, 206);
  assert.equal(await matching.text(), "2345");

  for (const validator of ['"app-v0"', 'W/"app-v1"']) {
    const response = await request("/assets/app.js", {
      headers: { range: "bytes=2-5", "if-range": validator },
    });
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("content-range"), null);
    assert.equal(response.headers.get("content-length"), "10");
    assert.equal(await response.text(), "0123456789");
  }
});

test("If-Range dates use advertised HTTP precision and stale dates return full 200", async () => {
  for (const validator of [
    "Wed, 12 Aug 2026 04:05:06 GMT",
    "Wed, 12 Aug 2027 04:05:06 GMT",
  ]) {
    const response = await request("/assets/app.js", {
      headers: { range: "bytes=6-9", "if-range": validator },
    });
    assert.equal(response.status, 206);
    assert.equal(await response.text(), "6789");
  }

  for (const validator of ["Wed, 12 Aug 2026 04:05:05 GMT", "not-a-validator"]) {
    const response = await request("/assets/app.js", {
      headers: { range: "bytes=99-100", "if-range": validator },
    });
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("content-range"), null);
    assert.equal(await response.text(), "0123456789");
  }
});

test("unsatisfiable ranges include the complete object length", async () => {
  const response = await request("/assets/app.js", { headers: { range: "bytes=99-100" } });
  assert.equal(response.status, 416);
  assert.equal(response.headers.get("content-range"), "bytes */10");
  assert.equal(response.headers.get("content-length"), null);
  assert.equal(await response.text(), "");
});

test("R2 read failures are not disguised as invalid byte ranges", async () => {
  const env = fixture();
  env.STATIC_BUCKET.get = async () => { throw new Error("storage unavailable"); };
  await assert.rejects(
    worker.fetch(new Request("https://static.example.invalid/assets/app.js", {
      headers: { range: "bytes=2-5" },
    }), env),
    /storage unavailable/,
  );
});

test("a Range for a missing URL does not turn the fallback page into a 206", async () => {
  const response = await request("/does-not-exist", { headers: { range: "bytes=0-2" } });
  assert.equal(response.status, 404);
  assert.equal(response.headers.get("content-range"), null);
  assert.equal(response.headers.get("content-length"), "7");
  assert.equal(await response.text(), "missing");
});

test("the fallback representation never answers 304 for a missing URL", async () => {
  const response = await request("/does-not-exist", {
    headers: { "if-none-match": '"missing-v1"' },
  });
  assert.equal(response.status, 404);
  assert.equal(await response.text(), "missing");
});

test("neutral deployment keeps the canonical gateway cache disabled and verifies catalog parity", () => {
  const workflow = readFileSync(path.join(root, ".github/workflows/neutral-edge-cutover.yml"), "utf8");
  assert.match(workflow, /\[cache\]\s+enabled = false/);
  assert.match(workflow, /wranglerVersion: ["']4\.125\.0["']/);
  assert.match(workflow, /compatibility_date = ["']2026-08-12["']/);
  const concurrency = workflow.match(/^concurrency:\n([\s\S]*?)\n\njobs:/m)?.[1] || "";
  assert.match(concurrency, /&& 'portal-production-release' \|\|/);
  assert.match(concurrency, /format\('portal-release-ineligible-\{0\}-\{1\}'/);
  assert.match(concurrency, /cancel-in-progress: false/);
  assert.match(workflow, /test -s "_neutral_site\/\$required"/);
  assert.match(workflow, /\.well-known\/edge-release\/\$STATIC_RELEASE\/data\/catalog\.json/);
  assert.match(workflow, /STATIC_PREFIX = "\$STATIC_PREFIX"/);
  assert.match(workflow, /STATIC_RELEASE = "\$STATIC_RELEASE"/);
  assert.match(workflow, /STATIC_TREE_SHA256 = "\$STATIC_TREE_SHA256"/);
  const acceptance = workflow.match(
    /- name: Accept prepared release through the live edge[\s\S]*?- name: Roll back failed release or completed rehearsal/,
  )?.[0] || "";
  assert.match(acceptance, /scripts\/edge_route_cutover\.py verify/);
  assert.match(acceptance, /api\/health\?runtime-data=1/);
  assert.match(acceptance, /catalog_versioned/);
  assert.match(acceptance, /rules_versioned/);
  const rollback = workflow.match(
    /- name: Roll back failed release or completed rehearsal[\s\S]*?- name: Verify exact previous release after rollback/,
  )?.[0] || "";
  assert.match(rollback, /steps\.edge_deploy\.outcome != 'skipped'/);
  assert.match(rollback, /steps\.release_acceptance\.outcome != 'success'/);
  assert.match(rollback, /needs\.prepare_release\.outputs\.operation == 'rehearse'/);
  assert.match(rollback, /command: rollback \$\{\{ env\.EDGE_PREVIOUS_VERSION_ID \}\} --message/);
  assert.match(workflow, /cmp _release_validation\/previous\/edge-state\.json/);
  assert.match(workflow, /--expect-version "\$EDGE_PREVIOUS_VERSION_ID"/);
  assert.doesNotMatch(workflow, /api\/hot-reports/);
  assert.doesNotMatch(workflow, /edge_route_cutover\.py migrate/);
  assert.doesNotMatch(workflow, /edge_route_cutover\.py rollback/);
  assert.doesNotMatch(workflow, /edge_route_cutover\.py purge/);
  assert.match(workflow, /cron: "30 1,5,9,13 \* \* \*"/);
  assert.match(workflow, /vars\.NEUTRAL_SCHEDULE_ENABLED == 'true'/);
  assert.match(workflow, /release-semantics\.json/);
});

test("retired publisher hubs and internal translation checkpoints are never served from a slot", async () => {
  for (const path of ["reports/institutions/jefferies/index.html", "ja/reports/institutions/jefferies/page-2.html", "data/i18n/cache-v1.json.gz"]) {
    for (const prefix of ["/", `/.well-known/edge-release/${RELEASE}/`]) {
      const env = fixture();
      env.STATIC_BUCKET.seed(path, "old indexed material");
      const response = await worker.fetch(new Request(`https://static.example.invalid${prefix}${path}`, {headers: {Range:"bytes=0-1"}}), env);
      assert.equal(response.status, 410);
      assert.match(response.headers.get("x-robots-tag"), /noindex/);
      assert.equal(await response.text(), "");
    }
  }
});

function guideFixture({ age = 0, items = [] } = {}) {
  const env = fixture();
  env.CANONICAL_HOST = "static.example.invalid";
  env.STATIC_BUCKET.seed("reports/index.html", "<h1>Reports</h1><p>Original</p>", { contentType: "text/html" });
  const guide = {
    id: "hot:0123456789abcdef", report_id: "a".repeat(24), title: "AI & capex", institution: "Research",
    added_at: new Date(Date.now() - 3600000).toISOString(), published_date: "2024-01-01",
    path: "/reports/" + "a".repeat(24) + ".html", question: "What matters?", guide: "Compare periods.",
    topic_slug: "artificial-intelligence", related: [{ path: "javascript:alert(1)", title: "unsafe" }],
  };
  env.STATIC_BUCKET.seed("guides", JSON.stringify({
    version: 1, generated_at: new Date(Date.now() - age * 3600000).toISOString(),
    items: items.map((row) => ({ ...guide, ...row })),
  }));
  env.STATIC_BUCKET.rows.set("_discovery/recent-guides/v1.json", env.STATIC_BUCKET.rows.get(PREFIX + "guides"));
  return (path, opts) => worker.fetch(new Request("https://static.example.invalid" + path, opts), env);
}

test("recent collections are server-rendered, separate additions from publication and reject invalid paths", async () => {
  const get = guideFixture({ items: [
    {}, { id: "hot:0000000000000001", report_id: "", path: "/doc.html?id=hot%3A0000000000000001",
      added_at: new Date(Date.now() - 100 * 3600000).toISOString() },
    { title: "<img onerror=x>" }, { path: "https://invalid.example" }, { institution: "富瑞" },
    { added_at: new Date(Date.now() + 3600000).toISOString() }, { added_at: "2020-01-01" },
  ] });
  const response = await get("/reports/recent/?ref=abc");
  const html = await response.text();
  assert.equal(response.headers.get("x-recent-guides"), "v1");
  assert.equal(response.headers.get("x-robots-tag"), null);
  assert.match(html, /data-recent-count="2"/);
  assert.match(html, /AI &amp; capex/);
  assert.match(html, /原报告 2024-01-01/);
  assert.match(html, /近 72 小时补录 · 1 篇/);
  assert.match(html, /rel="nofollow"/);
  assert.doesNotMatch(html, /javascript:|onerror|富瑞|ref=abc|unsafe/);
  const schema = JSON.parse(html.match(/<script type="application\/ld\+json">(.+?)<\/script>/)[1]);
  assert.equal(schema.mainEntity.itemListElement[0].url, "https://static.example.invalid/reports/" + "a".repeat(24) + ".html");
  assert.equal((await get("/reports/recent")).status, 301);
  assert.equal(await (await get("/reports/recent/", {method: "HEAD"})).text(), "");
  assert.equal((await get("/ja/reports/recent/")).status, 404);
});

test("hub additions cannot return a stale static 304 or change locale, release probes and old report paths", async () => {
  const get = guideFixture({items: [{}]});
  const page = await get("/reports/", {headers: {"if-none-match": '"reports/index.html-v1"'}});
  assert.equal(page.status, 200);
  assert.equal(page.headers.has("etag"), false);
  assert.match(await page.text(), /<h1>Reports<\/h1><aside .*?href="\/reports\/recent\/".*?<\/aside><p>Original<\/p>/);
  assert.equal(await (await get("/ko/reports/topics/artificial-intelligence/")).text(), "ko-ai-hub");
  assert.equal(await (await get("/")).text(), "home");
  assert.equal(await (await get("/.well-known/edge-release/" + RELEASE + "/reports/")).text(), "<h1>Reports</h1><p>Original</p>");
  assert.equal((await get("/reports/", {headers: {range: "bytes=0-5"}})).status, 206);
});

test("stale or absent projection omits hub links and marks the collection noindex", async () => {
  for (const get of [guideFixture({age:37, items:[{}]}), guideFixture()]) {
    assert.equal(await (await get("/reports/")).text(), "<h1>Reports</h1><p>Original</p>");
    const response = await get("/reports/recent/");
    assert.match(response.headers.get("x-robots-tag"), /noindex/);
    assert.match(await response.text(), /data-recent-count="0"/);
  }
});

test("Chinese guest home adds a single pair of stable links without touching other language or release bytes", async () => {
  const env = fixture();
  const old = '<div id="guestResearchHome"><form>retained</form><div id="homeChatMessages" class="report-chat-messages"></div></div><!-- guest-research-home:end -->';
  const get = (path, opts) => worker.fetch(new Request("https://static.example.invalid" + path, opts), env);
  env.STATIC_BUCKET.seed("index.html", old, {contentType:"text/html",etag:'"old"'});
  const first = await get("/", {headers: {"If-None-Match": '"old"'}});
  assert.equal(first.status, 200);
  assert.equal(first.headers.has("etag"), false);
  const html = await first.text();
  assert.match(html, /<form>retained<\/form><nav data-report-entry="v1"/);
  assert.match(html, /href="\/reports\/latest\/"/);
  assert.match(html, /href="\/reports\/recent\/"/);
  assert.equal(await (await get("/.well-known/edge-release/" + RELEASE + "/")).text(), old);
  assert.equal(await (await get("/ja/")).text(), "ja-home");
  const head = await get("/", {method:"HEAD"});
  assert.equal(head.headers.has("etag"), false);
  assert.equal(await head.text(), "");
  env.STATIC_BUCKET.seed("index.html", html, {contentType:"text/html",etag:'"new"'});
  assert.equal(await (await get("/")).text(), html);
  assert.equal((await get("/", {headers: {"If-None-Match": '"new"'}})).status, 304);
});

test("latest page exposes dated reports, distinct archive links, and only matching hub links", async () => {
  const env = fixture();
  const get = (path) => worker.fetch(new Request("https://static.example.invalid" + path), env);
  assert.match((await get("/reports/latest/")).headers.get("x-robots-tag"), /noindex/);
  const now = Date.now();
  const day = (days) => new Date(now - days * 86400000).toISOString().slice(0,10);
  const row = {id:"d".repeat(24), title:"New report", catalog_date:day(0), title_date:day(1),
    path:"/reports/" + "d".repeat(24) + ".html", institution:"Research", institution_slug:"example",
    related:[{title:"Historical match",path:"/reports/" + "c".repeat(24) + ".html",catalog_date:day(55)}]};
  env.STATIC_BUCKET.seed("arrivals", JSON.stringify({version:1,generated_at:new Date(now).toISOString(),
    items:[row,{...row,title_date:day(70)}, {...row,path:"/doc.html"}, {...row,title:"<bad>"},
      {...row,title_date:day(-3)}, {...row,institution:"富瑞"}]}));
  env.STATIC_BUCKET.rows.set("_discovery/latest-reports/v1.json", env.STATIC_BUCKET.rows.get(PREFIX + "arrivals"));
  for (const slug of ["example","other"]) env.STATIC_BUCKET.seed("reports/institutions/" + slug + "/index.html",
    "<h1>Research</h1><div>original</div>",{contentType:"text/html"});
  const page = await get("/reports/latest/");
  const html = await page.text();
  assert.equal(page.headers.get("x-latest-reports"), "v1");
  assert.match(html, /data-latest-count="1"/);
  assert.match(html, /New report/);
  assert.match(html, /Historical match/);
  assert.match(html, /标题日期/);
  assert.doesNotMatch(html, /datePublished|<bad>|富瑞/);
  assert.equal((await get("/reports/latest")).status,301);
  assert.equal((await get("/reports/recent/")).headers.get("x-robots-tag"),"noindex, follow");
  assert.match(await (await get("/reports/institutions/example/")).text(), /最新研报.*New report.*original/);
  assert.equal(await (await get("/reports/institutions/other/")).text(), "<h1>Research</h1><div>original</div>");
});

function supplementaryList(list, now, additions = {}) {
  const env = fixture();
  const latest = list === "latest";
  const day = (days) => new Date(now - days * 86400000).toISOString().slice(0, 10);
  const id = "b".repeat(24);
  const row = {
    id: latest ? id : "hot:fedcba9876543210", title: "Original report", path: "/reports/" + id + ".html",
    report_id: id, catalog_date: day(0), title_date: day(1), added_at: new Date(now - 3600000).toISOString(),
    related: [{ path: "/reports/" + "c".repeat(24) + ".html", title: "Prior study", catalog_date: day(45) }],
    ...additions,
  };
  env.STATIC_BUCKET.seed(row.path.slice(1), "untouched report", { contentType: "text/html" });
  env.STATIC_BUCKET.seed("projection", JSON.stringify({ version: 1, generated_at: new Date(now).toISOString(), items: [row] }));
  const key = latest ? "_discovery/latest-reports/v1.json" : "_discovery/recent-guides/v1.json";
  env.STATIC_BUCKET.rows.set(key, env.STATIC_BUCKET.rows.get(PREFIX + "projection"));
  return async (target = "/reports/" + list + "/") =>
    (await worker.fetch(new Request("https://static.example.invalid" + target), env)).text();
}

const reading = {
  path: "/blog/20240229-0123456789abcdef.html", title: '中文研究 "甲" & 乙',
  description: "比较 A & B 的实际成本。", private_note: "never render",
};
const comparison = { question: "增长来自 A & B 吗？", note: "检查两期的 '投入' 口径。", internal: "never render" };

for (const list of ["recent", "latest"]) {
  test(list + " adds escaped public interpretation and comparison, preserving notification and tracking anchors", async () => {
    const now = Date.now();
    const baseline = await supplementaryList(list, now)();
    const get = supplementaryList(list, now, { reading, comparison });
    const html = await get();
    assert.match(html, /<a data-interpretation="20240229-0123456789abcdef" href="\/blog\/20240229-0123456789abcdef\.html">中文研究 &quot;甲&quot; &amp; 乙<\/a>/);
    assert.match(html, /比较 A &amp; B 的实际成本。/);
    assert.match(html, /对照阅读 · 增长来自 A &amp; B 吗？/);
    assert.match(html, /检查两期的 &#39;投入&#39; 口径。/);
    assert.doesNotMatch(html, /never render/);
    assert.equal(await get("/reports/" + "b".repeat(24) + ".html"), "untouched report");
    for (const pattern of [/<a (?!data-interpretation)[^>]*>/g, /<script\b.*?<\/script>/gs, /<body .*?>/g]) {
      assert.deepEqual(html.match(pattern), baseline.match(pattern));
    }
  });

  test(list + " ignores unsafe or incomplete supplements without dropping or changing the original list", async () => {
    const now = Date.now();
    const baseline = await supplementaryList(list, now)();
    for (const path of [
      "https://static.example.invalid" + reading.path, "/" + reading.path, reading.path + "?token=secret",
      reading.path + "#id", reading.path + "\n", "/blog/../" + reading.path, "/blog/20230229-0123456789abcdef.html",
      "/blog/20990101-0123456789abcdef.html", "/blog/20240229-0123456789abcde.html", "/blog/page-2.html",
      "/blog/20240229-0123456789abcd%65f.html", "/doc.html?id=x", "javascript:alert(1)", [reading.path],
    ]) {
      assert.equal(await supplementaryList(list, now, { reading: { ...reading, path } })(), baseline);
    }
    for (const text of ["", "  ", "<script>bad()</script>", "name@example.invalid", "https://example.invalid",
      "token=secret", "富瑞", "bad\u202Etext", "x".repeat(481), null, {}]) {
      const extra = { reading: { ...reading, description: text }, comparison: { ...comparison, note: text } };
      assert.equal(await supplementaryList(list, now, extra)(), baseline);
    }
    const partial = { reading: { ...reading, title: "" }, comparison: { ...comparison, question: " " } };
    assert.equal(await supplementaryList(list, now, partial)(), baseline);
  });

  test(list + " only adds comparison for an eligible older link, independent of interpretation availability", async () => {
    const now = Date.now();
    for (const related of [[], [{ title: "Bad link", path: "/admin" }], null]) {
      const html = await supplementaryList(list, now, { reading, comparison, related })();
      assert.match(html, /data-interpretation/);
      assert.doesNotMatch(html, /对照阅读|增长来自|Bad link/);
    }
    const html = await supplementaryList(list, now, { reading: { ...reading, path: "/draft" }, comparison })();
    assert.match(html, /对照阅读/);
    assert.doesNotMatch(html, /中文解读|data-interpretation/);
  });
}

test("English research comparisons preserve commentary, established links and release probes", async () => {
  const env = fixture();
  const base = '<div id="guestResearchHome" lang="en"><section><form>existing form</form><div id="homeChatMessages" class="report-chat-messages"></div></section></div><!-- localized-research-body:end --><main>existing commentary</main>';
  const get = (path, opts) => worker.fetch(new Request("https://static.example.invalid" + path, opts), env);
  env.STATIC_BUCKET.seed("en/index.html", base, { contentType:"text/html", etag:'"old"' });
  const first = await get("/en/", {headers:{"If-None-Match":'"old"'}});
  assert.equal(first.status, 200);
  assert.equal(first.headers.has("etag"), false);
  const html = await first.text();
  assert.equal(html.match(/id="earnings-comparison"/g).length, 1);
  assert.equal(html.match(/data-research-prompt=/g).length, 3);
  assert.equal(html.match(/href="https:\/\/static\.cninfo\.com\.cn\/finalpage\/[0-9-]+\/[0-9]+\.PDF#page=\d+"/g).length, 3);
  assert.equal(html.match(/href="\/reports\/[0-9a-f]{24}\.html"/g).length, 4);
  assert.match(html, /<form>existing form<\/form>/);
  assert.ok(html.endsWith("<main>existing commentary</main>"));
  assert.doesNotMatch(html, /\/report\.html\?|\/en\/reports\/|\/download\b/);
  assert.equal(await (await get("/.well-known/edge-release/" + RELEASE + "/en/")).text(), base);
  assert.equal(await (await get("/ja/")).text(), "ja-home");
  const head = await get("/en/", {method:"HEAD"});
  assert.equal(head.headers.has("etag"), false);
  assert.equal(await head.text(), "");
  env.STATIC_BUCKET.seed("en/index.html", html, {contentType:"text/html"});
  assert.equal(await (await get("/en/")).text(), html);
  env.STATIC_BUCKET.seed("en/index.html", base.replace('lang="en"', 'lang="ja"'), {contentType:"text/html"});
  assert.doesNotMatch(await (await get("/en/")).text(), /earnings-comparison/);
});

test("reading filters use only validated rows and can be cleared without reloading or changing report links", async () => {
  const get = guideFixture({ items: [
    { reading, related: [{title: "Old study", path: "/reports/" + "c".repeat(24) + ".html"}] },
    { id: "hot:0000000000000001", title: "Solar", added_at: new Date(Date.now() - 100 * 3600000).toISOString() },
    { title: "<bad>", reading },
  ] });
  const html = await (await get("/reports/recent/")).text();
  assert.match(html, /role="search" aria-label="筛选本页研报" hidden/);
  assert.match(html, /有同题资料（1）/);
  assert.match(html, /有中文解读（1）/);
  assert.doesNotMatch(await (await guideFixture()("/reports/recent/")).text(), /id="reading-query"/);
  const latest = await supplementaryList("latest", Date.now(), { reading })();
  assert.match(latest, /id="reading-query"/);
  assert.doesNotMatch(latest, /data-filter="(?:reading|related)"/); // All results have both.
  const query = {value: "", focus() { this.focused = true; }};
  const fields = {
    "input[type=search]": query, "[data-filter=related]": {}, "[data-filter=reading]": {},
    "[role=status]": {}, p: {}, button: {addEventListener(name,fn) { this[name] = fn; }},
  };
  const panel = {hidden: true, querySelector: key => fields[key], addEventListener(name,fn) { this[name] = fn; }};
  const rows = ["AI & Capex", "AI Solar"].map((textContent,index) => ({
    textContent, querySelector: (selector) => index === 0 && ["aside a","h4 a"].includes(selector),
  }));
  const sections = rows.map(row => ({heading:{textContent:"收录 · 1 篇"},
    querySelector() {return this.heading;}, querySelectorAll() {return [row];}}));
  const script = html.match(/<script id="reading-filter-script">([\s\S]+?)<\/script>/)[1];
  const {runInNewContext} = await import("node:vm");
  runInNewContext(script, {document:{querySelector:()=>panel, querySelectorAll:()=>sections}, window:{addEventListener(){}}});
  assert.equal(panel.hidden,false);
  query.value = "ＡＩ   solar";
  panel.input();
  assert.deepEqual(rows.map(row => row.hidden), [true,false]);
  assert.equal(sections[0].hidden,true);
  assert.equal(fields["[role=status]"].textContent, "显示 1 / 2 篇");
  fields["[data-filter=related]"].checked = true;
  panel.input();
  assert.equal(fields.p.hidden,false);
  assert.equal(sections[1].hidden,true);
  fields.button.click();
  assert.equal(query.focused,true);
  assert.equal(fields.p.hidden,true);
  assert.deepEqual(rows.map(row => row.hidden), [false,false]);
  fields["[data-filter=reading]"].checked = true;
  panel.input();
  assert.deepEqual(rows.map(row => row.hidden), [false,true]);
});

for (const [lang, native, keyword] of [
  ["it", "Italiano", "stime degli analisti"], ["de", "Deutsch", "Analystenschätzungen"],
  ["fr", "Français", "prévisions des analystes"],
]) {
  test("Earnings guide retains the approved " + lang + " collection, links and access routes", async () => {
    const env = fixture();
    const root = "https://static.example.invalid";
    const path = "/" + lang + "/";
    const home = root + path;
    const get = (url = path, opts) => worker.fetch(new Request(root + url, opts), env);
    const seed = (html) => env.STATIC_BUCKET.seed(lang + "/index.html", html, { contentType: "text/html", etag: '"old"' });
    const article = "blog/20261106-23d06b09965532c1.html";
    const title = "KC桌面 · " + native;
    const graph = { "@type": "CollectionPage", url: home, name: title, inLanguage: lang,
      mainEntity: { "@type": "ItemList", numberOfItems: 1, itemListElement: [{ url: home + article }] } };
    const header = '<title>' + title + '</title><meta name="description" content="' + title + '">';
    const share = '<meta property="og:image" content="' + root + '/card.png">';
    const alternate = '<link rel="alternate" hreflang="' + lang + '" href="' + home + '">';
    const card = '<h2><a href="' + home + article + '">Apple</a></h2>';
    const base = '<html lang="' + lang + '"><head>' + header + '<meta name="robots" content="index,follow">'
      + '<link rel="canonical" href="' + home + '">' + alternate + share
      + '<script type="application/ld+json">' + JSON.stringify(graph) + '</script></head>'
      + '<body data-extended-portal="full" data-extended-ui="portal-shared-v1">'
      + '<nav><a href="' + root + '/research.html">AI Research</a><button id="accountGate">Login</button></nav>'
      + '<h1 id="searchTitle">' + title + '</h1><label><input id="searchInput"></label><div id="extendedResults">'
      + card + " ".repeat(530 * 1024) + '</div></body></html>';
    seed(base);
    const response = await get(path, {headers: {"If-None-Match": '"old"'}});
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("content-language"), lang);
    assert.equal(response.headers.has("etag"), false);
    const html = await response.text();
    assert.equal(html.match(/id="earnings-guide"/g)?.length, 1);
    assert.ok(html.includes(share) && html.includes(alternate) && html.includes(card));
    assert.ok(html.includes('<button id="accountGate">Login</button>') && html.includes('<input id="searchInput">'));
    assert.ok(html.indexOf('id="earnings-guide"') > html.indexOf('</label>'));
    assert.ok(html.includes('data-research-entry="earnings_guide_' + lang + '"'));
    assert.ok(html.includes('href="' + path + article + '"'));
    assert.ok(html.includes('href="/research.html" hreflang="zh-Hans"'));
    assert.ok(!html.includes(path + "reports/") && !html.includes(path + "research.html"));
    const schema = JSON.parse(html.match(/<script type="application\/ld\+json">([^<]+)<\/script>/)[1]);
    assert.deepEqual(schema.mainEntity, graph.mainEntity);
    assert.ok(schema.name.includes(keyword) && schema.name.endsWith(title));
    assert.ok(html.includes('<title>' + schema.name + '</title>'));
    assert.ok(html.includes('<meta property="og:title" content="' + schema.name + '">'));
    assert.ok(html.includes('<meta name="description" content="' + schema.description + '">'));
    assert.ok(html.includes('<meta property="og:description" content="' + schema.description + '">'));
    assert.ok(html.match(/<h1 id="searchTitle">([^<]+)<\/h1>/)[1].includes(keyword));
    assert.equal(await (await get(path + "?q=Apple")).text(), html);
    assert.equal(await (await get("/.well-known/edge-release/" + RELEASE + path)).text(), base);
    const head = await get(path, {method:"HEAD"});
    assert.equal(head.headers.has("etag"), false);
    assert.equal(await head.text(), "");
    assert.equal(await (await get(path, {headers:{Range:"bytes=0-71"}})).text(), Buffer.from(base).subarray(0, 72).toString());
    env.STATIC_BUCKET.seed(lang + "/" + article, base, { contentType: "text/html" });
    assert.equal(await (await get(path + article)).text(), base);
    for (const unchanged of [html, base.replace("index,follow", "noindex,follow"),
      base.replace("CollectionPage", "Article"), base.replace(header, "<title>Custom</title>"),
      base.replace('lang="' + lang + '"', 'lang="es"'), base.replace('portal-shared-v1', 'other')]) {
      seed(unchanged);
      assert.equal(await (await get()).text(), unchanged);
    }
    seed(base.replace(card, "").replace('/research.html', '/unavailable'));
    const retired = await (await get()).text();
    assert.ok(retired.includes(keyword));
    assert.doesNotMatch(retired, /data-research-entry|href="\/(de|it|fr)\/blog\//);
  });
}
