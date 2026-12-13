const SITE = "https://kcdesk.com";
const ORIGIN = /^https:\/\/(?:macronotes-feed\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.workers\.dev)$/;
const EPISODE = /^\/macronotes\/episodes\/(\d{4})(\d{2})(\d{2})-[a-f0-9]{64}\.mp3$/;
const BASE = "/macronotes/";

function closed(status = 404, headers = {}) {
  return new Response(null, { status, headers: { "cache-control": "no-store", ...headers } });
}

function unchanged(request, headers) {
  const etag = headers.get("etag");
  const field = request.headers.get("if-none-match") || "";
  return field.split(",").some(v => v.trim() === "*" || (etag && v.trim().replace(/^W\//, "") === etag));
}

// The producer emits plain RSS item tags and escapes user text as XML.
async function feed(request, bucket, key, origin, now) {
  const object = await bucket.get(key);
  if (!object) return closed();
  const xml = await object.text();
  let latest = null;
  const visible = [];
  const skeleton = xml.replace(/<item\b[^>]*>[\s\S]*?<\/item\s*>/g, item => {
    const dates = [...item.matchAll(/<pubDate>\s*([^<]*?)\s*<\/pubDate>/g)];
    if (dates.length !== 1 || item.indexOf("<item", 1) !== -1) return "";
    const stamp = Date.parse(dates[0][1]);
    if (!Number.isFinite(stamp) || stamp > now || new Date(stamp).toUTCString() !== dates[0][1]) return "";
    if (latest === null || stamp > latest) latest = stamp;
    visible.push(item);
    return "";
  }).replace(/<lastBuildDate\b[^>]*>[\s\S]*?<\/lastBuildDate>/g, "");
  if (/<\/?item\b/.test(skeleton) || !skeleton.includes("</channel>")) return closed(503);
  const built = latest === null ? "" : "<lastBuildDate>" + new Date(latest).toUTCString() + "</lastBuildDate>";
  const rendered = skeleton.replace("</channel>", () => built + visible.join("") + "</channel>")
    .replaceAll(SITE + BASE, origin + BASE);
  const body = new TextEncoder().encode(rendered);
  // The same stored XML changes at release time and has different URLs per origin.
  const hash = await crypto.subtle.digest("SHA-256", body);
  const headers = new Headers({
    "content-type": "application/rss+xml; charset=utf-8",
    "cache-control": "public, max-age=0, must-revalidate",
    "cloudflare-cdn-cache-control": "no-store",
    etag: '"' + btoa(String.fromCharCode(...new Uint8Array(hash))) + '"',
  });
  if (unchanged(request, headers)) return new Response(null, { status: 304, headers });
  headers.set("content-length", String(body.byteLength));
  return new Response(request.method === "HEAD" ? null : body, { headers });
}

function byteRange(value, size) {
  const match = /^bytes=(\d{0,15})-(\d{0,15})$/i.exec(value.trim());
  if (!match || (!match[1] && !match[2])) return null;
  const offset = match[1] ? Number(match[1]) : Math.max(0, size - Number(match[2]));
  const last = match[1] && match[2] ? Math.min(size - 1, Number(match[2])) : size - 1;
  return offset <= last ? { offset, length: last - offset + 1 } : null;
}

function released(object, now) {
  const release = object.customMetadata?.release;
  return typeof release === "string" && /^(0|[1-9]\d{0,11})$/.test(release) && Number(release) * 1000 <= now;
}

export async function handle(request, env) {
  const { origin, pathname } = new URL(request.url);
  if ((origin !== SITE && !ORIGIN.test(origin)) || !["GET", "HEAD"].includes(request.method)) return closed();
  const key = "public-podcasts" + pathname;
  const now = Date.now();
  const bucket = env.PODCAST;
  if (pathname === BASE + "feed.xml") return feed(request, bucket, key, origin, now);
  const audio = EPISODE.exec(pathname);
  if (audio) {
    const day = audio.slice(1).join("-");
    const date = new Date(day + "T00:00:00Z");
    if (!Number.isFinite(date.getTime()) || !date.toISOString().startsWith(day)) return closed();
  } else if (pathname !== BASE + "cover.jpg") return closed();

  const meta = await bucket.head(key);
  if (!meta || (audio && !released(meta, now))) return closed();
  const headers = new Headers({
    "content-type": audio ? "audio/mpeg" : "image/jpeg",
    "cache-control": audio ? "public, max-age=31536000, immutable" : "public, max-age=300",
  });
  if (meta.httpEtag) headers.set("etag", meta.httpEtag);
  if (audio) headers.set("accept-ranges", "bytes");
  if (unchanged(request, headers)) return new Response(null, { status: 304, headers });
  headers.set("content-length", String(meta.size));
  if (request.method === "HEAD") return new Response(null, { headers });

  let range;
  const ifRange = request.headers.get("if-range");
  if (audio && request.headers.has("range") && (!ifRange || ifRange === meta.httpEtag)) {
    range = byteRange(request.headers.get("range"), meta.size);
    if (!range) return closed(416, { "content-range": "bytes */" + meta.size, "accept-ranges": "bytes" });
    headers.set("content-range", "bytes " + range.offset + "-" + (range.offset + range.length - 1) + "/" + meta.size);
    headers.set("content-length", String(range.length));
  }
  const object = await bucket.get(key, range ? { range } : undefined);
  if (!object || (audio && !released(object, now))) return closed();
  if (object.httpEtag !== meta.httpEtag || object.size !== meta.size) return closed(503);
  return new Response(object.body, { status: range ? 206 : 200, headers });
}

export default { fetch: handle };
