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

test("localized research registration and application keep their fields and translate updated UI labels", () => {
  const locale = "en";
  const observers = [];
  const element = (children = [], attributes = {}) => ({
    nodeType: 1, childNodes: children, attributes,
    getAttribute(name) { return this.attributes[name] || null; },
    setAttribute(name, value) { this.attributes[name] = value; },
    closest() { return this; },
  });
  const text = nodeValue => ({ nodeType: 3, nodeValue });
  const label = text("  常用邮箱\n");
  const secretValue = "我的研究账号";
  const input = element([], { placeholder: "请填写对应账号或手机号", value: secretValue });
  const form = element([label, input]);
  const modal = { querySelectorAll: () => [form] };
  const document = { body: {}, getElementById: () => modal };
  class MutationObserver {
    constructor(callback) { this.callback = callback; observers.push(this); }
    observe() {}
    disconnect() {}
  }
  vm.runInNewContext(source.replace("export function startGuestResearch", "function startGuestResearch")
    + "\nlocalizeGuestAccountForms(locale)", { document, Node: { ELEMENT_NODE: 1, TEXT_NODE: 3 }, locale, MutationObserver });
  assert.equal(label.nodeValue, "  Email\n");
  assert.equal(input.attributes.placeholder, "Enter the username or phone number");
  assert.equal(input.attributes.value, secretValue);
  const message = text("申请已记录");
  observers[1].callback([{ type: "childList", target: form, addedNodes: [message] }]);
  assert.equal(message.nodeValue, "Application received");
  const outside = text(secretValue);
  observers[1].callback([{ type: "childList", target: elementOutside(), addedNodes: [outside] }]);
  assert.equal(outside.nodeValue, secretValue);

  function elementOutside() { return { closest() { return null; } }; }
});
