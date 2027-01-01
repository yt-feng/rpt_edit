const ALLOWED_PREFIX = /^(?:edge-static\/slots\/([ab])|edge-static\/releases\/([0-9a-f]{32}))\/$/;
const RELEASE_ID = /^[0-9a-f]{32}$/;
const TREE_SHA256 = /^[0-9a-f]{64}$/;
const RELEASE_CHECK_PATH = /^\/\.well-known\/edge-release\/([0-9a-f]{32})(?:\/(.*))?$/;
const EDGE_STATE_PATH = "/.well-known/edge-state";
const SHADOW_ROBOTS_POLICY = "noindex, nofollow, noarchive";
const SHADOW_ROBOTS_BODY = "User-agent: *\nDisallow: /\n";

const CACHE_POLICY = Object.freeze({
  html: Object.freeze({
    browser: "public, max-age=60",
    edge: "public, max-age=900, stale-while-revalidate=3600, stale-if-error=86400",
  }),
  runtimeJson: Object.freeze({
    browser: "public, max-age=300",
    edge: "public, max-age=300, stale-while-revalidate=300, stale-if-error=86400",
  }),
  seo: Object.freeze({
    browser: "public, max-age=300",
    edge: "public, max-age=900, stale-while-revalidate=3600, stale-if-error=86400",
  }),
  immutable: Object.freeze({
    browser: "public, max-age=31536000, immutable",
    edge: "public, max-age=31536000, immutable",
  }),
  shortAsset: Object.freeze({
    browser: "public, max-age=300",
    edge: "public, max-age=900, stale-while-revalidate=3600, stale-if-error=86400",
  }),
});

const VERSIONABLE_ASSET = /\.(?:avif|css|gif|ico|jpe?g|js|mjs|png|svg|ttf|wasm|webp|woff2?)$/i;
const CONTENT_HASH = /^[0-9a-f]{8,64}$/i;
const LOCALE_CONTENT_LANGUAGES = Object.freeze({
  "en": "en",
  "fr": "fr",
  "pt": "pt",
  "es": "es",
  "ja": "ja",
  "tr": "tr",
  "ru": "ru",
  "ar": "ar",
  "ko": "ko",
  "th": "th",
  "it": "it",
  "de": "de",
  "vi": "vi",
  "ms": "ms",
  "id": "id",
  "tl": "tl",
  "hi": "hi",
  "zh-Hant": "zh-Hant",
  "pl": "pl",
  "cs": "cs",
  "nl": "nl",
  "km": "km",
  "my": "my",
  "fa": "fa",
  "gu": "gu",
  "ur": "ur",
  "te": "te",
  "mr": "mr",
  "he": "he",
  "bn": "bn",
  "ta": "ta",
  "uk": "uk",
  "bo": "bo",
  "kk": "kk",
  "mn": "mn",
  "ug": "ug",
  "yue": "yue"
});
const CANONICAL_PATHS = Object.freeze({
  "/index": "/",
  "/index.html": "/",
  "/reports": "/reports/",
  "/reports/index.html": "/reports/",
  "/blog": "/blog/",
  "/blog/index.html": "/blog/",
  // Older cached app.js builds resolved the Excel import against the blog page.
  "/blog/assets/xlsx-export.js": "/assets/xlsx-export.js",
  "/reports/institutions/bernstein": "/reports/institutions/bernstein/",
  "/reports/institutions/bernstein/index.html": "/reports/institutions/bernstein/",
  "/charts.html": "/charts",
});

function localePath(pathname) {
  const match = /^\/([^/]+)(?=\/|$)/.exec(String(pathname || ""));
  if (!match || !Object.hasOwn(LOCALE_CONTENT_LANGUAGES, match[1])) {
    return { prefix: "", pathname: String(pathname || "") };
  }
  const prefix = `/${match[1]}`;
  return {
    prefix,
    pathname: String(pathname || "").slice(prefix.length) || "/",
  };
}

function canonicalPath(pathname) {
  if (pathname === "/cn" || pathname === "/cn/index.html") return "/cn/";
  if (pathname === "/reports/latest" || pathname === "/reports/latest/index.html") return "/reports/latest/";
  if (pathname === "/reports/recent" || pathname === "/reports/recent/index.html") return "/reports/recent/";
  const localized = localePath(pathname);
  if (localized.prefix && pathname === localized.prefix) return `${localized.prefix}/`;
  const target = CANONICAL_PATHS[localized.pathname] || "";
  return target && localized.prefix ? `${localized.prefix}${target}` : target;
}

function contentLanguage(pathname) {
  const releaseCheck = RELEASE_CHECK_PATH.exec(String(pathname || ""));
  const contentPath = releaseCheck ? `/${releaseCheck[2] || ""}` : pathname;
  if (contentPath === "/terms.html" || contentPath === "/terms"
    || contentPath === "/developer-api-en.html" || contentPath === "/developer-api-en") return "en";
  const localizedData = /^\/data\/i18n\/([^/]+)(?=\/|$)/.exec(contentPath);
  if (localizedData && Object.hasOwn(LOCALE_CONTENT_LANGUAGES, localizedData[1])) {
    return LOCALE_CONTENT_LANGUAGES[localizedData[1]];
  }
  const localizedSitemap = /^\/sitemap-(?:extended-)?([A-Za-z-]+)\.xml$/.exec(contentPath);
  if (localizedSitemap && Object.hasOwn(LOCALE_CONTENT_LANGUAGES, localizedSitemap[1])) {
    return LOCALE_CONTENT_LANGUAGES[localizedSitemap[1]];
  }
  const localized = localePath(contentPath);
  return localized.prefix
    ? LOCALE_CONTENT_LANGUAGES[localized.prefix.slice(1)]
    : "zh-Hans";
}

function canonicalPathForResolved(pathname, relative, candidate) {
  const sourcePath = String(pathname || "");
  if (!sourcePath || sourcePath.endsWith("/")) return "";
  const localized = localePath(sourcePath);
  // Dynamic canonicalization belongs to the new locale namespaces only.  The
  // established Chinese routes keep their existing behavior until they are
  // reviewed as a separate release.
  if (!localized.prefix) return "";
  const contentPath = localized.pathname;
  if (/^\/(?:api|assets|data|\.well-known)(?:\/|$)/i.test(contentPath)
    || /^\/favicon(?:\.|$)/i.test(contentPath)) {
    return "";
  }

  const lowerRelative = String(relative || "").toLowerCase();
  const lowerCandidate = String(candidate || "").toLowerCase();
  if (/\/index\.html$/i.test(contentPath)
    && lowerCandidate === lowerRelative
    && lowerCandidate.endsWith("/index.html")) {
    return sourcePath.replace(/index\.html$/i, "");
  }
  const lastSegment = lowerRelative.split("/").pop() || "";
  if (!lowerCandidate || !lastSegment || lastSegment.includes(".")) return "";
  if (lowerCandidate === `${lowerRelative}/index.html`) return `${sourcePath}/`;
  if (lowerCandidate !== `${lowerRelative}.html`) return "";
  // /charts is already the explicit pretty canonical for charts.html.
  if (Object.values(CANONICAL_PATHS).includes(contentPath)) return "";
  return `${sourcePath}.html`;
}

function canonicalRedirect(url, canonicalHostValue = "", targetPath = canonicalPath(url.pathname)) {
  const canonicalHost = String(canonicalHostValue || "").trim().toLowerCase();
  const hostNeedsRedirect = Boolean(canonicalHost && url.hostname.toLowerCase() !== canonicalHost);
  if (!targetPath && !hostNeedsRedirect) return null;
  const target = new URL(url);
  if (canonicalHost) {
    target.protocol = "https:";
    target.host = canonicalHost;
  }
  if (targetPath) target.pathname = targetPath;
  const headers = new Headers({
    location: target.toString(),
    "cache-control": "no-store",
    "cloudflare-cdn-cache-control": "no-store",
    "content-language": contentLanguage(target.pathname),
    "x-origin-class": "edge-static",
  });
  return new Response(null, { status: 301, headers });
}

