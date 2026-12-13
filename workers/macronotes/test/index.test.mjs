import assert from "node:assert/strict";
import test from "node:test";
import worker, { handle } from "../src/index.mjs";

const base = "https://kcdesk.com/macronotes/";
const alt = "https://macronotes-feed.demo-1.workers.dev/macronotes/";
const path = "episodes/20261214-" + "a".repeat(64) + ".mp3";
const when = "Mon, 14 Dec 2026 00:30:00 GMT";
const now = Date.parse(when);
const release = String(now / 1000);
const key = name => "public-podcasts/macronotes/" + name;
const item = (title, date) => '<item><title>' + title + '</title>' +
  (date ? '<pubDate>' + date + '</pubDate>' : '') + '<enclosure url="' + base + path + '"/></item>';
const rss = items => '<rss version="2.0"><channel><title>宏观笔记</title><link>' + base +
  'feed.xml</link><lastBuildDate>stale</lastBuildDate>' + items + '</channel></rss>';

function setup(t, xml = rss(item("本期", when))) {
  const clock = t.mock.method(Date, "now", () => now);
  const data = new Map([[key(path), "0123456789"], [key("cover.jpg"), "cover"], [key("feed.xml"), xml]]);
  const reads = [];
  const metadata = { release };
  const bucket = {
    async head(k) {
      reads.push(["HEAD", k]);
      if (!data.has(k)) return null;
      return { size: Buffer.byteLength(data.get(k)), customMetadata: metadata, httpEtag: '"file"' };
    },
    async get(k, { range } = {}) {
      const meta = await this.head(k);
      if (!meta) return null;
      reads.push(["GET", k, range]);
      const text = data.get(k);
      const body = range ? text.slice(range.offset, range.offset + range.length) : text;
      return { ...meta, body, text: async () => text };
    },
  };
  function get(name, headers = {}, method = "GET", root = base) {
    return handle(new Request(root + name, { method, headers }), { PODCAST: bucket });
  }
  return { clock, get, reads, metadata, data };
}

test("strict path, method and HTTPS origin allowlist before R2", async t => {
  assert.equal(worker.fetch, handle);
  const { get, reads } = setup(t);
  for (const name of ["", "extra", "feed.xml/", "feed%2exml", "episode.mp3", "cover.JPG", path + ".zip",
                      path.replace("20261214", "20260229"), path.replace("-a", "-A"), path.replace("-a", "-")]) {
    assert.equal((await get(name)).status, 404, name);
  }
  for (const host of ["http://kcdesk.com", new URL(base).origin + ".evil", "https://other.demo.workers.dev",
                       "https://macronotes-feed.a.b.workers.dev", "https://macronotes-feed.-x.workers.dev"]) {
    assert.equal((await get("feed.xml", {}, "GET", host + "/macronotes/")).status, 404);
  }
  assert.equal((await get(path, {}, "POST")).status, 404);
  assert.deepEqual(reads, []);
});

test("feed revalidates at the exact release second and differs by origin", async t => {
  const { get, clock } = setup(t);
  clock.mock.mockImplementation(() => now - 1);
  const before = await get("feed.xml");
  assert.doesNotMatch(await before.text(), /<item|lastBuildDate|\.mp3/);
  clock.mock.mockImplementation(() => now);
  const fresh = await get("feed.xml", { "if-none-match": before.headers.get("etag") });
  assert.equal(fresh.status, 200);
  assert.match(fresh.headers.get("content-type"), /^application\/rss\+xml/);
  assert.match(fresh.headers.get("cache-control"), /must-revalidate/);
  const xml = await fresh.text();
  assert.equal(Number(fresh.headers.get("content-length")), Buffer.byteLength(xml));
  assert.ok(xml.includes("<lastBuildDate>" + when + "</lastBuildDate>"));
  assert.ok(xml.includes(base + path));
  const tag = fresh.headers.get("etag");
  assert.equal((await get("feed.xml", { "if-none-match": tag })).status, 304);
  const head = await get("feed.xml", {}, "HEAD");
  assert.equal(head.headers.get("etag"), tag);
  assert.equal(await head.text(), "");
  const backup = await get("feed.xml", { "if-none-match": tag }, "GET", alt);
  assert.notEqual(backup.headers.get("etag"), tag);
  const fallback = await backup.text();
  assert.ok(fallback.includes(alt + path));
  assert.ok(!fallback.includes("kcdesk.com"));
});

