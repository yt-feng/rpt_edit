import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";
import { compareAdminUsers, directoryMatches, adminUserPage, bindAdminPasswordReset } from "../site_src/assets/admin-users.js";

const appPath = new URL("../site_src/assets/app.js", import.meta.url);
const usersSource = await readFile(new URL("../site_src/assets/admin-users.js", import.meta.url), "utf8");
const appSource = await readFile(appPath, "utf8");

function extractFunction(source, name) {
  const marker = `function ${name}(`;
  const start = source.indexOf(marker);
  assert.notEqual(start, -1, `${name} must exist`);
  const bodyStart = source.indexOf("{", source.indexOf(")", start));
  let depth = 0;
  for (let index = bodyStart; index < source.length; index += 1) {
    if (source[index] === "{") depth += 1;
    else if (source[index] === "}") {
      depth -= 1;
      if (depth === 0) return source.slice(start, index + 1);
    }
  }
  throw new Error(`${name} body is incomplete`);
}

test("admin users sort active accounts by recent login or registration and disabled accounts last", () => {
  const users = [
    { email: "disabled@example.invalid", disabled: true, last_login_at: "2026-08-24T10:00:00Z", created_at: "2026-08-24T10:00:00Z" },
    { email: "old@example.invalid", disabled: false, last_login_at: "2026-06-01T00:00:00Z", created_at: "2026-05-01T00:00:00Z" },
    { email: "new@example.invalid", disabled: false, last_login_at: "", created_at: "2026-08-23T00:00:00Z" },
    { email: "recent@example.invalid", disabled: false, last_login_at: "2026-08-24T00:00:00Z", created_at: "2026-01-01T00:00:00Z" },
  ];
  users.sort(compareAdminUsers);
  assert.deepEqual(users.map((user) => user.email), [
    "recent@example.invalid",
    "new@example.invalid",
    "old@example.invalid",
    "disabled@example.invalid",
  ]);
});

test("admin password reset UI selects a user and sends only an explicit confirmation", () => {
  assert.match(usersSource, /id="accountAdminPasswordResetEmail"/u);
  assert.match(usersSource, /重置为 123456/u);
  const resetRequest = extractFunction(usersSource, "resetAdminUserPassword");
  assert.match(resetRequest, /account-admin\/user-password-reset/u);
  assert.match(resetRequest, /JSON\.stringify\(\{ email, confirm_reset: true \}\)/u);
  assert.doesNotMatch(resetRequest, /password\s*:/u);
  assert.match(usersSource, /确认把 \$\{email\} 的密码重置为 123456/u);
});

function directory() {
  const rows = Array.from({ length: 832 }, (_, index) => ({
    id: String(index), username: "member" + index, email: "user" + index + "@example.invalid", role: "user",
  }));
  rows[0].role = "super";
  rows[1].role = "operator";
  rows[831].username = "member";
  return rows;
}

test("both searches prioritize an exact match on the last page and never truncate the reset list", () => {
  const rows = directory();
  assert.equal(directoryMatches(rows, "", true).length, 830);
  assert.equal(directoryMatches(rows, "member", true)[0], rows[831]);
  assert.equal(adminUserPage(rows, "ＭＥＭＢＥＲ", 0).rows[0], rows[831]);
  assert.deepEqual(directoryMatches(rows, " USER831@EXAMPLE.invalid ", true), [rows[831]]);
  assert.deepEqual(directoryMatches(rows, rows[0].email, true), []);
  assert.deepEqual(directoryMatches(rows, rows[1].email, true), []);
  assert.deepEqual(directoryMatches(rows, "absent", true), []);
});