function safeRelativePath(pathname) {
  let decoded;
  try {
    decoded = decodeURIComponent(pathname);
  } catch {
    return null;
  }
  if (decoded.includes("\0") || decoded.includes("\\") || decoded.includes("//")) return null;
  const relative = decoded.replace(/^\/+/, "");
  const parts = relative.split("/");
  if (parts.some((part) => part === "." || part === "..")) return null;
  if (!relative || relative.endsWith("/")) return relative + "index.html";
  return relative;
}

function candidatePaths(relative) {
  const values = [relative];
  const last = relative.split("/").pop() || "";
  if (last && !last.includes(".")) {
    values.push(relative + ".html");
    values.push(relative + "/index.html");
  }
  return [...new Set(values)];
}

// Reserve the complete private path before static lookup, including localized,
// extensionless, conditional and release-check requests. Never reuse an
// object's public validators or a previously authorized response.
async function privateDocument(request, env, prefix, releaseCheck) {
  const headers = {
    "cache-control": "private, no-store, no-transform",
    "cloudflare-cdn-cache-control": "no-store",
    "vary": "Authorization, Sec-Fetch-Mode, Accept",
    "content-type": "text/html; charset=utf-8",
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "x-robots-tag": "noindex, nofollow, noarchive",
    "referrer-policy": "no-referrer",
    "content-security-policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'self'",
  };
  const absent = (body = null) => new Response(body, { status: 404, headers });
  const url = new URL(request.url);
  if (releaseCheck || !["/activity", "/activity.html"].includes(url.pathname)) return absent();
  const authorization = request.headers.get("authorization");
  if (!authorization) {
    // Browser navigation cannot attach a bearer token. Only send an empty
    // entry point to retry with the current session. No protected HTML here.
    const mode = request.headers.get("sec-fetch-mode");
    const navigation = mode === "navigate" || (!mode && /\btext\/html\b/i.test(request.headers.get("accept") || ""));
    if (request.method === "GET" && navigation && !request.headers.has("range")) {
      return absent('<!doctype html><meta charset="utf-8"><body><script src="/assets/private-entry.js"></script>');
    }
    return absent();
  }
  if (!/^Bearer \S+$/i.test(authorization) || typeof env.API?.fetch !== "function") return absent();
  try {
    const auth = await env.API.fetch(new Request(new URL("/api/auth", url), {
      // Workers support manual redirects. Reject any non-200 response below.
      headers: { authorization }, redirect: "manual",
    }));
    if (auth.status !== 200 || auth.redirected) return absent();
    const { user } = await auth.json();
    if (!user?.id || user.disabled !== false || user.role !== "super" || user.is_super !== true) return absent();
    const key = prefix + "activity.html";
    const head = request.method === "HEAD";
    const object = head ? await env.STATIC_BUCKET.head(key) : await env.STATIC_BUCKET.get(key);
    if (!object) return absent();
    return new Response(head ? null : object.body, { headers: { ...headers, "x-private-view": "verified" } });
  } catch {
    return absent();
  }
}

function fallbackContentType(path) {
  const extension = (path.match(/\.([a-z0-9]+)$/i) || [])[1] || "";
  const types = {
    html: "text/html; charset=utf-8",
    css: "text/css; charset=utf-8",
    js: "text/javascript; charset=utf-8",
    json: "application/json; charset=utf-8",
    xml: "application/xml; charset=utf-8",
    txt: "text/plain; charset=utf-8",
    svg: "image/svg+xml",
    jpg: "image/jpeg",
    jpeg: "image/jpeg",
    png: "image/png",
    webp: "image/webp",
    ico: "image/x-icon",
    pdf: "application/pdf",
    wasm: "application/wasm",
    woff: "font/woff",
    woff2: "font/woff2",
  };
  return types[extension.toLowerCase()] || "application/octet-stream";
}

function isVersionedAsset(path, url) {
  if (!VERSIONABLE_ASSET.test(path)) return false;
  const segments = path.split("/");
  const filename = segments.pop() || "";
  const stem = filename.replace(/\.[^.]+$/, "");
  if (segments.some((segment) => CONTENT_HASH.test(segment))) return true;
  if (stem.split(/[._-]/).some((part) => CONTENT_HASH.test(part))) return true;
  const versions = url.searchParams.getAll("v");
  return versions.length === 1 && CONTENT_HASH.test(versions[0]);
}

function cachePolicyFor(path, url) {
  const lower = path.toLowerCase();
  if (lower.endsWith(".html")) return CACHE_POLICY.html;
  if (lower.endsWith(".json")) return CACHE_POLICY.runtimeJson;
  if (lower.endsWith(".xml") || lower.endsWith(".txt")) return CACHE_POLICY.seo;
  if (isVersionedAsset(path, url)) return CACHE_POLICY.immutable;
  return CACHE_POLICY.shortAsset;
}

function responseHeaders(object, path, url, releaseCheck = false) {
  const headers = new Headers();
  object.writeHttpMetadata(headers);
  headers.set("content-type", headers.get("content-type") || fallbackContentType(path));
  headers.set("content-language", contentLanguage(url.pathname));
  // The active Worker binding changes between immutable releases, so edge policy
  // is authoritative even when an older object carries legacy upload metadata.
  const cachePolicy = cachePolicyFor(path, url);
  headers.set("cache-control", releaseCheck ? "no-store" : cachePolicy.browser);
  // This Worker is the canonical-host gateway.  Its entrypoint must run before
  // any reusable representation is selected, otherwise an alias response can
  // be replayed to the canonical host by a shared Workers Cache key.
  headers.set("cloudflare-cdn-cache-control", "no-store");
  if (object.httpEtag) headers.set("etag", object.httpEtag);
  if (object.uploaded instanceof Date && Number.isFinite(object.uploaded.getTime())) {
    headers.set("last-modified", object.uploaded.toUTCString());
  }
  headers.set("accept-ranges", "bytes");
  headers.set("access-control-allow-origin", "*");
  headers.set("x-content-type-options", "nosniff");
  headers.set("referrer-policy", "strict-origin-when-cross-origin");
  headers.set("x-frame-options", "SAMEORIGIN");
  headers.set("x-origin-class", "edge-static");
  return headers;
}

function splitEtags(value) {
  const values = [];
  let start = 0;
  let quoted = false;
  for (let index = 0; index < value.length; index += 1) {
    const character = value[index];
    if (character === '"') quoted = !quoted;
    if (character === "," && !quoted) {
      values.push(value.slice(start, index).trim());
      start = index + 1;
    }
  }
  values.push(value.slice(start).trim());
  return values.filter(Boolean);
}

function weakEtag(value) {
  const trimmed = String(value || "").trim();
  return /^W\//i.test(trimmed) ? trimmed.slice(2).trim() : trimmed;
}

function isNotModified(request, object) {
  const ifNoneMatch = request.headers.get("if-none-match");
  if (ifNoneMatch !== null) {
    const candidates = splitEtags(ifNoneMatch);
    if (candidates.includes("*")) return true;
    if (!object.httpEtag) return false;
    const current = weakEtag(object.httpEtag);
    return candidates.some((candidate) => weakEtag(candidate) === current);
  }

  const ifModifiedSince = request.headers.get("if-modified-since");
  if (!ifModifiedSince || !(object.uploaded instanceof Date)) return false;
  const requestedTime = Date.parse(ifModifiedSince);
  const uploadedTime = object.uploaded.getTime();
  if (!Number.isFinite(requestedTime) || !Number.isFinite(uploadedTime)) return false;
  // HTTP dates have one-second precision. Compare the same value advertised in
  // Last-Modified instead of treating sub-second storage metadata as newer.
  return Math.floor(uploadedTime / 1000) <= Math.floor(requestedTime / 1000);
}

