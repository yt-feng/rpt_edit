import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const read = name => readFile(new URL(`../site_src/${name}`, import.meta.url), "utf8");
const spec = JSON.parse(await read("content-api.openapi.json"));
const en = await read("developer-api-en.html");
const zh = await read("developer-api.html");
const matches = (html, regex) => [...html.matchAll(regex)].map(m => m[1]);
const sections = html => matches(html, /id="(api-[a-z]+)" data-api-panel/g);
const samples = html => matches(html, /<code id="(code-[\w-]+)">/g);
const decode = text => text.replaceAll("&quot;", '"').replaceAll("&#x27;", "'")
  .replaceAll("&lt;", "<").replaceAll("&gt;", ">").replaceAll("&amp;", "&");

test("the account panel and both language switches link to the published guides", async () => {
  assert.match(await read("assets/app.js"), /href="\/developer-api-en\.html#apiStart"/);
  assert.match(zh, /data-api-language href="\/developer-api-en\.html"/);
  assert.match(en, /data-api-language href="\/developer-api\.html"/);
  assert.match(en, /<html lang="en">/);
  assert.match(en, /data-auth-open="login"/);
  assert.match(en, /rel="canonical" href="https:\/\/portal\.example\.invalid\/developer-api-en\.html"/);
  assert.equal(sections(en).length, 8);
  assert.deepEqual(sections(en), sections(zh));
  for (const id of samples(zh)) assert.ok(samples(en).includes(id), id);
});

for (const [language, html] of [["en", en], ["zh", zh]]) {
  test(`${language} API anchors, copy targets and JSON samples work without a network request`, () => {
    const ids = matches(html, /\bid="([^"]+)"/g);
    assert.equal(new Set(ids).size, ids.length);
    for (const id of matches(html, /href="#([^"]+)"/g)) assert.ok(ids.includes(id), id);
    assert.deepEqual(matches(html, /data-api-tab href="#([^"]+)"/g), sections(html));
    assert.deepEqual(matches(html, /data-api-copy="([^"]+)"/g).sort(), samples(html).sort());
    for (const [, id, text] of html.matchAll(/<code id="(code-[\w-]+)">([\s\S]*?)<\/code>/g)) {
      const value = decode(text).trim();
      if (value.startsWith("{")) assert.doesNotThrow(() => JSON.parse(value), id);
      if (value.startsWith("curl")) {
        assert.ok(value.includes('Authorization: Bearer $KCD_API_KEY'), id);
        assert.ok(value.includes(spec.servers[0].url + "/reports"), id);
      }
    }
    assert.doesNotMatch(html, /kcd_live_/);
  });
  test(`${language} endpoint scopes and field tables match the public OpenAPI contract`, () => {
    for (const [path, { get }] of Object.entries(spec.paths)) {
      assert.ok(html.includes(`<code>${path}</code></td><td><code>${get["x-required-scope"]}</code>`), path);
    }
    for (const { properties } of Object.values(spec.components.schemas)) {
      for (const name of Object.keys(properties)) assert.ok(html.includes(`<td><code>${name}</code></td>`), name);
    }
    assert.match(html, /href="content-api\.openapi\.json"/);
    assert.match(html, /href="downloads\/content-agent\.zip"/);
  });
}

test("English quickstart covers both report fields and downloadable metadata", () => {
  const quickstart = en.split('id="api-overview"')[1].split("</section>")[0];
  for (const term of ["KCD_API_KEY", "REPORT_ID/download", "artifacts?kind=metadata",
    "artifacts/report-metadata", "artifacts/ARTIFACT_ID", "--output metadata.json"]) {
    assert.ok(quickstart.includes(term), term);
  }
});