test("an appeal link opens only the super-admin search or login, without selecting or resetting", () => {
  for (const role of ["super", "operator", "user", "guest"]) {
    const gate = { classList: { toggle() {} }, addEventListener() {} };
    const opened = [];
    const ctx = {
      URLSearchParams,
      document: { getElementById: () => gate, addEventListener() {} },
      window: { location: { hash: "#admin-user-search=sample%2B1%40example.org", search: "", pathname: "/" },
        history: { replaceState(_state, _title, url) { assert.equal(url, "/"); } } },
      loadAuthSession: () => role === "guest" ? null : { user: { role } },
      isSuperSession: () => role === "super",
      showAccountAdminModal: (_url, search) => opened.push(["directory", search]),
      showAccountModal: (_url, context) => opened.push([context.mode, context.adminSearch]),
    };
    vm.runInNewContext(`(${extractFunction(appSource, "initAdminGate")})("/api")`, ctx);
    assert.deepEqual(opened, role === "super" ? [["directory", "sample+1@example.org"]]
      : role === "guest" ? [["login", "sample+1@example.org"]] : []);
  }
});

test("row and picker share one confirmation, clear stale selections and prevent duplicate writes", async (t) => {
  function element() {
    const listeners = {};
    return {
      value: "", dataset: {}, children: [], attrs: {},
      addEventListener(type, handler) { listeners[type] = handler; },
      emit(type, details) { return listeners[type]({ preventDefault() {}, ...details }); },
      replaceChildren(...nodes) { this.children = nodes; },
      setAttribute(key, value) { this.attrs[key] = value; },
      removeAttribute(key) { delete this.attrs[key]; },
      scrollIntoView() {}, focus() { document.activeElement = this; this.emit("focus"); },
    };
  }
  const input = element(), list = element(), hint = element(), submit = element(), form = element();
  const users = element(), tools = element(), status = element(), userSearch = element();
  form.querySelector = (key) => ({ input, '[role="listbox"]': list, small: hint, button: submit })[key];
  tools.insertAdjacentHTML = () => {};
  tools.querySelector = () => form;
  const rows = directory(), user = rows.at(-1);
  const button = { dataset: { email: user.email } };
  users.querySelectorAll = () => [button];
  const click = () => users.emit("click", { target: { closest: () => button } });
  const targets = { users, usersStatus: status, passwordTools: tools, userSearch, usersComplete: true,
    userDirectory: new Map(rows.map((row) => [row.email, row])) };
  const sent = [], prompts = [];
  let accept = false, complete;
  globalThis.document = { createElement: element };
  globalThis.window = { confirm(text) { prompts.push(text); return accept; } };
  t.after(() => { delete globalThis.document; delete globalThis.window; });
  bindAdminPasswordReset(targets, (email) => new Promise((done) => { sent.push(email); complete = done; }), () => {});
  tools.open = true;
  tools.emit("toggle");
  assert.equal(list.children.length, 830);
  input.value = "member";
  input.emit("input");
  input.emit("keydown", { key: "ArrowDown" });
  input.emit("keydown", { key: "Enter" });
  assert.equal(submit.disabled, false);
  assert.ok(input.value.includes(user.email));
  assert.equal(sent.length, 0);
  await form.emit("submit");
  assert.equal(sent.length, 0);
  assert.ok(prompts[0].includes(user.username) && prompts[0].includes(user.email));
  input.value = "other";
  input.emit("input");
  assert.equal(submit.disabled, true);
  assert.equal(list.hidden, true);
  accept = true;
  await form.emit("submit");
  assert.equal(sent.length, 0);
  const pending = click();
  await click();
  assert.deepEqual(sent, [user.email]);
  complete();
  await pending;
  assert.match(status.textContent, /已将.*123456/u);
  assert.equal(button.disabled, false);
  userSearch.value = user.email;
  targets.refreshPasswordPicker();
  assert.equal(input.value, user.email);
  input.emit("focus");
  assert.equal(list.children.length, 1);
  list.emit("click", { target: { closest: () => list.children[0] } });
  const pendingForm = form.emit("submit");
  await click();
  assert.deepEqual(sent, [user.email, user.email]);
  complete();
  await pendingForm;
  assert.equal(submit.disabled, true);
  assert.equal(input.value, "");
});