function isIfRangeMatch(request, object) {
  const value = String(request.headers.get("if-range") || "").trim();
  if (!value) return true;

  // If-Range uses strong entity-tag comparison. A weak validator must fall
  // back to the complete representation even if its opaque value matches.
  if (value.startsWith('"') || /^W\//i.test(value)) {
    const current = String(object.httpEtag || "").trim();
    return Boolean(current) && !/^W\//i.test(value) && !/^W\//i.test(current) && value === current;
  }

  if (!(object.uploaded instanceof Date)) return false;
  const requestedTime = Date.parse(value);
  const uploadedTime = object.uploaded.getTime();
  if (!Number.isFinite(requestedTime) || !Number.isFinite(uploadedTime)) return false;
  return Math.floor(uploadedTime / 1000) <= Math.floor(requestedTime / 1000);
}

function parseByteRange(value, size) {
  if (!Number.isSafeInteger(size) || size < 0) return null;
  const match = /^bytes=(\d*)-(\d*)$/i.exec(String(value || "").trim());
  if (!match || (!match[1] && !match[2]) || size === 0) return null;

  let start;
  let end;
  if (!match[1]) {
    const suffix = Number(match[2]);
    if (!Number.isSafeInteger(suffix) || suffix <= 0) return null;
    start = Math.max(0, size - suffix);
    end = size - 1;
  } else {
    start = Number(match[1]);
    end = match[2] ? Number(match[2]) : size - 1;
    if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 0 || end < start || start >= size) {
      return null;
    }
    end = Math.min(end, size - 1);
  }
  return { offset: start, length: end - start + 1 };
}

async function resolveObject(env, prefix, relative, headOnly, request, allowRange = true) {
  for (const candidate of candidatePaths(relative)) {
    const key = prefix + candidate;
    const rangeRequested = allowRange && !headOnly && request.headers.has("Range");
    if (headOnly) {
      const object = await env.STATIC_BUCKET.head(key);
      if (object) return { object, candidate };
      continue;
    }
    if (!rangeRequested) {
      const object = await env.STATIC_BUCKET.get(key);
      if (object) return { object, candidate };
      continue;
    }

    // R2 does not evaluate If-Range. Read metadata first so a stale validator
    // yields the complete 200 representation and only a genuinely invalid byte
    // range becomes 416. Storage errors are deliberately not rewritten as 416.
    const metadata = await env.STATIC_BUCKET.head(key);
    if (!metadata) continue;
    if (request.headers.has("If-Range") && !isIfRangeMatch(request, metadata)) {
      const object = await env.STATIC_BUCKET.get(key);
      if (object) return { object, candidate };
      continue;
    }
    const range = parseByteRange(request.headers.get("Range"), metadata.size);
    if (!range) return { rangeError: true, object: metadata, candidate };
    const object = await env.STATIC_BUCKET.get(key, { range });
    if (object) return { object, candidate };
  }
  return null;
}

function isShadowMode(env) {
  return env.SHADOW_MODE === "true";
}

