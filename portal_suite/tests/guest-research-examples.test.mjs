import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const source = await readFile(new URL("../site_src/assets/guest-research-home.js", import.meta.url), "utf8");

function scenario(examples, { value = "", focused = false, ok = true } = {}) {
  const element = () => ({ textContent: "published", setAttribute(key, val) { this[key] = val; } });
  const slots = [element(), element()], links = [element(), element()], calls = [];
  const home = {
    querySelector: () => ({ value }), contains: () => focused,
    querySelectorAll: selector => selector === "[data-weekly-prompt]" ? slots : links,
  };
  const context = { home, document: { activeElement: {} }, fetch: async (path, init) => {
    calls.push([path, init.credentials]);
    return { ok, json: async () => ({ examples }) };
  } };
  const run = vm.runInNewContext(source.replace("export function startGuestResearch", "function startGuestResearch")
      + "\nrefreshExamples(home)", context);
  return { run, slots, links, calls };
}

test("weekly examples bind the suggested question and its verified material together", async () => {
  const row = { label: "存储芯片", question: "不同机构如何看待存储芯片的需求？", path: "/reports/topics/tech-ai-semis/" };
  const s = scenario([row, { ...row, path: "https://example.invalid/" }]);
  await s.run;
  assert.deepEqual(s.calls, [["/api/research-examples", "omit"]]);
  assert.equal(s.slots[0]["data-research-prompt"], row.question);
  assert.equal(s.links[0].href, row.path);
  assert.equal(s.slots[1].textContent, "published");
  assert.equal(s.links[1].textContent, "published");
});

test("keep the static examples when a visitor has started or data is absent", async () => {
  for (const opts of [{ value: "已开始" }, { focused: true }, { ok: false }, {}]) {
    const s = scenario([], opts);
    await s.run;
    assert.equal(s.slots[0].textContent, "published");
    assert.equal(s.links[0].textContent, "published");
  }
});