test("hide missing, duplicate, malformed or future dates and derive latest visible date", async t => {
  const { get } = setup(t, rss(item("on-time", when) + item("earlier", "Sun, 13 Dec 2026 00:30:00 GMT")
    + item("invalid1") + item("invalid2", "bad") + item("invalid3", "Tue, 14 Dec 2026 00:30:00 GMT")
    + item("invalid4", "Tue, 15 Dec 2026 00:30:00 GMT")
    + item("invalid5", when + "</pubDate><pubDate>" + when)));
  const text = await (await get("feed.xml")).text();
  assert.equal(text.match(/<item>/g).length, 2);
  assert.ok(text.includes("<lastBuildDate>" + when + "</lastBuildDate>"));
  assert.doesNotMatch(text, /invalid|stale/);
});

test("audio release gates HEAD, conditional GET and range, malformed metadata stays closed", async t => {
  const { get, clock, metadata, reads } = setup(t);
  clock.mock.mockImplementation(() => now - 1);
  for (const value of [release, undefined, "", "NaN", "1.2", "123x", "-1"]) {
    metadata.release = value;
    for (const method of ["HEAD", "GET"]) {
      const response = await get(path, { range: "bytes=0-2", "if-none-match": "*" }, method);
      assert.equal(response.status, 404);
      assert.equal(response.headers.get("cache-control"), "no-store");
    }
  }
  assert.ok(reads.every(([method]) => method === "HEAD"));
});

test("GET, HEAD, cover, validators, missing objects", async t => {
  const { get, data } = setup(t);
  const full = await get(path);
  assert.equal(full.headers.get("content-type"), "audio/mpeg");
  assert.equal(full.headers.get("accept-ranges"), "bytes");
  assert.match(full.headers.get("cache-control"), /immutable/);
  assert.equal(await full.text(), "0123456789");
  const head = await get(path, {}, "HEAD");
  assert.equal(head.headers.get("content-length"), "10");
  assert.equal(await head.text(), "");
  assert.equal((await get(path, { "if-none-match": '"other", W/"file"' })).status, 304);
  assert.equal((await get("cover.jpg")).headers.get("content-type"), "image/jpeg");
  assert.equal((await get("cover.jpg", { "if-none-match": "*" })).status, 304);
  data.clear();
  for (const name of [path, "feed.xml", "cover.jpg"]) assert.equal((await get(name)).status, 404);
});

test("bounded, open and suffix ranges read only matching bytes from R2", async t => {
  const { get, reads } = setup(t);
  for (const [range, start, end] of [["0-1", 0, 1], ["2-", 2, 9], ["-3", 7, 9], ["8-99", 8, 9]]) {
    const response = await get(path, { range: "bytes=" + range });
    assert.equal(response.status, 206);
    assert.equal(response.headers.get("content-range"), "bytes " + start + "-" + end + "/10");
    assert.equal(response.headers.get("content-length"), String(end - start + 1));
    assert.equal(await response.text(), "0123456789".slice(start, end + 1));
    assert.deepEqual(reads.at(-1), ["GET", key(path), { offset: start, length: end - start + 1 }]);
  }
  for (const range of ["10-", "2-0", "-0", "-", "1-2,5-6", "x"]) {
    const response = await get(path, { range: "bytes=" + range });
    assert.equal(response.status, 416);
    assert.equal(response.headers.get("content-range"), "bytes */10");
  }
  assert.equal((await get(path, { range: "bytes=0-1", "if-range": '"old"' })).status, 200);
});