function protectShadowResponse(response, shadowMode) {
  if (!shadowMode) return response;
  const headers = new Headers(response.headers);
  headers.set("x-robots-tag", SHADOW_ROBOTS_POLICY);
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

function shadowRobotsResponse(request) {
  const headers = new Headers({
    "content-type": "text/plain; charset=utf-8",
    "content-language": "zh-Hans",
    "content-length": String(new TextEncoder().encode(SHADOW_ROBOTS_BODY).byteLength),
    "cache-control": "no-store",
    "cloudflare-cdn-cache-control": "no-store",
    "x-origin-class": "edge-static",
    "x-robots-tag": SHADOW_ROBOTS_POLICY,
  });
  return new Response(request.method === "HEAD" ? null : SHADOW_ROBOTS_BODY, {
    status: 200,
    headers,
  });
}

// Read-only public projection. Upload state, access records and PDFs are
// outside this renderer. A missing or stale projection leaves all hubs intact.
const RECENT_PATH = "/reports/recent/";
const RECENT_KEY = "_discovery/recent-guides/v1.json";
const HOUR_MS = 3600000;
const PUBLIC_REPORT_PATH = /^\/reports\/[a-f0-9]{24}\.html$/;

function guideText(value, limit) {
  if (typeof value !== "string" || value.length > limit ||
    /[<>@\\\x00-\x1f]|:\/\/|www\.|jefferies|富瑞|\bjef\b|(?:token|signature|key)=/iu.test(value)) return "";
  return value.trim();
}

// Enrich only the two reading lists, using the verified public projection.
// A malformed supplement is discarded independently of the underlying report.
function supplementText(value, limit) {
  const text = guideText(value, limit);
  if (!text || /[\p{Cf}\p{Cc}]/u.test(text)) return "";
  const normalized = text.normalize("NFKC");
  return guideText(normalized, limit) && !/(?:^|\D)1[3-9]\d{9}(?!\d)|\b[a-f0-9]{24,}\b/i.test(normalized) ? text : "";
}

function readingExtras(item, related, today) {
  const extra = {};
  const article = item.reading;
  const match = typeof article?.path === "string" &&
    /^\/blog\/(20\d{2})(\d{2})(\d{2})-[0-9a-f]{16}\.html$/.exec(article.path);
  if (match && latestDay(match[1] + "-" + match[2] + "-" + match[3], today)) {
    const title = supplementText(article.title, 160);
    const description = supplementText(article.description, 480);
    if (title && description) extra.reading = { path: article.path, title, description };
  }
  if (related.length && item.comparison) {
    const question = supplementText(item.comparison.question, 180);
    const note = supplementText(item.comparison.note, 480);
    if (question && note) extra.comparison = { question, note };
  }
  return extra;
}

function publicGuide(item, now) {
  if (!item || typeof item !== "object" || !/^hot:[0-9a-f]{16}$/.test(item.id)) return null;
  const added = Date.parse(item.added_at);
  if (!Number.isFinite(added) || added > now || now - added >= 28 * 24 * HOUR_MS) return null;
  const title = guideText(item.title, 160);
  if (!title || (item.institution && !guideText(item.institution, 100))) return null;
  const path = item.report_id ? "/reports/" + item.report_id + ".html" : "/doc.html?id=" + encodeURIComponent(item.id);
  if (item.path !== path || (item.report_id && !PUBLIC_REPORT_PATH.test(path))) return null;
  const related = Array.isArray(item.related) ? item.related.filter((other) =>
    other && guideText(other.title, 160) && typeof other.path === "string" && PUBLIC_REPORT_PATH.test(other.path)
      && other.path !== path).slice(0, 2) : [];
  const slug = (value) => typeof value === "string" && /^[a-z0-9-]{1,90}$/.test(value) ? value : "";
  return {
    title, path, id: item.id, added, related, fresh: now - added < 72 * HOUR_MS,
    ...readingExtras(item, related, new Date(now + 8 * HOUR_MS).toISOString().slice(0, 10)),
    institution: guideText(item.institution, 100), question: guideText(item.question, 180), guide: guideText(item.guide, 480),
    topic: slug(item.topic_slug), bank: slug(item.institution_slug),
    published: /^\d{4}-\d\d-\d\d$/.test(item.published_date) ? item.published_date : "",
  };
}

async function recentGuides(env, timeoutMs, key = RECENT_KEY) {
  let timer;
  try {
    const read = async () => {
      const object = await env.STATIC_BUCKET.get(key);
      if (!object || object.size > 384 * 1024) return [];
      const data = await new Response(object.body).json();
      const age = Date.now() - Date.parse(data.generated_at);
      if (data.version !== 1 || !(age >= 0 && age < 36 * HOUR_MS) || !Array.isArray(data.items)) return [];
      const now = Date.now();
      if (key === LATEST_KEY) return data.items.slice(0, 30).map((row) => publicArrival(row, now)).filter(Boolean);
      return data.items.slice(0, 40).map((row) => publicGuide(row, now)).filter(Boolean).sort((a, b) => b.added - a.added);
    };
    return await Promise.race([read(), new Promise((resolve) => { timer = setTimeout(() => resolve([]), timeoutMs); })]);
  } catch {
    return [];
  } finally {
    clearTimeout(timer);
  }
}

function guideHTML(value) {
  return String(value).replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;").replaceAll("'", "&#39;");
}

function interpretationHTML(reading) {
  if (!reading) return "";
  return '<h4>中文解读　<a data-interpretation="' + guideHTML(reading.path.slice(6, -5)) + '" href="'
    + guideHTML(reading.path) + '">' + guideHTML(reading.title) + '</a></h4><p>'
    + guideHTML(reading.description) + '</p>';
}

function comparisonHTML(comparison) {
  if (!comparison) return "";
  return '<h4>对照阅读 · ' + guideHTML(comparison.question) + '</h4><p>' + guideHTML(comparison.note) + '</p>';
}

function guideCard(row) {
  const date = new Date(row.added + 8 * HOUR_MS).toISOString().slice(0, 10);
  const context = [row.institution, row.published && "原报告 " + row.published, "本站补录 " + date].filter(Boolean);
  return '<article id="r-' + row.id.slice(4) + '"><p class="dates">' + guideHTML(context.join("　·　")) + '</p>'
    + '<h3><a data-guide="' + row.id + '" href="' + row.path + '"' + (PUBLIC_REPORT_PATH.test(row.path) ? "" : ' rel="nofollow"')
    + '>' + guideHTML(row.title) + '</a></h3>'
    + (row.question && row.guide ? '<h4>' + guideHTML(row.question) + '</h4><p>' + guideHTML(row.guide) + '</p>' : "")
    + interpretationHTML(row.reading)
    + (row.related.length ? '<aside>同题阅读<ul>' + row.related.map((r) =>
      '<li><a href="' + r.path + '">' + guideHTML(r.title) + '</a></li>').join("") + '</ul>'
      + comparisonHTML(row.comparison) + '</aside>' : "") + '</article>';
}

// The signed-off, public rows remain in the document even when scripting is
// unavailable. A filter only narrows these rows; the full catalog is separate.
function readingFilters(rows) {
  if (!rows.length) return "";
  const option = (name, label, count) => count > 0 && count < rows.length
    ? '<label><input type="checkbox" data-filter="' + name + '">' + label + '（' + count + '）</label>' : "";
  return '<div class="reading-filter" role="search" aria-label="筛选本页研报" hidden>'
    + '<label for="reading-query">在本页查找</label>'
    + '<div class="reading-fields"><input type="search" id="reading-query" maxlength="120" autocomplete="off"'
    + ' placeholder="公司、行业、机构或关键词"><button type="button">清空筛选</button></div>'
    + '<div class="reading-options">'
    + option("related", "有同题资料", rows.filter((row) => row.related.length).length)
    + option("reading", "有中文解读", rows.filter((row) => row.reading).length)
    + '<span role="status" aria-atomic="true"></span></div>'
    + '<p hidden>本页没有匹配项。可减少关键词、清空筛选，或<a href="/?view=catalog">检索全部研报</a>。</p></div>';
}

const READING_FILTER_SCRIPT = String.raw`<script id="reading-filter-script">
(() => {
  const panel = document.querySelector(".reading-filter");
  if (!panel) return;
  const query = panel.querySelector("input[type=search]");
  const related = panel.querySelector("[data-filter=related]");
  const reading = panel.querySelector("[data-filter=reading]");
  const reset = panel.querySelector("button");
  const normalize = value => value.normalize("NFKC").toLowerCase().trim();
  const groups = Array.from(document.querySelectorAll("main > section"), section => {
    const heading = section.querySelector("h2");
    const title = heading.textContent.replace(/ · \d+ 篇$/, "");
    const rows = Array.from(section.querySelectorAll("article"), article => ({
      article, text: normalize(article.textContent),
      related: !!article.querySelector("aside a"), reading: !!article.querySelector("h4 a"),
    }));
    return {section, heading, title, rows};
  });
  const total = groups.reduce((count, group) => count + group.rows.length, 0);
  function update() {
    const terms = normalize(query.value).split(/\s+/).filter(Boolean);
    let found = 0;
    for (const {section, heading, title, rows} of groups) {
      let count = 0;
      for (const row of rows) {
        row.article.hidden = (related?.checked && !row.related) || (reading?.checked && !row.reading)
          || !terms.every(term => row.text.includes(term));
        if (!row.article.hidden) count++;
      }
      heading.textContent = title + " · " + count + " 篇";
      section.hidden = !count;
      found += count;
    }
    panel.querySelector("[role=status]").textContent = "显示 " + found + " / " + total + " 篇";
    panel.querySelector("p").hidden = found !== 0;
  }
  panel.addEventListener("input", update);
  reset.addEventListener("click", () => {
    query.value = "";
    if (related) related.checked = false;
    if (reading) reading.checked = false;
    update();
    query.focus();
  });
  window.addEventListener("pageshow", update);
  update();
  panel.hidden = false;
})();
</script>`;

const READING_CSS = [
  "*{box-sizing:border-box}body{margin:0;background:#faf9f6;color:#162d3b;font:16px/1.8 system-ui,sans-serif;overflow-wrap:anywhere}",
  "main,nav,footer{max-width:840px;margin:auto;padding:22px clamp(20px,5vw,44px)}nav,footer{display:flex;gap:22px;align-items:center;flex-wrap:wrap;font-size:14px}",
  "nav{border-bottom:1px solid #cbd6d6}nav b{margin-right:auto;font-size:18px}a{color:#006362;text-underline-offset:4px}a:hover{color:#994522}",
  "header{padding:12px 0 20px}h1,h2,h3{line-height:1.45}h1{font:700 clamp(32px,6vw,46px)/1.3 serif;letter-spacing:.04em;margin:0 0 18px}",
  "h2{font-size:19px;margin:32px 0 0;padding:0 0 12px;border-bottom:2px solid #0a5352}h3{font-size:21px;margin:8px 0 18px}h4{margin:8px 0 4px}",
  "article{padding:26px 0;border-bottom:1px solid #cbd6d6;scroll-margin:20px}article:target{border-left:3px solid #a76438;padding-left:16px}",
  "p{margin:0 0 8px}header p,.dates,aside,footer{color:#49606b}.dates{font-size:14px;color:#705239}aside{font-size:14px;padding:14px 18px;background:#edf3f0;margin-top:18px}",
  "ul{margin:4px 0 0;padding-left:20px}li+li{margin-top:6px}",
  ".reading-filter{border-block:1px solid #cbd6d6;padding:14px 0;font-size:15px}.reading-filter>label{font-weight:650}",
  ".reading-fields,.reading-options,.reading-options label{display:flex;align-items:center;gap:10px}.reading-fields{margin:6px 0}",
  ".reading-fields input,.reading-fields button{font:inherit;min-height:44px;border:1px solid #859899;border-radius:6px;padding:6px 12px}",
  ".reading-fields input{min-width:0;flex:1;background:#fff;color:inherit;font-size:16px}.reading-fields button{background:#edf3f0;color:#104947;cursor:pointer}",
  ".reading-options{gap:0 16px;flex-wrap:wrap}.reading-options label{gap:7px;min-height:44px;cursor:pointer}.reading-options input{margin:0;width:18px;height:18px;accent-color:#006362}",
  ".reading-options span{margin-left:auto;color:#49606b;font-size:14px}.reading-filter p{margin:12px 0 0}.reading-filter :focus-visible{outline:3px solid #006362;outline-offset:2px}",
  "@media(max-width:410px){.reading-fields{flex-wrap:wrap}.reading-fields input{flex-basis:100%}.reading-fields button{width:100%}.reading-options span{margin-left:0}}",
].join("");

function guidePage(rows, origin, headOnly) {
  const canonical = origin + RECENT_PATH;
  const headers = new Headers({
    "content-type": "text/html; charset=utf-8", "content-language": "zh-Hans",
    "cache-control": "public, max-age=60, must-revalidate", "cloudflare-cdn-cache-control": "no-store",
    "x-origin-class": "edge-static", "x-recent-guides": "v1", "x-content-type-options": "nosniff",
    "x-frame-options": "SAMEORIGIN", "referrer-policy": "strict-origin-when-cross-origin",
  });
  if (!rows.length) headers.set("x-robots-tag", "noindex, follow");
  if (headOnly) return new Response(null, { headers });
  const list = { "@context": "https://schema.org", "@type": "CollectionPage", url: canonical,
    name: "近期热门报告", inLanguage: "zh-Hans", mainEntity: { "@type": "ItemList", numberOfItems: rows.length,
      itemListElement: rows.map((row, i) => ({ "@type": "ListItem", position: i + 1, name: row.title,
        url: PUBLIC_REPORT_PATH.test(row.path) ? origin + row.path : canonical + "#r-" + row.id.slice(4) })) } };
  const group = (label, subset) => subset.length ? '<section><h2>' + label + ' · ' + subset.length +
    ' 篇</h2>' + subset.map(guideCard).join("") + '</section>' : "";
  const body = '<!doctype html><html lang="zh-Hans"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
    + '<title>近期热门报告与研报阅读指南 | KC桌面</title><meta name="description" content="查看近 28 天人工补录的研究报告，分清原报告日期与本站补录时间，从阅读问题和同题资料回到原报告。">'
    + '<link rel="canonical" href="' + guideHTML(canonical) + '"><style>' + READING_CSS + '</style>'
    + (rows.length ? '<script type="application/ld+json">' + JSON.stringify(list).replaceAll("<", "\\u003c") + '</script>' : '<meta name="robots" content="noindex,follow">')
    + '<script defer src="/assets/analytics.js"></script></head>'
    + '<body data-page="recent_guides" data-recent-guides="v1" data-recent-count="' + rows.length + '">'
    + '<nav><b><a href="/">KC桌面</a></b><a href="/reports/">金融研报索引</a><a href="/reports/latest/">最新研报</a><a href="/?request=membership">会员申请</a></nav>'
    + '<main><header><h1>近期热门报告</h1><p>精选近 28 天人工补录的研究报告，按本站补录时间排列。有明确来源时另列原报告日期，时间均为北京时间。</p>'
    + '<p>阅读问题由本站整理，方便对照原文与同题资料。点击报告标题查看详情。</p></header>'
    + readingFilters(rows)
    + (rows.length ? group("近 72 小时补录", rows.filter((r) => r.fresh)) + group("此前 28 天内补录", rows.filter((r) => !r.fresh))
      : '<p>暂时没有可展示的补录导读。<a href="/reports/">浏览全部研报</a></p>')
    + '</main><footer><a href="/reports/">查看完整研报索引</a><a href="/">返回首页</a></footer>'
    + (rows.length ? READING_FILTER_SCRIPT : "")
    + '<script>document.addEventListener("click",function(e){var a=e.target.closest("a[data-guide]");'
    + 'if(a&&window.PortalSuiteAnalytics)window.PortalSuiteAnalytics.track("report_open",{source:"hot",action:"recent_guide_open",report_id:a.dataset.guide})})</script>'
    + '</body></html>';
  return new Response(body, { headers });
}

function guideAside(rows, pathname) {
  const related = rows.filter((row) => pathname === "/reports/" ||
    (row.topic && pathname === "/reports/topics/" + row.topic + "/") ||
    (row.bank && pathname === "/reports/institutions/" + row.bank + "/"));
  if (!related.length) return "";
  const fresh = related.filter((r) => r.fresh).slice(0, 3);
  const links = fresh.map((r) => '<li><a href="/reports/recent/#r-' + r.id.slice(4) + '">' + guideHTML(r.title) + '</a></li>').join("");
  return '<aside data-recent-guides="v1"><a href="/reports/recent/">近期热门报告 · 近 28 天补录</a>'
    + (links ? '<ul>' + links + '</ul>' : "") + '</aside>';
}

// Bridge pre-existing immutable Chinese home releases until the next full build.
// Identical markup in the source template makes this transition idempotent.
const REPORT_ENTRY = '<nav data-report-entry="v1" aria-label="研报浏览" style="display:flex;gap:20px;flex-wrap:wrap;margin-top:18px;font-size:14px"><a href="/reports/latest/" style="color:var(--guest-accent,#17624f);font-weight:600;text-underline-offset:4px">最新研报 →</a><a href="/reports/recent/" style="color:var(--guest-body,#315548);text-underline-offset:4px">近期热门报告</a></nav>';
const MESSAGE_ANCHOR = '<div id="homeChatMessages" class="report-chat-messages"></div>';

function addReadingEntry(html) {
  const anchor = html.indexOf(MESSAGE_ANCHOR);
  const start = html.indexOf('id="guestResearchHome"');
  const end = html.indexOf("<!-- guest-research-home:end -->");
  if (start < 0 || anchor <= start || end <= anchor || html.includes("data-report-entry=")
      || html.lastIndexOf(MESSAGE_ANCHOR) !== anchor) return html;
  return html.slice(0, anchor) + REPORT_ENTRY + "\n          " + html.slice(anchor);
}

// A reading aid on the English research surface. The source links point to
// public issuer filings and existing catalog entries, never private documents.
// Keep the commentary list and all its language and account routes intact.
const EARNINGS_COMPARISONS = [
  {
    question: "Yutong Bus · What could separate bullish and bearish analyst views?",
    answer: "Start with sales mix. Yutong reported 2025 gross margins of 29.62% on overseas sales and 19.09% on domestic sales. Hold each margin fixed and change only the overseas share of revenue. Then hold the mix fixed and change each margin. This separates the effect of selling in a different market from the effect of earning more per sale.",
    filing: "2026-03-31/1225050742.PDF#page=14",
    records: [["1b24658ba2e72e1abf7dd670", "UBS · Q3 2026 earnings"], ["756146f1d9b2f844ece5b72d", "Morgan Stanley · long-term outlook"]],
    prompt: "Compare Yutong Bus earnings assumptions for the same fiscal year. Which differences come from export mix, unit volumes or margins? Cite dated evidence and flag missing estimates.",
  },
  {
    question: "China Coal Xinji Energy · Which assumptions drive the stock outlook?",
    answer: "Separate coal sales from power generation before comparing earnings forecasts. In 2025, Xinji generated 14.223 billion kWh and delivered 13.446 billion kWh to the grid. Use the grid figure when checking tariff assumptions. For coal, check the tonnes sold externally and the price per tonne. Exclude internal transfers when combining the two businesses.",
    filing: "2026-03-28/1225040764.PDF#page=9",
    records: [],
    prompt: "Compare the coal and power assumptions behind China Coal Xinji Energy earnings scenarios. Check external coal volumes, realized prices, electricity delivered to the grid and tariffs. Distinguish disclosed figures from estimates and identify missing evidence.",
  },
  {
    question: "Songcheng Performance · How can I compare revenue forecasts?",
    answer: "Match each venue and holiday period first. For shows the company operates, compare paid attendance and average net ticket revenue. Keep fees for managing partner venues separate. If one forecast includes a new venue, compare the same venues first and add the opening separately. A first-quarter review and a third-quarter review cover different seasons.",
    filing: "2026-04-24/1225164604.PDF#page=9",
    records: [["1e7d3d5b27686a98d7ae8d0b", "UBS · Q1 2026 results"], ["1dcdf6f5fb414ec75c5b0e9c", "Goldman Sachs · Q3 2026 results"]],
    prompt: "Compare Songcheng Performance forecasts for the same venues and calendar period. Separate attendance, net ticket revenue, opening dates and management fees. Cite the original disclosures and label any assumptions.",
  },
];

function addEnglishComparisons(html) {
  const anchor = html.indexOf(MESSAGE_ANCHOR);
  const start = html.indexOf('id="guestResearchHome" lang="en"');
  const end = html.indexOf("<!-- localized-research-body:end -->");
  if (start < 0 || anchor <= start || end <= anchor || html.includes('id="earnings-comparison"')
      || html.lastIndexOf(MESSAGE_ANCHOR) !== anchor) return html;
  const examples = EARNINGS_COMPARISONS.map((item) => {
    const links = item.records.map(([id, label]) => '<a href="/reports/' + id + '.html">' + guideHTML(label) + '</a>').join(" · ");
    return '<details style="border-top:1px solid var(--guest-line);padding:12px 0">'
      + '<summary style="cursor:pointer;font-weight:600">' + guideHTML(item.question) + '</summary>'
      + '<p>' + guideHTML(item.answer) + '</p>'
      + '<a href="https://static.cninfo.com.cn/finalpage/' + item.filing + '" rel="noreferrer">2025 annual report, p. '
      + item.filing.split("#page=")[1] + ' (Chinese PDF)</a>'
      + (links ? '<p>Research index in Chinese · ' + links + '</p>' : "")
      + '<div class="guest-prompts"><button type="button" data-research-prompt="' + guideHTML(item.prompt)
      + '">Use this question</button></div></details>';
  }).join("");
  const block = '<section id="earnings-comparison" aria-labelledby="earnings-heading" style="color:var(--guest-body);font-size:15px;line-height:1.65;overflow-wrap:anywhere">'
    + '<h2 id="earnings-heading" style="font-size:21px;line-height:1.35">How to compare analyst earnings forecasts</h2>'
    + '<p>Match the forecast year and the dates of the estimates. Compare operating assumptions before valuation multiples. These questions use company filings to test scenarios. They do not represent analyst ratings.</p>'
    + examples + '</section>';
  // Place the guide below the existing question, answer and follow-up areas.
  const position = html.indexOf('</section>', anchor);
  if (position < 0 || position > end) return html;
  const offset = position + '</section>'.length;
  return html.slice(0, offset) + block + html.slice(offset);
}

// The approved translated collections contain commentary, not local copies of
// the member catalog. Link a reading only while its card is still published.
const EARNINGS_GUIDES = {
  "/it/": {
    language: "Italiano",
    heading: "Risultati trimestrali e stime degli analisti",
    description: "Cerca una società per nome o ticker. Confronta i ricavi e i margini pubblicati con le stime degli analisti per lo stesso trimestre.",
    guide: "I ricavi sono in linea con le attese, ma l’utile è diverso? Cerca la società per nome o ticker. Confronta il margine lordo del trimestre con la stima pubblicata prima dei risultati. Controlla poi quanto hanno inciso le spese operative.",
    reading: "Apple, ricavi e margini nel quarto trimestre fiscale",
    research: "Ricerca con IA in cinese",
    access: "Le domande sono riservate ai membri con accesso attivo a tutti i report.",
  },
  "/de/": {
    language: "Deutsch",
    heading: "Quartalszahlen und Analystenschätzungen",
    description: "Suchen Sie nach dem Börsenkürzel und vergleichen Sie die Schätzungen für Umsatz und Gewinn mit den Quartalszahlen des Unternehmens.",
    guide: "Wie nah lag die Prognose am tatsächlichen Gewinn? Suchen Sie nach dem Firmennamen oder dem Börsenkürzel. Vergleichen Sie die letzte Schätzung vor der Veröffentlichung mit dem Ergebnis desselben Quartals. Prüfen Sie, ob beide Werte um Einmaleffekte bereinigt sind.",
    reading: "Apple im vierten Geschäftsquartal – Umsatz und Margen",
    research: "KI-Recherche auf Chinesisch",
    access: "Für Fragen ist eine aktive Mitgliedschaft mit Zugriff auf alle Berichte erforderlich.",
  },
  "/fr/": {
    language: "Français",
    heading: "Résultats trimestriels et prévisions des analystes",
    description: "Recherchez une entreprise par nom ou symbole boursier. Comparez son chiffre d’affaires et sa marge brute aux prévisions du même trimestre.",
    guide: "Le chiffre d’affaires a-t-il atteint le niveau prévu ? Recherchez l’entreprise par nom ou symbole boursier. Retenez la dernière prévision disponible avant l’annonce des résultats. Vérifiez le trimestre fiscal et la devise, puis comparez la marge brute prévue à celle publiée.",
    reading: "Apple au quatrième trimestre de son exercice – ventes et marges",
    research: "Recherche par IA en chinois",
    access: "Seuls les membres disposant d’un accès actif à tous les rapports peuvent poser des questions.",
  },
};

function addEarningsGuide(html, path, origin) {
  const copy = EARNINGS_GUIDES[path];
  const lang = path.slice(1, -1);
  const label = "KC桌面 · " + copy.language;
  const canonical = origin + path;
  const oldTitle = '<title>' + label + '</title>';
  const oldDescription = '<meta name="description" content="' + label + '">';
  const oldHeading = '<h1 id="searchTitle">' + label + '</h1>';
  const search = html.indexOf('<input id="searchInput"');
  const afterSearch = html.indexOf('</label>', search);
  // Do not replace a custom title, a different UI generation or a partial collection.
  if (!html.includes('<html lang="' + lang + '"') || !html.includes('data-extended-portal="full"')
      || !html.includes('data-extended-ui="portal-shared-v1"') || !html.includes('id="extendedResults"')
      || search < 0 || afterSearch < search || !html.includes('<meta name="robots" content="index,follow">')
      || !html.includes('<link rel="canonical" href="' + canonical + '">')
      || !html.includes(oldTitle) || !html.includes(oldDescription) || !html.includes(oldHeading)
      || html.includes('id="earnings-guide"')) return html;
  const graph = /<script type="application\/ld\+json">([^<]+)<\/script>/.exec(html);
  if (!graph) return html;
  let page;
  try { page = JSON.parse(graph[1]); } catch { return html; }
  if (page?.["@type"] !== "CollectionPage" || page.url !== canonical || page.inLanguage !== lang
      || page.name !== label || page.mainEntity?.["@type"] !== "ItemList") return html;
  const title = copy.heading + " | " + label;
  page.name = title;
  page.description = copy.description;
  const meta = '<meta name="description" content="' + guideHTML(copy.description) + '">'
    + (html.includes('property="og:title"') ? "" : '<meta property="og:title" content="' + guideHTML(title) + '">')
    + (html.includes('property="og:description"') ? "" : '<meta property="og:description" content="' + guideHTML(copy.description) + '">')
    + (html.includes('property="og:url"') ? "" : '<meta property="og:url" content="' + guideHTML(canonical) + '">')
    + (html.includes('property="og:type"') ? "" : '<meta property="og:type" content="website">');
  const readingPath = path + "blog/20261106-23d06b09965532c1.html";
  const reading = html.includes('<h2><a href="' + origin + readingPath + '">')
    ? '<p><a href="' + readingPath + '">' + guideHTML(copy.reading) + '</a></p>' : "";
  const research = html.includes('href="' + origin + '/research.html"')
    ? '<p><a href="/research.html" hreflang="zh-Hans" data-research-entry="earnings_guide_' + lang + '">'
      + guideHTML(copy.research) + '</a> · ' + guideHTML(copy.access) + '</p>' : "";
  // Keep the search box above the reading aid on narrow screens.
  const offset = afterSearch + '</label>'.length;
  const guide = '<div id="earnings-guide" class="notice" style="grid-column:1/-1;margin:0;padding:10px 16px;line-height:1.55;overflow-wrap:anywhere"><p>'
    + guideHTML(copy.guide) + '</p>' + reading + research + '</div>';
  return (html.slice(0, offset) + guide + html.slice(offset))
    .replace(graph[0], () => '<script type="application/ld+json">'
    + JSON.stringify(page).replaceAll("<", "\\u003c") + '</script>')
    .replace(oldTitle, '<title>' + guideHTML(title) + '</title>')
    .replace(oldDescription, meta)
    .replace(oldHeading, '<h1 id="searchTitle">' + guideHTML(copy.heading) + '</h1>');
}

const LATEST_PATH = "/reports/latest/";
const LATEST_KEY = "_discovery/latest-reports/v1.json";

function latestDay(value, today) {
  if (typeof value !== "string" || !/^20\d\d-\d\d-\d\d$/.test(value) || value > today) return "";
  const stamp = Date.parse(value);
  return Number.isFinite(stamp) && new Date(stamp).toISOString().startsWith(value) ? value : "";
}

function publicArrival(item, now) {
  const today = new Date(now + 8 * HOUR_MS).toISOString().slice(0, 10);
  const min = new Date(now + 8 * HOUR_MS - 14 * 24 * HOUR_MS).toISOString().slice(0, 10);
  if (!item || typeof item.id !== "string" || !/^[0-9a-f]{24}$/.test(item.id)
      || item.path !== "/reports/" + item.id + ".html") return null;
  const title = guideText(item.title, 160);
  const institution = guideText(item.institution, 100);
  const recorded = latestDay(item.catalog_date, today);
  const published = latestDay(item.published_date, today);
  const dated = latestDay(item.title_date, today);
  if (!title || (item.institution && !institution) || !recorded || recorded < min ||
    (item.published_date && !published) || (item.title_date && !dated) || (published || dated || recorded) < min) return null;
  const related = Array.isArray(item.related) ? item.related.filter((r) => r &&
    guideText(r.title, 160) && typeof r.path === "string" && PUBLIC_REPORT_PATH.test(r.path) && r.path !== item.path
    && latestDay(r.catalog_date, today) && r.catalog_date < recorded).slice(0, 2) : [];
  const slug = (value) => typeof value === "string" && /^[a-z0-9-]{1,90}$/.test(value) ? value : "";
  return { title, institution, recorded, published, dated, related, id: item.id, path: item.path,
    ...readingExtras(item, related, today),
    topic: slug(item.topic_slug), bank: slug(item.institution_slug) };
}

function arrivalCard(row) {
  const date = row.published ? "原报告发布 " + row.published : row.dated ? "标题日期 " + row.dated : "";
  const context = [row.institution, date, "本站收录 " + row.recorded].filter(Boolean);
  const archive = row.related.map((r) => '<li><a data-older="' + r.path.slice(9, 33) + '" href="' + r.path + '">'
    + guideHTML(r.title) + '</a>　<time>' + r.catalog_date + '</time> 收录</li>').join("");
  return '<article id="r-' + row.id + '"><p class="dates">' + guideHTML(context.join("　·　")) + '</p>'
    + '<h3><a data-report="' + row.id + '" href="' + row.path + '">' + guideHTML(row.title) + '</a></h3>'
    + interpretationHTML(row.reading)
    + (archive ? '<aside>对照早期研究<ul>' + archive + '</ul>' + comparisonHTML(row.comparison) + '</aside>' : "")
    + '</article>';
}

function arrivalsPage(rows, origin, headOnly) {
  const canonical = origin + LATEST_PATH;
  const headers = new Headers({
    "content-type": "text/html; charset=utf-8", "content-language": "zh-Hans",
    "cache-control": "public, max-age=60, must-revalidate", "cloudflare-cdn-cache-control": "no-store",
    "x-origin-class": "edge-static", "x-latest-reports": "v1", "x-content-type-options": "nosniff",
    "x-frame-options": "SAMEORIGIN", "referrer-policy": "strict-origin-when-cross-origin",
  });
  if (!rows.length) headers.set("x-robots-tag", "noindex, follow");
  if (headOnly) return new Response(null, { headers });
  const list = { "@context": "https://schema.org", "@type": "CollectionPage", url: canonical,
    name: "最新研报", inLanguage: "zh-Hans", mainEntity: { "@type": "ItemList", numberOfItems: rows.length,
      itemListElement: rows.map((row, i) => ({ "@type": "ListItem", position: i + 1, name: row.title, url: origin + row.path })) } };
  const body = '<!doctype html><html lang="zh-Hans"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
    + '<title>最新研报与同题历史研究 | KC桌面</title><meta name="description" content="浏览近期新收录的投行和机构研究报告。查看报告日期与收录时间，并对照同一公司或研究议题的早期资料。">'
    + '<link rel="canonical" href="' + guideHTML(canonical) + '"><style>' + READING_CSS + '</style>'
    + (rows.length ? '<script type="application/ld+json">' + JSON.stringify(list).replaceAll("<", "\\u003c") + '</script>' : '<meta name="robots" content="noindex,follow">')
    + '<script defer src="/assets/analytics.js"></script></head>'
    + '<body data-page="latest_reports" data-latest-reports="v1" data-latest-count="' + rows.length + '">'
    + '<nav><b><a href="/">KC桌面</a></b><a href="/reports/">全部研报</a><a href="/reports/recent/">近期热门报告</a><a href="/?request=membership">会员申请</a></nav>'
    + '<main><header><h1>最新研报</h1><p>从近期收录的研究中选出日期较新的报告。标题日期取自报告名称，原报告发布日期只在有明确来源时列出。</p>'
    + '<p>找一份刚补齐的往期报告？<a href="/reports/recent/">查看近期热门报告</a></p></header>'
    + readingFilters(rows)
    + (rows.length ? '<section><h2>新收录 · ' + rows.length + ' 篇</h2>' + rows.map(arrivalCard).join("") + '</section>'
      : '<p>暂无可核实日期的新报告。<a href="/reports/">浏览全部研报</a></p>')
    + '</main><footer><a href="/reports/">完整研报索引</a><a href="/">返回首页</a></footer>'
    + (rows.length ? READING_FILTER_SCRIPT : "")
    + '<script>document.addEventListener("click",function(e){var a=e.target.closest("a[data-report],a[data-older]");'
    + 'if(a&&window.PortalSuiteAnalytics)window.PortalSuiteAnalytics.track("report_open",{source:"catalog",action:a.dataset.older?"latest_archive_open":"latest_report_open",report_id:a.dataset.older||a.dataset.report})})</script>'
    + '</body></html>';
  return new Response(body, { headers });
}

function arrivalsAside(rows, pathname) {
  const top = rows.filter((row) => pathname === "/reports/" ||
    (row.topic && pathname === "/reports/topics/" + row.topic + "/") ||
    (row.bank && pathname === "/reports/institutions/" + row.bank + "/")).slice(0, 3);
  if (!top.length) return "";
  return '<aside data-latest-reports="v1" style="margin:16px 0;padding:12px 16px;background:rgba(20,130,106,.07);border-left:3px solid #23816f;overflow-wrap:anywhere">'
    + '<strong><a href="/reports/latest/">最新研报</a></strong><ul style="margin:6px 0 0;padding-left:18px">'
    + top.map((row) => '<li><a href="' + row.path + '">' + guideHTML(row.title) + '</a></li>').join("") + '</ul></aside>';
}

const productionWorker = {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/api" || url.pathname.startsWith("/api/")) {
      if (!env.API || typeof env.API.fetch !== "function") {
        return new Response("Service Unavailable", { status: 503 });
      }
      return env.API.fetch(request);
    }

    if (request.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "access-control-allow-origin": "*",
          "access-control-allow-methods": "GET, HEAD, OPTIONS",
          "access-control-allow-headers": "Range, If-Range, If-None-Match, If-Modified-Since",
          "x-origin-class": "edge-static",
        },
      });
    }
    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response("Method Not Allowed", {
        status: 405,
        headers: { allow: "GET, HEAD, OPTIONS", "x-origin-class": "edge-static" },
      });
    }

    if (!RELEASE_CHECK_PATH.test(url.pathname)) {
      const redirect = canonicalRedirect(url, env.CANONICAL_HOST, canonicalPath(url.pathname));
      if (redirect) return redirect;
    }

    const prefix = String(env.STATIC_PREFIX || "");
    const prefixMatch = ALLOWED_PREFIX.exec(prefix);
    if (!prefixMatch) {
      return new Response("Service Unavailable", {
        status: 503,
        headers: { "x-origin-class": "edge-static" },
      });
    }
    const slot = prefixMatch[1] || "legacy";
    const legacyRelease = prefixMatch[2] || "";
    const configuredRelease = String(env.STATIC_RELEASE || "").trim().toLowerCase();
    const activeRelease = RELEASE_ID.test(configuredRelease) ? configuredRelease : legacyRelease;
    if (!activeRelease) {
      return new Response("Service Unavailable", {
        status: 503,
        headers: { "x-origin-class": "edge-static" },
      });
    }
    if (url.pathname === EDGE_STATE_PATH) {
      const treeSha256 = String(env.STATIC_TREE_SHA256 || "").trim().toLowerCase();
      return new Response(JSON.stringify({
        schema_version: 1,
        slot,
        release_id: activeRelease,
        ...(TREE_SHA256.test(treeSha256) ? { tree_sha256: treeSha256 } : {}),
      }) + "\n", {
        status: 200,
        headers: {
          "content-type": "application/json; charset=utf-8",
          "cache-control": "no-store",
          "cloudflare-cdn-cache-control": "no-store",
          "x-origin-class": "edge-static",
        },
      });
    }
    const releaseCheckMatch = RELEASE_CHECK_PATH.exec(url.pathname);
    const releaseCheck = Boolean(releaseCheckMatch);
    if (releaseCheckMatch && releaseCheckMatch[1] !== activeRelease) {
      return new Response("Not Found", {
        status: 404,
        headers: {
          "cache-control": "no-store",
          "cloudflare-cdn-cache-control": "no-store",
          "x-origin-class": "edge-static",
        },
      });
    }
    const requestedPath = releaseCheckMatch ? `/${releaseCheckMatch[2] || ""}` : url.pathname;
    const relative = safeRelativePath(requestedPath);
    if (relative === null) {
      return new Response("Bad Request", {
        status: 400,
        headers: { "x-origin-class": "edge-static" },
      });
    }

    if (/(?:^|\/)activity(?:\.html)?(?:\/|$)/i.test(relative)) {
      return privateDocument(request, env, prefix, releaseCheck);
    }
    const local = localePath("/" + relative).pathname;
    if (/^\/reports\/institutions\/(?:jefferies|jef|杰富瑞|傑富瑞|富瑞)(?:\/|$)/iu.test(local)
        || /^\/data\/i18n\/cache-v1\.json\.gz$/i.test(local)) {
      return new Response(null, { status: 410, headers: {
        "cache-control": "no-store", "cloudflare-cdn-cache-control": "no-store",
        "x-robots-tag": "noindex, nofollow, noarchive", "x-origin-class": "edge-static",
      } });
    }
    const headOnly = request.method === "HEAD";
    if (!releaseCheck && requestedPath === RECENT_PATH) {
      return guidePage(await recentGuides(env, 2500), url.origin, headOnly);
    }
    if (!releaseCheck && requestedPath === LATEST_PATH) {
      return arrivalsPage(await recentGuides(env, 2500, LATEST_KEY), url.origin, headOnly);
    }
    const hub = !releaseCheck && !request.headers.has("Range") &&
      /^\/reports\/(?:(?:institutions|topics)\/[a-z0-9-]+\/)?$/.test(requestedPath);
    const snapshot = hub ? Promise.all([recentGuides(env, 650), recentGuides(env, 650, LATEST_KEY)]) : null;
    const guideHome = Object.hasOwn(EARNINGS_GUIDES, requestedPath);
    const home = !releaseCheck && (guideHome || ["/", "/en/"].includes(requestedPath)) && !request.headers.has("Range");
    let resolved = await resolveObject(env, prefix, relative, headOnly && !home, request);
    if (!releaseCheck) {
      const resolvedTargetPath = resolved
        ? canonicalPathForResolved(requestedPath, relative, resolved.candidate)
        : "";
      const redirect = canonicalRedirect(url, env.CANONICAL_HOST, resolvedTargetPath);
      if (redirect) return redirect;
    }
    if (resolved && resolved.rangeError) {
      const headers = resolved.object
        ? responseHeaders(resolved.object, resolved.candidate, url)
        : new Headers({ "x-origin-class": "edge-static" });
      headers.set("content-range", `bytes */${resolved.object ? resolved.object.size : "*"}`);
      headers.delete("content-length");
      return new Response(null, {
        status: 416,
        headers,
      });
    }

    let status = 200;
    if (!resolved) {
      // A Range for a missing URL applies to the missing resource, not to the
      // site's fallback page. Return the complete 404 representation.
      resolved = await resolveObject(env, prefix, "404.html", headOnly, request, false);
      status = 404;
    }
    if (!resolved) {
      return new Response(headOnly ? null : "Not Found", {
        status: 404,
        headers: {
          "content-type": "text/plain; charset=utf-8",
          "x-origin-class": "edge-static",
        },
      });
    }

    const { object, candidate } = resolved;
    const headers = responseHeaders(object, candidate, url, releaseCheck);
    let body = object.body;
    // These three collections include the complete localized card list (>512 KiB).
    if (status === 200 && home && object.size < (guideHome ? 2 * 1024 * 1024 : 512 * 1024) &&
        headers.get("content-type").startsWith("text/html") && !headers.has("content-encoding")) {
      body = await new Response(body).arrayBuffer();
      const original = new TextDecoder().decode(body);
      const updated = guideHome ? addEarningsGuide(original, requestedPath, url.origin)
        : requestedPath === "/en/" ? addEnglishComparisons(original) : addReadingEntry(original);
      if (original !== updated) {
        for (const key of ["etag", "last-modified", "content-length", "accept-ranges"]) headers.delete(key);
        return new Response(headOnly ? null : updated, { headers });
      }
    }
    if (status === 200 && snapshot && object.size < 2 * 1024 * 1024 &&
        headers.get("content-type").startsWith("text/html") && !headers.has("content-encoding")) {
      const [recent, latest] = await snapshot;
      const extra = arrivalsAside(latest, requestedPath) + guideAside(recent, requestedPath);
      if (extra) {
        for (const key of ["etag", "last-modified", "content-length", "accept-ranges"]) headers.delete(key);
        if (headOnly) return new Response(null, { headers });
        const html = await new Response(object.body).text();
        return new Response(html.replace(/<\/h1>/i, (tag) => tag + extra), { headers });
      }
    }
    if (status === 200 && isNotModified(request, object)) {
      headers.delete("content-length");
      return new Response(null, { status: 304, headers });
    }
    if (status === 200 && !headOnly && request.headers.has("Range") && object.range && typeof object.range.offset === "number") {
      const start = object.range.offset;
      const length = object.range.length;
      headers.set("content-range", "bytes " + start + "-" + (start + length - 1) + "/" + object.size);
      headers.set("content-length", String(length));
      status = 206;
    } else {
      headers.set("content-length", String(object.size));
    }
    return new Response(headOnly ? null : body, { status, headers });
  },
};

export default {
  async fetch(request, env) {
    const shadowMode = isShadowMode(env);
    const url = new URL(request.url);
    if (shadowMode
      && url.pathname === "/robots.txt"
      && (request.method === "GET" || request.method === "HEAD")) {
      return shadowRobotsResponse(request);
    }
    return protectShadowResponse(await productionWorker.fetch(request, env), shadowMode);
  },
};
